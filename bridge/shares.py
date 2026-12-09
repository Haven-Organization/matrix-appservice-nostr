"""Reposts made in Matrix, published to Nostr.

A repost in Matrix is a record in the reposter's Profile Room carrying
MSC4501's ``org.matrix.msc4501.social.relates_to`` with rel_type
``org.matrix.msc4501.social.repost``, pointing at the original post. Two
things post such records:

- an MSC4501 client (Haven), as the user, alongside a 🔁 reaction on the
  original; with a caption it's a quote-post;
- another bridge's bot (the fediverse or Bluesky bridge), as a "q reposted
  X's post" card when the user reposts through that bridge, shown as the
  user (MSC4144 per-message profile).

In a Profile Room shared with those bridges, the repost reaches Nostr too:

- of a post that's on Nostr: a plain repost (``bridge.msc4501_records``) is
  a kind 6/16 repost; a quote is a note with the quoter's words and media
  and a q tag (note v9);
- of anything else (a fediverse or Bluesky post, or a Matrix message the
  bot can read): a note with the quoter's words and media, if any, whose
  post was reposted, its text and media, and "RT: <link>" to it as the
  last line (``notes.share_v5``).

The client's 🔁 reaction on the original comes with every repost and quote,
so for each user and original only one of them goes out: the reaction
waits ``bridge.repost_reaction_grace_seconds`` and reposts only if no
record came (``bridge.interactions``); a record after it publishes nothing
more for a plain repost.

Redacting the record (undoing the repost) deletes the note, as for any post.
An edited quote is republished with its new words.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request

from bridge import converted_video, domains, msc4501_records
from bridge.homeserver_client import HomeserverError
from bridge.media import MediaProblem, publish_matrix_media
from bridge.notes import MEDIA_MSGTYPES, SHARE_CONVERTERS, SHARE_VERSION, event_kind_of, repost_kind, repost_v1
from bridge.publishing import NotifyTarget
from bridge.users import bot_mxid, is_other_bot

logger = logging.getLogger(__name__)

RELATES_TO_FIELD = "org.matrix.msc4501.social.relates_to"
REPOST_REL_TYPE = "org.matrix.msc4501.social.repost"
PER_MESSAGE_PROFILE_FIELD = "com.beeper.per_message_profile"


def repost_relation(event: dict[str, Any]) -> dict[str, Any] | None:
    """The MSC4501 repost relation a message carries, if any."""
    if event.get("type") != "m.room.message":
        return None
    relation = (event.get("content") or {}).get(RELATES_TO_FIELD)
    if not isinstance(relation, dict) or relation.get("rel_type") != REPOST_REL_TYPE:
        return None
    if not isinstance(relation.get("event_id"), str) or not isinstance(relation.get("room_id"), str):
        return None
    return relation


async def maybe_publish_share(request: Request, event: dict[str, Any]) -> bool:
    relation = repost_relation(event)
    if relation is None:
        return False
    app = request.app
    config = app.state.config
    repository = app.state.repository
    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    content = event.get("content") or {}
    if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace" or "m.new_content" in content:
        return True  # an edit: republished by profile_posts.maybe_handle_edit, if it's of a published repost
    owner_id = await repository.get_id_for_profile_room(room_id)
    if owner_id is None:
        return is_other_bot(config, sender)  # another bridge's card elsewhere: not ours
    from bridge import profile_posters, shadow_ids

    if not await profile_posters.posts_as(app, owner_id, sender):
        if not is_other_bot(config, sender):
            return False
        # Another bridge's card: only for a repost by the room's owner (or
        # one of its allowed posters).
        shown_as = (content.get(PER_MESSAGE_PROFILE_FIELD) or {}).get("id")
        if shown_as is not None and not await profile_posters.posts_as(app, owner_id, shown_as):
            return True

    if not await shadow_ids.may_post_from_profile_room(app, owner_id) or not await shadow_ids.still_allowed(
        app, owner_id, room_id
    ):
        return True  # a third party's parked room: stays in Matrix
    original_event = relation["event_id"]
    original_room = relation["room_id"]
    record = msc4501_records.classify(content)
    nostr_row = await repository.get_event_by_matrix_event(original_event)
    if nostr_row is not None:
        if record.kind == "quote":
            await _quote_nostr_post(app, owner_id, event, nostr_row)
        elif not is_other_bot(config, sender):
            await _repost_nostr_post(app, owner_id, event, nostr_row)
        return True
    try:
        original = await app.state.homeserver.get_event(original_room, original_event, as_user_id=bot_mxid(config))
    except HomeserverError:
        original = None
    if not original or not original.get("content"):
        logger.info("Repost %s: can't read the original %s", event.get("event_id"), original_event)
        return True
    original_content = original.get("content") or {}
    if await profile_posters.posts_as(app, owner_id, original.get("sender", "")) and not original_content.get(
        "external_url"
    ):
        return True  # reposting your own Matrix message: it's already yours
    recipe: dict[str, Any] = {
        "kind": "share",
        "v": SHARE_VERSION,
        "room_id": room_id,
        "event_id": event.get("event_id", ""),
        "original_room": original_room,
        "original_event": original_event,
        "author": await _author_name(app, relation, original),
        "media": None,
    }
    if original_content.get("msgtype") in MEDIA_MSGTYPES:
        recipe["media"] = await _media_of(app, owner_id, original_content, event)
    await _publish_share(app, owner_id, event, original, recipe, record)
    return True


async def _media_of(app: FastAPI, author, content: dict[str, Any], event: dict[str, Any]) -> dict[str, Any] | None:
    try:
        content = await converted_video.with_known_copy(app, content)
        media = await publish_matrix_media(app, content, domains.http_base(app.state.config, author.name))
    except MediaProblem as exc:
        logger.info("Repost %s: leaving the media out (%s)", event.get("event_id"), exc)
        return None
    return {
        "url": media.url, "m": media.mime_type, "x": media.sha256, "size": media.size,
        "dim": f"{media.width}x{media.height}" if media.width and media.height else None,
    }


async def _publish_share(app: FastAPI, author, event: dict[str, Any], original: dict[str, Any],
                         recipe: dict[str, Any], record: msc4501_records.Record):
    if record.kind == "quote" and record.own_media:
        # A quote's own media: what the quoter attached.
        own = await _media_of(app, author, event.get("content") or {}, event)
        if own is not None:
            recipe["own_media"] = own
    text, tags = SHARE_CONVERTERS[recipe["v"]](event, original, recipe)
    return await _publish(app, author, event, recipe, text, tags)


async def republish_share(app: FastAPI, author, edited: dict[str, Any], source: dict[str, Any], *, edit: str):
    """An edited quote of a post that isn't on Nostr, as a new share made
    from ``edited`` (the edit's view, ``notes.edited_view``)."""
    try:
        original = await app.state.homeserver.get_event(source["original_room"], source["original_event"],
                                                        as_user_id=bot_mxid(app.state.config))
    except HomeserverError:
        original = None
    if not original or not original.get("content"):
        return None
    recipe: dict[str, Any] = {
        "kind": "share", "v": SHARE_VERSION, "room_id": source["room_id"], "event_id": source["event_id"],
        "original_room": source["original_room"], "original_event": source["original_event"],
        "author": source.get("author") or "", "media": source.get("media"), "edit": edit,
    }
    record = msc4501_records.classify(edited.get("content") or {})
    return await _publish_share(app, author, edited, original, recipe, record)


async def _quote_nostr_post(app: FastAPI, author, event: dict[str, Any], quoted) -> None:
    """A quote-post of a Nostr post: a note with the quoter's words and media
    and a q tag (``profile_posts._publish_post``). The 🔁 reaction that comes
    with it then reposts nothing."""
    from bridge.profile_posts import _publish_post

    sender = event.get("sender", "")
    event_id = event.get("event_id", "")
    async with msc4501_records.repost_slot(sender, quoted.id):
        row = await _publish_post(app, event, author, None)
        if row is not None:
            await msc4501_records.take_repost(app, sender, quoted.id, event_id)


async def _repost_nostr_post(app: FastAPI, author, event: dict[str, Any], target) -> None:
    """A plain repost of a Nostr post: a kind 6/16 repost, unless the
    🔁 reaction that comes with it reposted it already (the record is then
    only the Matrix side of that)."""
    from bridge.interactions import _sign_and_store, extra_relays_for, notify_local_author, reposted_original

    target = await reposted_original(app, target) or target
    sender = event.get("sender", "")
    event_id = event.get("event_id", "")
    room_id = event.get("room_id", "")
    async with msc4501_records.repost_slot(sender, target.id):
        if await msc4501_records.repost_taken(app, sender, target.id):
            return
        recipe = {
            "kind": "repost", "v": 1, "room_id": room_id, "event_id": event_id, "target": target.id,
            "target_pubkey": target.pubkey, "target_kind": target.kind,
            "relay_hint": domains.relay_url(app.state.config, author.name),
        }
        content, tags = repost_v1(event, recipe)
        row = await _sign_and_store(
            app, author, kind=repost_kind(recipe), content=content, tags=tags,
            created_at=int(event.get("origin_server_ts", 0)) // 1000, recipe=recipe, room_id=room_id,
            matrix_event_id=event_id, extra_relays=await extra_relays_for(app, [target.pubkey]),
            notify_target=NotifyTarget(room_id, event_id, "this repost"),
        )
        if row is None:
            return
        await msc4501_records.take_repost(app, sender, target.id, event_id)
    logger.info("Published repost %s from %s as %s", row.id, event_id, author.name)
    await notify_local_author(app, author, target, "repost")


async def _author_name(app: FastAPI, relation: dict[str, Any], original: dict[str, Any]) -> str:
    name = relation.get("displayname")
    if isinstance(name, str) and name.strip():
        return name.strip()
    sender = original.get("sender", "")
    try:
        profile = await app.state.homeserver.get_profile(sender)
    except HomeserverError:
        profile = {}
    name = (profile or {}).get("displayname")
    return name.strip() if isinstance(name, str) and name.strip() else sender


async def _publish(app: FastAPI, author, event: dict[str, Any], recipe: dict[str, Any], text: str,
                   tags: list[list[str]]):
    from bridge.profile_posts import _store_and_send

    if not text:
        return None
    room_id = event.get("room_id", "")
    event_id = event.get("event_id", "")
    row = await _store_and_send(
        app, author, kind=event_kind_of(recipe), content=text, tags=tags,
        created_at=int(event.get("origin_server_ts", 0)) // 1000, recipe=recipe, room_id=room_id,
        matrix_event_id=event_id, notify=NotifyTarget(room_id, event_id, "this repost"),
    )
    if row is not None:
        logger.info("Published repost %s from %s as %s", row.id, event_id, author.name)
    return row
