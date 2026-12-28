"""Remote Nostr accounts in Matrix: ghost users, Remote User Rooms, and
what's known about where each account publishes.

Every remote pubkey the bridge deals with gets a ghost, ``@nostr_<hex>``,
whose display name and avatar follow the account's latest profile
(kind 0). The NIP-05 handle in that profile is only shown once verified:
the bridge fetches it and checks it points back to the same key, as
NIP-05 requires. With ``bridge.msc4607_profile_connections`` set, the
ghost also carries its handle (or npub) as an MSC4462/MSC4607 profile
connection, and its room a bot-sent copy of it, as the sibling bridges'
ghosts do.

A **Remote User Room** is created the first time an account is followed,
or one of its posts needs a home in Matrix (a repost, the start of a
conversation). One room per account, shared by every local follower:
an MSC4501 profile room whose name, topic and avatar mirror the profile,
with the latest kind 0 kept in ``software.haven.nostr.profile`` state
(the raw event, so the relay can serve it).

Where an account publishes (its NIP-65 relay list, kind 10002) and where
it takes DMs (kind 10050) are cached as bookkeeping, refreshed now and
then from ``nostr.discovery_relays``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI

from bridge.backstage_space import creation_join_rule, ensure_ghost_access, join_ghost_to_backstage_space, maybe_fast_join_ghost
from bridge.bridge_info import PROTOCOL_ID, send_bridge_info
from bridge.event_sources import EMBED_FIELD, embedded_source
from bridge.homeserver_client import HomeserverError
from bridge.media import PROFILE_IMAGE_MAX_BYTES, prepare_image
from bridge.messages import invite_to_room
from bridge.msc4501 import (
    CONNECTIONS_FIELD,
    PROFILE_BANNER_STATE_TYPE,
    SOCIAL_PROFILE_ROOM_TYPE,
    SOCIAL_PROFILE_USER_ID_POWER_LEVEL,
    SOCIAL_PROFILE_USER_ID_STATE_TYPE,
    VERIFIED_CONNECTION_EVENT,
    profile_connections,
)
from bridge.nostr import event as nostr_event
from bridge.nostr import nip19
from bridge.render import (
    FORMATTED_DISPLAYNAME_FIELD,
    FORMATTED_ROOM_NAME_FIELD,
    build_formatted_displayname,
    build_formatted_topic,
    room_name_content,
    room_topic_content,
)
from bridge.nostr.nip05 import parse_identifier
from bridge.nostr.relay_pool import normalize_relay_url
from bridge.repository import EventRow, RemoteAccount
from bridge.safe_fetch import FetchError, UnsafeAddress
from bridge.tasks import run_in_background
from bridge.users import bot_mxid

logger = logging.getLogger(__name__)

PROFILE_STATE_TYPE = "software.haven.nostr.profile"
SOCIAL_PROFILE_ROOM_FIELD = "org.matrix.msc4501.social.profile_room"
RELAY_LIST_KIND = 10002
DM_RELAY_LIST_KIND = 10050
_REFRESH_EVERY = timedelta(hours=6)
_MAX_RELAYS = 8
_AVATAR_DOWNLOAD_MAX = 8 * 1024 * 1024


def ghost_user_id(app: FastAPI, pubkey: str) -> str:
    config = app.state.config
    return f"@{config.appservice.user_prefix}{pubkey}:{config.homeserver.server_name}"


def pubkey_of_ghost(app: FastAPI, user_id: str) -> str | None:
    config = app.state.config
    prefix = f"@{config.appservice.user_prefix}"
    suffix = f":{config.homeserver.server_name}"
    if not user_id.startswith(prefix) or not user_id.endswith(suffix):
        return None
    candidate = user_id[len(prefix):-len(suffix)]
    return candidate if len(candidate) == 64 and all(c in "0123456789abcdef" for c in candidate) else None


def short_npub(pubkey: str) -> str:
    npub = nip19.npub_encode(pubkey)
    return f"{npub[:12]}…{npub[-6:]}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# -- profiles ---------------------------------------------------------------------


def parse_profile(raw: dict[str, Any] | None) -> dict[str, str]:
    """The fields of a kind 0 the bridge uses, as clean strings."""
    if not raw:
        return {}
    try:
        data = json.loads(raw.get("content") or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for key, sources in (
        ("name", ("display_name", "displayName", "name")),
        ("about", ("about",)),
        ("picture", ("picture", "image")),
        ("banner", ("banner",)),
        ("nip05", ("nip05",)),
        ("lud16", ("lud16",)),
        ("website", ("website",)),
    ):
        for source in sources:
            value = data.get(source)
            if isinstance(value, str) and value.strip():
                out[key] = value.strip()
                break
    if "name" in out:
        out["name"] = out["name"][:100]
    if "about" in out:
        out["about"] = out["about"][:2000]
    return out


def display_name(remote: RemoteAccount, profile: dict[str, str]) -> str:
    return profile.get("name") or remote.nip05 or short_npub(remote.pubkey)


async def verify_nip05(app: FastAPI, identifier: str, pubkey: str) -> str | None:
    """``identifier`` if its domain says it belongs to ``pubkey``, else None.
    Redirects are not followed, as NIP-05 requires."""
    parsed = parse_identifier(identifier)
    if parsed is None:
        return None
    url = f"https://{parsed.domain}/.well-known/nostr.json?name={parsed.name}"
    try:
        fetched = await app.state.fetcher.get(url, max_bytes=256 * 1024, accept="application/json", max_redirects=0)
    except (FetchError, UnsafeAddress):
        return None
    if fetched.status != 200:
        return None
    try:
        names = json.loads(fetched.content).get("names") or {}
    except (ValueError, AttributeError):
        return None
    return str(parsed) if isinstance(names, dict) and names.get(parsed.name) == pubkey else None


async def _fetch_image(app: FastAPI, url: str) -> tuple[bytes, str] | None:
    try:
        fetched = await app.state.fetcher.get(url, max_bytes=_AVATAR_DOWNLOAD_MAX, accept="image/*")
    except (FetchError, UnsafeAddress):
        return None
    if fetched.status != 200:
        return None
    image = await prepare_image(fetched.content, max_bytes=PROFILE_IMAGE_MAX_BYTES)
    return (image.data, image.mime_type) if image is not None else None


async def _upload_image(app: FastAPI, url: str, ghost: str) -> str | None:
    from bridge.render import known_upload, upload_once

    # Avatars are resized, so their copies are kept apart from the file's own.
    source = url + "#avatar"
    known = await known_upload(app, source)
    if known is not None:
        return known
    image = await _fetch_image(app, url)
    if image is None:
        return None
    data, mime = image
    try:
        return await upload_once(app, data, mime, "avatar", source=source, as_user_id=ghost)
    except HomeserverError:
        logger.info("Could not store an avatar from %s", url, exc_info=True)
        return None


# -- ghosts -------------------------------------------------------------------------


async def _register_ghost(app: FastAPI, ghost: str) -> None:
    try:
        await app.state.homeserver.register_appservice_user(ghost[1:].split(":", 1)[0])
    except HomeserverError as exc:
        if exc.errcode != "M_USER_IN_USE":
            raise


async def apply_profile_fields(app: FastAPI, remote: RemoteAccount) -> None:
    """The ghost's extended profile fields (MSC4133), as the sibling bridges
    keep them: its Remote User Room (MSC4501, ``{"room_id", "via"}``), set
    where its setting wants it and removed where it doesn't. Only what
    differs is written. An old MSC4503 field is left as it is, and MSC4607
    connections are not part of this (see ``apply_profile_connections``).
    Best-effort: a homeserver without MSC4133 refuses, and that's fine."""
    config = app.state.config
    homeserver = app.state.homeserver
    ghost = remote.ghost_user_id
    wanted: dict[str, Any] = {
        SOCIAL_PROFILE_ROOM_FIELD: (
            {"room_id": remote.room_id, "via": [config.homeserver.server_name]}
            if config.bridge.set_msc4501_profile_room and remote.room_id else None
        ),
    }
    try:
        current = await homeserver.get_profile(ghost)
    except HomeserverError:
        current = {}
    for key, value in wanted.items():
        if current.get(key) == value:
            continue
        try:
            if value is None:
                if key in current:
                    await homeserver.delete_profile_field(ghost, key)
            else:
                await homeserver.set_profile_field(ghost, key, value)
        except HomeserverError:
            logger.debug("Homeserver won't take %s on %s (needs MSC4133)", key, ghost)


async def apply_profile_connections(app: FastAPI, remote: RemoteAccount) -> None:
    """With ``bridge.msc4607_profile_connections``, the ghost's Nostr account
    as a profile connection (MSC4462/MSC4607) and the bot's copy of it in
    its room. Only called when the room is made and when the verified
    NIP-05 changes, so ghosts from before the setting was turned on keep
    what they had until an admin cuts them over. Never removed. Only what
    differs is written. Best-effort."""
    config = app.state.config
    if not config.bridge.msc4607_profile_connections:
        return
    homeserver = app.state.homeserver
    ghost = remote.ghost_user_id
    connections = profile_connections(config, pubkey=remote.pubkey, nip05=remote.nip05)
    try:
        current = await homeserver.get_profile(ghost)
    except HomeserverError:
        current = {}
    if current.get(CONNECTIONS_FIELD) != connections:
        try:
            await homeserver.set_profile_field(ghost, CONNECTIONS_FIELD, connections)
        except HomeserverError:
            logger.debug("Homeserver won't take %s on %s (needs MSC4133)", CONNECTIONS_FIELD, ghost)
    if remote.room_id:
        await send_verified_connections(app, remote.room_id, ghost, connections)


async def send_verified_connections(app: FastAPI, room_id: str, ghost: str, connections: list[dict]) -> None:
    """The bot's copy of a ghost's connection in its profile room, which a
    client can trust where it can't trust a profile field. Skipped when
    already current. Keyed by the platform, so each bridge sharing a room
    vouches under its own key; a key starting with "@" is reserved for that
    user. Best-effort."""
    homeserver = app.state.homeserver
    bot = bot_mxid(app.state.config)
    content = {"user_id": ghost, **connections[0]}
    try:
        if await homeserver.get_room_state(room_id, VERIFIED_CONNECTION_EVENT, PROTOCOL_ID, as_user_id=bot) == content:
            return
        await homeserver.send_state_event(
            room_id, VERIFIED_CONNECTION_EVENT, content, as_user_id=bot, state_key=PROTOCOL_ID
        )
    except HomeserverError:
        logger.info("Could not send %s for %s in %s", VERIFIED_CONNECTION_EVENT, ghost, room_id, exc_info=True)


async def converge_all(app: FastAPI) -> None:
    """Startup pass: every remote account has its Remote User Room, and its
    ghost the profile fields the config asks for."""
    for remote in await app.state.repository.list_remote_accounts():
        try:
            if not remote.room_id:
                await ensure_room(app, remote)
            else:
                await apply_profile_fields(app, remote)
        except Exception:
            logger.warning("Could not bring %s up to date", remote.pubkey, exc_info=True)


async def get_or_create_remote(app: FastAPI, pubkey: str) -> RemoteAccount:
    """The account's record, ghost and Remote User Room, created (and its
    profile fetched) on first sight: every ghost has a room, so it always
    carries its MSC4501 profile room. Nobody is invited to a room made this
    way. Raises ``HomeserverError`` if the ghost can't be made."""
    repository = app.state.repository
    remote = await repository.get_remote_account(pubkey)
    if remote is not None:
        return remote
    ghost = ghost_user_id(app, pubkey)
    await _register_ghost(app, ghost)
    remote = RemoteAccount(pubkey=pubkey, ghost_user_id=ghost)
    await repository.save_remote_account(remote)
    try:
        await app.state.homeserver.set_display_name(ghost, short_npub(pubkey))
    except HomeserverError:
        pass
    remote = await refresh(app, remote, force=True)
    try:
        remote = await ensure_room(app, remote)
    except HomeserverError:
        logger.warning("Could not make a room for %s", pubkey, exc_info=True)
    return remote


async def refresh(app: FastAPI, remote: RemoteAccount, *, force: bool = False, hints: tuple[str, ...] = ()) -> RemoteAccount:
    """Fetch the account's latest profile and relay lists and apply them,
    unless that was done recently (``force`` to do it anyway)."""
    if not force and remote.checked_at and datetime.fromisoformat(remote.checked_at) > _now() - _REFRESH_EVERY:
        return remote
    config = app.state.config
    relays = [*hints, *remote.write_relays, *config.nostr.discovery_relays, *config.nostr.fallback_relays[:2]]
    events = await app.state.relay_pool.query(
        relays, [{"authors": [remote.pubkey], "kinds": [0, RELAY_LIST_KIND, DM_RELAY_LIST_KIND]}], timeout=8.0
    )
    newest: dict[int, dict[str, Any]] = {}
    for raw in events:
        try:
            event = nostr_event.verify(raw)
        except nostr_event.InvalidEvent:
            continue
        if event.pubkey != remote.pubkey:
            continue
        if event.kind not in newest or event.created_at > newest[event.kind]["created_at"]:
            newest[event.kind] = raw
    # Read again: it may have been given its room during the query.
    remote = await app.state.repository.get_remote_account(remote.pubkey) or remote
    remote = replace(remote, checked_at=_now().isoformat())
    for kind in (RELAY_LIST_KIND, DM_RELAY_LIST_KIND):
        if kind in newest:
            remote = apply_relay_list(remote, newest[kind])
    await app.state.repository.save_remote_account(remote)
    if 0 in newest:
        remote = await apply_profile(app, remote, newest[0])
    return remote


async def refresh_soon(app: FastAPI, remote: RemoteAccount) -> None:
    """For an account that just did something in a room here: if nobody
    follows it (a followed one's profile changes arrive by subscription)
    and its profile hasn't been looked up lately, do that in the
    background."""
    if remote.checked_at and datetime.fromisoformat(remote.checked_at) > _now() - _REFRESH_EVERY:
        return
    running: set[str] = app.state.remote_refreshes
    if remote.pubkey in running or await app.state.repository.list_followers_of_remote(remote.pubkey):
        return
    running.add(remote.pubkey)

    async def look_up() -> None:
        try:
            async with app.state.remote_refresh_slots:
                await refresh(app, remote)
        finally:
            running.discard(remote.pubkey)

    run_in_background(app, look_up(), name=f"refresh {remote.pubkey[:8]}")


def _relay_urls(values: list[str]) -> tuple[str, ...]:
    urls = []
    for value in values:
        if isinstance(value, str) and value.startswith(("wss://", "ws://")):
            urls.append(normalize_relay_url(value))
    return tuple(dict.fromkeys(urls))[:_MAX_RELAYS]


def apply_relay_list(remote: RemoteAccount, raw: dict[str, Any]) -> RemoteAccount:
    """Cache a kind 10002 (NIP-65) or 10050 (NIP-17) list, if newer."""
    created = int(raw.get("created_at") or 0)
    tags = [t for t in raw.get("tags") or [] if isinstance(t, list) and len(t) >= 2]
    if raw.get("kind") == DM_RELAY_LIST_KIND:
        return replace(remote, dm_relays=_relay_urls([t[1] for t in tags if t[0] == "relay"]))
    if created < remote.relays_at:
        return remote
    write = _relay_urls([t[1] for t in tags if t[0] == "r" and (len(t) < 3 or t[2] == "write")])
    read = _relay_urls([t[1] for t in tags if t[0] == "r" and (len(t) < 3 or t[2] == "read")])
    return replace(remote, write_relays=write, read_relays=read, relays_at=created)


async def apply_profile(app: FastAPI, remote: RemoteAccount, raw: dict[str, Any]) -> RemoteAccount:
    """Apply a verified kind 0 to the ghost and the account's room, if it
    is newer than the one already applied."""
    created = int(raw.get("created_at") or 0)
    if created <= remote.profile_at:
        return remote
    config = app.state.config
    homeserver = app.state.homeserver
    profile = parse_profile(raw)
    nip05 = await verify_nip05(app, profile["nip05"], remote.pubkey) if profile.get("nip05") else None
    handle_changed = nip05 != remote.nip05
    remote = replace(remote, nip05=nip05, profile_at=created)
    name = display_name(remote, profile)
    ghost = remote.ghost_user_id

    avatar_mxc = remote.avatar_mxc
    picture = profile.get("picture")
    if picture != remote.avatar_url:
        avatar_mxc = await _upload_image(app, picture, ghost) if picture else None
        remote = replace(remote, avatar_url=picture, avatar_mxc=avatar_mxc)
    try:
        current = await homeserver.get_profile(ghost)
    except HomeserverError:
        current = {}
    name_changed = current.get("displayname") != name
    avatar_changed = bool(avatar_mxc) and current.get("avatar_url") != avatar_mxc
    formatting = config.bridge.use_msc4589_formatted_displayname
    had_formatted = FORMATTED_DISPLAYNAME_FIELD in current
    # Also when the name is unchanged but a shortcode name still has no
    # formatted version (last renamed before MSC4589 was turned on).
    missing_formatted = bool(name) and ":" in name and not had_formatted
    # The room name's formatted version (MSC4591) goes with the
    # displayname's: on means the profile's current one (or the one made
    # below), off means whatever the room already has is left alone.
    room_formatted: str | None | object = _KEEP
    formatted_body = None
    update_formatted = False
    if formatting and not name_changed:
        room_formatted = (current.get(FORMATTED_DISPLAYNAME_FIELD) or {}).get("formatted_body")
    if formatting and (name_changed or missing_formatted):
        formatted_body = await build_formatted_displayname(app, raw, ghost, name)
        room_formatted = formatted_body
        # Nothing to set, and no stale value to clear either (most accounts
        # never use custom emoji in their name): skip the profile write and
        # the room sync. Still clears a name's that just lost its emoji.
        update_formatted = formatted_body is not None or had_formatted
    # The homeserver copies a profile change into the ghost's rooms without
    # its formatted name, which the join hook then has to put back (a
    # second, "made no changes" event per room). With MSC4069, such a
    # ghost's member events are written here instead, once. Other ghosts'
    # are left to the homeserver, with one copy for a name and avatar.
    inhibit = formatting and config.bridge.use_msc4069_inhibit_propagation and (update_formatted or had_formatted)
    # Not copied yet: the avatar's copy right after this has the name too.
    name_waits = config.bridge.use_msc4069_inhibit_propagation and name_changed and avatar_changed
    try:
        if name_changed:
            await homeserver.set_display_name(ghost, name, propagate=not (inhibit or name_waits))
        if avatar_changed:
            try:
                await homeserver.set_avatar_url(ghost, avatar_mxc, propagate=not inhibit)
            except HomeserverError:
                avatar_changed = False
                if name_waits and not inhibit:
                    await homeserver.set_display_name(ghost, name)
                raise
    except HomeserverError:
        logger.info("Could not update the profile of %s", ghost, exc_info=True)
    changes: dict[str, Any] = {"avatar_url": avatar_mxc} if inhibit and avatar_changed else {}
    if update_formatted:
        formatted = {"format": "org.matrix.custom.html", "formatted_body": formatted_body} if formatted_body is not None else None
        try:
            if formatted is not None:
                await homeserver.set_profile_field(ghost, FORMATTED_DISPLAYNAME_FIELD, formatted)
            else:
                await homeserver.delete_profile_field(ghost, FORMATTED_DISPLAYNAME_FIELD)
        except HomeserverError:
            logger.info("Could not update formatted display name for %s", ghost, exc_info=True)
        changes |= {"displayname": name, FORMATTED_DISPLAYNAME_FIELD: formatted}
    if changes:
        await _update_member_events(app, ghost, changes)
    # Only these fields: its room may have been made, or its relays learned,
    # while the profile was being applied.
    stored = await app.state.repository.get_remote_account(remote.pubkey) or remote
    remote = replace(
        stored, nip05=remote.nip05, profile_at=remote.profile_at, avatar_url=remote.avatar_url, avatar_mxc=remote.avatar_mxc
    )
    await app.state.repository.save_remote_account(remote)
    await apply_profile_fields(app, remote)
    if handle_changed and remote.room_id:
        await apply_profile_connections(app, remote)
    if remote.room_id:
        await _dress_room(app, remote, raw, profile, name, avatar_mxc, room_formatted)
    return remote



async def join_content(app: FastAPI, ghost: str) -> dict[str, Any]:
    """What a ghost's join event should contain besides what the homeserver
    fills in: its MSC4589 formatted display name, if it has one. Synapse puts
    a join request's body in the event, so the name is complete from the
    start and there's no second member event; on a homeserver that doesn't,
    ``maybe_add_formatted_displayname_on_join`` adds it afterwards."""
    config = app.state.config
    if (
        not config.bridge.use_msc4589_formatted_displayname
        or not ghost.startswith(f"@{config.appservice.user_prefix}")
        or not ghost.endswith(f":{config.homeserver.server_name}")
    ):
        return {}
    try:
        formatted = (await app.state.homeserver.get_profile(ghost)).get(FORMATTED_DISPLAYNAME_FIELD)
    except HomeserverError:
        return {}
    return {FORMATTED_DISPLAYNAME_FIELD: formatted} if formatted else {}


async def maybe_add_formatted_displayname_on_join(app: FastAPI, event: dict[str, Any]) -> None:
    """When one of this bridge's ghosts joins a room, copy its MSC4589
    formatted display name from its global profile onto the new member
    event: the homeserver fills a join's ``displayname`` from the profile
    but not this field. Never claims the event; does nothing unless the
    feature is on, the joiner is a ghost, the field is missing, and the
    profile's plain name matches the member event's."""
    config = app.state.config
    if not config.bridge.use_msc4589_formatted_displayname or event.get("type") != "m.room.member":
        return
    content = event.get("content") or {}
    ghost = event.get("state_key") or ""
    room_id = event.get("room_id")
    if (
        content.get("membership") != "join"
        or event.get("sender") != ghost
        or FORMATTED_DISPLAYNAME_FIELD in content
        or not room_id
        or not ghost.startswith(f"@{config.appservice.user_prefix}")
        or not ghost.endswith(f":{config.homeserver.server_name}")
    ):
        return
    homeserver = app.state.homeserver
    try:
        profile = await homeserver.get_profile(ghost)
        formatted = profile.get(FORMATTED_DISPLAYNAME_FIELD)
        if not formatted or profile.get("displayname") != content.get("displayname"):
            return
        current = await homeserver.get_room_state(room_id, "m.room.member", ghost, as_user_id=ghost) or {}
        if current.get("membership") != "join" or FORMATTED_DISPLAYNAME_FIELD in current:
            return
        await homeserver.send_state_event(
            room_id, "m.room.member", {**current, FORMATTED_DISPLAYNAME_FIELD: formatted}, as_user_id=ghost, state_key=ghost,
        )
    except HomeserverError:
        logger.debug("Could not add the formatted display name for %s in %s", ghost, room_id, exc_info=True)


async def _update_member_events(app: FastAPI, ghost: str, changes: dict[str, Any]) -> None:
    """Change these keys (None: remove) of ``ghost``'s own member event in
    every room it's joined to: ``FORMATTED_DISPLAYNAME_FIELD`` above all,
    which, unlike plain ``displayname``/``avatar_url``, the homeserver
    doesn't copy from the profile (MSC4589).

    Enumerated via ``homeserver.get_joined_rooms``, the complete list: a
    ghost is routinely also a member of rooms this bridge never created for
    it (someone else's Remote User Room it replied in, a shared room).
    Everything else on the current member event is kept."""
    homeserver = app.state.homeserver
    try:
        room_ids = await homeserver.get_joined_rooms(as_user_id=ghost)
    except HomeserverError:
        logger.info("Could not list joined rooms for ghost %s", ghost, exc_info=True)
        return

    for room in room_ids:
        try:
            current = await homeserver.get_room_state(room, "m.room.member", ghost, as_user_id=ghost)
        except HomeserverError:
            continue
        if current is None or current.get("membership") != "join":
            continue
        content = {key: value for key, value in {**current, **changes}.items() if value is not None}
        try:
            await homeserver.send_state_event(room, "m.room.member", content, as_user_id=ghost, state_key=ghost)
        except HomeserverError:
            logger.info("Could not update the member event of %s in %s", ghost, room, exc_info=True)


_KEEP = object()  # _dress_room: leave the room name's formatted version as it is


async def _dress_room(
    app: FastAPI, remote: RemoteAccount, raw: dict[str, Any], profile: dict[str, str], name: str,
    avatar_mxc: str | None, formatted_name: str | None | object = _KEEP,
) -> None:
    """Make the Remote User Room match the profile, and keep the raw kind 0
    in its state (the relay serves it from there). ``formatted_name`` is
    the ghost's formatted display name for the room name (MSC4591): None
    for none, or ``_KEEP`` to keep the room's own while its name matches."""
    assert remote.room_id is not None
    homeserver = app.state.homeserver
    ghost = remote.ghost_user_id
    room = remote.room_id

    async def set_state(event_type: str, content: dict[str, Any]) -> str | None:
        try:
            if await homeserver.get_room_state(room, event_type, as_user_id=ghost) == content:
                return None
            return await homeserver.send_state_event(room, event_type, content, as_user_id=ghost)
        except HomeserverError:
            logger.info("Could not set %s in %s", event_type, room, exc_info=True)
            return None

    async def set_topic(topic: str) -> None:
        try:
            current = await homeserver.get_room_state(room, "m.room.topic", as_user_id=ghost) or {}
        except HomeserverError:
            return
        # No empty topic for a room that has none.
        if not topic and not current.get("topic"):
            return
        if app.state.config.bridge.use_msc4589_formatted_displayname:
            # The bio's custom emoji as images in the topic's HTML version.
            html_topic = await build_formatted_topic(app, raw, ghost, topic) if topic else None
            content = room_topic_content(topic, html_topic)
        elif current.get("topic") == topic:
            return  # setting off: an HTML version already there stays
        else:
            content = {"topic": topic}
        if current == content:
            return
        try:
            await homeserver.send_state_event(room, "m.room.topic", content, as_user_id=ghost)
        except HomeserverError:
            logger.info("Could not set m.room.topic in %s", room, exc_info=True)

    if formatted_name is _KEEP:
        try:
            existing = await homeserver.get_room_state(room, "m.room.name", as_user_id=ghost) or {}
        except HomeserverError:
            existing = {}
        name_content: dict[str, Any] = {"name": name}
        if existing.get("name") == name and FORMATTED_ROOM_NAME_FIELD in existing:
            name_content[FORMATTED_ROOM_NAME_FIELD] = existing[FORMATTED_ROOM_NAME_FIELD]
    else:
        name_content = room_name_content(name, formatted_name)  # type: ignore[arg-type]
    await set_state("m.room.name", name_content)
    await set_topic(profile.get("about", ""))
    if avatar_mxc:
        await set_state("m.room.avatar", {"url": avatar_mxc})
    banner = profile.get("banner")
    if banner:
        banner_mxc = await _upload_image(app, banner, ghost)
        if banner_mxc:
            await set_state(PROFILE_BANNER_STATE_TYPE, {"url": banner_mxc})
    state_event_id = await set_state(PROFILE_STATE_TYPE, {EMBED_FIELD: raw})
    if state_event_id:
        await app.state.repository.put_event(
            EventRow(
                id=raw["id"], pubkey=remote.pubkey, kind=0, created_at=int(raw["created_at"]), sig=raw["sig"],
                source=json.dumps(embedded_source()), room_id=room, matrix_event_id=state_event_id, scope="followed",
            ),
            replace=True,
        )
    await send_bridge_info(app, room_id=room, pubkey=remote.pubkey, tidy=True)


# -- rooms ----------------------------------------------------------------------------


async def ensure_room(app: FastAPI, remote: RemoteAccount) -> RemoteAccount:
    """The account's Remote User Room, created if it has none yet. Raises
    ``HomeserverError`` if it can't be made."""
    if remote.room_id:
        return remote
    config = app.state.config
    homeserver = app.state.homeserver
    ghost = remote.ghost_user_id
    lock: asyncio.Lock = app.state.remote_locks.setdefault(remote.pubkey, asyncio.Lock())
    async with lock:
        fresh = await app.state.repository.get_remote_account(remote.pubkey)
        if fresh is not None and fresh.room_id:
            return fresh
        try:
            current = await homeserver.get_profile(ghost)
        except HomeserverError:
            current = {}
        join_rule, allow = await creation_join_rule(app, config.bridge.ghost_room_join_rule)
        self_join = allow is not None and await join_ghost_to_backstage_space(app, ghost)
        room_id = await homeserver.create_room(
            as_user_id=bot_mxid(config),
            name=current.get("displayname") or short_npub(remote.pubkey),
            invite=None if self_join else [ghost],
            avatar_mxc=remote.avatar_mxc,
            room_type=SOCIAL_PROFILE_ROOM_TYPE,
            # The ghost whose room this is sits at the bot's level, as in the
            # sibling bridges; followers stay at the default.
            power_level_users={ghost: 100},
            power_level_events={SOCIAL_PROFILE_USER_ID_STATE_TYPE: SOCIAL_PROFILE_USER_ID_POWER_LEVEL},
            power_level_invite=config.bridge.ghost_room_invite_level,
            join_rule=join_rule,
            join_rule_allow=allow,
            history_visibility="world_readable" if config.bridge.world_readable_remote_rooms else None,
            initial_state=[{"type": SOCIAL_PROFILE_USER_ID_STATE_TYPE, "state_key": "", "content": {"user_id": ghost}}],
        )
        if not self_join:
            await homeserver.join_room(room_id, as_user_id=ghost)
        elif not await maybe_fast_join_ghost(app, room_id=room_id, ghost_mxid=ghost):
            await homeserver.invite_user(room_id, ghost, as_user_id=bot_mxid(config))
            await homeserver.join_room(room_id, as_user_id=ghost)
        remote = replace(fresh or remote, room_id=room_id)
        await app.state.repository.save_remote_account(remote)
    logger.info("Created Remote User Room %s for %s", room_id, remote.pubkey)
    await apply_profile_fields(app, remote)
    await apply_profile_connections(app, remote)
    # Re-apply the profile now there's a room to dress.
    events = await app.state.relay_pool.query(
        [*remote.write_relays, *config.nostr.discovery_relays], [{"authors": [remote.pubkey], "kinds": [0], "limit": 1}]
    )
    latest = max((e for e in events if e.get("pubkey") == remote.pubkey), key=lambda e: e.get("created_at", 0), default=None)
    if latest is not None:
        try:
            nostr_event.verify(latest)
            remote = await apply_profile(app, replace(remote, profile_at=0), latest)
        except nostr_event.InvalidEvent:
            pass
    else:
        await send_bridge_info(app, room_id=room_id, pubkey=remote.pubkey)
    return remote


async def ensure_ghost_in_room(app: FastAPI, ghost: str, room_id: str) -> None:
    """Get a ghost into a room (a Profile Room it replies in, say). With
    ``bridge.backstage_space_enabled`` on, tries a plain self-join first
    (and lazily upgrades the room + joins the ghost to the backstage space
    if that fails once, then retries, see
    ``bridge.backstage_space.ensure_ghost_access``); otherwise, and as the
    fallback when that doesn't work (e.g. this room's mods never granted
    the bridge power over its ``join_rules``), the bot invites and the
    ghost joins, exactly as before."""
    homeserver = app.state.homeserver
    try:
        members = await homeserver.get_joined_members(room_id, as_user_id=bot_mxid(app.state.config))
    except HomeserverError:
        members = []
    if ghost in members:
        return
    if await ensure_ghost_access(app, room_id=room_id, ghost_mxid=ghost):
        return
    await invite_to_room(app, room_id, ghost)
    await homeserver.join_room(room_id, as_user_id=ghost)


def write_relays_for(app: FastAPI, remote: RemoteAccount | None) -> list[str]:
    """Where to look for an account's posts."""
    if remote is not None and remote.write_relays:
        return list(remote.write_relays)
    return list(app.state.config.nostr.fallback_relays)


def inbox_relays_for(app: FastAPI, remote: RemoteAccount | None) -> list[str]:
    """Where to send events meant for an account (its NIP-65 read relays)."""
    if remote is not None and remote.read_relays:
        return list(remote.read_relays)
    return []
