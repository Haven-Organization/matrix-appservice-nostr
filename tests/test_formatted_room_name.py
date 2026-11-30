"""MSC4591: a Remote User Room's name carries its ghost's MSC4589 formatted
display name, under the same setting, and in the same m.room.name event.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta
from types import SimpleNamespace

import pytest

from bridge import remote as remote_module
from bridge.homeserver_client import HomeserverError
from bridge.render import FORMATTED_DISPLAYNAME_FIELD, FORMATTED_ROOM_NAME_FIELD, room_name_content
from bridge.repository import RemoteAccount

PUBKEY = "a" * 64
GHOST = f"@nostr_{PUBKEY}:example.org"
FORMATTED = 'Alice <img data-mx-emoticon src="mxc://example.org/cat" alt=":cat:">'


def _formatted(body: str) -> dict:
    return {"format": "org.matrix.custom.html", "formatted_body": body}


def _app(config, homeserver, repository, *, enabled: bool) -> SimpleNamespace:
    bridge = dataclasses.replace(config.bridge, use_msc4589_formatted_displayname=enabled)
    return SimpleNamespace(state=SimpleNamespace(
        config=dataclasses.replace(config, bridge=bridge), homeserver=homeserver, repository=repository,
    ))


def _profile_event(name: str, created_at: int) -> dict:
    return {"id": f"{created_at:064x}", "sig": "0" * 128, "kind": 0, "pubkey": PUBKEY, "created_at": created_at,
            "tags": [], "content": f'{{"name": "{name}"}}'}


@pytest.fixture
def setup(config, homeserver, repository, monkeypatch):
    async def fake_build(app, raw, ghost, name):
        return FORMATTED if ":cat:" in name else None

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(remote_module, "build_formatted_displayname", fake_build)
    monkeypatch.setattr(remote_module, "apply_profile_fields", nothing)
    room = asyncio.run(homeserver.create_room(as_user_id=GHOST, name="placeholder"))
    remote = RemoteAccount(pubkey=PUBKEY, ghost_user_id=GHOST, room_id=room)
    return homeserver, repository, remote, room


def _apply(app, remote, name, created_at):
    return asyncio.run(remote_module.apply_profile(app, remote, _profile_event(name, created_at)))


def _room_name(homeserver, room):
    return asyncio.run(homeserver.get_room_state(room, "m.room.name", as_user_id=GHOST))


def test_room_name_content() -> None:
    assert room_name_content("A", None) == {"name": "A"}
    assert room_name_content("A", "<b>A</b>") == {"name": "A", FORMATTED_ROOM_NAME_FIELD: _formatted("<b>A</b>")}


def test_a_formatted_name_reaches_the_room_name_too(config, setup) -> None:
    homeserver, repository, remote, room = setup
    app = _app(config, homeserver, repository, enabled=True)
    remote = _apply(app, remote, "Alice :cat:", 10)
    assert homeserver.profiles[GHOST][FORMATTED_DISPLAYNAME_FIELD] == _formatted(FORMATTED)
    assert _room_name(homeserver, room) == {"name": "Alice :cat:", FORMATTED_ROOM_NAME_FIELD: _formatted(FORMATTED)}
    # Renamed to a plain name: both formatted versions go.
    _apply(app, remote, "Alice", 20)
    assert _room_name(homeserver, room) == {"name": "Alice"}


def test_off_leaves_the_room_name_plain(config, setup) -> None:
    homeserver, repository, remote, room = setup
    app = _app(config, homeserver, repository, enabled=False)
    _apply(app, remote, "Alice :cat:", 10)
    assert _room_name(homeserver, room) == {"name": "Alice :cat:"}


def test_off_keeps_a_formatted_room_name_already_there(config, setup) -> None:
    homeserver, repository, remote, room = setup
    remote = _apply(_app(config, homeserver, repository, enabled=True), remote, "Alice :cat:", 10)
    # Turned off later, and the same profile re-published: nothing cleared.
    _apply(_app(config, homeserver, repository, enabled=False), remote, "Alice :cat:", 20)
    assert _room_name(homeserver, room)[FORMATTED_ROOM_NAME_FIELD] == _formatted(FORMATTED)


def _propagating(homeserver, monkeypatch, *, honours_msc4069: bool):
    """Profile writes copied into the ghost's rooms the way a homeserver
    does it: without the formatted name. Returns the member events sent."""
    sent = []
    real_state = homeserver.send_state_event
    for room_id in asyncio.run(homeserver.get_joined_rooms(as_user_id=GHOST)):
        member = {"membership": "join", **homeserver.profiles[GHOST]}
        asyncio.run(real_state(room_id, "m.room.member", member, as_user_id=GHOST, state_key=GHOST))

    async def send_state(room_id, event_type, content, *, as_user_id, state_key=""):
        if event_type == "m.room.member":
            sent.append(content)
        return await real_state(room_id, event_type, content, as_user_id=as_user_id, state_key=state_key)

    def copying(real):
        async def write(user_id, value, *, propagate=True):
            await real(user_id, value)
            if propagate or not honours_msc4069:
                profile = homeserver.profiles[user_id]
                content = {"membership": "join", **{k: profile[k] for k in ("displayname", "avatar_url") if k in profile}}
                for room_id in await homeserver.get_joined_rooms(as_user_id=user_id):
                    await send_state(room_id, "m.room.member", content, as_user_id=user_id, state_key=user_id)
        return write

    monkeypatch.setattr(homeserver, "send_state_event", send_state)
    for method in ("set_display_name", "set_avatar_url"):
        monkeypatch.setattr(homeserver, method, copying(getattr(homeserver, method)))
    return sent


def _with_msc4069(app):
    config = app.state.config
    app.state.config = dataclasses.replace(
        config, bridge=dataclasses.replace(config.bridge, use_msc4069_inhibit_propagation=True))
    return app


def _apply_picture(app, remote, name, picture, created_at):
    event = _profile_event(name, created_at)
    event["content"] = f'{{"name": "{name}", "picture": "{picture}"}}'
    return asyncio.run(remote_module.apply_profile(app, remote, event))


@pytest.mark.parametrize("honoured", [True, False])
def test_an_avatar_change_keeps_the_formatted_name_in_one_event(config, setup, monkeypatch, honoured) -> None:
    homeserver, repository, remote, room = setup

    async def upload(app, url, ghost):
        return f"mxc://example.org/{url[-1]}"

    monkeypatch.setattr(remote_module, "_upload_image", upload)
    app = _with_msc4069(_app(config, homeserver, repository, enabled=True))
    remote = _apply_picture(app, remote, "Alice :cat:", "https://img.example/1", 10)
    sent = _propagating(homeserver, monkeypatch, honours_msc4069=honoured)
    _apply_picture(app, remote, "Alice :cat:", "https://img.example/2", 20)
    assert len(sent) == (1 if honoured else 2)
    assert sent[-1]["avatar_url"] == "mxc://example.org/2" and sent[-1]["membership"] == "join"
    if honoured:
        assert sent[-1][FORMATTED_DISPLAYNAME_FIELD] == _formatted(FORMATTED)


def test_a_rename_and_new_avatar_are_one_event_each_room(config, setup, monkeypatch) -> None:
    homeserver, repository, remote, room = setup

    async def upload(app, url, ghost):
        return f"mxc://example.org/{url[-1]}"

    monkeypatch.setattr(remote_module, "_upload_image", upload)
    app = _with_msc4069(_app(config, homeserver, repository, enabled=True))
    remote = _apply_picture(app, remote, "Alice", "https://img.example/1", 10)
    sent = _propagating(homeserver, monkeypatch, honours_msc4069=True)
    remote = _apply_picture(app, remote, "Bob :cat:", "https://img.example/2", 20)
    [content] = sent
    assert content["displayname"] == "Bob :cat:" and content["avatar_url"] == "mxc://example.org/2"
    assert content[FORMATTED_DISPLAYNAME_FIELD] == _formatted(FORMATTED)
    # Back to a plain name: the formatted one goes, in one event.
    sent.clear()
    remote = _apply_picture(app, remote, "Bob", "https://img.example/2", 30)
    [content] = sent
    assert content["displayname"] == "Bob" and FORMATTED_DISPLAYNAME_FIELD not in content
    # With no formatted name involved, the homeserver does the copying.
    sent.clear()
    _apply_picture(app, remote, "Bob", "https://img.example/3", 40)
    [content] = sent
    assert content == {"membership": "join", "displayname": "Bob", "avatar_url": "mxc://example.org/3"}


def test_a_plain_rename_and_new_avatar_are_one_event_each_room(config, setup, monkeypatch) -> None:
    homeserver, repository, remote, room = setup

    async def upload(app, url, ghost):
        return f"mxc://example.org/{url[-1]}"

    monkeypatch.setattr(remote_module, "_upload_image", upload)
    app = _with_msc4069(_app(config, homeserver, repository, enabled=False))
    remote = _apply_picture(app, remote, "Alice", "https://img.example/1", 10)
    sent = _propagating(homeserver, monkeypatch, honours_msc4069=True)
    remote = _apply_picture(app, remote, "Bob", "https://img.example/2", 20)
    assert sent == [{"membership": "join", "displayname": "Bob", "avatar_url": "mxc://example.org/2"}]
    # The avatar can't be set: the new name still gets to the rooms.
    sent.clear()

    async def refuse(*args, **kwargs):
        raise HomeserverError(500, "M_UNKNOWN", "no")

    monkeypatch.setattr(homeserver, "set_avatar_url", refuse)
    _apply_picture(app, remote, "Carol", "https://img.example/3", 30)
    assert [c["displayname"] for c in sent] == ["Carol"]


def test_no_empty_topic_for_a_room_without_one(config, setup) -> None:
    homeserver, repository, remote, room = setup
    app = _app(config, homeserver, repository, enabled=False)

    def topic():
        return asyncio.run(homeserver.get_room_state(room, "m.room.topic", as_user_id=GHOST))

    def apply(about, created_at):
        event = _profile_event("Alice", created_at)
        event["content"] = f'{{"name": "Alice", "about": "{about}"}}'
        return asyncio.run(remote_module.apply_profile(app, remote, event))

    apply("", 10)
    assert topic() is None
    apply("Hello", 20)
    assert topic() == {"topic": "Hello"}
    apply("", 30)
    assert topic() == {"topic": ""}


def test_an_unfollowed_account_is_looked_up_at_most_every_six_hours(config, setup, monkeypatch) -> None:
    homeserver, repository, remote, room = setup
    app = _app(config, homeserver, repository, enabled=False)
    app.state.remote_refreshes = set()
    app.state.background_tasks = set()
    looked_up = []

    async def refresh(app, remote, **kwargs):
        looked_up.append(remote.pubkey)

    monkeypatch.setattr(remote_module, "refresh", refresh)

    async def acts(account, times=1):
        app.state.remote_refresh_slots = asyncio.Semaphore(4)
        for _ in range(times):
            await remote_module.refresh_soon(app, account)
        await asyncio.gather(*app.state.background_tasks)

    now = remote_module._now()
    recent = dataclasses.replace(remote, checked_at=(now - timedelta(hours=5)).isoformat())
    stale = dataclasses.replace(remote, checked_at=(now - timedelta(hours=7)).isoformat())
    asyncio.run(acts(recent))
    assert looked_up == []
    asyncio.run(acts(stale, times=3))
    assert looked_up == [PUBKEY] and not app.state.remote_refreshes

    async def followers(pubkey):
        return [1]

    monkeypatch.setattr(repository, "list_followers_of_remote", followers)
    asyncio.run(acts(stale))
    assert looked_up == [PUBKEY]
