"""Each Matrix user's notifications room: a private room with the bot
where new followers, replies, mentions, reactions, reposts and zaps are
reported (from step 6 of the build order on). One per Matrix user, not
per ID: once a user has several IDs, each notification names the ID it
is for.

It is kept apart from Profile Rooms so that anyone else invited into a
Profile Room can't see who is interacting with its owner. A user of an
additional domain with a bot of its own gets it from that bot
(``bridge.domain_bots``). It is a direct message with the bot unless
``bridge.notifications_room_as_dm`` is off (see ``_create_notifications_room``).
"""

from __future__ import annotations

import html
import logging
from typing import Any

from fastapi import FastAPI

from bridge.homeserver_client import HomeserverError
from bridge.messages import notice
from bridge.spaces import NOTIFICATIONS_ROOM_SPACE_ORDER, add_room_to_space
from bridge.user_settings import get_setting
from bridge.users import bot_mxid

logger = logging.getLogger(__name__)

_EXPLANATION = (
    "I'll message you here whenever something on Nostr involves one of your IDs: new followers, replies, "
    "mentions, reactions, reposts and zaps. Stay in this room to keep getting them."
)


def can_encrypt(config: Any) -> bool:
    """Whether the bridge can read and send end-to-end encrypted messages
    (``bridge.encryption``, see ``bridge.e2ee``). Only the primary bot can:
    a domain's own bot has no device."""
    return bool(getattr(getattr(config.bridge, "encryption", None), "enabled", False))


async def _is_encrypted(app: FastAPI, room_id: str, as_user_id: str) -> bool:
    """Whether ``room_id`` has ``m.room.encryption`` state. A failed check
    counts as unencrypted."""
    try:
        return await app.state.homeserver.get_room_state(room_id, "m.room.encryption", as_user_id=as_user_id) is not None
    except HomeserverError:
        logger.debug("Could not check encryption of %s", room_id, exc_info=True)
        return False


async def _discard_room(app: FastAPI, room_id: str, matrix_user_id: str, creator: str) -> None:
    """Withdraw the user's invite to a room just made, then leave and
    forget it. Best-effort."""
    homeserver = app.state.homeserver
    try:
        await homeserver.kick_user(room_id, matrix_user_id, as_user_id=creator)
    except HomeserverError:
        logger.debug("Could not withdraw the invite to %s", room_id, exc_info=True)
    try:
        await homeserver.leave_room(room_id, as_user_id=creator)
        await homeserver.forget_room(room_id, as_user_id=creator)
    except HomeserverError:
        logger.info("Could not leave and forget %s", room_id, exc_info=True)


async def ensure_notifications_room(app: FastAPI, matrix_user_id: str) -> str | None:
    """Get-or-create the user's notifications room. Returns its room ID, or
    ``None`` if it couldn't be created, or isn't made: a third party at
    matrix-only tier never gets one (one kept from an earlier tier stays)."""
    existing = (await app.state.repository.get_user_rooms(matrix_user_id)).notifications_room_id
    if existing is not None:
        return existing
    from bridge.shadow_ids import is_matrix_only

    if await is_matrix_only(app, matrix_user_id):
        return None
    try:
        return await _create_notifications_room(app, matrix_user_id)
    except HomeserverError:
        logger.warning("Could not create a notifications room for %s", matrix_user_id, exc_info=True)
        return None


async def _create_notifications_room(app: FastAPI, matrix_user_id: str) -> str:
    """Make the user a notifications room and record it as theirs. With
    ``bridge.notifications_room_as_dm`` it is a direct message (a DM
    invite, trusted_private_chat); otherwise an ordinary private room. A
    homeserver can force encryption on new DMs: if this one came out
    encrypted and its bot can't encrypt (``can_encrypt``), it is discarded
    and an ordinary room made instead. Raises ``HomeserverError`` if it can't be made."""
    repository = app.state.repository
    config = app.state.config
    from bridge import domain_bots

    # A domain's own users' and those granted access on it (bridge.domain_bots).
    domain_bot = await domain_bots.bot_for_granted_user(app, matrix_user_id)
    creator = domain_bot or bot_mxid(config)

    async def _create(as_dm: bool) -> str:
        return await app.state.homeserver.create_room(
            as_user_id=creator,
            name=config.bridge.notifications_room_name,
            invite=[matrix_user_id],
            is_direct=as_dm,
            preset="trusted_private_chat" if as_dm else "private_chat",
            avatar_mxc=config.bridge.notifications_room_avatar_mxc or config.appservice.bot_avatar_mxc,
        )

    as_dm = config.bridge.notifications_room_as_dm
    room_id = await _create(as_dm)
    bot_encrypts = domain_bot is None and can_encrypt(config)
    if as_dm and not bot_encrypts and await _is_encrypted(app, room_id, creator):
        logger.info(
            "Notifications DM %s for %s came out encrypted; making an unencrypted room instead", room_id, matrix_user_id
        )
        await _discard_room(app, room_id, matrix_user_id, creator)
        room_id = await _create(False)
    if domain_bot is not None:
        # Before anything else is done in it as the bot.
        await domain_bots.record_room(app, room_id, domain_bot)
    await repository.set_user_notifications_room(matrix_user_id, room_id)
    from bridge.room_widget import add_widget_once

    await add_widget_once(app, room_id, matrix_user_id)
    await add_room_to_space(app, matrix_user_id, room_id, order=NOTIFICATIONS_ROOM_SPACE_ORDER)
    name = config.bridge.notifications_room_name
    # An ordinary message with a bold header: the first thing in a new room
    # should stand out, not be muted like a notice.
    await notice(
        app,
        room_id,
        f"{name}\n{_EXPLANATION}",
        html_message=f"<p><strong>{html.escape(name)}</strong></p><p>{html.escape(_EXPLANATION)}</p>",
        msgtype="m.text",
    )
    logger.info("Created notifications room %s for %s", room_id, matrix_user_id)
    return room_id


class SharedRoomError(Exception):
    """The notifications room is shared by several people."""


async def replace_notifications_room(app: FastAPI, matrix_user_id: str) -> str:
    """Give the user a fresh notifications room in place of the one they
    have: notifications go to the new one from now on, and the old one is
    taken out of their space, tombstoned to point at it, and told so.
    Returns the new room's ID; raises ``HomeserverError`` if it can't be
    made, ``LookupError`` if they have no notifications room yet, and
    ``SharedRoomError`` if others share it (they would be left behind)."""
    homeserver = app.state.homeserver
    bot = bot_mxid(app.state.config)
    old_room = (await app.state.repository.get_user_rooms(matrix_user_id)).notifications_room_id
    if old_room is None:
        raise LookupError("no notifications room yet")
    if len(await app.state.repository.get_notifications_room_owners(old_room)) > 1:
        raise SharedRoomError("the notifications room is shared")
    new_room = await _create_notifications_room(app, matrix_user_id)
    link = f"https://matrix.to/#/{new_room}"
    try:
        await notice(app, old_room, f"This room has been replaced by {link}. Notifications go there from now on.",
                     html_message=f'<p>This room has been replaced by <a href="{link}">the new notifications room</a>. Notifications go there from now on.</p>')
    except HomeserverError:
        logger.info("Could not tell %s it was replaced", old_room, exc_info=True)
    try:
        await homeserver.send_state_event(
            old_room, "m.room.tombstone", {"body": "This room has been replaced.", "replacement_room": new_room}, as_user_id=bot
        )
    except HomeserverError:
        logger.info("Could not tombstone %s", old_room, exc_info=True)
    space = (await app.state.repository.get_user_rooms(matrix_user_id)).space_room_id
    if space:
        try:
            await homeserver.send_state_event(space, "m.space.child", {}, as_user_id=bot, state_key=old_room)
        except HomeserverError:
            logger.info("Could not take %s out of the space", old_room, exc_info=True)
    logger.info("Replaced notifications room %s with %s for %s", old_room, new_room, matrix_user_id)
    return new_room


async def notify(
    app: FastAPI,
    nostr_id,
    plain: str,
    rich: str,
    *,
    extra: dict | None = None,
    media: dict | None = None,
    kind: str | None = None,
) -> str | None:
    """Tell the owner of ``nostr_id`` something in their notifications room.
    Once they have more than one ID, the message names the ID it is for.
    ``media`` (a Matrix media message's url/info/msgtype) makes the
    notification that image or video, with the text as its caption.
    ``kind`` (a ``notify_*`` preference key): it is about someone's
    interaction with them, so it is dropped (None) while they have that
    kind off (``set``, or the widget's Settings > Notifications), and tags
    them in ``m.mentions`` unless they turned off ``notification_mentions``:
    only highlighted events reach clients' Notifications panel; a muted room
    stays muted. Returns the Matrix event ID."""
    repository = app.state.repository
    if kind is not None and not await get_setting(repository, nostr_id.matrix_user_id, kind):
        return None
    room_id = await ensure_notifications_room(app, nostr_id.matrix_user_id)
    if room_id is None:
        return None
    owned = await app.state.repository.list_ids_for_user(nostr_id.matrix_user_id)
    if len(owned) > 1:
        plain = f"{nostr_id.name}: {plain}"
        rich = f"<strong>{html.escape(nostr_id.name)}</strong>: {rich}"
    content: dict = {"msgtype": "m.text", "body": plain, "format": "org.matrix.custom.html", "formatted_body": rich}
    if media:
        content = {**media, "body": plain, "format": "org.matrix.custom.html", "formatted_body": rich}
    if extra:
        content.update(extra)
    if kind is not None and await get_setting(repository, nostr_id.matrix_user_id, "notification_mentions"):
        content["m.mentions"] = {"user_ids": [nostr_id.matrix_user_id]}
    try:
        return await app.state.homeserver.send_message_event(room_id, content, as_user_id=bot_mxid(app.state.config))
    except HomeserverError:
        logger.warning("Could not notify %s", nostr_id.matrix_user_id, exc_info=True)
        return None
