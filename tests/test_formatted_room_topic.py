"""A Remote User Room's topic is its ghost's bio; with
bridge.use_msc4589_formatted_displayname on, a bio with custom emoji
(NIP-30) also gets an HTML version (m.topic) showing them.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest

from bridge import remote as remote_module
from bridge.render import ROOM_TOPIC_FIELD, build_formatted_topic, room_topic_content
from bridge.repository import RemoteAccount

PUBKEY = "b" * 64
GHOST = f"@nostr_{PUBKEY}:example.org"
CAT = "mxc://example.org/cat"


def _app(config, homeserver, repository, *, enabled: bool) -> SimpleNamespace:
    bridge = dataclasses.replace(config.bridge, use_msc4589_formatted_displayname=enabled)
    return SimpleNamespace(state=SimpleNamespace(
        config=dataclasses.replace(config, bridge=bridge), homeserver=homeserver, repository=repository,
    ))


def _profile_event(about: str, created_at: int) -> dict:
    return {"id": f"{created_at:064x}", "sig": "0" * 128, "kind": 0, "pubkey": PUBKEY, "created_at": created_at,
            "tags": [["emoji", "cat", CAT]], "content": json.dumps({"name": "Bob", "about": about})}


@pytest.fixture
def setup(config, homeserver, repository, monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(remote_module, "apply_profile_fields", nothing)
    room = asyncio.run(homeserver.create_room(as_user_id=GHOST, name="placeholder"))
    remote = RemoteAccount(pubkey=PUBKEY, ghost_user_id=GHOST, room_id=room)
    return homeserver, repository, remote, room


def _apply(app, remote, about, created_at):
    return asyncio.run(remote_module.apply_profile(app, remote, _profile_event(about, created_at)))


def _topic(homeserver, room):
    return asyncio.run(homeserver.get_room_state(room, "m.room.topic", as_user_id=GHOST))


def test_room_topic_content() -> None:
    assert room_topic_content("hi", None) == {"topic": "hi"}
    assert room_topic_content("hi", "<b>hi</b>") == {"topic": "hi", ROOM_TOPIC_FIELD: {"m.text": [
        {"mimetype": "text/html", "body": "<b>hi</b>"}, {"mimetype": "text/plain", "body": "hi"},
    ]}}


def test_build_formatted_topic_escapes_and_keeps_lines() -> None:
    raw = {"tags": [["emoji", "cat", CAT]], "content": ""}
    html_topic = asyncio.run(build_formatted_topic(SimpleNamespace(), raw, GHOST, "a<b> :cat:\n:dog:"))
    assert html_topic == (f'a&lt;b&gt; <img data-mx-emoticon height="32" src="{CAT}" alt=":cat:" title=":cat:">'
                          "<br>:dog:")
    assert asyncio.run(build_formatted_topic(SimpleNamespace(), raw, GHOST, "no emoji :dog:")) is None


def test_a_bio_with_emoji_gets_an_html_topic(config, setup) -> None:
    homeserver, repository, remote, room = setup
    app = _app(config, homeserver, repository, enabled=True)
    remote = _apply(app, remote, "hi :cat:", 10)
    topic = _topic(homeserver, room)
    assert topic["topic"] == "hi :cat:"
    assert f'src="{CAT}"' in topic[ROOM_TOPIC_FIELD]["m.text"][0]["body"]
    # The emoji gone from the bio: the HTML version goes too.
    _apply(app, remote, "hi", 20)
    assert _topic(homeserver, room) == {"topic": "hi"}


def test_off_keeps_plain_topics_and_leaves_an_html_one(config, setup) -> None:
    homeserver, repository, remote, room = setup
    remote = _apply(_app(config, homeserver, repository, enabled=False), remote, "hi :cat:", 10)
    assert _topic(homeserver, room) == {"topic": "hi :cat:"}
    remote = _apply(_app(config, homeserver, repository, enabled=True), remote, "hi :cat:", 20)
    assert ROOM_TOPIC_FIELD in _topic(homeserver, room)
    # Turned off again with the same bio: the HTML version already there stays.
    _apply(_app(config, homeserver, repository, enabled=False), remote, "hi :cat:", 30)
    assert ROOM_TOPIC_FIELD in _topic(homeserver, room)
