"""The widget's combined Create Profile (``POST /widget/api/new_profile``),
the same request in all three bridges.

One call makes the ID (or upgrades the user's shadow ID in place, as
``[create profile`` does), gives it a Profile Room and sets the profile:

- ``room_id`` empty: a new Profile Room, as ``[create profile`` makes
  (the bot creates it, so it can always set its state; the owner gets 99).
- ``room_id`` given: that room is adopted, as ``[link <id> keep`` would,
  once the widget has invited the bot (``link_bot``: the user's domain bot
  when they have one, recorded as that bot's room before it joins, so it
  is the one acting there from then on). The bot joins and
  checks the room for itself, never trusting the widget: the room must say
  it is this user's profile room (MSC4501 ``profile_user_id`` naming them
  exactly), not be a space or encrypted, and have the user joined and
  in control of it (as for ``[link``: an admin, or able to change its
  name, topic and avatar).
  Anything wrong, or anything failing before the room is linked, and the
  bot leaves again.
  State the bot lacks the power to set is reported as ``needs_power`` and
  kept for ``profile_sync_now``. A field the user couldn't set themselves
  there is skipped: the bot never does for them what they couldn't.

``sync`` takes the name, avatar and banner from the user's global Matrix
profile and keeps them following it (``bridge.profile_sync``); otherwise
the request's own values are used (null: leave as is, or the bridge's
default for a new room; an empty avatar or banner removes it). ``bio``
becomes the room's topic. ``dry_run`` checks what can be checked without
changing anything: no key is made and nothing is published.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException

from bridge import domain_bots, domains, ids, profile_sync, shadow_ids
from bridge.admins import is_admin
from bridge.homeserver_client import HomeserverError
from bridge.messages import notice
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE, SOCIAL_PROFILE_USER_ID_STATE_TYPE
from bridge.nostr import nip19
from bridge.repository import NostrId
from bridge.users import bot_mxid
from bridge.widget_answers import room_in

logger = logging.getLogger(__name__)

_NAME_LIMIT = 100
_BIO_LIMIT = 2000


async def link_bot(app: FastAPI, user: str) -> str:
    """The bot the widget invites into a room to be adopted: the one that
    runs ``user``'s Profile Rooms, their domain's own bot when they have
    one, else the primary bot (``bridge.domain_bots.bot_for_owner``)."""
    return await domain_bots.bot_for_owner(app, user)


async def may_create(app: FastAPI, user: str) -> bool:
    """Whether ``user`` may have a profile of their own: allowed by this
    server, and for a third party, a full grant."""
    config = app.state.config
    if not ids.user_allowed(config, user):
        return False
    if not shadow_ids.is_third_party(config, user):
        return True
    if not config.bridge.third_party_access:
        return False
    return await shadow_ids.resolve_third_party_tier(app, user) == "full"


class Refused(Exception):
    """A refusal the user can do something about: ``{"ok": false}``."""


# The request


def _text(body: dict[str, Any], key: str, limit: int) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be text.")
    return value.strip()[:limit]


def _image(body: dict[str, Any], key: str) -> str | None:
    """None: not given. "": remove it. Else an mxc:// URI."""
    value = body.get(key)
    if value is None or value == "":
        return value
    if not isinstance(value, str) or not value.startswith("mxc://") or len(value) > 255:
        raise HTTPException(400, f"{key} must be an mxc:// URI.")
    return value


def parse(body: dict[str, Any]) -> dict[str, Any]:
    custom_id = body.get("custom_id") or ""
    room_id = body.get("room_id") or ""
    if not isinstance(custom_id, str) or not isinstance(room_id, str):
        raise HTTPException(400, "custom_id and room_id must be text.")
    if room_id and (not room_id.startswith("!") or room_in(room_id) != room_id):
        raise HTTPException(400, "room_id must be a room ID.")
    for flag in ("sync", "dry_run"):
        if not isinstance(body.get(flag, False), bool):
            raise HTTPException(400, f"{flag} must be true or false.")
    return {
        "custom_id": custom_id.strip(), "room_id": room_id, "sync": bool(body.get("sync")),
        "dry_run": bool(body.get("dry_run")),
        "display_name": _text(body, "display_name", _NAME_LIMIT), "bio": _text(body, "bio", _BIO_LIMIT),
        "avatar_mxc": _image(body, "avatar_mxc"), "banner_mxc": _image(body, "banner_mxc"),
    }


# Checks


async def _name_for(app: FastAPI, user: str, custom_id: str) -> tuple[str, NostrId | None]:
    """The ID to make (its name, and the user's own ID it upgrades in
    place, if any), with ``[create profile``'s rules. Raises ``Refused``."""
    config = app.state.config
    repository = app.state.repository
    if not await may_create(app, user):
        raise Refused("This server hasn't enabled Nostr profiles for your account.")
    if custom_id:
        name = domains.requested(config, user, custom_id)
        if name is None:
            raise Refused(f"Your Nostr IDs are always @{domains.user_domain(config, user)}.")
    else:
        name = shadow_ids.default_id_name(config, user)
    own = await repository.get_id_by_name(name)
    if own is not None and own.matrix_user_id == user:
        if own.profile_room_id:
            raise Refused(f"{domains.handle(config, name)} is already yours, with its own Profile Room.")
        return name, own
    if not custom_id:
        # A shadow ID that had to take another name: still the one upgraded.
        owned = await repository.list_ids_for_user(user)
        if len(owned) == 1 and not owned[0].profile_room_id:
            return owned[0].name, owned[0]
    limit = await ids.limit_problem(app, user, is_admin=await is_admin(config, app.state.homeserver, user))
    if limit is not None:
        raise Refused(limit.message)
    problem = await ids.check_new_name(app, name, user)
    if problem is not None:
        message = f"Couldn't create {domains.handle(config, name)}: {problem.message}"
        if not custom_id:
            suggestion = await ids.suggest_available(app, name, user)
            if suggestion is not None:
                message += f" {domains.handle(config, suggestion)} is free; choose another name."
        raise Refused(message)
    return name, None


async def _room_in_use(app: FastAPI, user: str, room_id: str) -> None:
    """Refuses a room the bridge already uses for something else, before
    the bot joins it (so it is never left by mistake)."""
    repository = app.state.repository
    linked = await repository.get_id_for_profile_room(room_id)
    if linked is not None:
        raise Refused(f"That room is already the Profile Room of {domains.handle(app.state.config, linked.name)}.")
    if await repository.get_remote_account_for_room(room_id) is not None:
        raise Refused("That room shows a Nostr account's posts; it can't be a Profile Room.")
    rooms = await repository.get_user_rooms(user)
    if room_id in (rooms.notifications_room_id, rooms.space_room_id):
        raise Refused("Your notifications room and your space can't be Profile Rooms.")
    if await repository.get_dm_room_info(room_id) is not None:
        raise Refused("That room is a Nostr DM; it can't be a Profile Room.")


async def _bot_banned(app: FastAPI, room_id: str, bot: str) -> bool:
    try:
        member = await app.state.homeserver.get_room_state(room_id, "m.room.member", bot, as_user_id=bot)
    except HomeserverError:
        return False  # not readable before joining: the join itself will tell
    return (member or {}).get("membership") == "ban"


def _eligibility_problem(state: dict[tuple[str, str], dict[str, Any]], user: str) -> str | None:
    """Why the room, as the bot reads it, can't be adopted as ``user``'s."""
    content = lambda t, k="": (state.get((t, k)) or {}).get("content") or {}  # noqa: E731
    if content("m.room.create").get("type") == "m.space":
        return "A space can't be a Profile Room."
    if content(SOCIAL_PROFILE_USER_ID_STATE_TYPE).get("user_id") != user:
        return "That room isn't marked as your profile room."
    if content("m.room.member", user).get("membership") != "join":
        return "You need to be in that room."
    if ("m.room.encryption", "") in state:
        return "That room is encrypted, so I can't read it. A Profile Room has to be unencrypted."
    # As "[link": the user controls the room (marked as theirs, so being
    # able to change its profile is enough). Each field is checked again,
    # for the owner, when it is set (profile_sync.apply_state).
    from bridge.room_links import _ADMIN_LEVEL, _level_for_state, _power_of

    mine = _power_of(state, user)
    if mine < _ADMIN_LEVEL and not all(mine >= _level_for_state(state, t) for t in ("m.room.name", "m.room.topic", "m.room.avatar")):
        return (
            f"You (not me) need to be an admin of this room to make it your Profile Room: power level 100, "
            f"and you have {mine}. If it's already your profile room on another bridge, being able to change "
            "its name, topic and avatar is enough."
        )
    return None


# What the profile becomes


def _wanted(choice: dict[str, Any], synced: dict[str, str | None] | None) -> dict[str, dict[str, Any]]:
    """The room state the request asks for. With sync, the global profile
    (a missing display name leaves the room's name as it is)."""
    wanted: dict[str, dict[str, Any]] = {}
    if synced is not None:
        for field, state_type in profile_sync.FIELDS:
            content = profile_sync.content_for(state_type, synced[field])
            if content is not None:
                wanted[state_type] = content
    else:
        if choice["display_name"]:
            wanted["m.room.name"] = {"name": choice["display_name"]}
        for key, state_type in (("avatar_mxc", "m.room.avatar"), ("banner_mxc", PROFILE_BANNER_STATE_TYPE)):
            if choice[key] is not None:
                wanted[state_type] = {"url": choice[key]} if choice[key] else {}
    if choice["bio"] is not None:
        wanted["m.room.topic"] = {"topic": choice["bio"]}
    return wanted


async def _record_sync(app: FastAPI, room_id: str, synced: dict[str, str | None] | None, done: set[str],
                       pending: dict[str, dict[str, Any]]) -> None:
    record: dict[str, Any] = {"on": synced is not None}
    if synced is not None:
        for field, state_type in profile_sync.FIELDS:
            if state_type in done or profile_sync.content_for(state_type, synced[field]) is None:
                record[field] = synced[field]
    if pending:
        record["pending"] = pending
    await profile_sync.store(app, room_id, record)


def _created_message(app: FastAPI, nostr_id: NostrId, room_id: str, *, adopted: bool) -> str:
    handle = domains.handle(app.state.config, nostr_id.name)
    npub = nip19.npub_encode(nostr_id.pubkey)
    where = f"{room_id} is now its Profile Room" if adopted else f"Its Profile Room is {room_id}"
    return (f"Created your Nostr ID {handle} ({npub}). {where}: its name, topic and avatar are your Nostr profile, "
            "and anything published from it is public on Nostr.")


# The request, handled


async def new_profile(app: FastAPI, user: str, choice: dict[str, Any]) -> dict[str, Any]:
    try:
        return await _new_profile(app, user, choice)
    except Refused as refused:
        return {"ok": False, "message": str(refused)}


async def _new_profile(app: FastAPI, user: str, choice: dict[str, Any]) -> dict[str, Any]:
    name, existing = await _name_for(app, user, choice["custom_id"])
    room_id = choice["room_id"]
    if room_id:
        await _room_in_use(app, user, room_id)
        bot = await link_bot(app, user)
        if await _bot_banned(app, room_id, bot):
            raise Refused(f"{bot} is banned from that room; unban it first.")
    if choice["dry_run"]:
        return {"ok": True, "message": "Ready."}
    synced = None
    if choice["sync"]:
        synced = await profile_sync.global_profile(app, user)
        if synced is None:
            raise Refused("I couldn't read your Matrix profile; try again in a minute.")
    if room_id:
        return await _adopt(app, user, name, existing, room_id, choice, synced)
    return await _create_new(app, user, name, existing, choice, synced)


async def _make_id(app: FastAPI, user: str, name: str, existing: NostrId | None) -> NostrId:
    if existing is not None:
        return existing
    try:
        return await ids.create_id(app, user, name)
    except ids.IdRejected as exc:
        raise Refused(f"Couldn't create {domains.handle(app.state.config, name)}: {exc.rejection.message}") from exc


async def _finish(app: FastAPI, user: str, nostr_id: NostrId) -> None:
    from bridge.identity_events import sync_identity
    from bridge.profile_rooms import ensure_user_rooms

    await ensure_user_rooms(app, user)
    nostr_id = await app.state.repository.get_id(nostr_id.id) or nostr_id
    try:
        await sync_identity(app, nostr_id)
    except HomeserverError:
        logger.warning("Could not publish the identity of %s yet", nostr_id.name, exc_info=True)


async def _create_new(app: FastAPI, user: str, name: str, existing: NostrId | None, choice: dict[str, Any],
                      synced: dict[str, str | None] | None) -> dict[str, Any]:
    from bridge.profile_rooms import create_profile_room, default_profile_name

    nostr_id = await _make_id(app, user, name, existing)
    first = len(await app.state.repository.list_ids_for_user(user)) == 1
    wanted = _wanted(choice, synced)
    # What the request leaves out is the bridge's default, as for "[create profile".
    if "m.room.name" not in wanted:
        wanted["m.room.name"] = {"name": await default_profile_name(app, nostr_id, first=first)}
    if "m.room.avatar" not in wanted and first:
        global_avatar = synced["avatar_mxc"] if synced else (await profile_sync.global_profile(app, user) or {}).get("avatar_mxc")
        if global_avatar:
            wanted["m.room.avatar"] = {"url": global_avatar}
    # An empty image is no state at all in a new room.
    profile = {t: c for t, c in wanted.items() if c and (t != "m.room.topic" or c.get("topic"))}
    try:
        created = await create_profile_room(app, nostr_id, first=first, profile=profile)
    except HomeserverError:
        logger.warning("Could not create the Profile Room of %s", name, exc_info=True)
        raise Refused(f"{domains.handle(app.state.config, name)} exists, but I couldn't create its Profile Room. "
                      "Try again in a minute.")
    assert created.profile_room_id is not None
    await _record_sync(app, created.profile_room_id, synced, set(wanted), {})
    await _finish(app, user, created)
    return {"ok": True, "message": _created_message(app, created, created.profile_room_id, adopted=False),
            "room_id": created.profile_room_id, "id": created.name}


async def _adopt(app: FastAPI, user: str, name: str, existing: NostrId | None, room_id: str, choice: dict[str, Any],
                 synced: dict[str, str | None] | None) -> dict[str, Any]:
    from bridge.identity_events import PROFILE_EXTRA_STATE_TYPE
    from bridge.room_links import _attach, _current_profile, _state

    homeserver = app.state.homeserver
    bot = await link_bot(app, user)
    recorded = bot != bot_mxid(app.state.config)
    if recorded:
        # Before it joins: everything done in the room as the bot from now
        # on (here, and on its invite arriving) is done by the domain bot.
        await domain_bots.record_room(app, room_id, bot)
    try:
        await homeserver.join_room(room_id, as_user_id=bot)
    except HomeserverError:
        if recorded:
            await app.state.room_bots.forget(room_id)
        raise Refused(f"I couldn't join that room. Invite {bot} to it first.")
    linked = False
    try:
        try:
            state = await _state(app, room_id)
        except HomeserverError:
            raise Refused("I couldn't read that room's state.")
        problem = _eligibility_problem(state, user)
        if problem is not None:
            raise Refused(problem)
        wanted = _wanted(choice, synced)
        if existing is not None and (PROFILE_EXTRA_STATE_TYPE, "") not in state:
            # As "[link keep": the room's profile, plus the fields a room has
            # no place for (website, Lightning address) from the ID's own.
            extra = (await _current_profile(app, existing)).get(PROFILE_EXTRA_STATE_TYPE)
            if extra:
                wanted[PROFILE_EXTRA_STATE_TYPE] = extra
        nostr_id = await _make_id(app, user, name, existing)
        # Another bridge already running this room may give this bot the
        # power it lacks there (it does when the owner invited this bot).
        await profile_sync.wait_for_sibling_grant(
            app, room_id, [t for t in wanted if t in profile_sync.GRANT_TYPES])
        try:
            done, needs_power = await profile_sync.apply_state(app, room_id, wanted, owner=user)
        except HomeserverError:
            logger.info("Could not set the profile of %s yet", room_id, exc_info=True)
            done, needs_power = set(), list(wanted)
        pending = {t: wanted[t] for t in needs_power}
        await _record_sync(app, room_id, synced, done, pending)
        nostr_id = await _attach(app, nostr_id, room_id)
        linked = True
    finally:
        if not linked:
            try:
                await homeserver.leave_room(room_id, as_user_id=bot)
            except HomeserverError:
                logger.info("Could not leave %s again", room_id, exc_info=True)
            if recorded:
                await app.state.room_bots.forget(room_id)
    await _finish(app, user, nostr_id)
    message = _created_message(app, nostr_id, room_id, adopted=True)
    try:
        await notice(app, room_id, f"This is now the Profile Room of {domains.handle(app.state.config, nostr_id.name)}. "
                                   "What you post here is published on Nostr.")
    except HomeserverError:
        pass
    answer: dict[str, Any] = {"ok": True, "message": message, "room_id": room_id, "id": nostr_id.name}
    if needs_power:
        answer["needs_power"] = needs_power
        answer["message"] = message + " " + await profile_sync.power_note(app, room_id, needs_power)
    return answer


async def sync_now(app: FastAPI, user: str, room_id: str) -> dict[str, Any]:
    """``POST /widget/api/profile_sync_now``: the caller's Profile Room
    (``room_id``, else their Active ID's) set again from what is stored."""
    repository = app.state.repository
    if room_id:
        nostr_id = await repository.get_id_for_profile_room(room_id)
        if nostr_id is None or nostr_id.matrix_user_id != user:
            return {"ok": False, "message": "That isn't one of your Profile Rooms."}
    else:
        nostr_id = await ids.active_id(app, user)
        if nostr_id is None or not nostr_id.profile_room_id:
            return {"ok": False, "message": "You have no Profile Room."}
        room_id = nostr_id.profile_room_id
    needs_power = await profile_sync.apply_now(app, room_id)
    if needs_power:
        return {"ok": True, "message": await profile_sync.power_note(app, room_id, needs_power), "needs_power": needs_power}
    return {"ok": True, "message": "Your profile is up to date."}


async def set_sync(app: FastAPI, user: str, room_id: str, on: bool) -> dict[str, Any]:
    """``POST /widget/api/profile_sync``, the Profile page's switch: profile
    sync on or off for one of the caller's Profile Rooms, as
    ``sync profile on|off``."""
    nostr_id = await app.state.repository.get_id_for_profile_room(room_id) if room_id else None
    if nostr_id is None or nostr_id.matrix_user_id != user:
        return {"ok": False, "message": "That isn't one of your Profile Rooms."}
    await profile_sync.set_on(app, room_id, on)
    if not on:
        return {"ok": True, "message": "Profile sync is off. The room keeps its current name, avatar and banner."}
    needs_power = await profile_sync.apply_now(app, room_id)
    message = "Profile sync is on: your Profile Room's name, avatar and banner now follow your Matrix profile."
    if needs_power:
        return {"ok": True, "message": message + " " + await profile_sync.power_note(app, room_id, needs_power),
                "needs_power": needs_power}
    return {"ok": True, "message": message}
