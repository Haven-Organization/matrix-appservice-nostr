"""Ghosts get into rooms through the backstage space, which the bot lets
them into, before any room invite."""

from __future__ import annotations

from dataclasses import replace

import pytest

from bridge import backstage_space
from bridge import remote as remotes
from bridge.homeserver_client import HomeserverError

from .conftest import FakeHomeserver, make_client

PUBKEY = "ab" * 32


class RuledHomeserver(FakeHomeserver):
    """Applies join rules, and records who sent each invite."""

    def __init__(self) -> None:
        super().__init__()
        self.sent_invites: list[tuple[str, str, str]] = []
        self.space_invites_fail = False
        self.self_joins_fail = False
        self.space_join_times_out = False
        self.join_timeouts: list[tuple[str, float | None]] = []

    async def invite_user(self, room_id, user_id, *, as_user_id, is_direct=False):
        creation = self._room(room_id)["state"].get(("m.room.create", ""))
        if self.space_invites_fail and creation and creation["content"].get("type") == "m.space":
            raise HomeserverError(403, "M_FORBIDDEN", "no")
        self.sent_invites.append((room_id, user_id, as_user_id))
        await super().invite_user(room_id, user_id, as_user_id=as_user_id)
        self._store(room_id, "m.room.member", {"membership": "invite"}, as_user_id, user_id)

    async def join_room(self, room_id, *, as_user_id, timeout=None):
        room = self._room(room_id)
        self.join_timeouts.append((room_id, timeout))
        creation = room["state"].get(("m.room.create", ""))
        if self.space_join_times_out and creation and creation["content"].get("type") == "m.space":
            import httpx

            raise httpx.ReadTimeout("slow space")
        rules = (room["state"].get(("m.room.join_rules", "")) or {"content": {}})["content"]
        allowed = not self.self_joins_fail and any(
            as_user_id in self._room(c["room_id"])["members"] for c in rules.get("allow") or []
        )
        if not (allowed or (room_id, as_user_id) in self.invites):
            raise HomeserverError(403, "M_FORBIDDEN", "not invited")
        await super().join_room(room_id, as_user_id=as_user_id)
        self._store(room_id, "m.room.member", {"membership": "join"}, as_user_id, as_user_id)


@pytest.fixture
def env(config, repository, relay_pool):
    hs = RuledHomeserver()

    def start(enabled=True, **bridge):
        made = replace(config, bridge=replace(
            config.bridge, backstage_space_enabled=enabled, use_synapse_admin_api=True, **bridge))
        return make_client(made, repository, hs, relay_pool)

    return hs, start


def _room_of(client):
    remote = client.portal.call(remotes.get_or_create_remote, client.app, PUBKEY)
    return client.portal.call(remotes.ensure_room, client.app, remote)


def _space(client):
    return client.portal.call(backstage_space.ensure_backstage_space, client.app)


def test_own_room_is_joined_through_the_space(env):
    hs, start = env
    with start() as client:
        remote = _room_of(client)
        space, ghost = _space(client), remote.ghost_user_id
        bot = f"@{client.app.state.config.appservice.bot_localpart}:example.org"
        assert [i for i in hs.sent_invites if i[1] == ghost] == [(space, ghost, bot)]
        created = next(c for c in hs.created if c["room_id"] == remote.room_id)
        assert not created["invite"] and created["join_rule"] == "knock_restricted"
        assert created["join_rule_allow"] == [{"type": "m.room_membership", "room_id": space}]
        assert ghost in hs.rooms[remote.room_id]["members"]


def test_space_is_joined_once(env):
    hs, start = env
    with start() as client:
        ghost = _room_of(client).ghost_user_id
        before = len(hs.sent_invites), len(hs.joined)
        assert client.portal.call(backstage_space.join_ghost_to_backstage_space, client.app, ghost) is True
        assert (len(hs.sent_invites), len(hs.joined)) == before


@pytest.mark.parametrize("broken", ["space_invites_fail", "self_joins_fail"])
def test_room_invite_is_the_fallback(env, broken):
    hs, start = env
    setattr(hs, broken, True)
    with start() as client:
        remote = _room_of(client)
        assert (remote.room_id, remote.ghost_user_id) in hs.invites
        assert remote.ghost_user_id in hs.rooms[remote.room_id]["members"]


@pytest.mark.parametrize("settings", [{"enabled": False}, {"ghost_room_join_rule": "public"}])
def test_rooms_the_space_does_not_cover(env, settings):
    hs, start = env
    with start(**settings) as client:
        remote = _room_of(client)
        created = next(c for c in hs.created if c["room_id"] == remote.room_id)
        assert created["invite"] == [remote.ghost_user_id] and created["join_rule_allow"] is None


def test_another_room_tries_the_space_before_its_own_invite(env):
    hs, start = env
    with start() as client:
        bot = f"@{client.app.state.config.appservice.bot_localpart}:example.org"
        room = client.portal.call(lambda: hs.create_room(as_user_id=bot, join_rule="invite"))
        ghost = "@nostr_x:example.org"
        client.portal.call(remotes.ensure_ghost_in_room, client.app, ghost, room)
        assert hs.sent_invites == [(_space(client), ghost, bot)]
        assert ghost in hs.rooms[room]["members"]


def test_a_slow_space_join_falls_back_to_an_invite(env):
    """Joining a big space can outlast an ordinary request's timeout: it is
    given longer, and if it still times out the ghost is invited into its
    room instead of the room never being made."""
    hs, start = env
    hs.space_join_times_out = True
    with start() as client:
        remote = _room_of(client)
        space, ghost = _space(client), remote.ghost_user_id
        assert (space, backstage_space.SPACE_JOIN_TIMEOUT) in hs.join_timeouts
        assert ghost not in hs.rooms[space]["members"]
        assert ghost in hs.rooms[remote.room_id]["members"]
