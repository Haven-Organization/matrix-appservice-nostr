"""The Matrix Application Service API: the homeserver -> bridge half.

The homeserver PUTs batches of events here whenever something happens in a
room one of the bridge's users is in, authenticating with the shared
``hs_token``: the bridge's own, or that of an additional domain's own bot
(``bridge.domain_bots``), whose registration sends its rooms' events here
too. Implemented per the spec, so any homeserver works:

- ``PUT /_matrix/app/v1/transactions/{txnId}``: events. Homeservers retry
  a transaction until it's acknowledged, so events are deduplicated, by
  event ID rather than transaction ID: Synapse on SQLite starts numbering
  transactions from 1 again after a restart, and dropping a reused ID would
  silently lose new events. A room both the bot and a domain's bot are in
  comes from both registrations; its events are still handled once.
- ``POST /_matrix/app/v1/ping``: the homeserver checking it can reach us.
- ``GET /_matrix/app/v1/users/{userId}`` and ``.../rooms/{alias}``: the
  homeserver asking whether we want to create a user or room it was asked
  about. Ghosts are only ever created by the bridge itself, so no.

Each event goes to a chain of handlers; the first to claim it ends its
processing. The chain grows as features land (see DESIGN.md, "Build
order").
"""

from __future__ import annotations

import hmac
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from bridge.commands import maybe_handle_command
from bridge.confirm import maybe_handle_confirmation
from bridge.encrypted_media import maybe_claim_answer
from bridge.dms import maybe_send_dm
from bridge.interactions import maybe_handle_reaction
from bridge.membership import maybe_handle_join, maybe_handle_knock, maybe_handle_leave, maybe_handle_profile_state
from bridge.messages import notice
from bridge.profile_posts import maybe_handle_edit, maybe_handle_redaction, maybe_publish_message, publish_posted_elsewhere
from bridge.polls import maybe_handle_vote, maybe_publish_poll
from bridge.secret_guard import maybe_catch_secret
from bridge.shares import maybe_publish_share, repost_relation
from bridge.concord import maybe_publish as maybe_publish_concord
from bridge.git_rooms import maybe_open_issue
from bridge.concord_owner import maybe_invite_ghost, maybe_sync_topic
from bridge.games_room import maybe_handle_card_reaction
from bridge.groups import maybe_publish as maybe_publish_group
from bridge import domain_bots, posted_elsewhere, shadow_ids
from bridge.inviting import maybe_resync_invite_level
from bridge.users import bot_mxid, is_bot, is_bridge_user, is_local_user, is_other_bot
from bridge.homeserver_client import HomeserverError

logger = logging.getLogger(__name__)

router = APIRouter()

_EMPTY = {"status_code": 200, "content": "{}", "media_type": "application/json"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_hs_token(request: Request, authorization: str | None, access_token: str | None) -> None:
    """Verify the request is from our homeserver: ``hs_token`` as a Bearer
    header (spec v1.4+) or, from older homeservers, an ``access_token``
    query parameter. Either registration's: the bridge's own, or a
    domain bot's."""
    config = request.app.state.config
    expected = [config.appservice.hs_token, *domain_bots.hs_tokens(config)]
    presented = ""
    if authorization and authorization.lower().startswith("bearer "):
        presented = authorization[len("bearer ") :]
    elif access_token:
        presented = access_token
    if not presented:
        raise HTTPException(status_code=401, detail={"errcode": "M_UNAUTHORIZED", "error": "Missing hs_token"})
    # Every token is compared, so the time taken doesn't say which matched.
    matches = [hmac.compare_digest(presented.encode(), token.encode()) for token in expected if token]
    if not any(matches):
        raise HTTPException(status_code=403, detail={"errcode": "M_FORBIDDEN", "error": "Invalid hs_token"})


async def _primary_bot_in(request: Request, room_id: str, as_user_id: str) -> bool:
    try:
        members = await request.app.state.homeserver.get_joined_members(room_id, as_user_id=as_user_id)
    except HomeserverError:
        return False
    return bot_mxid(request.app.state.config) in members


async def _greets(request: Request, inviter: str, domain_bot: str | None) -> bool:
    """Whether the bot (``domain_bot``: that domain's own bot) welcomes
    ``inviter`` to a new direct chat, as one of the users it looks after.
    A local user is the primary bot's, and a domain bot's when they're on
    its server name. A user of another homeserver needs a grant of their
    own at full tier (the welcome is about making a profile, which shadow
    and matrix-only tiers can't), and for a domain bot their IDs must go on its domain."""
    app = request.app
    config = app.state.config
    if shadow_ids.is_third_party(config, inviter):
        if not inviter.startswith("@") or is_bridge_user(config, inviter) or not config.bridge.third_party_access:
            return False
        if await shadow_ids.resolve_third_party_tier(app, inviter) != "full":
            return False
        return domain_bot is None or await domain_bots.bot_for_granted_user(app, inviter) == domain_bot
    if domain_bot is None:
        return is_local_user(config, inviter)
    return domain_bots.bot_for_user(config, inviter) == domain_bot


async def _taken_over(request: Request, room_id: str) -> bool:
    """Whether the bot, invited into ``room_id``, takes it over from the
    domain bot acting there: not in a room that domain bot made, or one
    that is a Profile Room (``bridge.domain_bots.bot_for_owner``), where it
    keeps acting and the bot only joins."""
    domain_bot = await domain_bots.room_bot(request.app, room_id)
    if domain_bot is None:
        return False
    if await request.app.state.repository.get_id_for_profile_room(room_id) is not None:
        return False
    try:
        state = await request.app.state.homeserver.get_full_state(room_id, as_user_id=domain_bot)
    except HomeserverError:
        return True
    creator = next((e.get("sender") for e in state if e.get("type") == "m.room.create" and e.get("state_key") == ""), None)
    return creator != domain_bot


async def maybe_accept_invite(request: Request, event: dict) -> bool:
    """An invite to the bot (or a domain's own bot): join, so the homeserver
    sends us the room's events. Returns True if this was one.

    A domain bot's room is recorded as its own (``bridge.domain_bots``)
    unless the primary bot is in it too, so the bot's answers there come
    from it; the primary bot invited into such a room takes it over,
    unless the domain bot made it or it is a Profile Room. A
    domain bot invited by the bridge itself (the bot, another domain bot or
    a ghost: into a bridge room, to invite its own users there, see
    ``bridge.inviting``) just joins: no greeting, and the room stays the
    primary bot's."""
    if event.get("type") != "m.room.member":
        return False
    content = event.get("content") or {}
    config = request.app.state.config
    invited = event.get("state_key", "")
    if content.get("membership") != "invite" or not is_bot(config, invited):
        return False
    room_id = event.get("room_id", "")
    inviter = event.get("sender", "")
    homeserver = request.app.state.homeserver
    domain = domain_bots.all_bots(config).get(invited)
    if domain is not None and is_bridge_user(config, inviter):
        try:
            await homeserver.join_room(room_id, as_user_id=invited)
        except HomeserverError:
            # Maybe already joined by whoever invited it; never leave.
            logger.info("Could not join %s on invite from %s", room_id, inviter, exc_info=True)
        return True
    if domain is None and await domain_bots.room_bot(request.app, room_id) is not None:
        if await _taken_over(request, room_id):
            await request.app.state.room_bots.forget(room_id)
        else:
            # The domain bot keeps acting there: the bot only joins, as
            # itself (a plain join would be made as that domain bot).
            try:
                await homeserver.join_room(room_id, as_user_id=invited, as_itself=True)
            except HomeserverError:
                logger.warning("Could not join %s on invite from %s", room_id, inviter, exc_info=True)
            return True
    try:
        await homeserver.join_room(room_id, as_user_id=invited)
    except HomeserverError:
        logger.warning("Could not join %s on invite from %s", room_id, inviter, exc_info=True)
        return True
    if domain is not None:
        if await _primary_bot_in(request, room_id, invited):
            return True  # the bot answers there
        await domain_bots.record_room(request.app, room_id, invited)
    ours = await _greets(request, inviter, invited if domain is not None else None)
    # With the bot's encryption on (bridge.e2ee), an encrypted room works
    # for the primary bot; a domain's own bot has no device.
    bot_encrypts = domain is None and getattr(request.app.state, "e2ee", None) is not None
    try:
        encrypted = not bot_encrypts and await homeserver.get_room_state(
            room_id, "m.room.encryption", as_user_id=invited
        ) is not None
    except HomeserverError:
        encrypted = False
    if encrypted:
        # Without bridge.encryption the bot can't read encrypted rooms, and
        # clients commonly create direct chats encrypted by default.
        await notice(
            request.app,
            room_id,
            "This room is encrypted, so I can't read anything said in it. "
            "Please invite me to a new room with encryption turned off.",
        )
    elif content.get("is_direct") and ours:
        prefix = config.appservice.command_prefix
        await notice(
            request.app,
            room_id,
            f'Hi! Say "{prefix}create profile" to get a Nostr ID, or "{prefix}help" to see what I can do.',
        )
    return True


async def maybe_domain_bot_left(request: Request, event: dict) -> bool:
    """A domain's own bot left (or was removed from) a room: the room is no
    longer its, if it was. Returns True if this was that, so nothing else
    (unfollowing, say) acts on it."""
    if event.get("type") != "m.room.member" or (event.get("content") or {}).get("membership") not in ("leave", "ban"):
        return False
    if not domain_bots.is_domain_bot(request.app.state.config, event.get("state_key", "")):
        return False
    room_id = event.get("room_id", "")
    if await domain_bots.room_bot(request.app, room_id) == event.get("state_key"):
        await request.app.state.room_bots.forget(room_id)
    return True


async def maybe_check_invite_level(request: Request, event: dict) -> bool:
    """A real user's member event: maybe check the room's invite level
    (``bridge.inviting``). Never claims the event."""
    return await maybe_resync_invite_level(request.app, event)


_HANDLERS = (
    maybe_accept_invite,
    maybe_domain_bot_left,
    maybe_check_invite_level,
    # A Nostr account's ghost invited to a Concord community's rooms: a
    # Direct Invite on Nostr.
    maybe_invite_ghost,
    maybe_handle_knock,
    maybe_handle_join,
    maybe_handle_leave,
    # A 🎮 on a game card, added or taken away: loads the game (before
    # reactions and redactions go to Nostr).
    maybe_handle_card_reaction,
    maybe_handle_redaction,
    # An attached channel room's topic changed: the channel's too (never
    # claims the event).
    maybe_sync_topic,
    maybe_handle_profile_state,
    # Before anything that could act on (or publish) the message.
    maybe_catch_secret,
    # An edit of a published note: republished (after the secret check).
    maybe_handle_edit,
    # Before commands: a bare "confirm" is recognized by what it replies
    # to, not by a prefix or a tag.
    maybe_handle_confirmation,
    # A "confirm" or 👍 for a sibling bridge's encrypted-media question.
    maybe_claim_answer,
    maybe_handle_command,
    # A Concord community's channel room: its messages, reactions, edits
    # and redactions go to the community.
    maybe_publish_concord,
    # A NIP-29 group's room: the same, to the group's relay.
    maybe_publish_group,
    # A Concord community's git repository room: a new message opens an issue.
    maybe_open_issue,
    maybe_handle_reaction,
    maybe_publish_poll,
    maybe_handle_vote,
    maybe_send_dm,
    # A repost (MSC4501) made in a Profile Room, by the user or through
    # another bridge sharing the room.
    maybe_publish_share,
    # Last: anything else in a Profile Room may be a post, and a reply to a
    # Nostr post anywhere is a reply.
    maybe_publish_message,
)


async def handle_event(request: Request, event: dict[str, Any]) -> None:
    from bridge import converted_video, encrypted_media
    from bridge.remote import maybe_add_formatted_displayname_on_join

    # Never claims the event: a ghost's join just gets its MSC4589
    # formatted display name copied onto the new member event.
    await maybe_add_formatted_displayname_on_join(request.app, event)

    # Another bridge's decrypted copy of a forwarded encrypted file.
    if event.get("type") == encrypted_media.ANNOUNCE_TYPE:
        await encrypted_media.on_announce(request.app, event)
        return
    # Another bridge's MP4 of a video (bridge.converted_video).
    if event.get("type") == converted_video.ANNOUNCE_TYPE:
        await converted_video.on_announce(request.app, event)
        return
    # Other bots and bridges' ghosts: their messages, reactions, votes and
    # redactions are never acted on (they're not people with Nostr IDs, even
    # when they're on this server). Room state they set still counts: another
    # bridge updating the room's name or avatar changes the profile here too.
    # The exceptions: a bridge's card for a repost its user made (published
    # here too, bridge.shares), redactions (undoing such a repost), and a
    # sibling bot's post marked as one the room's owner made in another app
    # (bridge.posted_elsewhere), which goes to the post path alone below
    # (a marked repost card stays a repost card).
    elsewhere_owner = None if repost_relation(event) is not None else (
        await posted_elsewhere.accepted_owner(request.app, event))
    if (
        elsewhere_owner is None
        and "state_key" not in event
        and is_other_bot(request.app.state.config, event.get("sender", ""))
        and event.get("type") != "m.room.redaction"
        and repost_relation(event) is None
    ):
        return
    from bridge.messages import answering, done_answering
    from bridge.notes import sticker_as_image
    from bridge.tasks import run_in_background

    # A sticker goes everywhere an image does (posts, replies, DMs,
    # communities, groups).
    event = sticker_as_image(event)
    # A forwarded encrypted file that already has a decrypted copy: that copy.
    # Announced too (unless a bridge already did), so the others needn't ask.
    resolved = await encrypted_media.resolve(request.app, event)
    if resolved is not event:
        run_in_background(request.app, encrypted_media.announce_if_needed(request.app, event.get("room_id", ""), event),
                          name="announce decrypted copy")
        event = resolved
    token = answering(event)  # the bot answers in the event's thread, if it's in one
    try:
        if elsewhere_owner is not None:
            # Published as the owner's post, and nothing else: never a
            # command, a confirmation or anything run as the owner.
            await publish_posted_elsewhere(request.app, event, elsewhere_owner)
            return
        for handler in _HANDLERS:
            if await handler(request, event):
                return
    finally:
        done_answering(token)


# A message the bot decrypted (bridge.e2ee) goes only to these: a pasted
# secret is still caught, then "confirm" replies to the bot's own messages,
# then commands. Nothing from an encrypted room is ever published to Nostr,
# so no other handler sees it.
_DECRYPTED_HANDLERS = (
    maybe_catch_secret,
    maybe_handle_confirmation,
    maybe_handle_command,
)


async def handle_decrypted_event(request: Request, event: dict[str, Any]) -> None:
    from bridge.messages import answering, done_answering

    if is_other_bot(request.app.state.config, event.get("sender", "")):
        return  # never acted on, as in handle_event
    token = answering(event)  # the bot answers in the event's thread, if it's in one
    try:
        for handler in _DECRYPTED_HANDLERS:
            if await handler(request, event):
                return
    finally:
        done_answering(token)


async def dispatch_late_decrypted(app: Any, event: dict[str, Any]) -> None:
    """``bridge.e2ee``'s ``on_late_decrypt``: an encrypted event whose room
    key only came in a later transaction. Its event ID was claimed when it
    arrived, so it is handled once, here."""
    from starlette.requests import Request as StarletteRequest

    request = StarletteRequest({"type": "http", "app": app, "method": "PUT", "path": "/", "headers": []})
    try:
        await handle_decrypted_event(request, event)
    except Exception:
        logger.exception("Error handling late-decrypted event %s in %s", event.get("event_id"), event.get("room_id"))


async def _decrypted(request: Request, e2ee: Any, event: dict[str, Any]) -> dict[str, Any] | None:
    """``event`` decrypted, if it's an encrypted message from someone other
    than the bot in a room the bot is in and the bot can read it."""
    if e2ee is None or event.get("type") != "m.room.encrypted" or event.get("sender") == e2ee.bot_mxid:
        return None
    return await e2ee.decrypt(event)


@router.put("/_matrix/app/v1/transactions/{txn_id}")
async def put_transaction(
    request: Request,
    txn_id: str,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    _check_hs_token(request, authorization, access_token)
    repository = request.app.state.repository
    try:
        body: dict[str, Any] = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"errcode": "M_NOT_JSON", "error": str(exc)}) from exc
    e2ee = getattr(request.app.state, "e2ee", None)
    if e2ee is not None and isinstance(body, dict):
        # Room keys and device changes first, so this transaction's own
        # encrypted events can already be decrypted below.
        await e2ee.handle_transaction(body)
    events = body.get("events") if isinstance(body, dict) else None
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict):
            continue
        # A retried transaction carries events already handled. Claimed
        # before handling, so an event that fails isn't retried forever.
        event_id = event.get("event_id")
        if isinstance(event_id, str) and not await repository.claim_event(event_id, _now()):
            continue
        try:
            decrypted = await _decrypted(request, e2ee, event)
            if decrypted is not None:
                await handle_decrypted_event(request, decrypted)
            else:
                await handle_event(request, event)
        except Exception:
            logger.exception(
                "Error handling event %s (%s) in %s", event.get("event_id"), event.get("type"), event.get("room_id")
            )
    return Response(**_EMPTY)


@router.post("/_matrix/app/v1/ping")
async def ping(
    request: Request,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    _check_hs_token(request, authorization, access_token)
    return Response(**_EMPTY)


@router.get("/_matrix/app/v1/users/{user_id}")
async def query_user(
    request: Request,
    user_id: str,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    _check_hs_token(request, authorization, access_token)
    return JSONResponse({"errcode": "M_NOT_FOUND", "error": "No such user"}, status_code=404)


@router.get("/_matrix/app/v1/rooms/{alias}")
async def query_room(
    request: Request,
    alias: str,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    _check_hs_token(request, authorization, access_token)
    return JSONResponse({"errcode": "M_NOT_FOUND", "error": "No such room"}, status_code=404)
