"""Who invites a user into one of the bridge's rooms, and the invite power
level of Profile Rooms and Remote User Rooms.

An additional domain's own bot (``bridge.domain_bots``) invites its own
users (users of its server name, and users of other homeservers granted
access on its domain), so the invite comes from the bot they know. The
room stays the primary bot's: the domain bot only joins it to invite, is
raised to the room's invite level if it needs that, and is never recorded
as the room's bot. Whenever that can't be done, the usual inviter invites
instead, so nobody loses access. Rooms the bridge makes for one of a domain
bot's users alone are that bot's own (``domain_bots.bot_for_owner``): it
makes them and invites its user as it does.

Two exceptions keep the usual inviter: DM rooms (``bridge.dms``, the
user's domain bot's own when they have one), and the backstage space's
admin invite.

``bridge.profile_room_invite_level`` and ``bridge.ghost_room_invite_level``
set the ``invite`` power level of new rooms. Existing rooms are brought in
line lazily: a member event of a real user in one of them checks it, at
most once per room per ``RESYNC_COOLDOWN_SECONDS``, a few rooms at a time,
in the background.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import FastAPI

from bridge import domain_bots
from bridge.additional_domains import is_local_server
from bridge.homeserver_client import HomeserverError
from bridge.tasks import run_in_background
from bridge.users import is_bridge_user, is_other_bot

logger = logging.getLogger(__name__)

# The lazy invite level check: once per room per this long, and this many
# rooms at a time.
RESYNC_COOLDOWN_SECONDS = 6 * 60 * 60
RESYNC_CONCURRENCY = 2


def _server(mxid: str) -> str:
    return mxid.partition(":")[2].lower()


async def inviter_for(app: FastAPI, default_inviter: str, invitee: str) -> str:
    """Who should invite ``invitee`` where ``default_inviter`` would: the
    domain bot of the invitee's domain when it's on another server name
    than ``default_inviter``, otherwise ``default_inviter``. Raw server
    names are compared, not "is it local": the point is whose bot the
    invitee sees."""
    if _server(default_inviter) == _server(invitee):
        return default_inviter
    try:
        bot = await domain_bots.bot_for_granted_user(app, invitee)
    except Exception:
        logger.info("Could not tell which bot looks after %s", invitee, exc_info=True)
        return default_inviter
    if bot is None or _server(bot) == _server(default_inviter):
        return default_inviter
    return bot


async def _state(app: FastAPI, room_id: str, as_user: str) -> dict[tuple[str, str], dict[str, Any]]:
    events = await app.state.homeserver.get_full_state(room_id, as_user_id=as_user)
    return {(e.get("type", ""), e.get("state_key", "")): e for e in events}


def _levels(state: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any] | None:
    content = (state.get(("m.room.power_levels", "")) or {}).get("content")
    return dict(content) if isinstance(content, dict) else None


def _invite_level(levels: dict[str, Any]) -> int:
    value = levels.get("invite", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _hosted_here(app: FastAPI, state: dict[tuple[str, str], dict[str, Any]]) -> bool:
    """Whether a user of this homeserver made the room. A room made
    elsewhere keeps its usual inviter."""
    creator = (state.get(("m.room.create", "")) or {}).get("sender") or ""
    return bool(creator) and is_local_server(app.state.config, _server(creator))


def _setter(state: dict[tuple[str, str], dict[str, Any]], candidates: list[str], joined: list[str],
            at_least: int) -> str | None:
    """The first of ``candidates`` in the room who may change its power
    levels and give out ``at_least`` (room v12 creators count as above every
    level)."""
    from bridge.room_links import _level_for_state, _power_of

    needed = max(at_least, _level_for_state(state, "m.room.power_levels"))
    for candidate in dict.fromkeys(candidates):
        if candidate in joined and _power_of(state, candidate) >= needed:
            return candidate
    return None


async def ensure_bot_can_invite(app: FastAPI, room_id: str, domain_bot: str, helper: str) -> bool:
    """Get ``domain_bot`` into ``room_id`` able to invite: joined (on its
    own, through the backstage space, or invited by ``helper``, who is in
    the room with power) and at the room's invite level (raised to exactly
    that if below it, by ``helper`` or the primary bot). False if any of
    that fails, or the room wasn't made on this homeserver."""
    homeserver = app.state.homeserver
    bot = await domain_bots.acting_bot(app, room_id)
    try:
        state = await _state(app, room_id, helper)
        if not _hosted_here(app, state):
            return False
        joined = await homeserver.get_joined_members(room_id, as_user_id=helper)
        if domain_bot not in joined:
            try:
                await homeserver.join_room(room_id, as_user_id=domain_bot)
            except HomeserverError:
                await homeserver.invite_user(room_id, domain_bot, as_user_id=helper)
                await homeserver.join_room(room_id, as_user_id=domain_bot)
            state = await _state(app, room_id, helper)
            joined = await homeserver.get_joined_members(room_id, as_user_id=helper)
        levels = _levels(state)
        if levels is None:
            return True  # no power levels: anyone may invite
        from bridge.room_links import _power_of

        needed = _invite_level(levels)
        if _power_of(state, domain_bot) >= needed:
            return True
        setter = _setter(state, [helper, bot], joined, needed)
        if setter is None:
            logger.info("Nobody here can let %s invite in %s", domain_bot, room_id)
            return False
        levels["users"] = {**(levels.get("users") or {}), domain_bot: needed}
        await homeserver.send_state_event(room_id, "m.room.power_levels", levels, as_user_id=setter)
    except HomeserverError:
        logger.info("Could not get %s ready to invite in %s", domain_bot, room_id, exc_info=True)
        return False
    return True


async def invite_into_bridge_room(app: FastAPI, room_id: str, invitee: str, default_inviter: str) -> str:
    """Invite ``invitee`` into one of the bridge's rooms: by their domain's
    own bot when they have one (``inviter_for``), else, or if that fails,
    by ``default_inviter``. Returns who invited. Raises ``HomeserverError``
    if ``default_inviter``'s invite fails."""
    homeserver = app.state.homeserver
    inviter = await inviter_for(app, default_inviter, invitee)
    if inviter != default_inviter and await ensure_bot_can_invite(app, room_id, inviter, default_inviter):
        try:
            await homeserver.invite_user(room_id, invitee, as_user_id=inviter)
            return inviter
        except HomeserverError:
            logger.info("%s could not invite %s to %s", inviter, invitee, room_id, exc_info=True)
    await homeserver.invite_user(room_id, invitee, as_user_id=default_inviter)
    return default_inviter


async def creation_invites(app: FastAPI, creator: str, users: list[str]) -> tuple[list[str], list[str]]:
    """``users`` split into those ``creator`` invites as it creates a room,
    and those their domain's bot invites once it's made
    (``invite_after_creation``)."""
    now: list[str] = []
    later: list[str] = []
    for user in users:
        (now if await inviter_for(app, creator, user) == creator else later).append(user)
    return now, later


async def invite_after_creation(app: FastAPI, room_id: str, users: list[str], creator: str) -> None:
    """Invite ``users`` (``creation_invites``'s second list) into the room
    ``creator`` just made. Best-effort."""
    for user in users:
        try:
            await invite_into_bridge_room(app, room_id, user, creator)
        except HomeserverError:
            logger.warning("Could not invite %s to %s", user, room_id, exc_info=True)


# Invite power levels


def _resync_state(app: FastAPI) -> tuple[dict[str, float], asyncio.Semaphore]:
    state = app.state
    if getattr(state, "invite_level_checked", None) is None:
        state.invite_level_checked = {}
    if getattr(state, "invite_level_limit", None) is None:
        state.invite_level_limit = asyncio.Semaphore(RESYNC_CONCURRENCY)
    return state.invite_level_checked, state.invite_level_limit


async def maybe_resync_invite_level(app: FastAPI, event: dict) -> bool:
    """A real user's member event in a room: check, in the background, that
    a Profile Room's or Remote User Room's invite level is the configured
    one (``resync_invite_level``), at most once per room per
    ``RESYNC_COOLDOWN_SECONDS``. Never claims the event."""
    if event.get("type") != "m.room.member":
        return False
    config = app.state.config
    user = event.get("state_key") or ""
    room_id = event.get("room_id") or ""
    if not room_id or not user.startswith("@") or is_bridge_user(config, user) or is_other_bot(config, user):
        return False
    checked, _limit = _resync_state(app)
    now = time.monotonic()
    last = checked.get(room_id)
    if last is not None and now - last < RESYNC_COOLDOWN_SECONDS:
        return False
    if len(checked) > 10_000:
        for room, at in list(checked.items()):
            if now - at >= RESYNC_COOLDOWN_SECONDS:
                del checked[room]
    checked[room_id] = now
    run_in_background(app, _resync_limited(app, room_id), name="invite level check")
    return False


async def _resync_limited(app: FastAPI, room_id: str) -> None:
    _checked, limit = _resync_state(app)
    async with limit:
        try:
            await resync_invite_level(app, room_id)
        except Exception:
            logger.warning("Could not check the invite level of %s", room_id, exc_info=True)


async def resync_invite_level(app: FastAPI, room_id: str) -> bool:
    """Set the ``invite`` level of a Profile Room or Remote User Room the
    bridge made (its creator is the bot; a linked or adopted room is never
    changed) to its setting, when it differs, keeping every other level as it is. The
    domain bots in the room are raised to it first if below it, so they can
    still invite. True when the power levels were changed."""
    config = app.state.config
    repository = app.state.repository
    # The bot that made the room: a domain bot's own Profile Room's is it.
    bot = await domain_bots.acting_bot(app, room_id)
    remote = await repository.get_remote_account_for_room(room_id)
    if remote is not None:
        wanted = config.bridge.ghost_room_invite_level
        keep = [bot, remote.ghost_user_id]
    elif await repository.get_id_for_profile_room(room_id) is not None:
        wanted = config.bridge.profile_room_invite_level
        keep = [bot]
    else:
        return False
    from bridge.room_links import _power_of

    try:
        state = await _state(app, room_id, bot)
        if (state.get(("m.room.create", "")) or {}).get("sender") != bot:
            return False  # a room linked or adopted, not made by the bridge: its own levels
        levels = _levels(state)
        if levels is None:
            return False
        current = _invite_level(levels)
        if current == wanted:
            return False
        joined = await app.state.homeserver.get_joined_members(room_id, as_user_id=bot)
        setter = _setter(state, keep, joined, max(current, wanted))
        if setter is None:
            logger.info("No bridge user can change the invite level of %s", room_id)
            return False
        users = dict(levels.get("users") or {})
        for user in dict.fromkeys([*keep, *domain_bots.all_bots(config)]):
            if user in joined and _power_of(state, user) < wanted:
                users[user] = wanted
        levels["users"] = users
        levels["invite"] = wanted
        await app.state.homeserver.send_state_event(room_id, "m.room.power_levels", levels, as_user_id=setter)
    except HomeserverError:
        logger.info("Could not set the invite level of %s", room_id, exc_info=True)
        return False
    logger.info("Set the invite level of %s to %d (was %d)", room_id, wanted, current)
    return True
