"""The notifications room: a direct message with the bot or an ordinary
room (bridge.notifications_room_as_dm), the fallback when the homeserver
forces encryption on a new DM, and the welcome's wording."""

from __future__ import annotations

import logging

import pytest

from bridge import bridge_settings, notifications, spaces
from bridge.config import ConfigError, parse_config

from .conftest import FakeHomeserver, make_client, raw_config

USER = "@alice:example.org"
BOT = "@nostrbot:example.org"


def _notifications_rooms(hs):
    return [c for c in hs.created if c["name"] == "Nostr Notifications"]


def _welcome(hs, room_id):
    return [content for room, content, _ in hs.sent if room == room_id and "Stay in this room" in content.get("body", "")]


def test_a_dm_by_default(config, repository, relay_pool):
    assert config.bridge.notifications_room_as_dm is True
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        room = client.portal.call(notifications.ensure_notifications_room, client.app, USER)
    [created] = _notifications_rooms(hs)
    assert created["room_id"] == room
    assert created["is_direct"] is True
    assert created["preset"] == "trusted_private_chat"
    assert created["invite"] == [USER]
    assert hs.left == [] and hs.forgotten == []


def test_an_ordinary_room_when_turned_off(repository, relay_pool):
    config = parse_config(raw_config(bridge={"notifications_room_as_dm": False}))
    hs = FakeHomeserver()
    hs.encrypt_direct_rooms = True  # not a DM, so not encrypted
    with make_client(config, repository, hs, relay_pool) as client:
        room = client.portal.call(notifications.ensure_notifications_room, client.app, USER)
    [created] = _notifications_rooms(hs)
    assert created["room_id"] == room
    assert created["is_direct"] is False
    assert created["preset"] == "private_chat"
    assert hs.left == []


def test_an_encrypted_dm_is_replaced_by_an_ordinary_room(config, repository, relay_pool, caplog):
    caplog.set_level(logging.INFO, logger="bridge.notifications")
    hs = FakeHomeserver()
    hs.encrypt_direct_rooms = True
    with make_client(config, repository, hs, relay_pool) as client:
        call = client.portal.call
        assert notifications.can_encrypt(client.app.state.config) is False
        room = call(notifications.ensure_notifications_room, client.app, USER)
        assert call(repository.get_user_rooms, USER).notifications_room_id == room
    dm, ordinary = _notifications_rooms(hs)
    assert dm["is_direct"] is True and ordinary["is_direct"] is False
    assert ordinary["preset"] == "private_chat" and ordinary["room_id"] == room
    assert ("m.room.encryption", "") not in hs.rooms[room]["state"]
    # The DM's invite is withdrawn, and the bot leaves and forgets it.
    assert (dm["room_id"], USER) in hs.kicked
    assert (dm["room_id"], BOT) in hs.left and (dm["room_id"], BOT) in hs.forgotten
    # Only the ordinary room gets the welcome.
    assert _welcome(hs, dm["room_id"]) == [] and len(_welcome(hs, room)) == 1
    assert any(r.levelno == logging.INFO and "came out encrypted" in r.getMessage() for r in caplog.records)


def test_replacing_falls_back_too(config, repository, relay_pool):
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        call = client.portal.call
        old = call(notifications.ensure_notifications_room, client.app, USER)
        call(spaces.ensure_user_space, client.app, USER)
        hs.encrypt_direct_rooms = True
        new = call(notifications.replace_notifications_room, client.app, USER)
    assert new != old
    assert ("m.room.encryption", "") not in hs.rooms[new]["state"]
    assert [c["is_direct"] for c in _notifications_rooms(hs)] == [True, True, False]
    assert hs.rooms[old]["state"][("m.room.tombstone", "")]["content"]["replacement_room"] == new


def test_an_unencrypted_dm_is_kept_when_the_bridge_can_encrypt(config, repository, relay_pool, monkeypatch):
    monkeypatch.setattr(notifications, "can_encrypt", lambda config: True)
    hs = FakeHomeserver()
    hs.encrypt_direct_rooms = True
    with make_client(config, repository, hs, relay_pool) as client:
        room = client.portal.call(notifications.ensure_notifications_room, client.app, USER)
    [created] = _notifications_rooms(hs)
    assert created["room_id"] == room and hs.left == []


@pytest.mark.parametrize("as_dm", [True, False])
def test_the_welcome_wording(repository, relay_pool, as_dm):
    config = parse_config(raw_config(bridge={"notifications_room_as_dm": as_dm}))
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        room = client.portal.call(notifications.ensure_notifications_room, client.app, USER)
    [welcome] = _welcome(hs, room)
    name, explanation = welcome["body"].split("\n")
    assert name == "Nostr Notifications"
    assert explanation == (
        "I'll message you here whenever something on Nostr involves one of your IDs: new followers, replies, "
        "mentions, reactions, reposts and zaps. Stay in this room to keep getting them."
    )
    assert welcome["msgtype"] == "m.text"
    assert "--" not in welcome["body"] and "\u2014" not in welcome["body"]


def test_the_setting_must_be_a_bool():
    with pytest.raises(ConfigError, match="notifications_room_as_dm"):
        parse_config(raw_config(bridge={"notifications_room_as_dm": "yes"}))


def test_the_setting_is_an_admin_setting():
    [definition] = [d for d in bridge_settings.known_settings() if d.key == "bridge.notifications_room_as_dm"]
    assert definition.value_type == "bool" and definition.editable
