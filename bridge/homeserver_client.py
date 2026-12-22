"""Async wrapper around the Matrix Client-Server API.

Every interaction this bridge has with Matrix goes through this client,
authenticated with the AppService's ``as_token`` and acting as the bot or
a ghost via ``user_id=`` impersonation (the AppService API's identity
assertion). An additional domain's own bot acts with its own
registration's token, and stands in for the primary bot in its rooms
(``use_domain_bots``, see ``bridge.domain_bots``). It uses only endpoints
in the Matrix spec, so it works with any spec-compliant homeserver. The one Synapse-only call the bridge can
make lives apart from it, in ``bridge.admins``.

It is a thin, typed wrapper: it knows nothing about Nostr or Profile Rooms.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)


class HomeserverError(Exception):
    """The homeserver returned an error response."""

    def __init__(self, status_code: int, errcode: str | None, error: str | None) -> None:
        self.status_code = status_code
        self.errcode = errcode
        self.error = error
        super().__init__(f"Homeserver error {status_code} {errcode}: {error}")


@dataclass(frozen=True)
class MediaDownload:
    content: bytes
    content_type: str
    content_disposition: str | None = None


@dataclass(frozen=True)
class MediaStream:
    """A media item whose body hasn't been read: ``chunks`` yields it, and
    ``aclose`` must be awaited once done with it (read or not)."""
    status: int
    headers: dict[str, str]
    chunks: Callable[[], Any]
    aclose: Callable[[], Awaitable[None]]


def _error_from(response: httpx.Response) -> HomeserverError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return HomeserverError(response.status_code, body.get("errcode"), body.get("error"))


_NO_PROPAGATION = {"org.matrix.msc4069.propagate": "false"}


class HomeserverClient:
    def __init__(self, base_url: str, *, as_token: str, timeout: float = 15.0) -> None:
        self._as_token = as_token
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)
        self._default_room_version: str | None = None
        # Extra content for a user's join event (see bridge.remote.join_content).
        self.join_content: Callable[[str], Awaitable[dict[str, Any]]] | None = None
        # Additional domains' own bots (bridge.domain_bots): each acts with
        # its own registration's as_token, and in its rooms stands in for
        # the primary bot.
        self._primary_bot: str | None = None
        self._user_tokens: dict[str, str] = {}
        self._room_bot: Callable[[str], Awaitable[str | None]] | None = None
        # The bot's encryption (bridge.e2ee), when bridge.encryption is on:
        # the primary bot's messages into encrypted rooms are encrypted.
        self.e2ee: Any = None

    def use_domain_bots(
        self, primary_bot: str, tokens: dict[str, str], room_bot: Callable[[str], Awaitable[str | None]]
    ) -> None:
        """``tokens``: each domain bot's MXID with its as_token. ``room_bot``:
        the domain bot acting in a room, or None for the primary bot."""
        self._primary_bot = primary_bot
        self._user_tokens = dict(tokens)
        self._room_bot = room_bot

    async def acting_user(self, room_id: str | None, as_user_id: str | None) -> str | None:
        """Who a request ``as_user_id`` in ``room_id`` is made as: the room's
        domain bot in place of the primary bot, otherwise unchanged."""
        if room_id and as_user_id and as_user_id == self._primary_bot and self._room_bot is not None:
            return await self._room_bot(room_id) or as_user_id
        return as_user_id

    def _token_for(self, as_user_id: str | None) -> str:
        return self._user_tokens.get(as_user_id or "", self._as_token)

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def http(self) -> httpx.AsyncClient:
        """The underlying client, for the rare caller that needs a raw
        request against the homeserver (e.g. ``bridge.admins``)."""
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        as_user_id: str | None = None,
        room_id: str | None = None,
        token_user: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        """``room_id``: the room the request acts in, for ``acting_user``.
        ``token_user``: whose registration's token to use when the request
        isn't made as anyone (``as_user_id`` decides otherwise)."""
        as_user_id = await self.acting_user(room_id, as_user_id)
        token = self._token_for(as_user_id or token_user)
        headers = {"Authorization": f"Bearer {token}"} if authenticated else {}
        request_params = dict(params or {})
        if as_user_id:
            request_params["user_id"] = as_user_id
        response = await self._client.request(
            method, path, headers=headers, params=request_params, json=json_body,
            timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
        )
        if response.status_code >= 400:
            raise _error_from(response)
        return response.json() if response.content else {}

    # -- server --------------------------------------------------------------

    async def get_versions(self) -> dict[str, Any]:
        """Public and side-effect-free: used as a startup readiness probe."""
        return await self._request("GET", "/_matrix/client/versions", authenticated=False)

    async def ping_appservice(self, appservice_id: str) -> int | None:
        """Ask the homeserver to ping this AppService back (spec v1.7).
        Returns the round trip in milliseconds, or ``None`` if the
        homeserver doesn't support the endpoint. Raises if it does and the
        ping failed: the homeserver can't reach the bridge."""
        try:
            result = await self._request(
                "POST",
                f"/_matrix/client/v1/appservice/{quote(appservice_id, safe='')}/ping",
                json_body={"transaction_id": f"ping-{uuid.uuid4().hex}"},
            )
        except HomeserverError as exc:
            if exc.status_code in (404, 405) or exc.errcode == "M_UNRECOGNIZED":
                return None
            raise
        duration = result.get("duration_ms")
        return int(duration) if isinstance(duration, (int, float)) else 0

    async def _is_pre_v12_default(self) -> bool:
        """Whether rooms this homeserver creates by default predate room
        version 12, which changed how a room's creator relates to its power
        levels (see ``create_room``). Unknown counts as pre-v12."""
        if self._default_room_version is None:
            try:
                caps = await self._request("GET", "/_matrix/client/v3/capabilities")
                self._default_room_version = caps.get("capabilities", {}).get("m.room_versions", {}).get("default") or "1"
            except HomeserverError:
                self._default_room_version = "1"
        try:
            return int(self._default_room_version) < 12
        except ValueError:
            return True

    # -- users and profiles --------------------------------------------------

    async def register_appservice_user(self, localpart: str, *, registration_of: str | None = None) -> str:
        """Provision a user in the AppService's namespace. Returns the full
        MXID. ``registration_of``: a domain bot's MXID, to register it with
        its own registration."""
        body = await self._request(
            "POST",
            "/_matrix/client/v3/register",
            json_body={"type": "m.login.application_service", "username": localpart, "inhibit_login": True},
            token_user=registration_of,
        )
        return body["user_id"]

    async def set_display_name(self, user_id: str, display_name: str, *, propagate: bool = True) -> None:
        """``propagate=False``: don't copy it into the user's rooms (MSC4069, on
        a homeserver that has it; others ignore it)."""
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{quote(user_id, safe='@:')}/displayname",
            json_body={"displayname": display_name},
            params=None if propagate else _NO_PROPAGATION,
            as_user_id=user_id,
        )

    async def set_avatar_url(self, user_id: str, mxc_uri: str, *, propagate: bool = True) -> None:
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{quote(user_id, safe='@:')}/avatar_url",
            json_body={"avatar_url": mxc_uri},
            params=None if propagate else _NO_PROPAGATION,
            as_user_id=user_id,
        )

    async def get_profile(self, user_id: str) -> dict[str, Any]:
        """``{"displayname": ..., "avatar_url": "mxc://..."}`` (keys may be absent)."""
        return await self._request("GET", f"/_matrix/client/v3/profile/{quote(user_id, safe='@:')}")

    async def set_profile_field(self, user_id: str, key: str, value: Any) -> None:
        """Set a custom profile field (MSC4133, extensible profiles). Raises
        ``HomeserverError`` on a homeserver without it."""
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{quote(user_id, safe='@:')}/{quote(key, safe='')}",
            json_body={key: value},
            as_user_id=user_id,
        )

    async def delete_profile_field(self, user_id: str, key: str) -> None:
        """Remove a custom profile field (MSC4133)."""
        await self._request(
            "DELETE", f"/_matrix/client/v3/profile/{quote(user_id, safe='@:')}/{quote(key, safe='')}", as_user_id=user_id
        )

    # -- rooms ---------------------------------------------------------------

    async def create_room(
        self,
        *,
        as_user_id: str,
        name: str | None = None,
        topic: str | None = None,
        invite: list[str] | None = None,
        avatar_mxc: str | None = None,
        room_type: str | None = None,
        power_level_users: dict[str, int] | None = None,
        power_level_events: dict[str, int] | None = None,
        is_direct: bool = False,
        preset: str = "private_chat",
        join_rule: str | None = None,
        join_rule_allow: list[dict[str, Any]] | None = None,
        history_visibility: str | None = None,
        initial_state: list[dict[str, Any]] | None = None,
        power_level_invite: int | None = None,
    ) -> str:
        """Create a room as ``as_user_id``. Returns the room ID.

        ``power_level_users`` is applied on top of the defaults, and
        ``power_level_invite`` (the level needed to invite) too. The creator
        must not be given a level in a v12+ room (creators are implicitly
        above every level there) but must be listed in an older one, so that
        is handled here."""
        body: dict[str, Any] = {"preset": preset, "is_direct": is_direct}
        if name:
            body["name"] = name
        if topic:
            body["topic"] = topic
        if invite:
            body["invite"] = invite
        state: list[dict[str, Any]] = list(initial_state or [])
        if avatar_mxc:
            state.append({"type": "m.room.avatar", "state_key": "", "content": {"url": avatar_mxc}})
        if join_rule:
            rules: dict[str, Any] = {"join_rule": join_rule}
            if join_rule_allow:
                rules["allow"] = join_rule_allow
            state.append({"type": "m.room.join_rules", "state_key": "", "content": rules})
        if history_visibility:
            state.append(
                {"type": "m.room.history_visibility", "state_key": "", "content": {"history_visibility": history_visibility}}
            )
        if state:
            body["initial_state"] = state
        if room_type:
            body["creation_content"] = {"type": room_type}
        override: dict[str, Any] = {}
        if power_level_users:
            users = dict(power_level_users)
            if await self._is_pre_v12_default():
                users.setdefault(as_user_id, 100)
            override["users"] = users
        if power_level_events:
            override["events"] = dict(power_level_events)
        if power_level_invite is not None:
            override["invite"] = power_level_invite
        if override:
            body["power_level_content_override"] = override
        result = await self._request("POST", "/_matrix/client/v3/createRoom", json_body=body, as_user_id=as_user_id)
        return result["room_id"]

    async def invite_user(self, room_id: str, user_id: str, *, as_user_id: str, is_direct: bool = False) -> None:
        body: dict[str, Any] = {"user_id": user_id}
        if is_direct:
            body["is_direct"] = True
        await self._request(
            "POST", f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/invite", json_body=body, as_user_id=as_user_id,
            room_id=room_id,
        )

    async def join_room(
        self, room_id: str, *, as_user_id: str, timeout: float | None = None, as_itself: bool = False
    ) -> None:
        """``timeout``: seconds to wait, in place of the client's default (a
        big space can take the homeserver longer). ``as_itself``: the
        primary bot joins even a room a domain bot acts in, in place of
        that domain bot (see ``acting_user``)."""
        extra = await self.join_content(as_user_id) if self.join_content else {}
        await self._request(
            "POST", f"/_matrix/client/v3/join/{quote(room_id, safe='')}", as_user_id=as_user_id, json_body=extra or None,
            room_id=None if as_itself else room_id, timeout=timeout,
        )

    async def leave_room(self, room_id: str, *, as_user_id: str) -> None:
        await self._request("POST", f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/leave", as_user_id=as_user_id,
                            room_id=room_id)

    async def forget_room(self, room_id: str, *, as_user_id: str) -> None:
        """Forget a room already left, so it drops out of the room list."""
        await self._request("POST", f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/forget", as_user_id=as_user_id,
                            room_id=room_id)

    async def kick_user(self, room_id: str, user_id: str, *, as_user_id: str, reason: str | None = None) -> None:
        body: dict[str, Any] = {"user_id": user_id}
        if reason:
            body["reason"] = reason
        await self._request("POST", f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/kick", as_user_id=as_user_id, json_body=body,
                            room_id=room_id)

    async def get_joined_members(self, room_id: str, *, as_user_id: str) -> list[str]:
        result = await self._request(
            "GET", f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/joined_members", as_user_id=as_user_id, room_id=room_id
        )
        return list(result.get("joined", {}).keys())

    async def send_message_event(
        self,
        room_id: str,
        content: dict[str, Any],
        *,
        as_user_id: str,
        ts: int | None = None,
        event_type: str = "m.room.message",
    ) -> str:
        """Send a message event. ``ts`` (Unix milliseconds) uses the
        AppService timestamp-massaging parameter, to show the event at
        that time rather than when the bridge processed it. Every
        ``m.room.message`` carries ``m.mentions`` (see
        ``with_mentions_default``)."""
        if event_type == "m.room.message":
            content = with_mentions_default(content)
        replaced = edited_event_id(content)
        if replaced:
            # m.new_content keeps everyone the new version mentions; the
            # top level names only who it newly mentions (see
            # newly_mentioned). If the version it replaces can't be read,
            # nobody is notified rather than everyone again.
            new_content = {"m.mentions": content.get("m.mentions") or {}, **content["m.new_content"]}
            previous = await self._previous_mentions(room_id, replaced, as_user_id)
            content = {**content, "m.new_content": new_content,
                       "m.mentions": {} if previous is None else newly_mentioned(new_content["m.mentions"], previous)}
        if self.e2ee is not None and await self.acting_user(room_id, as_user_id) == self.e2ee.bot_mxid:
            event_type, content = await self._encrypt_for_bot(room_id, event_type, content)
        result = await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/send/{quote(event_type, safe='')}/{uuid.uuid4().hex}",
            json_body=content,
            params={"ts": ts} if ts is not None else None,
            as_user_id=as_user_id,
            room_id=room_id,
        )
        return result["event_id"]

    async def _previous_mentions(self, room_id: str, event_id: str, as_user_id: str) -> dict[str, Any] | None:
        """The ``m.mentions`` of the version an edit of ``event_id``
        replaces: the newest edit the server bundles with it, or else the
        original. ``None`` when that can't be read (gone, encrypted, or
        the homeserver didn't answer)."""
        try:
            event = await self.get_event(room_id, event_id, as_user_id=as_user_id)
            if not isinstance(event, dict):
                return None
            latest = ((event.get("unsigned") or {}).get("m.relations") or {}).get("m.replace")
            if isinstance(latest, dict) and "content" not in latest and isinstance(latest.get("event_id"), str):
                # Older servers bundle only the edit's ID.
                latest = await self.get_event(room_id, latest["event_id"], as_user_id=as_user_id)
        except (HomeserverError, httpx.HTTPError):
            return None
        return version_mentions(event, latest)

    async def _encrypt_for_bot(self, room_id: str, event_type: str, content: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """``bridge.e2ee``'s encrypt_if_needed. If that fails the message goes
        out unencrypted, as it did before the bot could encrypt."""
        try:
            return await self.e2ee.encrypt_if_needed(room_id, event_type, content)
        except Exception:
            logger.warning("Could not encrypt the bot's %s in %s, sending it unencrypted", event_type, room_id, exc_info=True)
            return event_type, content

    async def send_state_event(
        self, room_id: str, event_type: str, content: dict[str, Any], *, as_user_id: str, state_key: str = ""
    ) -> str:
        result = await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/state/{quote(event_type, safe='')}/{quote(state_key, safe='')}",
            json_body=content,
            as_user_id=as_user_id,
            room_id=room_id,
        )
        return result.get("event_id", "")

    async def get_room_state(
        self, room_id: str, event_type: str, state_key: str = "", *, as_user_id: str
    ) -> dict[str, Any] | None:
        """The content of one current state event, or ``None`` if the room
        has no such state. Any other failure raises."""
        try:
            return await self._request(
                "GET",
                f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/state/{quote(event_type, safe='')}/{quote(state_key, safe='')}",
                as_user_id=as_user_id,
                room_id=room_id,
            )
        except HomeserverError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def resolve_room_alias(self, alias: str) -> str:
        """The room a published alias (``#name:example.org``) points to."""
        result = await self._request("GET", f"/_matrix/client/v3/directory/room/{quote(alias, safe='')}")
        return result["room_id"]

    async def get_joined_rooms(self, *, as_user_id: str) -> list[str]:
        result = await self._request("GET", "/_matrix/client/v3/joined_rooms", as_user_id=as_user_id)
        rooms = result.get("joined_rooms") if isinstance(result, dict) else None
        return [r for r in rooms if isinstance(r, str)] if isinstance(rooms, list) else []

    async def get_full_state(self, room_id: str, *, as_user_id: str) -> list[dict[str, Any]]:
        """Every current state event in the room, with event IDs."""
        result = await self._request(
            "GET", f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/state", as_user_id=as_user_id, room_id=room_id
        )
        return [event for event in result if isinstance(event, dict)] if isinstance(result, list) else []

    async def get_event(
        self, room_id: str, event_id: str, *, as_user_id: str, decrypt: bool = False
    ) -> dict[str, Any] | None:
        """A single event, or ``None`` if it doesn't exist (or isn't
        visible). Any other failure raises: callers rebuilding Nostr events
        from Matrix rely on "missing" and "couldn't ask" staying distinct.
        ``decrypt``: an encrypted event comes back decrypted when the bot can
        read it (``bridge.e2ee``). Only for the bot's own business (the
        warning a "confirm" answers), never for anything published."""
        try:
            event = await self._request(
                "GET",
                f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/event/{quote(event_id, safe='')}",
                as_user_id=as_user_id,
                room_id=room_id,
            )
        except HomeserverError as exc:
            if exc.status_code == 404:
                return None
            raise
        if (
            decrypt
            and self.e2ee is not None
            and isinstance(event, dict)
            and event.get("type") == "m.room.encrypted"
            and await self.acting_user(room_id, as_user_id) == self.e2ee.bot_mxid
        ):
            decrypted = await self.e2ee.decrypt({**event, "room_id": event.get("room_id") or room_id})
            if decrypted is not None:
                return decrypted
        return event

    async def get_messages(self, room_id: str, *, as_user_id: str, limit: int = 100,
                           from_token: str | None = None) -> dict[str, Any]:
        """One page of the room's timeline, newest first: ``chunk`` and,
        while there's more, ``end`` (the ``from_token`` for the next page)."""
        params: dict[str, Any] = {"dir": "b", "limit": str(limit)}
        if from_token:
            params["from"] = from_token
        return await self._request("GET", f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/messages",
                                   params=params, as_user_id=as_user_id, room_id=room_id)

    async def get_relations(self, room_id: str, event_id: str, rel_type: str, *, as_user_id: str, limit: int = 100,
                            from_token: str | None = None) -> dict[str, Any]:
        """One page of the events relating to ``event_id`` with ``rel_type``:
        ``chunk`` and, while there's more, ``next_batch``."""
        params: dict[str, Any] = {"limit": str(limit)}
        if from_token:
            params["from"] = from_token
        return await self._request(
            "GET", f"/_matrix/client/v1/rooms/{quote(room_id, safe='')}/relations/{quote(event_id, safe='')}/{quote(rel_type, safe='')}",
            params=params, as_user_id=as_user_id, room_id=room_id)

    async def latest_relation(self, room_id: str, event_id: str, rel_type: str, event_type: str, *,
                              as_user_id: str) -> dict[str, Any] | None:
        """The newest event of ``event_type`` relating to ``event_id`` with
        ``rel_type``, or None: one page of one event, newest first."""
        result = await self._request(
            "GET",
            f"/_matrix/client/v1/rooms/{quote(room_id, safe='')}/relations/{quote(event_id, safe='')}"
            f"/{quote(rel_type, safe='')}/{quote(event_type, safe='')}",
            params={"limit": "1", "dir": "b"}, as_user_id=as_user_id, room_id=room_id)
        chunk = result.get("chunk") or []
        return chunk[0] if chunk else None

    async def redact_event(self, room_id: str, event_id: str, *, as_user_id: str, reason: str | None = None) -> str | None:
        """Redacts ``event_id``. Returns the redaction's event ID."""
        answer = await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/redact/{quote(event_id, safe='')}/{uuid.uuid4().hex}",
            json_body={"reason": reason} if reason else {},
            as_user_id=as_user_id,
            room_id=room_id,
        )
        redaction = (answer or {}).get("event_id")
        return redaction if isinstance(redaction, str) else None

    # -- media ---------------------------------------------------------------

    async def upload_media(self, data: bytes, content_type: str, filename: str, *, as_user_id: str) -> str:
        """Upload to the homeserver's media repository. Returns the ``mxc://`` URI."""
        response = await self._client.post(
            "/_matrix/media/v3/upload",
            headers={"Authorization": f"Bearer {self._token_for(as_user_id)}", "Content-Type": content_type},
            params={"filename": filename, "user_id": as_user_id},
            content=data,
        )
        if response.status_code >= 400:
            raise _error_from(response)
        return response.json()["content_uri"]

    async def download_media(self, mxc: str) -> MediaDownload | None:
        """A media item via the authenticated media API (spec v1.11), or
        ``None`` if it doesn't exist. Any other failure raises."""
        server_name, _, media_id = mxc.removeprefix("mxc://").partition("/")
        if not mxc.startswith("mxc://") or not server_name or not media_id or "/" in media_id:
            return None
        response = await self._client.get(
            f"/_matrix/client/v1/media/download/{quote(server_name, safe=':')}/{quote(media_id, safe='')}",
            headers={"Authorization": f"Bearer {self._as_token}"},
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise _error_from(response)
        return MediaDownload(
            content=response.content,
            content_type=response.headers.get("content-type", "application/octet-stream"),
            content_disposition=response.headers.get("content-disposition"),
        )

    async def open_media(self, mxc: str, *, range_header: str | None = None) -> MediaStream | None:
        """Like ``download_media``, but streamed: the body is passed on in
        chunks instead of held in memory whole. ``range_header`` is sent on
        as ``Range``; a homeserver that supports it answers 206."""
        server_name, _, media_id = mxc.removeprefix("mxc://").partition("/")
        if not mxc.startswith("mxc://") or not server_name or not media_id or "/" in media_id:
            return None
        headers = {"Authorization": f"Bearer {self._as_token}"}
        if range_header:
            headers["Range"] = range_header
        request = self._client.build_request(
            "GET", f"/_matrix/client/v1/media/download/{quote(server_name, safe=':')}/{quote(media_id, safe='')}",
            headers=headers,
        )
        response = await self._client.send(request, stream=True)
        if response.status_code == 404:
            await response.aclose()
            return None
        if response.status_code >= 400:
            try:
                await response.aread()
            finally:
                await response.aclose()
            raise _error_from(response)
        return MediaStream(
            status=response.status_code,
            headers={k.lower(): v for k, v in response.headers.items()},
            chunks=response.aiter_raw,
            aclose=response.aclose,
        )

    # -- widgets -------------------------------------------------------------

    async def verify_openid_token(self, access_token: str, *, host: str | None = None) -> str | None:
        """The ``@user:server`` a Matrix OpenID token (what a widget gets
        from its client) belongs to, or ``None`` if it isn't valid. Uses the
        spec's federation ``openid/userinfo`` endpoint on this homeserver.

        ``host``: the server name the token was issued for, when it is
        another name of this homeserver than the one ``base_url`` answers
        as. A homeserver serving several names (Synaxis does) only knows a
        token when asked under the name it was issued for."""
        try:
            response = await self._client.get(
                "/_matrix/federation/v1/openid/userinfo", params={"access_token": access_token},
                headers={"Host": host} if host else None,
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            sub = response.json().get("sub")
        except ValueError:
            return None
        return sub if isinstance(sub, str) else None


def with_mentions_default(content: dict[str, Any]) -> dict[str, Any]:
    """``content`` with an empty ``m.mentions`` unless it has its own, and
    the same for an edit's ``m.new_content``. Under intentional mentions,
    clients and push rules only fall back to matching a user's name in the
    text when the key is missing, so an empty one keeps a bot reply or
    mirrored post that happens to contain someone's name from highlighting
    for them (as in matrix-appservice-activitypub). A message that is meant
    to reach someone (a notification) sets its own."""
    content = {"m.mentions": {}, **content}
    new_content = content.get("m.new_content")
    if isinstance(new_content, dict) and "m.mentions" not in new_content:
        content["m.new_content"] = {**new_content, "m.mentions": content["m.mentions"]}
    return content


def edited_event_id(content: dict[str, Any]) -> str | None:
    """The event an edit (``m.replace`` with ``m.new_content``) replaces."""
    relates = content.get("m.relates_to")
    if not isinstance(content.get("m.new_content"), dict) or not isinstance(relates, dict):
        return None
    if relates.get("rel_type") != "m.replace" or not isinstance(relates.get("event_id"), str):
        return None
    return relates["event_id"]


def newly_mentioned(new: Any, previous: Any) -> dict[str, Any]:
    """An edit's top-level ``m.mentions`` under intentional mentions: only
    the users (and ``@room``) this version mentions that the version it
    replaces didn't. Repeating the full list would make push rules
    notify the people already mentioned all over again."""
    new = new if isinstance(new, dict) else {}
    previous = previous if isinstance(previous, dict) else {}
    seen = previous.get("user_ids") if isinstance(previous.get("user_ids"), list) else []
    users = new.get("user_ids") if isinstance(new.get("user_ids"), list) else []
    out: dict[str, Any] = {}
    fresh = [u for u in dict.fromkeys(users) if u not in seen]
    if fresh:
        out["user_ids"] = fresh
    if new.get("room") is True and previous.get("room") is not True:
        out["room"] = True
    return out


def version_mentions(original: Any, latest_edit: Any) -> dict[str, Any] | None:
    """The ``m.mentions`` of an event's current version: its newest edit's
    ``m.new_content`` if it has one, else its own content. ``None`` when
    the version can't be read (an encrypted event, say)."""
    if isinstance(latest_edit, dict):
        new_content = (latest_edit.get("content") or {}).get("m.new_content")
        return (new_content.get("m.mentions") or {}) if isinstance(new_content, dict) else None
    if not isinstance(original, dict) or original.get("type") == "m.room.encrypted":
        return None
    content = original.get("content")
    return (content.get("m.mentions") or {}) if isinstance(content, dict) else None
