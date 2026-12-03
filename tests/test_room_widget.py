"""The bridge adds its widget by itself only to a local user's own rooms."""

from __future__ import annotations

from bridge import notifications, spaces
from bridge import remote as remotes
from bridge.room_widget import add_missing_widgets

from .conftest import FakeHomeserver, make_client

PUBKEY = "ab" * 32
USER = "@alice:example.org"


def _widgets(hs, room_id):
    return [key for (kind, key) in hs.rooms[room_id]["state"] if kind == "m.widget"]


def test_only_the_users_own_rooms_get_the_widget(config, repository, relay_pool):
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        call = client.portal.call
        remote = call(remotes.ensure_room, client.app, call(remotes.get_or_create_remote, client.app, PUBKEY))
        space = call(spaces.ensure_user_space, client.app, USER)
        room = call(notifications.ensure_notifications_room, client.app, USER)
        call(add_missing_widgets, client.app)
        assert _widgets(hs, remote.room_id) == []
        assert _widgets(hs, space) == []
        assert len(_widgets(hs, room)) == 1


def test_replacing_a_space_moves_its_rooms(config, repository, relay_pool):
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        call = client.portal.call
        room = call(notifications.ensure_notifications_room, client.app, USER)
        old = call(spaces.ensure_user_space, client.app, USER)
        call(spaces.add_room_to_space, client.app, USER, "!other:example.org")
        new = call(spaces.replace_user_space, client.app, USER)
        assert new != old
        assert call(repository.get_user_rooms, USER).space_room_id == new

        def children(space):
            return {key: e["content"] for (kind, key), e in hs.rooms[space]["state"].items() if kind == "m.space.child" and e["content"].get("via")}

        assert set(children(new)) == {room, "!other:example.org"}
        assert children(new)[room].get("order") == spaces.NOTIFICATIONS_ROOM_SPACE_ORDER
        assert children(old) == {}
        assert hs.rooms[old]["state"][("m.room.tombstone", "")]["content"]["replacement_room"] == new


def test_replacing_the_notifications_room(config, repository, relay_pool):
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        call = client.portal.call
        old = call(notifications.ensure_notifications_room, client.app, USER)
        space = call(spaces.ensure_user_space, client.app, USER)
        new = call(notifications.replace_notifications_room, client.app, USER)
        assert new != old
        assert call(repository.get_user_rooms, USER).notifications_room_id == new
        assert hs.rooms[old]["state"][("m.room.tombstone", "")]["content"]["replacement_room"] == new
        assert hs.rooms[space]["state"][("m.space.child", old)]["content"] == {}
        assert hs.rooms[space]["state"][("m.space.child", new)]["content"].get("via")
        assert len(_widgets(hs, new)) == 1
