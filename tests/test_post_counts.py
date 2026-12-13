"""External post counts (bridge.post_counts): the relay tally, the hidden
counts event, and when it's refreshed."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from bridge import post_counts
from bridge.repository import EventRow
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.widget_browse import tally

POST = "a" * 64
REMOTE = "b" * 64
BOT = "@nostr:example.org"


def run(coroutine):
    return asyncio.run(coroutine)


def _event(eid: str, kind: int, pubkey: str, content: str = "", tags=None) -> dict:
    return {"id": eid, "kind": kind, "pubkey": pubkey, "content": content, "tags": tags or [["e", POST]],
            "created_at": 1, "sig": "0" * 128}


# -- the tally --------------------------------------------------------------------------------


def test_tally_counts_each_event_and_each_author_once():
    events = [
        _event("1", 7, "u1", "+"),
        _event("1", 7, "u1", "+"),  # the same event from another relay
        _event("2", 7, "u1", ""),  # the same author liking again
        _event("3", 7, "u2", "🔥"),
        _event("4", 7, "u3", "🔥"),
        _event("5", 7, "u3", "🔥"),  # u3 again
        _event("6", 7, "u4", "-"),
        _event("7", 7, "u5", ":blob:", tags=[["e", POST], ["emoji", "blob", "https://img.example.org/blob.png"]]),
        _event("8", 6, "u1"),
        _event("9", 16, "u1"),  # a generic repost by the same author
        _event("10", 6, "u2"),
        _event("11", 1, "u6", "a reply", tags=[["e", POST, "", "root"]]),
        _event("12", 1, "u6", "another", tags=[["e", POST, "", "root"]]),
        _event("13", 7, "u7", "+", tags=[["e", "other"]]),
    ]
    entry = tally(events, [POST])[POST]
    assert entry["likes"] == 1
    assert entry["reactions"] == {"🔥": 2, "-": 1, ":blob:": 1}
    assert entry["emoji"] == {":blob:": "https://img.example.org/blob.png"}
    assert entry["reposts"] == 2
    assert entry["replies"] == 2


def test_fetch_counts_shapes_the_tally(monkeypatch):
    async def fake_tally(app, ids, relays, auth=None, *, verify=False):
        assert verify
        return {POST: {"likes": 3, "reposts": 0, "replies": 1, "reactions": {"🔥": 1, ":blob:": 2},
                       "emoji": {":blob:": "https://img.example.org/blob.png"}}}

    async def fake_mxc(app, url, ghost):
        return "mxc://example.org/blob"

    async def relays(app, pubkey):
        return ["wss://relay.one.example"]

    monkeypatch.setattr("bridge.widget_browse.post_tally", fake_tally)
    monkeypatch.setattr("bridge.inbound._emoji_mxc", fake_mxc)
    monkeypatch.setattr(post_counts, "_relays_for", relays)
    app = SimpleNamespace(state=SimpleNamespace(config=_config()))
    counts = run(post_counts.fetch_counts(app, POST, REMOTE))
    assert counts == {
        "likes": 3, "reposts": 0, "replies": 1,
        "reactions": [{"key": ":blob:", "count": 2, "mxc": "mxc://example.org/blob"}, {"key": "🔥", "count": 1}],
    }


# -- the counts event -------------------------------------------------------------------------


class FakeHomeserver:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def latest_relation(self, room_id, event_id, rel_type, event_type, *, as_user_id):
        mine = [e for e in self.sent if e["content"]["m.relates_to"]["event_id"] == event_id]
        return mine[-1] if mine else None

    async def send_message_event(self, room_id, content, *, as_user_id, event_type="m.room.message", ts=None):
        self.sent.append({"type": event_type, "sender": as_user_id, "content": content})
        return f"$counts{len(self.sent)}"


def _config(**bridge):
    return SimpleNamespace(
        bridge=SimpleNamespace(post_counts=True, post_counts_refresh_seconds=300, **bridge),
        appservice=SimpleNamespace(bot_localpart="nostr"),
        homeserver=SimpleNamespace(server_name="example.org"),
    )


def _app(pubkey: str = REMOTE):
    repository = SqliteBridgeRepository(":memory:")
    run(repository.put_event(EventRow(id=POST, pubkey=pubkey, kind=1, created_at=1, sig="0" * 128, source="{}",
                                      room_id="!room:example.org", matrix_event_id="$post")))
    return SimpleNamespace(state=SimpleNamespace(config=_config(), repository=repository, homeserver=FakeHomeserver()))


@pytest.fixture(autouse=True)
def _fresh_state():
    post_counts._last_refresh.clear()
    post_counts._waiting.clear()
    yield
    post_counts._last_refresh.clear()
    post_counts._waiting.clear()


def _feed(monkeypatch, sequence: list[dict | None]):
    calls = []

    async def fake_fetch(app, post_id, pubkey):
        calls.append(post_id)
        return sequence.pop(0)

    monkeypatch.setattr(post_counts, "fetch_counts", fake_fetch)
    return calls


def test_only_changed_nonzero_counts_are_stored(monkeypatch):
    app = _app()
    sent = app.state.homeserver.sent
    _feed(monkeypatch, [
        {"likes": 0, "reposts": 0, "replies": 0},
        {"likes": 2, "reposts": 0, "replies": 0, "reactions": [{"key": "🔥", "count": 1}]},
        {"likes": 2, "reposts": 0, "replies": 0, "reactions": [{"key": "🔥", "count": 1}]},
        {"likes": 0, "reposts": 0, "replies": 0},
    ])
    run(post_counts._refresh(app, POST, interaction=True))
    assert sent == []  # nothing to count yet
    run(post_counts._refresh(app, POST, interaction=True))
    assert len(sent) == 1
    content = sent[0]["content"]
    assert sent[0]["type"] == post_counts.COUNTS_EVENT_TYPE and sent[0]["sender"] == BOT
    assert content["likes"] == 2 and content["reactions"] == [{"key": "🔥", "count": 1}]
    assert content["source"] == "relays" and isinstance(content["fetched_at"], int)
    assert content["m.relates_to"] == {"rel_type": "m.reference", "event_id": "$post"}
    run(post_counts._refresh(app, POST, interaction=True))
    assert len(sent) == 1  # unchanged
    run(post_counts._refresh(app, POST, interaction=True))
    assert len(sent) == 2 and sent[1]["content"]["likes"] == 0  # back to nothing, said


def test_an_import_after_a_recent_event_isnt_fetched_again(monkeypatch):
    app = _app()
    app.state.homeserver.sent.append({
        "type": post_counts.COUNTS_EVENT_TYPE, "sender": BOT,
        "content": {"likes": 1, "fetched_at": int(time.time() * 1000), "m.relates_to": {"event_id": "$post"}},
    })
    calls = _feed(monkeypatch, [{"likes": 5, "reposts": 0, "replies": 0}])
    run(post_counts._refresh(app, POST, interaction=False))
    assert calls == []
    run(post_counts._refresh(app, POST, interaction=True))  # an interaction still asks
    assert calls == [POST]


def test_a_local_users_post_is_never_fetched(monkeypatch):
    app = _app()

    async def ours(pubkey):
        return object() if pubkey == REMOTE else None

    app.state.repository.get_id_by_pubkey = ours
    calls = _feed(monkeypatch, [{"likes": 5, "reposts": 0, "replies": 0}])
    run(post_counts._refresh(app, POST, interaction=True))
    assert calls == [] and app.state.homeserver.sent == []


def _runs(monkeypatch):
    runs = []

    async def fake_run(app, post_id, *, interaction, delay=0):
        runs.append((post_id, interaction))

    monkeypatch.setattr(post_counts, "_run", fake_run)
    return runs


def test_interactions_inside_the_cooldown_make_one_later_refresh(monkeypatch):
    app = _app()
    app.state.config.bridge.post_counts_refresh_seconds = 0.2
    runs = _runs(monkeypatch)

    async def scenario():
        for _ in range(3):
            post_counts.refresh_counts(app, POST)
        await asyncio.sleep(0.05)
        assert runs == [(POST, True)]
        await asyncio.sleep(0.3)

    run(scenario())
    assert runs == [(POST, True), (POST, True)]


def test_an_import_inside_the_cooldown_is_dropped(monkeypatch):
    app = _app()
    runs = _runs(monkeypatch)

    async def scenario():
        post_counts.refresh_counts(app, POST, interaction=False)
        post_counts.refresh_counts(app, POST, interaction=False)
        await asyncio.sleep(0.05)

    run(scenario())
    assert runs == [(POST, False)]
    assert not post_counts._waiting


def test_turned_off_nothing_is_fetched(monkeypatch):
    app = _app()
    app.state.config.bridge.post_counts = False
    runs = _runs(monkeypatch)

    async def scenario():
        post_counts.refresh_counts(app, POST)
        await asyncio.sleep(0.05)

    run(scenario())
    assert runs == []


def test_settings_parse_and_default(tmp_path):
    from bridge.config import parse_config
    from tests.conftest import raw_config

    config = parse_config(raw_config())
    assert config.bridge.post_counts is True and config.bridge.post_counts_refresh_seconds == 300
    raw = raw_config()
    raw["bridge"].update({"post_counts": False, "post_counts_refresh_seconds": 60})
    config = parse_config(raw)
    assert config.bridge.post_counts is False and config.bridge.post_counts_refresh_seconds == 60
