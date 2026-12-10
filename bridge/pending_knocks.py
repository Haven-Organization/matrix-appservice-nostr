"""Letting in knocks that came before a grant.

A knock on a Remote User Room from someone the bridge can't yet vouch for
is left alone (``bridge.membership.maybe_handle_knock``), and a knock never
fires again on its own. So right after an mxid or homeserver grant, every
Remote User Room is checked for a knock the grant now allows, as in
matrix-appservice-activitypub. This reads each room's state and can take a
while, so it runs after the grant has been answered.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import FastAPI

from bridge.homeserver_client import HomeserverError
from bridge.inviting import invite_into_bridge_room
from bridge.messages import notice
from bridge.shadow_ids import may_use_bridge
from bridge.tasks import run_in_background

logger = logging.getLogger(__name__)

# How many rooms are read at once.
_CONCURRENCY = 8


async def accept_pending_knocks(app: FastAPI, *, mxid: str = "", homeserver: str = "") -> int:
    """Let in every waiting knock by ``mxid``, or by anyone on
    ``homeserver``, on a Remote User Room, if they may now enter. Returns
    how many were let in."""
    homeserver = homeserver.lower()
    client = app.state.homeserver
    accepted = 0
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def knockers(room_id: str, reader: str) -> list[str]:
        if mxid:
            content = await client.get_room_state(room_id, "m.room.member", mxid, as_user_id=reader)
            return [mxid] if (content or {}).get("membership") == "knock" else []
        return [
            event.get("state_key", "")
            for event in await client.get_full_state(room_id, as_user_id=reader)
            if event.get("type") == "m.room.member"
            and (event.get("content") or {}).get("membership") == "knock"
            and str(event.get("state_key", "")).partition(":")[2].lower() == homeserver
        ]

    async def check(remote) -> None:
        nonlocal accepted
        async with gate:
            try:
                waiting = await knockers(remote.room_id, remote.ghost_user_id)
            except HomeserverError:
                return
            for knocker in waiting:
                if not await may_use_bridge(app, knocker):
                    continue
                try:
                    await invite_into_bridge_room(app, remote.room_id, knocker, remote.ghost_user_id)
                    accepted += 1
                except HomeserverError:
                    logger.warning("Could not let %s into %s", knocker, remote.room_id, exc_info=True)

    remotes = await app.state.repository.list_remote_accounts_with_rooms()
    await asyncio.gather(*(check(remote) for remote in remotes))
    return accepted


def accept_pending_knocks_later(
    app: FastAPI, room_id: str, done_message: str, *, mxid: str = "", homeserver: str = ""
) -> None:
    """``accept_pending_knocks`` once the grant has been answered, then
    ``done_message`` (with ``{n}``) if any knock was let in. From the
    widget it goes to the admin's notifications room."""
    async def run() -> None:
        accepted = await accept_pending_knocks(app, mxid=mxid, homeserver=homeserver)
        if accepted:
            await notice(app, room_id, done_message.format(n=accepted))

    run_in_background(app, run(), name="pending-knocks")
