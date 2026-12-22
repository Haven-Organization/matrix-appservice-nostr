"""Profile sync: a Profile Room's name, avatar and banner following its
owner's global Matrix profile (the same design in all three bridges).

Turned on per Profile Room, when the profile is created from the widget
(its "Sync name, avatar and banner" box) or with ``[sync profile on``.
What is kept, in the bridge's key/value state under
``profile_sync:<room ID>``, as JSON: ``on``, and the global values last
applied (``display_name``, ``avatar_mxc``, ``banner_mxc``; a key is absent
until that field has been applied once). Values the bot couldn't set yet
for lack of power wait under ``pending`` (state contents by type) until
``apply_now`` runs again.

Two triggers, both checked against the GLOBAL profile, read through the
bridge's own homeserver client (``GET /profile/{user}``; the banner is the
MSC4133 field ``chat.commet.profile_banner``):

- The owner's member event in the room changing their name or avatar.
  That alone proves nothing (it may be a per-room nickname): the global
  profile is read and only what differs from the last applied values is
  acted on.
- A poll every ``bridge.profile_sync_interval_minutes`` (0: off), which
  also catches banner changes (those never reach rooms as member events).

Several bridges may share one Profile Room, each with sync on. They never
fight: each waits its own fixed delay after a change (activitypub 0 s,
atproto 15 s, nostr ``SYNC_DELAY_SECONDS``), and its poll fires at that
offset past the interval, then re-reads the room's state right before
sending and sends only what still differs. A field another bridge already
set is recorded as applied all the same, so it isn't retried. The room's
own state change then republishes the Nostr profile as any edit does.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from fastapi import FastAPI

from bridge.domain_bots import acting_bot
from bridge.homeserver_client import HomeserverError
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE
from bridge.tasks import run_in_background
from bridge.users import bot_mxid

logger = logging.getLogger(__name__)

# This bridge's place in the stagger between sibling bridges sharing a
# Profile Room (activitypub 0, atproto 15, nostr 30 seconds).
SYNC_DELAY_SECONDS = 30
# The global banner: an MSC4133 profile field holding a bare mxc:// URI.
GLOBAL_BANNER_FIELD = "chat.commet.profile_banner"
STATE_PREFIX = "profile_sync:"

# Global profile field -> the room state it is applied to.
FIELDS = (("display_name", "m.room.name"), ("avatar_mxc", "m.room.avatar"), ("banner_mxc", PROFILE_BANNER_STATE_TYPE))
STATE_TYPES = tuple(t for _, t in FIELDS)


def _mxc(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith("mxc://") else None


def _name(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


async def global_profile(app: FastAPI, user: str) -> dict[str, str | None] | None:
    """``{"display_name", "avatar_mxc", "banner_mxc"}`` of ``user``'s global
    Matrix profile, or None when it can't be read."""
    try:
        profile = await app.state.homeserver.get_profile(user)
    except HomeserverError:
        logger.info("Could not read the profile of %s", user, exc_info=True)
        return None
    return {
        "display_name": _name(profile.get("displayname")),
        "avatar_mxc": _mxc(profile.get("avatar_url")),
        "banner_mxc": _mxc(profile.get(GLOBAL_BANNER_FIELD)),
    }


def content_for(state_type: str, value: str | None) -> dict[str, Any] | None:
    """The room state content for a profile value. None: leave the room's
    as it is (a missing display name). An empty dict removes an image."""
    if state_type == "m.room.name":
        return {"name": value} if value else None
    return {"url": value} if value else {}


def same(state_type: str, current: dict[str, Any] | None, wanted: dict[str, Any]) -> bool:
    """Whether the room already says what ``wanted`` would: then sending it
    would be a no-op, which is never sent."""
    current = current or {}
    if state_type == "m.room.name":
        return (current.get("name") or "") == (wanted.get("name") or "")
    if state_type == "m.room.topic":
        return (current.get("topic") or "") == (wanted.get("topic") or "")
    if state_type in ("m.room.avatar", PROFILE_BANNER_STATE_TYPE):
        return (current.get("url") or None) == (wanted.get("url") or None)
    return current == wanted


# Storage


async def load(app: FastAPI, room_id: str) -> dict[str, Any]:
    raw = await app.state.repository.get_state(STATE_PREFIX + room_id)
    try:
        record = json.loads(raw) if raw else {}
    except ValueError:
        record = {}
    return record if isinstance(record, dict) else {}


async def store(app: FastAPI, room_id: str, record: dict[str, Any]) -> None:
    await app.state.repository.set_state(STATE_PREFIX + room_id, json.dumps(record, sort_keys=True))


async def is_on(app: FastAPI, room_id: str) -> bool:
    return bool((await load(app, room_id)).get("on"))


async def set_on(app: FastAPI, room_id: str, on: bool) -> None:
    record = await load(app, room_id)
    record["on"] = on
    await store(app, room_id, record)


async def set_pending(app: FastAPI, room_id: str, pending: dict[str, dict[str, Any]]) -> None:
    record = await load(app, room_id)
    if pending:
        record["pending"] = pending
    else:
        record.pop("pending", None)
    await store(app, room_id, record)


# Applying


def _lock(app: FastAPI, room_id: str) -> asyncio.Lock:
    locks = getattr(app.state, "profile_sync_locks", None)
    if locks is None:
        locks = app.state.profile_sync_locks = {}
    return locks.setdefault(room_id, asyncio.Lock())


async def apply_state(app: FastAPI, room_id: str, wanted: dict[str, dict[str, Any]], *,
                      owner: str) -> tuple[set[str], list[str]]:
    """Set each piece of room state in ``wanted`` that differs from what
    the room says now (read right before sending, never from a cache).
    The bot only does what the profile's ``owner`` could do themselves: a
    field they lack the power to set is skipped (and logged), never set on
    their behalf. Returns (the types the room now says as wanted, sent or
    already so; the types the bot lacks the power to set)."""
    from bridge.room_links import _level_for_state, _power_of, _state

    if not wanted:
        return set(), []
    bot = await acting_bot(app, room_id)
    state = await _state(app, room_id)
    have = _power_of(state, bot)
    theirs = _power_of(state, owner)
    done: set[str] = set()
    needs_power: list[str] = []
    for state_type, content in wanted.items():
        current = (state.get((state_type, "")) or {}).get("content")
        if same(state_type, current, content):
            done.add(state_type)
            continue
        if _level_for_state(state, state_type) > theirs:
            logger.info("Not setting %s in %s: %s may not set it there", state_type, room_id, owner)
            continue
        if _level_for_state(state, state_type) > have:
            needs_power.append(state_type)
            continue
        try:
            await app.state.homeserver.send_state_event(room_id, state_type, content, as_user_id=bot)
        except HomeserverError as exc:
            if exc.status_code == 403:
                needs_power.append(state_type)
            else:
                logger.info("Could not set %s in %s", state_type, room_id, exc_info=True)
            continue
        done.add(state_type)
    return done, needs_power


async def _owner(app: FastAPI, room_id: str) -> str | None:
    nostr_id = await app.state.repository.get_id_for_profile_room(room_id)
    return nostr_id.matrix_user_id if nostr_id is not None else None


async def sync_room(app: FastAPI, room_id: str, *, force: bool = False) -> list[str]:
    """Bring a sync-on Profile Room's name, avatar and banner in line with
    its owner's global profile: the fields that changed globally since they
    were last applied, or (``force``) all of them. Returns what the bot
    lacks the power to set."""
    async with _lock(app, room_id):
        record = await load(app, room_id)
        if not record.get("on"):
            return []
        owner = await _owner(app, room_id)
        if owner is None:
            return []
        profile = await global_profile(app, owner)
        if profile is None:
            return []
        changed = [(field, state_type) for field, state_type in FIELDS
                   if force or field not in record or record.get(field) != profile[field]]
        if not changed:
            return []
        wanted = {}
        for field, state_type in changed:
            content = content_for(state_type, profile[field])
            if content is not None:
                wanted[state_type] = content
        try:
            done, needs_power = await apply_state(app, room_id, wanted, owner=owner)
        except HomeserverError:
            logger.info("Could not read the state of %s", room_id, exc_info=True)
            return []
        record = await load(app, room_id)
        for field, state_type in changed:
            if state_type in done or state_type not in wanted:
                record[field] = profile[field]
        await store(app, room_id, record)
        return needs_power


async def apply_now(app: FastAPI, room_id: str) -> list[str]:
    """What the widget sets once the bot was given power: the values that
    were waiting for it, then (sync on) the whole global profile. Returns
    what the bot still can't set."""
    record = await load(app, room_id)
    pending = record.get("pending") if isinstance(record.get("pending"), dict) else {}
    needs_power: list[str] = []
    owner = await _owner(app, room_id)
    if pending and owner is not None:
        async with _lock(app, room_id):
            try:
                done, missing = await apply_state(app, room_id, pending, owner=owner)
            except HomeserverError:
                logger.info("Could not read the state of %s", room_id, exc_info=True)
                done, missing = set(), list(pending)
            await set_pending(app, room_id, {t: c for t, c in pending.items() if t not in done})
            needs_power.extend(missing)
    if record.get("on"):
        needs_power.extend(t for t in await sync_room(app, room_id, force=True) if t not in needs_power)
    return needs_power


# Triggers


def _changed_profile(event: dict[str, Any]) -> bool:
    """A member event that is a profile change of someone joined before."""
    content = event.get("content") or {}
    prev = (event.get("unsigned") or {}).get("prev_content") or {}
    if content.get("membership") != "join" or prev.get("membership") != "join":
        return False
    return content.get("displayname") != prev.get("displayname") or content.get("avatar_url") != prev.get("avatar_url")


async def on_member_event(app: FastAPI, event: dict[str, Any]) -> None:
    """The owner of a sync-on Profile Room changed their name or avatar
    there: after this bridge's delay, compare with the global profile."""
    if event.get("type") != "m.room.member" or not _changed_profile(event):
        return
    room_id = event.get("room_id", "")
    if not room_id or event.get("state_key") != await _owner(app, room_id) or not await is_on(app, room_id):
        return
    scheduled = getattr(app.state, "profile_sync_scheduled", None)
    if scheduled is None:
        scheduled = app.state.profile_sync_scheduled = set()
    if room_id in scheduled:
        return  # the one already waiting reads the profile when it runs

    async def later() -> None:
        try:
            await asyncio.sleep(SYNC_DELAY_SECONDS)
        finally:
            scheduled.discard(room_id)
        await sync_room(app, room_id)

    scheduled.add(room_id)
    run_in_background(app, later(), name=f"profile sync {room_id}")


async def sync_all(app: FastAPI) -> None:
    """One pass over every sync-on Profile Room."""
    for key, raw in await app.state.repository.list_state(STATE_PREFIX):
        try:
            if not json.loads(raw).get("on"):
                continue
        except (ValueError, AttributeError):
            continue
        room_id = key[len(STATE_PREFIX):]
        try:
            await sync_room(app, room_id)
        except Exception:
            logger.warning("Profile sync of %s failed", room_id, exc_info=True)


def next_poll_delay(interval_minutes: int, now: float) -> float:
    """Seconds until the next poll: this bridge's offset past the next
    multiple of the interval, so sibling bridges' polls stay staggered."""
    period = interval_minutes * 60
    return (now // period + 1) * period + SYNC_DELAY_SECONDS - now


async def poll_loop(app: FastAPI) -> None:
    """Runs until shutdown. The interval is read each time, so a change
    from the Admin settings applies from the next poll."""
    while True:
        interval = app.state.config.bridge.profile_sync_interval_minutes
        if interval <= 0:
            await asyncio.sleep(60)
            continue
        await asyncio.sleep(next_poll_delay(interval, time.time()))
        try:
            await sync_all(app)
        except Exception:
            logger.warning("Profile sync poll failed", exc_info=True)


# [sync profile [on|off]

_PURPOSES = {"m.room.name": "the room's name", "m.room.avatar": "the room's avatar",
             PROFILE_BANNER_STATE_TYPE: "the room's banner", "m.room.topic": "the room's topic"}


async def power_note(app: FastAPI, room_id: str, needs_power: list[str]) -> str:
    """What to tell the user when the bot in ``room_id`` (a domain bot's
    own, ``bridge.domain_bots``) can't set some of the profile."""
    what = ", ".join(dict.fromkeys(_PURPOSES.get(t, t) for t in needs_power))
    return (f"I can't change {what} here yet: give {await acting_bot(app, room_id)} a higher power level in the "
            "room's settings, then turn sync on again.")


async def handle_command(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    from bridge.admins import is_admin
    from bridge.messages import notice

    prefix = app.state.config.appservice.command_prefix
    words = argument.lower().split()
    usage = f'Usage: "{prefix}sync profile [on|off]", sent in a Profile Room.'
    if not words or words[0] != "profile" or len(words) > 2 or (len(words) == 2 and words[1] not in ("on", "off")):
        await notice(app, room_id, usage)
        return
    owner = await _owner(app, room_id) if room_id else None
    if owner is None:
        await notice(app, room_id, usage)
        return
    if sender != owner and not await is_admin(app.state.config, app.state.homeserver, sender):
        await notice(app, room_id, "Only this Profile Room's owner or a bridge admin can change that.")
        return
    on = await is_on(app, room_id)
    if len(words) == 1:
        await notice(app, room_id, (
            "Profile sync is on: this room's name, avatar and banner follow its owner's Matrix profile."
            if on else "Profile sync is off: this room's name, avatar and banner are its own.")
            + f' "{prefix}sync profile {"off" if on else "on"}" turns it {"off" if on else "on"}.')
        return
    if words[1] == "off":
        await set_on(app, room_id, False)
        await notice(app, room_id, "Profile sync is off. The room keeps its current name, avatar and banner.")
        return
    await set_on(app, room_id, True)
    needs_power = await apply_now(app, room_id)
    message = "Profile sync is on: this room's name, avatar and banner now follow its owner's Matrix profile."
    await notice(app, room_id, message + (" " + await power_note(app, room_id, needs_power) if needs_power else ""))


# Sibling bridges granting each other power
# Trusted only from config: appservice.other_bot_users, the exact MXIDs of
# sibling bridges' bots (never a pattern, never anything in room state).

# The profile's fields a sibling bot needs to be able to set.
GRANT_TYPES = ("m.room.name", "m.room.avatar", PROFILE_BANNER_STATE_TYPE, "m.room.topic")
# How long new_profile waits for a sibling bridge to grant this bot power
# in an adopted room, and how often it looks.
SIBLING_GRANT_WAIT_SECONDS = 30
SIBLING_GRANT_POLL_SECONDS = 2
# Of the bridges sharing a Profile Room, only the leader (see _grant_leader)
# gives a joining sibling bot power at once. Any other waits this long,
# then gives it only if it still lacks the power. Well inside the joining
# bridge's own SIBLING_GRANT_WAIT_SECONDS.
SIBLING_GRANT_FALLBACK_SECONDS = 10
# One delayed fallback per (room, joining bot).
_fallbacks: dict[tuple[str, str], asyncio.Task[Any]] = {}


def sibling_bots(config: Any) -> list[str]:
    return list(config.appservice.other_bot_users)


def needed_level(state: dict[tuple[str, str], dict[str, Any]], types: Any = GRANT_TYPES) -> int:
    from bridge.room_links import _level_for_state

    return max((_level_for_state(state, t) for t in types), default=0)


async def _invited_by(app: FastAPI, event: dict[str, Any]) -> str | None:
    """Who sent the invite a join replaced: the replaced state event, as
    the homeserver gives it, else what it says in ``unsigned``."""
    unsigned = event.get("unsigned") or {}
    replaced = unsigned.get("replaces_state")
    if isinstance(replaced, str) and replaced:
        try:
            previous = await app.state.homeserver.get_event(event.get("room_id", ""), replaced,
                                                            as_user_id=bot_mxid(app.state.config))
        except HomeserverError:
            previous = None
        if previous is not None:
            content = previous.get("content") or {}
            return previous.get("sender") if content.get("membership") == "invite" else None
    if (unsigned.get("prev_content") or {}).get("membership") == "invite":
        sender = unsigned.get("prev_sender")
        return sender if isinstance(sender, str) else None
    return None


def _grant_level(state: dict[tuple[str, str], dict[str, Any]], granter: str, joiner: str, owner: str) -> int | None:
    """The level ``granter`` would give ``joiner``: what the profile needs,
    capped at ``granter``'s and ``owner``'s own level. None when ``joiner``
    has enough already or ``granter`` can't give it more."""
    from bridge.room_links import _power_of

    if (state.get(("m.room.power_levels", "")) or {}).get("content") is None:
        return None  # no power levels: anyone may set the profile
    needed = needed_level(state)
    have = _power_of(state, joiner)
    if have >= needed:
        return None
    own = _power_of(state, granter)
    if own < needed_level(state, ("m.room.power_levels",)) or own <= have:
        return None
    level = min(needed, own, _power_of(state, owner))
    return level if level > have else None


def _joined(state: dict[tuple[str, str], dict[str, Any]], user: str) -> bool:
    return ((state.get(("m.room.member", user)) or {}).get("content") or {}).get("membership") == "join"


def _grant_leader(state: dict[tuple[str, str], dict[str, Any]], bots: list[str], joiner: str, owner: str) -> str | None:
    """Which of ``bots`` (this bridge's bot and the sibling bots in the room)
    gives ``joiner`` power: of those able to, room v12+ creators first, then
    the highest power level, then the lowest MXID. Every bridge works this
    out the same way, so only one sends."""
    from bridge.room_links import _CREATOR, _power_of

    able = [b for b in dict.fromkeys(bots) if b != joiner and _grant_level(state, b, joiner, owner) is not None]
    able.sort(key=lambda b: (_power_of(state, b) < _CREATOR, -_power_of(state, b), b))
    return able[0] if able else None


async def _send_grant(app: FastAPI, room_id: str, joiner: str, owner: str, *, require_joined: bool = False) -> bool:
    """Give ``joiner`` power by the room's state as it is right now. True
    when a power levels event was sent."""
    from bridge.room_links import _state

    bot = await acting_bot(app, room_id)
    try:
        state = await _state(app, room_id)
    except HomeserverError:
        logger.info("Could not read the state of %s", room_id, exc_info=True)
        return False
    if require_joined and not _joined(state, joiner):
        return False
    level = _grant_level(state, bot, joiner, owner)
    if level is None:
        return False
    content = dict((state.get(("m.room.power_levels", "")) or {}).get("content") or {})
    content["users"] = {**(content.get("users") or {}), joiner: level}
    try:
        await app.state.homeserver.send_state_event(room_id, "m.room.power_levels", content, as_user_id=bot)
    except HomeserverError:
        logger.info("Could not give %s power in %s", joiner, room_id, exc_info=True)
        return False
    logger.info("Gave sibling bot %s power level %d in Profile Room %s", joiner, level, room_id)
    return True


async def _grant_fallback(app: FastAPI, room_id: str, joiner: str, owner: str) -> None:
    """When the leader didn't give ``joiner`` power in time, do it."""
    await asyncio.sleep(SIBLING_GRANT_FALLBACK_SECONDS)
    await _send_grant(app, room_id, joiner, owner, require_joined=True)


def _schedule_fallback(app: FastAPI, room_id: str, joiner: str, owner: str) -> None:
    key = (room_id, joiner)
    running = _fallbacks.get(key)
    if running is not None and not running.done():
        return
    task = run_in_background(app, _grant_fallback(app, room_id, joiner, owner), name="sibling-grant-fallback")
    _fallbacks[key] = task

    def done(finished: asyncio.Task[Any]) -> None:
        if _fallbacks.get(key) is finished:
            del _fallbacks[key]

    task.add_done_callback(done)


async def on_sibling_join(app: FastAPI, event: dict[str, Any]) -> None:
    """A sibling bridge's bot joined one of this bridge's Profile Rooms on
    its owner's invite: give it the power to set the profile there, capped
    at this bot's own level and the owner's, never lowering it. When
    several bridges share the room only the leader (``_grant_leader``) does
    it at once; the others check again after
    ``SIBLING_GRANT_FALLBACK_SECONDS`` in the background."""
    from bridge.room_links import _state

    sibling = event.get("state_key", "")
    room_id = event.get("room_id", "")
    if (event.get("type") != "m.room.member" or (event.get("content") or {}).get("membership") != "join"
            or sibling not in sibling_bots(app.state.config)):
        return
    owner = await _owner(app, room_id)
    if owner is None or await _invited_by(app, event) != owner:
        return
    bot = await acting_bot(app, room_id)
    try:
        state = await _state(app, room_id)
    except HomeserverError:
        logger.info("Could not read the state of %s", room_id, exc_info=True)
        return
    if _grant_level(state, bot, sibling, owner) is None:
        return
    bots = [bot, *(s for s in sibling_bots(app.state.config) if _joined(state, s))]
    leader = _grant_leader(state, bots, sibling, owner)
    if leader != bot:
        logger.info("Leaving giving %s power in %s to %s", sibling, room_id, leader)
        _schedule_fallback(app, room_id, sibling, owner)
        return
    # Read again right before sending: another bridge may have just done it.
    await _send_grant(app, room_id, sibling, owner)


async def wait_for_sibling_grant(app: FastAPI, room_id: str, types: list[str]) -> None:
    """In a room being adopted, where this bot can't set ``types`` yet but
    a trusted sibling bot there could grant it that: wait (up to
    ``SIBLING_GRANT_WAIT_SECONDS``) for the grant, which a sibling bridge
    makes when this bot joins on the owner's invite."""
    from bridge.room_links import _power_of, _state

    bot = await acting_bot(app, room_id)
    siblings = sibling_bots(app.state.config)
    if not types or not siblings:
        return
    deadline = time.monotonic() + SIBLING_GRANT_WAIT_SECONDS
    first = True
    while True:
        try:
            state = await _state(app, room_id)
        except HomeserverError:
            return
        needed = needed_level(state, types)
        if _power_of(state, bot) >= needed:
            return
        if first:
            first = False
            grant_level = max(needed, needed_level(state, ("m.room.power_levels",)))
            if not any(((state.get(("m.room.member", s)) or {}).get("content") or {}).get("membership") == "join"
                       and _power_of(state, s) >= grant_level for s in siblings):
                return  # nobody here who could grant it
            logger.info("Waiting for a sibling bridge to give %s power in %s", bot, room_id)
        if time.monotonic() >= deadline:
            return
        await asyncio.sleep(SIBLING_GRANT_POLL_SECONDS)
