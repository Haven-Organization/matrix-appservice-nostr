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
from bridge.widget_browse import reaction_pills, tally

POST = "a" * 64
REMOTE = "b" * 64
PREFIX = "@nostr_"
GHOST = "@nostr_bbbb:example.org"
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



def test_reaction_pills_are_the_emoji_reactions_most_first():
    events = [
        _event("1", 7, "u1", "+"),
        _event("2", 7, "u2", "🔥"),
        _event("3", 7, "u3", "🔥"),
        _event("4", 7, "u4", "-"),
        _event("5", 7, "u5", ":blob:", tags=[["e", POST], ["emoji", "blob", "https://img.example.org/blob.png"]]),
        _event("6", 7, "u6", ":nopic:"),  # a shortcode with no image: not shown
    ]
    assert reaction_pills(tally(events, [POST])[POST]) == [
        {"name": "🔥", "url": None, "count": 2},
        {"name": "blob", "url": "https://img.example.org/blob.png", "count": 1},
    ]

def test_fetch_counts_shapes_the_tally(monkeypatch):
    async def fake_tally(app, ids, relays, auth=None, *, verify=False, exclude=frozenset()):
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
        # The post's Matrix reactions.
        self.reactions: list[dict] = []
        # Other Matrix events, by event id (repost cards and records).
        self.events: dict[str, dict] = {}
        self.state: dict[tuple[str, str], dict] = {}
        self.state_senders: list[tuple[str, str]] = []
        self.creator = BOT

    async def get_relations(self, room_id, event_id, rel_type, *, as_user_id, limit=100, from_token=None):
        assert rel_type == "m.annotation"
        return {"chunk": [r for r in self.reactions if r["content"]["m.relates_to"]["event_id"] == event_id]}

    async def latest_relation(self, room_id, event_id, rel_type, event_type, *, as_user_id):
        mine = [e for e in self.sent if e["content"]["m.relates_to"]["event_id"] == event_id]
        return mine[-1] if mine else None

    async def get_full_state(self, room_id, *, as_user_id):
        return [
            {"type": t, "state_key": "", "sender": self.creator if t == "m.room.create" else BOT, "content": dict(c)}
            for (r, t), c in self.state.items()
            if r == room_id
        ]

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        self.state[(room_id, event_type)] = content
        self.state_senders.append((event_type, as_user_id))
        return "$state"

    async def send_message_event(self, room_id, content, *, as_user_id, event_type="m.room.message", ts=None):
        self.sent.append({"type": event_type, "sender": as_user_id, "content": content})
        return f"$counts{len(self.sent)}"

    async def get_event(self, room_id, event_id, *, as_user_id, decrypt=False):
        return self.events.get(event_id)


def _config(**bridge):
    return SimpleNamespace(
        bridge=SimpleNamespace(post_counts=True, post_counts_refresh_seconds=300, **bridge),
        appservice=SimpleNamespace(bot_localpart="nostr", user_prefix="nostr_"),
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

    async def fake_fetch(app, post_id, pubkey, exclude=frozenset()):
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


# -- net of what Matrix shows ---------------------------------------------------------------


def _reaction(event_id: str, key: str, sender: str = "@someone:example.org") -> dict:
    return {"type": "m.reaction", "event_id": event_id, "sender": sender,
            "content": {"m.relates_to": {"rel_type": "m.annotation", "event_id": "$post", "key": key}}}


def _stored(app, eid: str, kind: int, matrix_event_id: str, pubkey: str = "c" * 64) -> None:
    run(app.state.repository.put_event(EventRow(id=eid, pubkey=pubkey, kind=kind, created_at=1, sig="0" * 128,
                                                source="{}", room_id="!room:example.org",
                                                matrix_event_id=matrix_event_id)))


def test_matrix_reactions_map_to_the_nostr_events_they_stand_for():
    app = _app()
    _stored(app, "1" * 64, 7, "$ghost_like")  # a ghost's reaction, mirrored in from a kind 7
    _stored(app, "2" * 64, 7, "$our_like", pubkey="d" * 64)  # a local user's like, signed here
    _stored(app, "3" * 64, 6, "$our_repost", pubkey="d" * 64)  # a local user's 🔁, a kind 6
    app.state.homeserver.reactions = [
        _reaction("$ghost_like", "👍", "@nostr_cccc:example.org"),
        _reaction("$our_like", "👍"),
        _reaction("$our_repost", "🔁"),
        _reaction("$matrix_only", "🔥"),  # never sent anywhere: nothing to leave out
    ]
    shown = run(post_counts.shown_in_matrix(app, "!room:example.org", "$post", BOT))
    assert shown == {
        "1" * 64, "2" * 64, "3" * 64,
        ("c" * 64, "+"), ("d" * 64, "+"), ("d" * 64, "repost"),
    }


def test_the_tally_leaves_out_what_matrix_shows(monkeypatch):
    from bridge import widget_browse

    events = [
        _event("1" * 64, 7, "u1", "+"),
        _event("2" * 64, 7, "u2", "+"),
        _event("3" * 64, 6, "u2"),
        _event("4" * 64, 7, "u3", "🔥"),
    ]

    async def fake_query(app, relays, filters, auth, timeout=None):
        return list(events)

    monkeypatch.setattr(widget_browse, "_query", fake_query)
    full = run(widget_browse.post_tally(None, [POST], ["wss://relay.example"]))[POST]
    net = run(widget_browse.post_tally(None, [POST], ["wss://relay.example"], exclude={"1" * 64, "3" * 64}))[POST]
    assert (full["likes"], full["reposts"], full["reactions"]) == (2, 1, {"🔥": 1})
    assert (net["likes"], net["reposts"], net["reactions"]) == (1, 0, {"🔥": 1})


def test_a_reaction_shown_in_matrix_covers_the_same_one_made_in_a_nostr_app(monkeypatch):
    from bridge import widget_browse

    events = [
        _event("1" * 64, 7, "u1", "+"),  # liked from a Nostr app first
        _event("2" * 64, 7, "u1", "+"),  # then 👍 in Matrix, signed by the bridge
        _event("3" * 64, 7, "u2", "+"),
        _event("4" * 64, 16, "u1"),
        _event("5" * 64, 7, "u1", "🔥"),
    ]

    async def fake_query(app, relays, filters, auth, timeout=None):
        return list(events)

    monkeypatch.setattr(widget_browse, "_query", fake_query)
    net = run(widget_browse.post_tally(None, [POST], ["wss://relay.example"],
                                       exclude={"2" * 64, ("u1", "+"), ("u1", "repost")}))[POST]
    assert (net["likes"], net["reposts"], net["reactions"]) == (1, 0, {"🔥": 1})


def test_counts_are_fetched_net_and_marked(monkeypatch):
    app = _app()
    _stored(app, "1" * 64, 7, "$our_like")
    app.state.homeserver.reactions = [_reaction("$our_like", "👍")]
    asked = []

    async def fake_fetch(app_, post_id, pubkey, exclude=frozenset()):
        asked.append(set(exclude))
        return {"likes": 0, "reposts": 0, "replies": 0} if len(asked) == 1 else {"likes": 3, "reposts": 0, "replies": 0}

    monkeypatch.setattr(post_counts, "fetch_counts", fake_fetch)
    run(post_counts._refresh(app, POST, interaction=True))
    # Only our own like was there: nothing left once it's taken out.
    assert asked == [{"1" * 64, ("c" * 64, "+")}] and app.state.homeserver.sent == []
    run(post_counts._refresh(app, POST, interaction=True))
    content = app.state.homeserver.sent[0]["content"]
    assert content["likes"] == 3 and content["matrix_excluded"] == ["likes", "reposts", "reactions"]


def test_an_old_event_without_matrix_excluded_is_rewritten_once(monkeypatch):
    app = _app()
    app.state.homeserver.sent.append({
        "type": post_counts.COUNTS_EVENT_TYPE, "sender": BOT,
        "content": {"likes": 2, "reposts": 0, "replies": 0, "fetched_at": 1, "m.relates_to": {"event_id": "$post"}},
    })
    _feed(monkeypatch, [{"likes": 2, "reposts": 0, "replies": 0}, {"likes": 2, "reposts": 0, "replies": 0}])
    run(post_counts._refresh(app, POST, interaction=True))
    assert len(app.state.homeserver.sent) == 2
    assert app.state.homeserver.sent[1]["content"]["matrix_excluded"] == post_counts.MATRIX_EXCLUDED
    run(post_counts._refresh(app, POST, interaction=True))
    assert len(app.state.homeserver.sent) == 2  # now unchanged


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


# -- reposts shown as MSC4501 records -------------------------------------------------------

REPOST_REL = "org.matrix.msc4501.social.repost"


def _record(event_id: str, target: str, sender: str, **extra) -> dict:
    return {"event_id": event_id, "type": "m.room.message", "sender": sender,
            "content": {"body": "x", "org.matrix.msc4501.social.relates_to": {
                "rel_type": REPOST_REL, "event_id": target, "room_id": "!room:example.org"}, **extra}}


def _stored_repost(app, eid: str, pubkey: str, *, room_id=None, matrix_event_id=None, scope="public", kind=6) -> None:
    run(app.state.repository.put_event(EventRow(
        id=eid, pubkey=pubkey, kind=kind, created_at=1, sig="0" * 128, source="{}", room_id=room_id,
        matrix_event_id=matrix_event_id, scope=scope, tags=(("e", POST),),
    )))


def test_reposts_shown_as_records_are_left_out():
    app = _app()
    local = run(app.state.repository.insert_id(
        name="q", matrix_user_id="@q:example.org", pubkey="d" * 64, secret_key="v1:x", key_origin="generated",
        created_at="2026-12-13T00:00:00Z",
    ))
    run(app.state.repository.add_follow(local.id, "e" * 64, "2026-12-13T00:00:00Z"))
    homeserver = app.state.homeserver
    homeserver.events = {
        "$card": _record("$card", "$post", "@nostr_eeee:example.org"),  # a followed reposter's card
        "$record": _record("$record", "$post", "@q:example.org"),  # a local repost made from a record
        "$elsewhere": _record("$elsewhere", "$other", "@q:example.org"),  # a record of something else
    }
    _stored_repost(app, "1" * 64, "e" * 64, room_id="!ghost:example.org", matrix_event_id="$card", scope="followed")
    _stored_repost(app, "2" * 64, "d" * 64, room_id="!profile:example.org", matrix_event_id="$record", kind=16)
    _stored_repost(app, "3" * 64, "f" * 64)  # made only on Nostr or from the widget: no Matrix event
    _stored_repost(app, "4" * 64, "9" * 64, room_id="!profile:example.org", matrix_event_id="$elsewhere")
    shown = run(post_counts.reposts_shown_in_matrix(app, POST, "!room:example.org", "$post", BOT))
    assert shown == {"1" * 64, ("e" * 64, "repost"), "2" * 64, ("d" * 64, "repost")}


def test_a_repost_record_is_netted_in_the_stored_counts(monkeypatch):
    app = _app()
    app.state.homeserver.events = {"$record": _record("$record", "$post", "@q:example.org")}
    _stored_repost(app, "2" * 64, "d" * 64, room_id="!profile:example.org", matrix_event_id="$record")
    asked = []

    async def fake_fetch(app_, post_id, pubkey, exclude=frozenset()):
        asked.append(set(exclude))
        return {"likes": 1, "reposts": 0}

    monkeypatch.setattr(post_counts, "fetch_counts", fake_fetch)
    run(post_counts._refresh(app, POST, interaction=True))
    assert asked == [{"2" * 64, ("d" * 64, "repost")}]


def _senders_fake(fake_cls, bot_level):
    fake = fake_cls()
    fake.state[("!room", "m.room.create")] = {"room_version": "11"}
    fake.state[("!room", "m.room.power_levels")] = {
        "users": {BOT: bot_level, "@admin:example.org": 100},
        "state_default": 50,
        "events": {"m.room.power_levels": 100},
    }
    fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)] = {"senders": ["@other_bridge:example.org"]}
    return fake


def test_senders_list_names_the_bot_and_locks_its_level():
    post_counts._LISTED.clear()
    fake = _senders_fake(FakeHomeserver, 100)
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    senders = fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)]["senders"]
    assert senders == ["@other_bridge:example.org", BOT]
    levels = fake.state[("!room", "m.room.power_levels")]
    assert levels["events"][post_counts.SENDERS_EVENT_TYPE] == 100
    assert levels["users"]["@admin:example.org"] == 100
    # Checked once a while, not on every counts event.
    writes = len(fake.state_senders)
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert len(fake.state_senders) == writes


def test_senders_list_without_power_to_lock_it():
    post_counts._LISTED.clear()
    fake = _senders_fake(FakeHomeserver, 50)
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert BOT in fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)]["senders"]
    assert post_counts.SENDERS_EVENT_TYPE not in fake.state[("!room", "m.room.power_levels")]["events"]


def test_senders_list_already_naming_the_bot_is_left_alone():
    post_counts._LISTED.clear()
    fake = _senders_fake(FakeHomeserver, 100)
    fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)] = {"senders": [BOT]}
    fake.state[("!room", "m.room.power_levels")]["events"][post_counts.SENDERS_EVENT_TYPE] = 100
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert fake.state_senders == []


def test_senders_list_in_a_ghosts_own_v12_room():
    # The ghost created the room, so it outranks everyone without being
    # in the users list, and the bot has no power there.
    post_counts._LISTED.clear()
    fake = FakeHomeserver()
    fake.creator = GHOST
    fake.state[("!room", "m.room.create")] = {"room_version": "12"}
    fake.state[("!room", "m.room.power_levels")] = {"users": {}, "state_default": 50, "events": {"m.room.power_levels": 100}}
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)]["senders"] == [BOT]
    assert fake.state[("!room", "m.room.power_levels")]["events"][post_counts.SENDERS_EVENT_TYPE] == 100
    assert {sender for _, sender in fake.state_senders} == {GHOST}


def test_senders_list_not_written_by_someone_elses_creator():
    post_counts._LISTED.clear()
    fake = FakeHomeserver()
    fake.creator = "@someone:example.org"
    fake.state[("!room", "m.room.create")] = {"room_version": "12"}
    fake.state[("!room", "m.room.power_levels")] = {"users": {}, "state_default": 50}
    assert not run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert fake.state_senders == []
