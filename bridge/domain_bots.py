"""An additional domain's own bot (``bridge.additional_domains`` entries
with ``as_token`` and ``hs_token``).

The homeserver registers a second AppService for such a domain whose only
user is the bot, ``@<bot_localpart>:<matrix_server_name>``. That bot greets
the domain's users and answers them: it is the one they start a chat with.
Users of other homeservers granted access whose IDs go on that domain
(``[allow ... domain <d>``) count as its users too. It also runs the rooms
the bridge makes for one of its users alone (``bot_for_owner``): their
notifications room, Profile Rooms (made or adopted), space, DM rooms,
Games room and the Concord communities they create. Ghosts and the rooms
shared by everyone on the bridge (Remote User Rooms, NIP-29 groups,
Concord communities joined from a link, the backstage space) stay with the
primary bot; the domain bot invites its users into those
(``bridge.inviting``): it joins them only for that, and they are never
recorded as its rooms.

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


async def bot_for_owner(app: Any, user_id: str) -> str:
    """The bot that makes and runs the rooms the bridge has for ``user_id``
    alone: their domain's bot (``bot_for_granted_user``), else the primary
    bot."""
    from bridge.users import bot_mxid

    primary = bot_mxid(app.state.config)
    if not _with_bots(app.state.config):
        return primary
    return await bot_for_granted_user(app, user_id) or primary


async def create_room_as(app: Any, creator: str, **kwargs: Any) -> str:
    """Create a room as ``creator`` (``bot_for_owner``). A domain bot's room
    is recorded as its own at once, so whatever is then done in it as the
    bot is done by that domain bot and the primary bot never needs to be in
    it. When the homeserver forces encryption on the room, which a domain
    bot can't read, but the primary bot can (``bridge.encryption``), it is
    dropped and the primary bot makes the room instead, as before.
    ``kwargs``: ``HomeserverClient.create_room``'s."""
    from bridge.users import bot_mxid

    homeserver = app.state.homeserver
    room_id = await homeserver.create_room(as_user_id=creator, **kwargs)
    primary = bot_mxid(app.state.config)
    if creator == primary:
        return room_id
    await record_room(app, room_id, creator)
    from bridge.notifications import _is_encrypted, can_encrypt

    if not can_encrypt(app.state.config) or not await _is_encrypted(app, room_id, creator):
        return room_id
    logger.info("Room %s made by %s came out encrypted; the bot makes it instead", room_id, creator)
    await _discard(app, room_id, list(kwargs.get("invite") or ()), creator)
    return await homeserver.create_room(as_user_id=primary, **kwargs)


async def _discard(app: Any, room_id: str, invited: list[str], creator: str) -> None:
    """Withdraw the invites to a room ``creator`` just made, then leave,
    forget and stop recording it. Best-effort."""
    from bridge.homeserver_client import HomeserverError

    homeserver = app.state.homeserver
    for user in invited:
        try:
            await homeserver.kick_user(room_id, user, as_user_id=creator)
        except HomeserverError:
            logger.debug("Could not withdraw the invite of %s to %s", user, room_id, exc_info=True)
    try:
        await homeserver.leave_room(room_id, as_user_id=creator)
        await homeserver.forget_room(room_id, as_user_id=creator)
    except HomeserverError:
        logger.info("Could not leave and forget %s", room_id, exc_info=True)
    await app.state.room_bots.forget(room_id)


async def acting_bot(app: Any, room_id: str) -> str:
    """The bot acting in ``room_id``: its domain bot (``room_bot``), else
    the primary bot. For comparing with the room's state (power levels,
    members, senders); requests made as the primary bot are swapped anyway."""
    from bridge.users import bot_mxid

    return await room_bot(app, room_id) or bot_mxid(app.state.config)


async def joined_rooms(app: Any) -> set[str]:
    """Every room the primary bot or a domain bot is in. Raises
    ``HomeserverError`` if any bot's can't be read: a partial answer would
    make a room look gone that is still there."""
    from bridge.users import bot_mxid

    homeserver = app.state.homeserver
    rooms = set(await homeserver.get_joined_rooms(as_user_id=bot_mxid(app.state.config)))
    for bot in all_bots(app.state.config):
        rooms |= set(await homeserver.get_joined_rooms(as_user_id=bot))
    return rooms


def via(config: Any, bot: str) -> list[str]:
    """``via`` servers for a room ``bot`` is in: its server name, then the
    bridge's own."""
    return list(dict.fromkeys([bot.partition(":")[2], config.homeserver.server_name]))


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
