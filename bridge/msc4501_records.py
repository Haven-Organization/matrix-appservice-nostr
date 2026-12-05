"""What an MSC4501 record in a Profile Room is: a plain repost, a quote, a
cross-posted reply, or none of those, and what its poster wrote.

MSC4501 clients post these as ``m.room.message`` events carrying
``org.matrix.msc4501.social.relates_to``. Their ``body`` is written for
clients that don't know MSC4501 ("commentary, then 🔁 reposted X's post:,
a quote of it and its link", or "⤵️ Reply to X's post:, the reply, the
link"), so it is never what gets published when the record says what its
poster wrote in ``social.body``. The sibling bridges classify records the
same way.

- Plain repost (rel_type repost): ``content_inline`` is true (the event is
  a copy of the original: its media is the original's, its ``social.body``
  the original's words), or ``social.body`` and ``social.formatted_body``
  are both empty, or (older events) the body is only a permalink to the
  original. Nothing of the poster's own.
- Quote (rel_type repost, not plain): the caption is ``social.body``
  (``social.formatted_body`` for HTML). Without it: a media-only quote
  (body is the file name, so no caption) or an older event whose body is
  the commentary, perhaps followed by the permalink.
- Cross-posted reply (rel_type reply): ``social.body``, else the body.

In a quote or a reply, the event's own media is the poster's attachment.

``classify`` and ``post_view`` are part of the frozen converters that use
them (note v9, comment v4, share v5 in ``bridge.notes``): any change to
what they return for an existing event changes those notes, so a different
reading needs new converter versions and a new function here.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

RELATES_TO_FIELD = "org.matrix.msc4501.social.relates_to"
REPOST_REL_TYPE = "org.matrix.msc4501.social.repost"
REPLY_REL_TYPE = "org.matrix.msc4501.social.reply"
SOCIAL_BODY_FIELD = "org.matrix.msc4501.social.body"
SOCIAL_FORMATTED_BODY_FIELD = "org.matrix.msc4501.social.formatted_body"

_MEDIA_MSGTYPES = ("m.image", "m.video", "m.audio", "m.file")
_PERMALINK_RE = re.compile(r"(?:https://matrix\.to/#/|matrix:)\S+")
_LAST_WORD_RE = re.compile(r"(?:^|\s)(\S+)$")


@dataclass(frozen=True)
class Record:
    kind: str  # "plain" | "quote" | "reply" | "none"
    text: str = ""  # what the poster wrote (plain text)
    html: str = ""  # the same as HTML, if the record has it
    own_media: bool = False  # the event's media is the poster's attachment
    relation: dict[str, Any] | None = None


NONE = Record("none")


def relation_of(content: dict[str, Any]) -> dict[str, Any] | None:
    """The record's repost or reply relation, if it has a usable one."""
    relation = content.get(RELATES_TO_FIELD) if isinstance(content, dict) else None
    if (not isinstance(relation, dict) or relation.get("rel_type") not in (REPOST_REL_TYPE, REPLY_REL_TYPE)
            or not isinstance(relation.get("event_id"), str) or not relation["event_id"]):
        return None
    return relation


def _has_media(content: dict[str, Any]) -> bool:
    return content.get("msgtype") in _MEDIA_MSGTYPES and bool(content.get("url") or content.get("file"))


def _is_bare_name(content: dict[str, Any]) -> bool:
    """A media event whose body is only its file name: no caption."""
    filename = content.get("filename")
    return content.get("msgtype") in _MEDIA_MSGTYPES and (not filename or filename == content.get("body"))


def is_permalink_to(text: str, relation: dict[str, Any]) -> bool:
    """Whether ``text`` is just a matrix.to or matrix: link to the
    relation's event."""
    text = text.strip()
    if not text or _PERMALINK_RE.fullmatch(text) is None:
        return False
    event_id = str(relation.get("event_id") or "")
    return bool(event_id) and event_id.lstrip("$") in unquote(text)


def _formatted(content: dict[str, Any]) -> str:
    formatted = content.get("formatted_body")
    return formatted if content.get("format") == "org.matrix.custom.html" and isinstance(formatted, str) else ""


def _without_trailing_permalink(text: str, relation: dict[str, Any]) -> str:
    text = text.strip()
    match = _LAST_WORD_RE.search(text)
    if match and is_permalink_to(match.group(1), relation):
        return text[:match.start(1)].strip()
    return text


def classify(content: dict[str, Any]) -> Record:
    """What the record with this content is (``NONE`` for anything else)."""
    relation = relation_of(content)
    if relation is None:
        return NONE
    has_social = isinstance(content.get(SOCIAL_BODY_FIELD), str)
    social_text = str(content.get(SOCIAL_BODY_FIELD) or "").strip() if has_social else ""
    social_html = content.get(SOCIAL_FORMATTED_BODY_FIELD)
    social_html = social_html.strip() if isinstance(social_html, str) else ""
    body = content.get("body") if isinstance(content.get("body"), str) else ""
    own_media = _has_media(content)

    if relation["rel_type"] == REPLY_REL_TYPE:
        if has_social:
            return Record("reply", social_text, social_html if social_text else "", own_media, relation)
        if _is_bare_name(content):
            return Record("reply", "", "", own_media, relation)
        return Record("reply", body.strip(), _formatted(content), own_media, relation)

    if (relation.get("content_inline") is True
            or (has_social and social_text == "" and content.get(SOCIAL_FORMATTED_BODY_FIELD) == "")
            or is_permalink_to(body, relation)):
        return Record("plain", relation=relation)
    if has_social:
        return Record("quote", social_text, social_html if social_text else "", own_media, relation)
    if _is_bare_name(content):
        return Record("quote", "", "", own_media, relation)  # a media-only quote
    text = _without_trailing_permalink(body, relation)
    rich = _formatted(content) if text == body.strip() else ""
    return Record("quote", text, rich, own_media, relation)


def post_view(event: dict[str, Any]) -> dict[str, Any]:
    """``event`` as the post its poster made: for a quote or a cross-posted
    reply, its content with ``body``/``formatted_body`` replaced by what the
    poster wrote (and a media event's caption likewise), so the note
    converters publish that and not the fallback text. Anything else is
    returned as it is."""
    content = event.get("content") if isinstance(event, dict) else None
    if not isinstance(content, dict):
        return event
    record = classify(content)
    if record.kind not in ("quote", "reply"):
        return event
    view = {key: value for key, value in content.items()
            if key not in ("body", "formatted_body", "format", "filename", SOCIAL_BODY_FIELD,
                           SOCIAL_FORMATTED_BODY_FIELD)}
    if record.own_media:
        filename = str(content.get("filename") or "") or "file"
        if record.text:
            view["body"] = record.text
            view["filename"] = filename if filename != record.text else f"{filename} "
        else:
            view["body"] = view["filename"] = filename
    elif content.get("msgtype") in _MEDIA_MSGTYPES:
        # Media whose file isn't there: only its words.
        view["msgtype"] = "m.text"
        view["body"] = record.text
    else:
        view["body"] = record.text
    if record.text:
        view["format"] = "org.matrix.custom.html"
        view["formatted_body"] = record.html or html.escape(record.text)
    return {**event, "content": view}


# -- one act per user and original -------------------------------------------------
# A client posting a repost or quote record also reacts 🔁 to the original,
# and one posting a cross-posted reply also replies in the original's thread.
# Only one of each pair reaches Nostr. Which one did is kept in the bridge's
# state store, under the Matrix user and the Nostr event acted on, naming the
# Matrix event whose Nostr event went out; that counts only while that event
# is still in the index (undoing it frees the slot).

_locks: dict[str, asyncio.Lock] = {}


class _Slot:
    """Serializes the check and the publishing for one key."""

    def __init__(self, key: str) -> None:
        self.key = key

    async def __aenter__(self) -> None:
        self.lock = _locks.setdefault(self.key, asyncio.Lock())
        await self.lock.acquire()

    async def __aexit__(self, *_exc: Any) -> None:
        self.lock.release()
        if not self.lock.locked() and _locks.get(self.key) is self.lock:
            _locks.pop(self.key, None)


def _repost_key(user_id: str, target_id: str) -> str:
    return f"msc4501:repost:{user_id}:{target_id}"


def _reply_key(user_id: str, parent_id: str) -> str:
    return f"msc4501:reply:{user_id}:{parent_id}"


def repost_slot(user_id: str, target_id: str) -> _Slot:
    return _Slot(_repost_key(user_id, target_id))


def reply_slot(user_id: str, parent_id: str) -> _Slot:
    return _Slot(_reply_key(user_id, parent_id))


async def _live(app: Any, matrix_event_id: str) -> bool:
    row = await app.state.repository.get_event_by_matrix_event(matrix_event_id, include_copies=False)
    return row is not None


async def repost_taken(app: Any, user_id: str, target_id: str) -> str | None:
    """The Matrix event (a 🔁 or a record) through which ``user_id`` already
    reposted or quoted the Nostr event ``target_id``, if it still stands."""
    value = await app.state.repository.get_state(_repost_key(user_id, target_id))
    return value if value and await _live(app, value) else None


async def take_repost(app: Any, user_id: str, target_id: str, matrix_event_id: str) -> None:
    await app.state.repository.set_state(_repost_key(user_id, target_id), matrix_event_id)


# Copies of one reply: the thread reply and its cross-posted feed copy are
# sent together, so the other side's within this many seconds, or with the
# same words, is the same reply.
REPLY_PAIR_SECONDS = 120


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:16]


async def reply_taken(app: Any, user_id: str, parent_id: str, *, side: str, text: str, ts: int) -> bool:
    """Whether the other copy (``side`` is "thread" or "feed") of this reply
    by ``user_id`` to the Nostr event ``parent_id`` already went out. Each
    published copy pairs with one copy at most."""
    raw = await app.state.repository.get_state(_reply_key(user_id, parent_id))
    try:
        mark = json.loads(raw) if raw else None
    except ValueError:
        mark = None
    if not isinstance(mark, dict) or mark.get("side") == side or not isinstance(mark.get("event"), str):
        return False
    paired = mark.get("digest") == _digest(text) or abs(int(mark.get("ts") or 0) - ts) <= REPLY_PAIR_SECONDS * 1000
    if not paired or not await _live(app, mark["event"]):
        return False
    # The pair is complete: the next reply, on either side, is a new one.
    await app.state.repository.delete_state(_reply_key(user_id, parent_id))
    return True


async def take_reply(app: Any, user_id: str, parent_id: str, *, side: str, text: str, ts: int,
                     matrix_event_id: str) -> None:
    await app.state.repository.set_state(_reply_key(user_id, parent_id), json.dumps(
        {"side": side, "event": matrix_event_id, "ts": ts, "digest": _digest(text)}, separators=(",", ":")))
