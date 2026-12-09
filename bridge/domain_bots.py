"""An additional domain's own bot (``bridge.additional_domains`` entries
with ``as_token`` and ``hs_token``).

The homeserver registers a second AppService for such a domain whose only
user is the bot, ``@<bot_localpart>:<matrix_server_name>``. That bot greets
the domain's users and answers them: it is the one they start a chat with,
and it makes their notifications room. Users of other homeservers granted
access whose IDs go on that domain (``[allow ... domain <d>``) count as its
users too. Everything else (Profile Rooms, ghosts, spaces, mirroring) stays
with the primary bot, but the domain bot invites its users into those
rooms (``bridge.inviting``): it joins them only for that, and they are
never recorded as its rooms.

Rooms the domain bot is in, and the primary bot isn't, are recorded in the
bridge's key/value state (``domain_bot_room:<room ID>`` = the bot's MXID).
In those rooms the homeserver client acts as the domain bot whenever the
code acts as the primary bot (``install``), so nothing that sends a notice
or reads state as ``bot_mxid`` needs to know which bot is there.
"""

from __future__ import annotations

import logging
from typing import Any

from bridge.additional_domains import AdditionalDomain

logger = logging.getLogger(__name__)

_STATE_PREFIX = "domain_bot_room:"


def _with_bots(config: Any) -> tuple[AdditionalDomain, ...]:
    return tuple(d for d in (getattr(config.bridge, "additional_domains", ()) or ()) if d.has_bot)


def mxid(config: Any, entry: AdditionalDomain) -> str:
    """The MXID of ``entry``'s bot."""
    return f"@{config.appservice.bot_localpart}:{entry.matrix_server_name}"


def all_bots(config: Any) -> dict[str, AdditionalDomain]:
    """Every domain bot's MXID, with its domain."""
    return {mxid(config, d): d for d in _with_bots(config)}


def is_domain_bot(config: Any, user_id: str) -> bool:
    return user_id in all_bots(config)


def bot_for_user(config: Any, user_id: str) -> str | None:
    """The domain bot that looks after ``user_id`` (a user of a domain with
    a bot of its own), or None."""
    server = user_id.partition(":")[2].lower()
    found = next((d for d in _with_bots(config) if d.matrix_server_name == server), None)
    return mxid(config, found) if found is not None else None


def bot_for_domain(config: Any, domain: str) -> str | None:
    """The bot of the additional domain ``domain``, or None (the primary,
    or a domain without a bot of its own)."""
    domain = domain.lower().rstrip(".")
    found = next((d for d in _with_bots(config) if d.domain == domain), None)
    return mxid(config, found) if found is not None else None


async def bot_for_granted_user(app: Any, user_id: str) -> str | None:
    """The domain bot that looks after ``user_id``: ``bot_for_user`` for a
    user of a domain's own server name, or, for a user of another
    homeserver with a grant of their own (``[allow``, any tier but a ban,
    matrix-only included, third-party access on), the bot of the domain their IDs go on
    (``bridge.domains.user_domain``, their grant's domain included). None
    for anyone else. For their notifications room, which bot greets them,
    and who invites them into the bridge's rooms (``bridge.inviting``):
    their Profile Rooms, spaces and ghosts stay the primary bot's. At
    matrix-only it only invites them: no notifications room is made for
    them (``notifications.ensure_notifications_room``) and they aren't
    greeted (``appservice_routes._greets`` wants full)."""
    config = app.state.config
    found = bot_for_user(config, user_id)
    if found is not None:
        return found
    from bridge import domains, shadow_ids

    if not shadow_ids.is_third_party(config, user_id) or not await shadow_ids.may_use_bridge(app, user_id):
        return None
    return bot_for_domain(config, domains.user_domain(config, user_id))


def hs_tokens(config: Any) -> list[str]:
    """The ``hs_token`` of every domain bot's registration."""
    return [d.hs_token for d in _with_bots(config)]


class RoomBots:
    """Which rooms are a domain bot's: read from the bridge's state once,
    then kept in memory (only this process writes it)."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository
        self._rooms: dict[str, str] | None = None

    async def _load(self) -> dict[str, str]:
        if self._rooms is None:
            rows = await self._repository.list_state(_STATE_PREFIX)
            self._rooms = {key[len(_STATE_PREFIX):]: value for key, value in rows}
        return self._rooms

    async def get(self, room_id: str) -> str | None:
        return (await self._load()).get(room_id)

    async def record(self, room_id: str, bot: str) -> None:
        rooms = await self._load()
        if rooms.get(room_id) == bot:
            return
        await self._repository.set_state(_STATE_PREFIX + room_id, bot)
        rooms[room_id] = bot

    async def forget(self, room_id: str) -> None:
        rooms = await self._load()
        if rooms.pop(room_id, None) is not None:
            await self._repository.delete_state(_STATE_PREFIX + room_id)


def install(app: Any) -> None:
    """Hand the homeserver client the domain bots' tokens and the rooms
    they act in. A no-op without any domain bot."""
    config = app.state.config
    bots = all_bots(config)
    app.state.room_bots = RoomBots(app.state.repository)
    homeserver = app.state.homeserver
    if not bots or not hasattr(homeserver, "use_domain_bots"):
        return
    from bridge.users import bot_mxid

    homeserver.use_domain_bots(
        bot_mxid(config), {bot: entry.as_token for bot, entry in bots.items()}, app.state.room_bots.get
    )


async def record_room(app: Any, room_id: str, bot: str) -> None:
    await app.state.room_bots.record(room_id, bot)


async def room_bot(app: Any, room_id: str) -> str | None:
    """The domain bot acting in ``room_id``, or None (the primary bot)."""
    room_bots = getattr(app.state, "room_bots", None)
    return await room_bots.get(room_id) if room_bots is not None else None
