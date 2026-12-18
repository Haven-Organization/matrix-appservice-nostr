"""The widget's post buttons: reply, repost, quote, like and react, as in
matrix-appservice-activitypub.

What the user can send in Matrix themselves, the widget sends through the
widget API as them, and the bridge publishes it as it does any of their
events: a 👍 or emoji reaction in a room they're in (``bridge.interactions``),
a thread reply there (``bridge.profile_posts``), a repost or quote record in
a room of theirs (``bridge.shares``). These routes do the rest. A post is
named by its Nostr event id (``uri``, as the page's post cards have it),
with its ``nevent`` (relay hints and author) to find one the bridge hasn't
seen.

- ``POST /widget/api/post/mine`` ``{uris}``: per post, what the user's IDs
  already did to it (``like``, ``repost``: null or ``{events}``, the Matrix
  events (``{room_id, event_id}``) to redact to undo it; ``reactions``:
  ``[{key, events}]``), ``reacts`` (always true: Nostr takes emoji
  reactions) and, for one in Matrix, where (``room_id``, ``event_id``) and
  whether they are in that room (``member``).
- ``POST /widget/api/post/prepare`` ``{uri, purpose, nevent?}``: makes sure
  the post is in Matrix, importing it if need be (``importing.import_post``,
  which invites nobody), and says where, with its event (for a record of
  it) and the user's Profile Room. ``purpose`` "reply" may import with any
  ID (a shadow one made if need be); "repost" and "quote" need a Profile
  Room, as importing does (``importing.may_import``).
- ``POST /widget/api/post/react`` ``{uri, key, shortcode?, undo?, nevent?}``:
  a kind 7 reaction straight to Nostr, signed by the user's Active ID, for a
  post they won't react to in Matrix. Kept in the relay index with no
  Matrix event behind it (an ``inline`` source), so ``mine`` knows of it;
  undone by a kind 5 deletion, kept the same way.
- ``POST /widget/api/post/reply`` ``{uri, content, nevent?}`` (``content``
  may carry one uploaded file as ``media``): a reply where
  the user isn't in the post's room. The bot sends it in the post's thread
  with an MSC4144 per-message profile naming the user, and it is published
  as their ID's, as if they had sent it.
- ``POST /widget/api/post/own`` ``{uri}`` or ``{room_id, event_id}``: one
  of the user's own posts in Matrix, to edit or delete: who sent it
  (``by``: "user", which the user's client changes itself, or "bridge", a
  reply the bot sent for them) and its words as they stand. ``mine`` says
  of such a post ``own``, the same "user" or "bridge".
- ``POST /widget/api/post/edit`` ``{uri | room_id + event_id, content}``
  and ``POST /widget/api/post/delete`` (same, without content): a reply
  the bot sent for the user, edited or redacted, and Nostr told as for the
  user's own edits and redactions (``bridge.profile_posts``: an edit is a
  deletion of the old note and a new one, a redaction a deletion). Haven
  calls these too, signed in the way the widget is (``/widget/api/session``).

No table of its own: everything is a row of the relay index.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from bridge import domains, ids, shadow_ids
from bridge.event_sources import inline_source
from bridge.homeserver_client import HomeserverError
from bridge.msc4501 import PER_MESSAGE_PROFILE_FIELD
from bridge.nostr import nip19
from bridge.notes import LIKE_KEYS, reaction_v1
from bridge.repository import EventRow, NostrId
from bridge.users import bot_mxid
from bridge.widget import _body, _session_user
from bridge.widget_answers import AnsweringRoute

logger = logging.getLogger(__name__)

router = APIRouter(route_class=AnsweringRoute)

_NO_STORE = {"Cache-Control": "no-store"}
_MAX_URIS = 100
_MAX_BODY = 20000
_PURPOSES = ("reply", "repost", "quote")
_HEX_ID = re.compile(r"^[0-9a-f]{64}$")
_REACTION_KIND = 7
_DELETION_KIND = 5
_REPOST_KINDS = (6, 16)


def _uri(body: dict[str, Any]) -> str:
    uri = body.get("uri")
    if not isinstance(uri, str) or not _HEX_ID.match(uri):
        raise HTTPException(400, "uri must be the post's event id.")
    return uri


def _pointer(body: dict[str, Any], uri: str) -> nip19.EventPointer:
    """Where to look for the post: its nevent's relays and author, if the
    page sent one for this same post."""
    from bridge.importing import ImportProblem, parse_post_reference

    nevent = body.get("nevent")
    if isinstance(nevent, str) and len(nevent) < 2000:
        try:
            reference = parse_post_reference(nevent)
        except ImportProblem:
            reference = None
        if isinstance(reference, nip19.EventPointer) and reference.id == uri:
            return reference
    return nip19.EventPointer(uri)


async def _in_matrix(app: Any, uri: str) -> EventRow | None:
    row = await app.state.repository.get_event(uri)
    return row if row is not None and row.room_id and row.matrix_event_id else None


async def _acting(app: Any, user: str) -> NostrId:
    """The ID the user acts as (their Active one), minting a shadow one if
    they have none and may."""
    resolution = await shadow_ids.ensure_shadow_id(app, user, "")
    nostr_id = resolution.nostr_id
    if nostr_id is None or not await shadow_ids.still_allowed(app, nostr_id, ""):
        raise HTTPException(403, "You don't have a Nostr ID on this bridge.")
    return nostr_id


async def profile_room(app: Any, user: str) -> str | None:
    """Where the user's reposts go: their Active ID's Profile Room, if it
    has a working one (``bridge.shares`` publishes the records there)."""
    active = await ids.active_id(app, user)
    if active is None or not active.profile_room_id or await shadow_ids.effective_tier(app, active) != "full":
        return None
    return active.profile_room_id


async def _is_member(app: Any, user: str, room_id: str) -> bool:
    try:
        member = await app.state.homeserver.get_room_state(
            room_id, "m.room.member", user, as_user_id=bot_mxid(app.state.config)
        )
    except HomeserverError:
        return False
    return (member or {}).get("membership") == "join"


def _target_of(row: EventRow) -> str | None:
    """What a reaction (its last e tag) or repost (its first) is on."""
    targets = [value for name, value in row.tags if name == "e"]
    if not targets:
        return None
    return targets[-1] if row.kind == _REACTION_KIND else targets[0]


def _is_like(key: str) -> bool:
    return key.startswith(LIKE_KEYS)


async def _reaction_key(app: Any, row: EventRow) -> str | None:
    """The emoji of one of the user's reactions as the page names it: the
    Matrix reaction's key when there is one, else what the row was made
    with (the key kept beside an inline source, or its content)."""
    if row.room_id and row.matrix_event_id:
        try:
            event = await app.state.homeserver.get_event(
                row.room_id, row.matrix_event_id, as_user_id=bot_mxid(app.state.config)
            )
        except HomeserverError:
            event = None
        relation = ((event or {}).get("content") or {}).get("m.relates_to") or {}
        if (event or {}).get("type") == "m.reaction" and isinstance(relation.get("key"), str):
            return relation["key"]
    try:
        source = json.loads(row.source)
    except ValueError:
        return None
    if isinstance(source.get("matrix_key"), str):
        return source["matrix_key"]
    content = source.get("content") if source.get("kind") == "inline" else None
    if not isinstance(content, str):
        return None
    return "👍" if content in ("", "+") else content


def _events_of(row: EventRow) -> list[dict[str, str]]:
    """The Matrix event whose redaction undoes ``row``. The bridge then
    redacts the rest (a repost's card and 🔁) itself. None for one sent
    without Matrix, which /post/react undoes."""
    if row.room_id and row.matrix_event_id:
        return [{"room_id": row.room_id, "event_id": row.matrix_event_id}]
    return []


async def _mine(app: Any, user: str, uris: list[str]) -> list[EventRow]:
    """The user's IDs' reactions and reposts of the posts ``uris``."""
    pubkeys = [i.pubkey for i in await app.state.repository.list_ids_for_user(user)]
    if not pubkeys or not uris:
        return []
    return await app.state.repository.query_events(
        {"authors": pubkeys, "kinds": [_REACTION_KIND, *_REPOST_KINDS], "#e": uris},
        limit=2000, now=int(time.time()),
    )


@router.post("/widget/api/post/mine")
async def post_mine(request: Request) -> JSONResponse:
    body = await _body(request)
    user = _session_user(request)
    uris = body.get("uris")
    if not isinstance(uris, list) or len(uris) > _MAX_URIS or not all(isinstance(u, str) for u in uris):
        raise HTTPException(400, "uris must be a list of posts.")
    uris = [u for u in dict.fromkeys(uris) if _HEX_ID.match(u)]
    app = request.app
    posts: dict[str, dict[str, Any]] = {
        uri: {"like": None, "repost": None, "reactions": [], "reacts": True} for uri in uris
    }
    for row in await _mine(app, user, uris):
        mine = posts.get(_target_of(row) or "")
        if mine is None:
            continue
        events = _events_of(row)
        if row.kind in _REPOST_KINDS:
            mine["repost"] = {"events": events}
            continue
        key = await _reaction_key(app, row)
        if not key or key == "-":
            continue
        if _is_like(key):
            mine["like"] = {"events": events}
        elif not any(r["key"] == key for r in mine["reactions"]):
            mine["reactions"].append({"key": key, "events": events})
    rooms: dict[str, bool] = {}
    pubkeys = await _own_pubkeys(app, user)
    for uri in uris:
        row = await _in_matrix(app, uri)
        if row is None:
            continue
        if row.room_id not in rooms:
            rooms[row.room_id] = await _is_member(app, user, row.room_id)
        posts[uri].update(room_id=row.room_id, event_id=row.matrix_event_id, member=rooms[row.room_id])
        if row.pubkey in pubkeys:
            try:
                event = await app.state.homeserver.get_event(row.room_id, row.matrix_event_id,
                                                             as_user_id=bot_mxid(app.state.config))
            except HomeserverError:
                continue
            by = _sent_as(app, user, event, row)
            if by:
                posts[uri]["own"] = by
    return JSONResponse({"posts": posts}, headers=_NO_STORE)


async def _import(app: Any, uri: str, body: dict[str, Any]) -> EventRow:
    """Brings the post into Matrix, as "[import" does but without inviting
    anyone (the user acts on it from the widget), and returns its row."""
    from bridge.importing import ImportProblem, fetch_post, import_post

    try:
        raw = await fetch_post(app, _pointer(body, uri))
        return await import_post(app, raw)
    except ImportProblem as exc:
        raise HTTPException(502, str(exc)) from exc
    except HomeserverError as exc:
        raise HTTPException(502, "The homeserver rejected that action. Try again.") from exc


@router.post("/widget/api/post/prepare")
async def post_prepare(request: Request) -> JSONResponse:
    from bridge.importing import import_needs_profile, may_import
    from bridge.inbound import _thread_root_of

    body = await _body(request)
    user = _session_user(request)
    uri = _uri(body)
    purpose = body.get("purpose")
    if purpose not in _PURPOSES:
        raise HTTPException(400, "purpose must be reply, repost or quote.")
    app = request.app
    row = await _in_matrix(app, uri)
    if row is None:
        if purpose == "reply":
            await _acting(app, user)
        elif not await may_import(app, user):
            raise HTTPException(403, import_needs_profile(app))
        row = await _import(app, uri, body)
    config = app.state.config
    bot = bot_mxid(config)
    homeserver = app.state.homeserver
    try:
        event = await homeserver.get_event(row.room_id, row.matrix_event_id, as_user_id=bot)
    except HomeserverError as exc:
        raise HTTPException(502, "Couldn't read that post from Matrix.") from exc
    event = event or {}
    content = event.get("content") if isinstance(event.get("content"), dict) else {}
    sender = event.get("sender", "")
    profile = content.get(PER_MESSAGE_PROFILE_FIELD)
    displayname = profile.get("displayname") if isinstance(profile, dict) else None
    if not displayname:
        try:
            displayname = ((await homeserver.get_room_state(row.room_id, "m.room.member", sender, as_user_id=bot))
                           or {}).get("displayname")
        except HomeserverError:
            displayname = None
    return JSONResponse({
        "room_id": row.room_id,
        "event_id": row.matrix_event_id,
        "thread_root": await _thread_root_of(app, row.room_id, row.matrix_event_id),
        "member": await _is_member(app, user, row.room_id),
        # The post in Matrix, for a repost or quote record of it.
        "sender": sender,
        "displayname": displayname if isinstance(displayname, str) else "",
        "content": content,
        "via": [config.homeserver.server_name],
        # Where the user's reposts go: their Active ID's Profile Room.
        "profile_room": await profile_room(app, user),
    }, headers=_NO_STORE)


async def _target(app: Any, uri: str, body: dict[str, Any]) -> dict[str, Any]:
    """The post as Nostr has it (its pubkey and kind, for the reaction's
    tags): from the index, else from relays."""
    from bridge.inbound import fetch_event

    pointer = _pointer(body, uri)
    raw = await fetch_event(app, uri, hints=list(pointer.relays), author=pointer.author)
    if raw is None or not isinstance(raw.get("pubkey"), str):
        raise HTTPException(502, "Couldn't find that post on any relay.")
    return raw


async def _sign_and_keep(app: Any, author: NostrId, *, kind: int, content: str, tags: list[list[str]],
                         extra: dict[str, Any] | None = None, extra_relays: list[str] | None = None) -> EventRow:
    """Signs an event no Matrix event stands behind, keeps it in the index
    as signed (an inline source, with ``extra`` beside it for the bridge's
    own use) and publishes it."""
    from bridge.inbound import index_tags
    from bridge.publishing import publish_in_background

    event = await app.state.signer.sign(author.pubkey, kind=kind, content=content, created_at=int(time.time()), tags=tags)
    if event is None:
        reason = app.state.signer.last_error.pop(author.pubkey, "the bridge doesn't hold this ID's key")
        raise HTTPException(502, f"That wasn't sent to Nostr: {reason}")
    signed_tags = [list(tag) for tag in event.tags]
    row = EventRow(
        id=event.id, pubkey=event.pubkey, kind=kind, created_at=event.created_at, sig=event.sig,
        source=json.dumps({**inline_source(kind, signed_tags, event.content), **(extra or {})},
                          ensure_ascii=False, separators=(",", ":")),
        tags=index_tags(signed_tags),
    )
    await app.state.repository.put_event(row)
    publish_in_background(app, event, extra_relays=extra_relays)
    return row


_REMOTE_EMOJI_URL_MAX = 1000
_SHORTCODE_RE = re.compile(r"^:[A-Za-z0-9_-]{1,100}:$")


async def _emoji(app: Any, author: NostrId, key: str, shortcode: Any) -> dict[str, str] | None:
    """A custom emoji (an mxc:// key and its shortcode) as NIP-30 has it,
    its image made public, as a Matrix reaction's is."""
    from bridge.media import EMOJI_IMAGE_MAX_BYTES, publish_matrix_image

    if key.startswith("https://"):
        # Another app's custom emoji, by its own image (a reaction under the
        # post): sent as that emoji, never fetched.
        if len(key) > _REMOTE_EMOJI_URL_MAX or not isinstance(shortcode, str) or not _SHORTCODE_RE.match(shortcode):
            raise HTTPException(400, "That emoji can't be sent.")
        return {"shortcode": shortcode.strip(":"), "url": key}
    if not key.startswith("mxc://"):
        return None
    if not isinstance(shortcode, str) or not shortcode.strip(":"):
        raise HTTPException(400, "A custom emoji needs its shortcode.")
    published = await publish_matrix_image(app, key, max_bytes=EMOJI_IMAGE_MAX_BYTES,
                                           base=domains.http_base(app.state.config, author.name))
    if published is None:
        raise HTTPException(502, "That emoji's image couldn't be sent to Nostr.")
    return {"shortcode": re.sub(r"[^a-zA-Z0-9_-]", "", shortcode.strip(":")) or "emoji", "url": published.url}


@router.post("/widget/api/post/react")
async def post_react(request: Request) -> JSONResponse:
    from bridge.interactions import REPOST_KEY, extra_relays_for, notify_local_author
    from bridge.post_counts import refresh_counts

    body = await _body(request)
    user = _session_user(request)
    uri = _uri(body)
    key = body.get("key")
    if (not isinstance(key, str) or not key or key == REPOST_KEY
            or len(key) > (_REMOTE_EMOJI_URL_MAX if key.startswith("https://") else 300)):
        raise HTTPException(400, "key must be an emoji.")
    undo = bool(body.get("undo"))
    like = _is_like(key)
    app = request.app
    repository = app.state.repository
    actor = await _acting(app, user)

    mine = []
    for row in await _mine(app, user, [uri]):
        if row.kind != _REACTION_KIND or row.matrix_event_id or _target_of(row) != uri:
            continue
        found = await _reaction_key(app, row) or ""
        if (_is_like(found) if like else found == key):
            mine.append(row)
    if undo:
        for row in mine:
            author = await repository.get_id_by_pubkey(row.pubkey)
            if author is None:
                continue
            await _sign_and_keep(app, author, kind=_DELETION_KIND, content="",
                                 tags=[["e", row.id], ["k", str(_REACTION_KIND)]])
            await repository.delete_event(row.id)
        refresh_counts(app, uri)
        return JSONResponse({"ok": True})
    if mine:
        return JSONResponse({"ok": True})

    raw = await _target(app, uri, body)
    emoji = await _emoji(app, actor, key, body.get("shortcode"))
    recipe = {
        "target": uri, "target_pubkey": raw["pubkey"], "target_kind": int(raw.get("kind", 1)),
        "relay_hint": domains.relay_url(app.state.config, actor.name), "emoji": emoji,
    }
    # The same tags and content a Matrix reaction with this key makes.
    content, tags = reaction_v1({"content": {"m.relates_to": {"key": key}}}, recipe)
    await _sign_and_keep(app, actor, kind=_REACTION_KIND, content=content, tags=tags,
                         extra={"matrix_key": key}, extra_relays=await extra_relays_for(app, [raw["pubkey"]]))
    target = await _in_matrix(app, uri)
    if target is not None:
        await notify_local_author(app, actor, target, "like", reaction=None if content == "+" else content)
    refresh_counts(app, uri)
    return JSONResponse({"ok": True})


_MEDIA_MSGTYPES = {"m.image", "m.video", "m.audio"}


def _reply_media(media: Any) -> dict[str, Any] | None:
    """The file the composer attached (uploaded by the user's client): its
    msgtype, mxc and info, or None. Only what an outgoing post can carry."""
    if not isinstance(media, dict):
        return None
    msgtype, url = media.get("msgtype"), media.get("url")
    if msgtype not in _MEDIA_MSGTYPES or not isinstance(url, str) or not url.startswith("mxc://") or len(url) > 255:
        raise HTTPException(400, "That attachment can't be sent.")
    out: dict[str, Any] = {"msgtype": msgtype, "url": url}
    name = media.get("filename")
    if isinstance(name, str) and name.strip():
        out["filename"] = name.strip()[:255]
    info = media.get("info")
    if isinstance(info, dict):
        kept = {k: info[k] for k in ("mimetype", "size", "w", "h", "duration")
                if isinstance(info.get(k), (str, int)) and not isinstance(info.get(k), bool)}
        if kept:
            out["info"] = kept
    return out


def _reply_content(body: dict[str, Any]) -> dict[str, Any]:
    """The reply as the widget's composer made it: body and, optionally,
    formatted_body and one attached file, its caption the body (MSC2530),
    which goes out as the note's media. The relation and profile are the
    bridge's."""
    content = body.get("content")
    if not isinstance(content, dict):
        raise HTTPException(400, "content is required.")
    media = _reply_media(content.get("media"))
    text = content.get("body")
    if not isinstance(text, str) or len(text) > _MAX_BODY or not (text.strip() or media):
        raise HTTPException(400, "Write something first.")
    if media:
        out: dict[str, Any] = dict(media)
        out.setdefault("filename", "attachment")
        if not text.strip():
            # No caption: the body is the file's name (media_caption).
            out["body"] = out["filename"]
            text = ""
        else:
            out["body"] = text
    else:
        out = {"msgtype": "m.text", "body": text}
    formatted = content.get("formatted_body")
    if text and isinstance(formatted, str) and formatted and len(formatted) <= _MAX_BODY * 4:
        out["format"] = "org.matrix.custom.html"
        out["formatted_body"] = formatted
    mentions = content.get("m.mentions")
    users = mentions.get("user_ids") if isinstance(mentions, dict) else None
    out["m.mentions"] = {"user_ids": [u for u in users if isinstance(u, str)][:50]} if isinstance(users, list) else {}
    return out


@router.post("/widget/api/post/reply")
async def post_reply(request: Request) -> JSONResponse:
    from bridge.inbound import _per_message_profile, _thread_root_of
    from bridge.profile_posts import publish_reply_for

    body = await _body(request)
    user = _session_user(request)
    uri = _uri(body)
    content = _reply_content(body)
    app = request.app
    actor = await _acting(app, user)
    parent = await _in_matrix(app, uri) or await _import(app, uri, body)
    content["m.relates_to"] = {
        "rel_type": "m.thread",
        "event_id": await _thread_root_of(app, parent.room_id, parent.matrix_event_id),
        "is_falling_back": False,
        "m.in_reply_to": {"event_id": parent.matrix_event_id},
    }
    if app.state.config.bridge.msc4144_per_message_profiles:
        content[PER_MESSAGE_PROFILE_FIELD] = await _per_message_profile(app, actor)
    bot = bot_mxid(app.state.config)
    try:
        event_id = await app.state.homeserver.send_message_event(parent.room_id, content, as_user_id=bot)
        event = await app.state.homeserver.get_event(parent.room_id, event_id, as_user_id=bot)
    except HomeserverError as exc:
        raise HTTPException(502, "Couldn't post the reply in Matrix.") from exc
    # Published as the user's own: the bot only carried it into the room.
    await publish_reply_for(app, {
        "type": "m.room.message", "room_id": parent.room_id, "event_id": event_id, "content": content,
        "origin_server_ts": (event or {}).get("origin_server_ts") or int(time.time() * 1000),
    }, user)
    return JSONResponse({"room_id": parent.room_id, "event_id": event_id})


# The user's own posts: edit and delete.

# What the bridge made from a Matrix message of the user's, which an edit
# or redaction of it changes on Nostr (``profile_posts.maybe_handle_edit``).
_OWN_SOURCES = ("note", "comment", "file", "share")
# What the bot sends for the user (post/reply): a note or a comment.
_CARRIED_SOURCES = ("note", "comment")


async def _own_pubkeys(app: Any, user: str) -> set[str]:
    return {i.pubkey for i in await app.state.repository.list_ids_for_user(user)}


def _sent_as(app: Any, user: str, event: dict[str, Any] | None, row: EventRow) -> str | None:
    """"user" for the user's own event, "bridge" for a reply the bot sent
    for them (their MSC4144 profile on it), else None. Only for what the
    bridge published from that event (not, say, a post made in another
    Nostr app that the bot shows with their profile)."""
    from bridge.notes import is_redacted
    from bridge.users import is_bot

    if not event or is_redacted(event):
        return None
    try:
        kind = json.loads(row.source).get("kind")
    except ValueError:
        return None
    if event.get("sender") == user and kind in _OWN_SOURCES:
        return "user"
    profile = (event.get("content") or {}).get(PER_MESSAGE_PROFILE_FIELD)
    if (is_bot(app.state.config, event.get("sender", "")) and kind in _CARRIED_SOURCES
            and isinstance(profile, dict) and profile.get("id") == user):
        return "bridge"
    return None


async def _own_post(app: Any, user: str, body: dict[str, Any]) -> tuple[EventRow, dict[str, Any], str]:
    """The user's post the request names, its Matrix event and who sent it.
    By its Matrix event when the request names one: a post edited on Nostr
    is a new event there, but the same one in Matrix."""
    repository = app.state.repository
    event_id = body.get("event_id")
    if event_id is not None:
        room_id = body.get("room_id")
        if not isinstance(room_id, str) or not isinstance(event_id, str) or not event_id.startswith("$"):
            raise HTTPException(400, "Name the post by uri, or by room_id and event_id.")
        row = await repository.get_event_by_matrix_event(event_id, include_copies=False)
        if row is not None and (row.room_id != room_id or row.matrix_event_id != event_id):
            row = None
    else:
        row = await repository.get_event(_uri(body))
    if row is None or not row.room_id or not row.matrix_event_id or row.pubkey not in await _own_pubkeys(app, user):
        raise HTTPException(404, "That isn't one of your posts.")
    try:
        event = await app.state.homeserver.get_event(row.room_id, row.matrix_event_id, as_user_id=bot_mxid(app.state.config))
    except HomeserverError as exc:
        raise HTTPException(502, "Couldn't read that post from Matrix.") from exc
    if event is None:
        raise HTTPException(404, "That post is gone from Matrix.")
    by = _sent_as(app, user, event, row)
    if by is None:
        raise HTTPException(403, "That post can't be changed from here.")
    return row, event, by


async def _current_content(app: Any, row: EventRow, event: dict[str, Any]) -> dict[str, Any]:
    """The post's content as it stands: its latest edit's, if any."""
    content = event.get("content") or {}
    try:
        edits = (await app.state.homeserver.get_relations(
            row.room_id, row.matrix_event_id, "m.replace", as_user_id=bot_mxid(app.state.config)
        )).get("chunk") or []
    except HomeserverError:
        edits = []
    edits = [e for e in edits if e.get("sender") == event.get("sender")
             and isinstance((e.get("content") or {}).get("m.new_content"), dict)]
    if edits:
        latest = max(edits, key=lambda e: e.get("origin_server_ts") or 0)
        content = latest["content"]["m.new_content"]
    return content


@router.post("/widget/api/post/own")
async def post_own(request: Request) -> JSONResponse:
    body = await _body(request)
    user = _session_user(request)
    app = request.app
    row, event, by = await _own_post(app, user, body)
    content = await _current_content(app, row, event)
    media = ({k: content[k] for k in ("msgtype", "url", "info", "filename") if k in content}
             if content.get("msgtype") in _MEDIA_MSGTYPES else None)
    text = content.get("body") if isinstance(content.get("body"), str) else ""
    if media and not (isinstance(content.get("filename"), str) and content["filename"] != text):
        text = ""  # no caption: the body is the file's name
    # A quote or repost record (MSC4501) is edited from an MSC4501 client;
    # the words of a plain message or a reply, here.
    editable = content.get("msgtype") in ("m.text", "m.notice", *_MEDIA_MSGTYPES) and not any(
        k.startswith("org.matrix.msc4501.") for k in (event.get("content") or {})
    )
    out: dict[str, Any] = {
        "room_id": row.room_id, "event_id": row.matrix_event_id, "uri": row.id, "by": by, "body": text,
        "media": media, "editable": editable,
    }
    if text and content.get("format") == "org.matrix.custom.html" and isinstance(content.get("formatted_body"), str):
        out["formatted_body"] = content["formatted_body"]
    return JSONResponse(out, headers=_NO_STORE)


def _bridge_sent(by: str) -> None:
    if by != "bridge":
        raise HTTPException(409, "You sent this one yourself: change it in Matrix.")


@router.post("/widget/api/post/edit")
async def post_edit(request: Request) -> JSONResponse:
    from bridge.profile_posts import maybe_handle_edit

    body = await _body(request)
    user = _session_user(request)
    app = request.app
    row, event, by = await _own_post(app, user, body)
    _bridge_sent(by)
    content = body.get("content")
    if isinstance(content, dict) and isinstance(content.get("media"), dict):
        raise HTTPException(400, "An edit can't change the attachment.")
    current = await _current_content(app, row, event)
    words = content.get("body") if isinstance(content, dict) else None
    edited = _reply_content(body) if isinstance(words, str) and words.strip() else None
    if current.get("msgtype") in _MEDIA_MSGTYPES:
        new_content: dict[str, Any] = {k: current[k] for k in ("msgtype", "url", "info", "filename") if k in current}
        new_content.setdefault("filename", "attachment")
        new_content["body"] = edited["body"] if edited else new_content["filename"]
        for key in ("format", "formatted_body"):
            if edited and key in edited:
                new_content[key] = edited[key]
        new_content["m.mentions"] = (edited or {}).get("m.mentions", {})
    elif edited is None:
        raise HTTPException(400, "Write something first.")
    else:
        new_content = edited
    profile = (event.get("content") or {}).get(PER_MESSAGE_PROFILE_FIELD)
    if isinstance(profile, dict):
        new_content[PER_MESSAGE_PROFILE_FIELD] = profile
    fallback: dict[str, Any] = {k: v for k, v in new_content.items() if k != "m.mentions"}
    fallback["body"] = "* " + new_content["body"]
    if "formatted_body" in new_content:
        fallback["formatted_body"] = "* " + new_content["formatted_body"]
    fallback["m.new_content"] = new_content
    fallback["m.relates_to"] = {"rel_type": "m.replace", "event_id": row.matrix_event_id}
    fallback["m.mentions"] = new_content.get("m.mentions", {})
    bot = bot_mxid(app.state.config)
    try:
        edit_id = await app.state.homeserver.send_message_event(row.room_id, fallback, as_user_id=bot)
        sent = await app.state.homeserver.get_event(row.room_id, edit_id, as_user_id=bot)
    except HomeserverError as exc:
        raise HTTPException(502, "Couldn't edit the reply in Matrix.") from exc
    # Published as the user's own edit: the bot only carried it.
    await maybe_handle_edit(request, {
        "type": "m.room.message", "sender": user, "room_id": row.room_id, "event_id": edit_id, "content": fallback,
        "origin_server_ts": (sent or {}).get("origin_server_ts") or int(time.time() * 1000),
    }, carried_by_bot=True)
    return JSONResponse({"room_id": row.room_id, "event_id": edit_id})


@router.post("/widget/api/post/delete")
async def post_delete(request: Request) -> JSONResponse:
    from bridge.profile_posts import maybe_handle_redaction

    body = await _body(request)
    user = _session_user(request)
    app = request.app
    row, _event, by = await _own_post(app, user, body)
    _bridge_sent(by)
    # Redacted first: the deletion on Nostr is rebuilt from the redaction,
    # as any is. Then Nostr is told as for the user's own redaction. The
    # bot's redaction, coming back from the homeserver, finds the note
    # already gone (or, if it comes first, deletes it the same way).
    try:
        redaction = await app.state.homeserver.redact_event(row.room_id, row.matrix_event_id, as_user_id=bot_mxid(app.state.config))
    except HomeserverError as exc:
        raise HTTPException(502, "Couldn't remove it from Matrix.") from exc
    await maybe_handle_redaction(request, {
        "type": "m.room.redaction", "sender": user, "room_id": row.room_id, "event_id": redaction or "",
        "redacts": row.matrix_event_id, "content": {}, "origin_server_ts": int(time.time() * 1000),
    })
    return JSONResponse({"ok": True})
