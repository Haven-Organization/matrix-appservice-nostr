"""Allowed posters: other Matrix users who may post as a Profile Room's ID.

Normally only an ID's owner has their messages in its Profile Room
published as that ID. The owner (or a bridge admin) can allow others, from
any homeserver, with ``[posters add <mxid>``. An allowed poster's messages
in that room are then handled exactly as the owner's: posts, replies,
polls, media, reactions, votes and reposts all go out signed as the room's
ID (never the poster's own). They may edit or delete only what they posted
themselves. Anywhere else nothing changes for them.

The list is kept per ID (by its numeric id, so it survives a rename or a
new Profile Room) in the bridge's key/value state, checked again at every
action, so removing someone stops them at once. If the owner's own ID is
parked (a third party without full access), its posters are parked with
it, since every post still goes through the owner's checks.
"""

from __future__ import annotations

import json
import logging
import re

from fastapi import FastAPI

from bridge import domains
from bridge.admins import is_admin
from bridge.messages import invite_to_room, notice
from bridge.repository import NostrId
from bridge.users import is_bot, is_bridge_user

logger = logging.getLogger(__name__)

_KEY = "profile_posters:{}"  # an ID's numeric id -> JSON list of MXIDs
_MXID_RE = re.compile(r"^@[^:\s]+:[A-Za-z0-9.\-]+(?::\d+)?$")


async def list_posters(app: FastAPI, nostr_id: NostrId) -> list[str]:
    raw = await app.state.repository.get_state(_KEY.format(nostr_id.id))
    if not raw:
        return []
    try:
        posters = json.loads(raw)
    except ValueError:
        return []
    return [p for p in posters if isinstance(p, str)] if isinstance(posters, list) else []


async def _save(app: FastAPI, nostr_id: NostrId, posters: list[str]) -> None:
    repository = app.state.repository
    if posters:
        await repository.set_state(_KEY.format(nostr_id.id), json.dumps(posters))
    else:
        await repository.delete_state(_KEY.format(nostr_id.id))


async def drop(app: FastAPI, id_number: int) -> None:
    """Forget an ID's posters (it was deleted)."""
    await app.state.repository.delete_state(_KEY.format(id_number))


async def _banned(repository, mxid: str) -> bool:
    """Whether a bridge admin banned ``mxid`` (an mxid rule at tier
    "banned"): an owner's permission doesn't override that."""
    return any(r.rule_type == "mxid" and r.value == mxid and r.tier == "banned"
               for r in await repository.list_third_party_allows())


async def is_poster(app: FastAPI, nostr_id: NostrId, mxid: str) -> bool:
    """Whether ``mxid`` is an allowed poster of ``nostr_id`` (its owner isn't one)."""
    if mxid == nostr_id.matrix_user_id or is_bridge_user(app.state.config, mxid):
        return False
    return mxid in await list_posters(app, nostr_id) and not await _banned(app.state.repository, mxid)


async def posts_as(app: FastAPI, nostr_id: NostrId, sender: str) -> bool:
    """Whether ``sender``'s messages in ``nostr_id``'s Profile Room are its
    posts: its owner, or one of its allowed posters."""
    return sender == nostr_id.matrix_user_id or await is_poster(app, nostr_id, sender)


async def room_id_for_poster(app: FastAPI, sender: str, room_id: str) -> NostrId | None:
    """The ID of the Profile Room ``room_id`` if ``sender`` is one of its
    allowed posters (not its owner, who is found as before)."""
    profile = await app.state.repository.get_id_for_profile_room(room_id)
    if profile is not None and await is_poster(app, profile, sender):
        return profile
    return None


# -- [posters --------------------------------------------------------------------------------


def _usage(p: str) -> str:
    return f"Usage: {p}posters | {p}posters add @user:example.org | {p}posters remove @user:example.org"


async def handle_command(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    config = app.state.config
    p = config.appservice.command_prefix
    nostr_id = await app.state.repository.get_id_for_profile_room(room_id)
    if nostr_id is None:
        await notice(app, room_id, f'Run "{p}posters" in a Profile Room: it\'s about that room\'s identity.')
        return
    handle = domains.handle(config, nostr_id.name)
    parts = argument.split()
    if not parts or parts[0].lower() == "list":
        if len(parts) > 1:
            await notice(app, room_id, _usage(p))
            return
        posters = await list_posters(app, nostr_id)
        if not posters:
            await notice(app, room_id, f"Only its owner posts as {handle} from this room.")
            return
        lines = [f"Besides its owner, these users post as {handle} from this room:"]
        lines.extend(f"- {mxid}" for mxid in posters)
        await notice(app, room_id, "\n".join(lines))
        return
    action = parts[0].lower()
    if action not in ("add", "remove") or len(parts) != 2:
        await notice(app, room_id, _usage(p))
        return
    if sender != nostr_id.matrix_user_id and not await is_admin(config, app.state.homeserver, sender):
        await notice(app, room_id, f"Only the owner of {handle} or a bridge admin can change who posts as it.")
        return
    mxid = parts[1]
    if not _MXID_RE.match(mxid):
        await notice(app, room_id, f"{mxid} doesn't look like a valid MXID (e.g. @user:example.org).")
        return
    posters = await list_posters(app, nostr_id)
    if action == "remove":
        if mxid not in posters:
            await notice(app, room_id, f"{mxid} isn't allowed to post as {handle}.")
            return
        await _save(app, nostr_id, [m for m in posters if m != mxid])
        await notice(app, room_id, f"{mxid} no longer posts as {handle}. What they already posted stays.")
        return
    if mxid == nostr_id.matrix_user_id:
        await notice(app, room_id, f"{mxid} owns {handle}, so they already post as it.")
        return
    if is_bridge_user(config, mxid) or is_bot(config, mxid):
        await notice(app, room_id, f"{mxid} is the bridge's own bot or ghost, and can't post as {handle}.")
        return
    if mxid in posters:
        await notice(app, room_id, f"{mxid} already posts as {handle}.")
        return
    await _save(app, nostr_id, [*posters, mxid])
    await invite_to_room(app, room_id, mxid)
    await notice(
        app, room_id,
        f"{mxid} can now post as {handle} from this room: their posts, replies, polls, reactions and reposts "
        f'here go out signed as {handle}. "{p}posters remove {mxid}" stops it.',
    )
