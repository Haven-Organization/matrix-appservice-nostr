"""Shared fixtures: a valid config, an in-memory repository, a fake
homeserver that keeps rooms, state, events and media in memory, and a
relay pool that records what would have been published."""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bridge.config import BridgeConfig, parse_config
from bridge.homeserver_client import HomeserverClient, HomeserverError, MediaDownload, MediaStream
from bridge.nostr.event import Event
from bridge.nostr.relay_pool import PublishResult
from bridge.server import create_app
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.tasks import drain

HS_TOKEN = "hs_test_token"


def raw_config(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        # The 🔁 reaction's grace (bridge.repost_reaction_grace_seconds) off,
        # so tests don't wait; the tests of the grace set their own.
        "bridge": {"domain": "example.org", "admins": ["@admin:example.org"], "repost_reaction_grace_seconds": 0},
        "homeserver": {"base_url": "http://homeserver.invalid", "server_name": "example.org"},
        "appservice": {
            "registration_path": "./appservice-registration.yaml",
            "id": "nostr-test",
            "hs_token": HS_TOKEN,
            "as_token": "as_test_token",
        },
        "nostr": {
            "relay_url": "wss://nostr.example.org",
            "key_encryption_secret": "k" * 64,
            "publish_relays": ["wss://relay.one.example", "wss://relay.two.example"],
        },
    }
    for section, values in overrides.items():
        raw.setdefault(section, {}).update(values)
    return raw


@pytest.fixture
def config() -> BridgeConfig:
    return parse_config(raw_config())


class FakeHomeserver(HomeserverClient):
    """Just enough of a Matrix homeserver, in memory."""

    def __init__(self) -> None:
        super().__init__("http://homeserver.invalid", as_token="as_test_token")
        self._ids = itertools.count(1)
        self.rooms: dict[str, dict[str, Any]] = {}
        self.profiles: dict[str, dict[str, Any]] = {}
        self.media: dict[str, tuple[bytes, str]] = {}
        self.sent: list[tuple[str, dict[str, Any], str]] = []
        self.joined: list[tuple[str, str]] = []
        self.invites: list[tuple[str, str]] = []
        # (room, invitee, who invited them), after any domain bot swap.
        self.invited_by: list[tuple[str, str, str]] = []
        self.created: list[dict[str, Any]] = []
        self.redactions: list[tuple[str, str, str]] = []
        self.kicked: list[tuple[str, str]] = []
        self.openid_tokens: dict[str, str] = {}
        self.openid_hosts: list[str | None] = []
        # Overrides for get_room_state: (room, type) -> content.
        self.room_state: dict[tuple[str, str], dict[str, Any]] = {}
        self.aliases: dict[str, str] = {}
        # Like a homeserver that forces encryption on new direct messages.
        self.encrypt_direct_rooms = False
        self.left: list[tuple[str, str]] = []
        self.forgotten: list[tuple[str, str]] = []

    def _room(self, room_id: str) -> dict[str, Any]:
        return self.rooms.setdefault(room_id, {"state": {}, "events": {}, "members": set()})

    def _store(self, room_id: str, event_type: str, content: dict, sender: str, state_key: str | None = None) -> dict:
        event = {
            "event_id": f"$ev{next(self._ids)}",
            "room_id": room_id,
            "type": event_type,
            "sender": sender,
            "content": content,
            "origin_server_ts": 1_700_000_000_000,
        }
        if state_key is not None:
            event["state_key"] = state_key
            self._room(room_id)["state"][(event_type, state_key)] = event
        self._room(room_id)["events"][event["event_id"]] = event
        return event

    async def create_room(self, *, as_user_id, name=None, topic=None, invite=None, avatar_mxc=None, room_type=None,
                          power_level_users=None, power_level_events=None, is_direct=False, preset="private_chat",
                          join_rule=None, join_rule_allow=None, history_visibility=None, initial_state=None,
                          power_level_invite=None):
        room_id = f"!room{next(self._ids)}:example.org"
        self.created.append({"room_id": room_id, "name": name, "invite": invite, "room_type": room_type,
                             "power_level_users": power_level_users, "power_level_events": power_level_events,
                             "join_rule": join_rule, "join_rule_allow": join_rule_allow, "is_direct": is_direct, "initial_state": initial_state,
                             "avatar_mxc": avatar_mxc, "preset": preset,
                             "power_level_invite": power_level_invite})
        room = self._room(room_id)
        room["members"].add(as_user_id)
        self._store(room_id, "m.room.create", {"type": room_type} if room_type else {}, as_user_id, "")
        users = {as_user_id: 100, **(power_level_users or {})}
        levels = {"users": users, "events": power_level_events or {}}
        if power_level_invite is not None:
            levels["invite"] = power_level_invite
        self._store(room_id, "m.room.power_levels", levels, as_user_id, "")
        if join_rule:
            self._store(room_id, "m.room.join_rules", {"join_rule": join_rule, **({"allow": join_rule_allow} if join_rule_allow else {})}, as_user_id, "")
        for state in initial_state or []:
            self._store(room_id, state["type"], state["content"], as_user_id, state.get("state_key", ""))
        if avatar_mxc:
            self._store(room_id, "m.room.avatar", {"url": avatar_mxc}, as_user_id, "")
        if is_direct and self.encrypt_direct_rooms:
            self._store(room_id, "m.room.encryption", {"algorithm": "m.megolm.v1.aes-sha2"}, as_user_id, "")
        if name:
            self._store(room_id, "m.room.name", {"name": name}, as_user_id, "")
        if topic:
            self._store(room_id, "m.room.topic", {"topic": topic}, as_user_id, "")
        for user in invite or []:
            self.invites.append((room_id, user))
        return room_id

    async def invite_user(self, room_id, user_id, *, as_user_id, is_direct=False):
        self.invites.append((room_id, user_id))
        self.invited_by.append((room_id, user_id, await self.acting_user(room_id, as_user_id)))

    async def join_room(self, room_id, *, as_user_id, timeout=None, as_itself=False):
        if not as_itself:
            as_user_id = await self.acting_user(room_id, as_user_id)
        self.joined.append((room_id, as_user_id))
        self._room(room_id)["members"].add(as_user_id)

    async def get_joined_members(self, room_id, *, as_user_id):
        return sorted(self._room(room_id)["members"])

    async def send_message_event(self, room_id, content, *, as_user_id, ts=None, event_type="m.room.message"):
        as_user_id = await self.acting_user(room_id, as_user_id)
        self.sent.append((room_id, content, as_user_id))
        return self._store(room_id, event_type, content, as_user_id)["event_id"]

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        as_user_id = await self.acting_user(room_id, as_user_id)
        if state_key.startswith("@") and state_key != as_user_id:
            # The spec's auth rule: a key starting with "@" is that user's own.
            raise HomeserverError(403, "M_FORBIDDEN", "You are not allowed to set others state")
        return self._store(room_id, event_type, content, as_user_id, state_key)["event_id"]

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        if (room_id, event_type) in self.room_state:
            return self.room_state[(room_id, event_type)]
        event = self._room(room_id)["state"].get((event_type, state_key))
        return dict(event["content"]) if event else None

    async def resolve_room_alias(self, alias):
        if alias not in self.aliases:
            raise HomeserverError(404, "M_NOT_FOUND", "Room alias not found")
        return self.aliases[alias]

    async def get_joined_rooms(self, *, as_user_id):
        return sorted(room_id for room_id, room in self.rooms.items() if as_user_id in room["members"])

    async def get_full_state(self, room_id, *, as_user_id):
        return list(self._room(room_id)["state"].values())

    async def get_event(self, room_id, event_id, *, as_user_id, decrypt=False):
        return self._room(room_id)["events"].get(event_id)

    async def get_messages(self, room_id, *, as_user_id, limit=100, from_token=None):
        events = list(reversed(self._room(room_id)["events"].values()))  # newest first
        start = int(from_token or 0)
        page = events[start:start + limit]
        return {"chunk": page, **({"end": str(start + limit)} if start + limit < len(events) else {})}

    async def get_relations(self, room_id, event_id, rel_type, *, as_user_id, limit=100, from_token=None):
        related = [e for e in self._room(room_id)["events"].values()
                   if ((e.get("content") or {}).get("m.relates_to") or {}).get("rel_type") == rel_type
                   and e["content"]["m.relates_to"].get("event_id") == event_id]
        related.reverse()  # newest first
        start = int(from_token or 0)
        page = related[start:start + limit]
        return {"chunk": page, **({"next_batch": str(start + limit)} if start + limit < len(related) else {})}

    async def get_profile(self, user_id):
        if user_id not in self.profiles:
            raise HomeserverError(404, "M_NOT_FOUND", "Profile was not found")
        return dict(self.profiles[user_id])

    async def upload_media(self, data, content_type, filename, *, as_user_id):
        mxc = f"mxc://example.org/upload{next(self._ids)}"
        self.media[mxc] = (data, content_type)
        return mxc

    async def download_media(self, mxc):
        if mxc not in self.media:
            return None
        data, content_type = self.media[mxc]
        return MediaDownload(content=data, content_type=content_type)

    async def open_media(self, mxc, *, range_header=None):
        if mxc not in self.media:
            return None
        data, content_type = self.media[mxc]
        status, headers = 200, {"content-type": content_type, "content-length": str(len(data)), "accept-ranges": "bytes"}
        if range_header and range_header.startswith("bytes="):
            start, _, end = range_header[6:].partition("-")
            first, last = int(start or 0), min(int(end) if end else len(data) - 1, len(data) - 1)
            headers["content-range"] = f"bytes {first}-{last}/{len(data)}"
            data, status = data[first:last + 1], 206
            headers["content-length"] = str(len(data))
        self.opened_media = getattr(self, "opened_media", 0) + 1

        async def chunks():
            for i in range(0, len(data), 4):
                yield data[i:i + 4]

        async def aclose():
            self.closed_media = getattr(self, "closed_media", 0) + 1

        return MediaStream(status=status, headers=headers, chunks=chunks, aclose=aclose)

    async def register_appservice_user(self, localpart, *, registration_of=None):
        user = f"@{localpart}:example.org"
        self.profiles.setdefault(user, {})
        return user

    async def set_display_name(self, user_id, display_name, *, propagate=True):
        self.profiles.setdefault(user_id, {})["displayname"] = display_name

    async def set_avatar_url(self, user_id, mxc_uri, *, propagate=True):
        self.profiles.setdefault(user_id, {})["avatar_url"] = mxc_uri

    async def set_profile_field(self, user_id, key, value):
        self.profiles.setdefault(user_id, {})[key] = value

    async def delete_profile_field(self, user_id, key):
        self.profiles.setdefault(user_id, {}).pop(key, None)

    async def redact_event(self, room_id, event_id, *, as_user_id, reason=None):
        as_user_id = await self.acting_user(room_id, as_user_id)
        self.redactions.append((room_id, event_id, as_user_id))
        event = self._room(room_id)["events"].get(event_id)
        if event is not None:
            event["content"] = {}
            event.setdefault("unsigned", {})["redacted_because"] = {"sender": as_user_id}
        return f"$redaction{next(self._ids)}"

    async def leave_room(self, room_id, *, as_user_id):
        as_user_id = await self.acting_user(room_id, as_user_id)
        self._room(room_id)["members"].discard(as_user_id)
        self.left.append((room_id, as_user_id))

    async def forget_room(self, room_id, *, as_user_id):
        self.forgotten.append((room_id, as_user_id))

    async def kick_user(self, room_id, user_id, *, as_user_id, reason=None):
        self._room(room_id)["members"].discard(user_id)
        self.kicked.append((room_id, user_id))

    async def verify_openid_token(self, access_token, *, host=None):
        self.openid_hosts.append(host)
        return self.openid_tokens.get(access_token)

    def messages(self, room_id: str, event_type: str = "m.room.message") -> list[dict]:
        return [e for e in self._room(room_id)["events"].values() if e["type"] == event_type]

    def state_of(self, room_id: str, event_type: str) -> dict | None:
        event = self._room(room_id)["state"].get((event_type, ""))
        return event["content"] if event else None

    def sent_to(self, room_id: str) -> list[dict]:
        return [content for room, content, _ in self.sent if room == room_id]


class FakeRelayPool:
    """Records publishes instead of connecting anywhere."""

    def __init__(self) -> None:
        self.published: list[tuple[Event, list[str]]] = []
        # relay URL -> (accepted, message); relays not listed accept.
        self.answers: dict[str, tuple[bool, str]] = {}
        # Events "on the network", found by query().
        self.network: list[dict] = []
        self.subscriptions: list[tuple[str, list[dict]]] = []
        self.handlers: list[tuple[str, list[dict], Any]] = []
        self.publish_hooks: list[Any] = []

    async def publish(self, event: Event, relays: list[str], timeout: float | None = None,
                      on_accept=None) -> list[PublishResult]:
        self.published.append((event, list(relays)))
        for hook in self.publish_hooks:
            hook(event, relays)
        results = [PublishResult(relay, *self.answers.get(relay, (True, ""))) for relay in relays]
        for result in results:
            if result.accepted and on_accept is not None:
                on_accept(result)
        return results

    def of_kind(self, kind: int) -> list[Event]:
        return [event for event, _ in self.published if event.kind == kind]

    def connections(self) -> list:
        return []

    async def query(self, urls, filters, *, timeout=8.0, auth_pubkey=None, patience=None):
        from bridge.relay_server import matches

        found = {}
        for event in self.network:
            if any(matches(f, event) for f in filters):
                found[event["id"]] = event
        return list(found.values())

    def subscribe(self, url, filters, on_event, **kwargs):
        self.subscriptions.append((url, filters))
        self.handlers.append((url, filters, on_event))
        return f"sub{len(self.subscriptions)}"

    def deliver(self, url, event):
        """Hand ``event`` to every subscription on ``url`` it matches."""
        from bridge.relay_server import matches

        for sub_url, filters, handler in list(self.handlers):
            if sub_url == url and any(matches(f, event) for f in filters):
                handler(url, "sub", event)

    async def unsubscribe(self, url, sub_id):
        pass

    async def relay_info(self, url: str) -> dict:
        return {}

    async def close(self) -> None:
        pass

    def kinds(self) -> list[int]:
        return [event.kind for event, _ in self.published]


@pytest.fixture
def homeserver() -> FakeHomeserver:
    hs = FakeHomeserver()
    hs.profiles["@q:example.org"] = {"displayname": "Q Person"}
    hs.profiles["@admin:example.org"] = {"displayname": "Admin"}
    return hs


@pytest.fixture
def relay_pool() -> FakeRelayPool:
    return FakeRelayPool()


@pytest.fixture
def repository() -> SqliteBridgeRepository:
    return SqliteBridgeRepository(":memory:")


def make_client(config, repository, homeserver, relay_pool):
    app = create_app(config, repository=repository, homeserver=homeserver, relay_pool=relay_pool, run_startup_checks=False)
    return TestClient(app)


@pytest.fixture
def client(config, repository, homeserver, relay_pool):
    with make_client(config, repository, homeserver, relay_pool) as test_client:
        yield test_client


def settle(client: TestClient) -> None:
    """Let background work (publishing, profile syncs) finish."""
    client.portal.call(drain, client.app)
