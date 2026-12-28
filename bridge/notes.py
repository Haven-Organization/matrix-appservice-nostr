"""Turning Matrix messages into Nostr notes (kind 1) and redactions into
deletions (kind 5), the same way every time.

The bridge doesn't keep event content (``bridge.event_sources``), so every
conversion here runs at least twice: when the Matrix event arrives, and
again whenever the event is requested, straight from the homeserver. Both
runs must give identical bytes. So each converter is a frozen contract:

- It may depend only on the Matrix event and its recipe, never on the
  clock, config, or who is in the room now. Anything else it needs (which
  key a pill pointed at, the published media URL, what the post replies
  to, a relay hint) is decided once and written into the recipe.
- Once events exist under a version it must never change. To convert
  differently, add ``..._v2`` and write new events with ``"v": 2``; old
  ones keep rebuilding under the rules they were made with.

Tests pin every version's output byte for byte (``tests/vectors/note-v1-golden.json``).

Note recipe, version 1::

    {"kind": "note", "v": 1, "room_id", "event_id",
     "mentions": [{"user_id", "pubkey"}],   # pills to rewrite as nostr:npub
     "p": [pubkey, ...],                     # p tags, in order
     "reply": {"root", "root_pubkey", "parent", "parent_pubkey"} | None,
     "relay_hint": "wss://...",
     "media": {"url", "m", "x", "size", "dim"} | None}
"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import unquote

from bridge.nostr import nip19

NOTE_KIND = 1
DELETION_KIND = 5

MEDIA_MSGTYPES = ("m.image", "m.video", "m.audio", "m.file")
POSTABLE_MSGTYPES = ("m.text", "m.emote", *MEDIA_MSGTYPES)

_MX_REPLY_RE = re.compile(r"<mx-reply>.*?</mx-reply>", re.DOTALL | re.IGNORECASE)
_PILL_RE = re.compile(
    r"""<a\s[^>]*?href\s*=\s*["']https://matrix\.to/#/([^"'?]+)[^"']*["'][^>]*>(.*?)</a>""", re.DOTALL | re.IGNORECASE
)
_TAG_RE = re.compile(r"<[^>]+>")
_LINK_RE = re.compile(r"""<a\s[^>]*?href\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""", re.DOTALL | re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_SPOILER_RE = re.compile(r"""data-mx-spoiler(?:\s*=\s*["']([^"']*)["'])?""", re.IGNORECASE)


def is_redacted(event: dict[str, Any] | None) -> bool:
    return not event or "redacted_because" in (event.get("unsigned") or {}) or not event.get("content")


def message_body(content: dict[str, Any]) -> str:
    """A message's body without the quoted "> ..." fallback some clients
    prepend to a reply: the text the sender actually wrote."""
    body = content.get("body")
    if not isinstance(body, str):
        return ""
    if ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id"):
        lines = body.split("\n")
        while lines and lines[0].startswith(">"):
            lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
        body = "\n".join(lines)
    return body


def _formatted(content: dict[str, Any]) -> str:
    if content.get("format") != "org.matrix.custom.html":
        return ""
    formatted = content.get("formatted_body")
    return _MX_REPLY_RE.sub("", formatted) if isinstance(formatted, str) else ""


def pills(content: dict[str, Any]) -> list[tuple[str, str]]:
    """The user pills in a message, in order: (user ID, link text)."""
    found = []
    for href, inner in _PILL_RE.findall(_formatted(content)):
        target = unquote(href)
        if target.startswith("@"):
            found.append((target, html.unescape(_TAG_RE.sub("", inner))))
    return found


def sticker_as_image(event: dict[str, Any]) -> dict[str, Any]:
    """A sticker (``m.sticker``) as the image message it amounts to, so it
    goes everywhere an image does. Its body is the sticker's description,
    not a caption, and with no ``filename`` it isn't taken for one."""
    if not isinstance(event, dict) or event.get("type") != "m.sticker":
        return event
    content = {**(event.get("content") or {}), "msgtype": "m.image"}
    content.pop("filename", None)
    return {**event, "type": "m.room.message", "content": content}


def has_caption(content: dict[str, Any]) -> bool:
    """A media message has a caption when its body isn't just the file name
    (MSC2530: the name is then in ``filename``)."""
    filename = content.get("filename")
    return isinstance(filename, str) and bool(filename) and filename != content.get("body")


def spoiler_reason(content: dict[str, Any]) -> str | None:
    """The reason of the first spoiler in the message ("" for none given),
    or ``None`` if it has no spoiler."""
    match = _SPOILER_RE.search(_formatted(content))
    if match is None:
        return None
    return html.unescape(match.group(1) or "")


_MD_PILL_RE = re.compile(r"\[([^\]\n]*)\]\(https://matrix\.to/#/([^)\s?]+)[^)\s]*\)")


def npub_mentions(text: str, content: dict[str, Any], keys: dict[str, str]) -> str:
    """``text`` with each user pill as ``nostr:npub...`` (NIP-27) when
    ``keys`` has the user's key, or as its plain name when it doesn't.
    Pills are found as Markdown links to matrix.to, which some clients put
    in the plain body, or else by their text, in order."""

    def markdown(match: re.Match[str]) -> str:
        user_id = unquote(match.group(2))
        if not user_id.startswith("@"):
            return match.group(0)
        pubkey = keys.get(user_id)
        return "nostr:" + nip19.npub_encode(pubkey) if pubkey else (match.group(1) or user_id)

    replaced = _MD_PILL_RE.sub(markdown, text)
    if replaced != text:
        return replaced
    return _replace_pills_v1(text, content, [{"user_id": u, "pubkey": k} for u, k in keys.items()])


# -- kind 1, version 1 -------------------------------------------------------


def _replace_pills_v1(text: str, content: dict[str, Any], mentions: list[dict[str, str]]) -> str:
    """Each pill of a mentioned user, found in order in ``text``, replaced
    by ``nostr:npub...`` (NIP-27). Pills whose text can't be found are left
    as they are."""
    keys = {m["user_id"]: m["pubkey"] for m in mentions}
    position = 0
    for user_id, label in pills(content):
        pubkey = keys.get(user_id)
        if not pubkey or not label:
            continue
        index = text.find(label, position)
        if index < 0:
            continue
        replacement = "nostr:" + nip19.npub_encode(pubkey)
        text = text[:index] + replacement + text[index + len(label):]
        position = index + len(replacement)
    return text


def note_v1(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """(content, tags) of the note a Matrix message becomes."""
    content = event.get("content") or {}
    msgtype = content.get("msgtype")
    if msgtype in MEDIA_MSGTYPES:
        text = message_body(content) if has_caption(content) else ""
    else:
        text = message_body(content)
    text = _replace_pills_v1(text, content, recipe.get("mentions") or []).strip()
    if msgtype == "m.emote" and text:
        # "/me waves": italics in the many clients that render markdown.
        text = f"*{text}*"
    media = recipe.get("media")
    if media:
        text = f"{text}\n{media['url']}" if text else media["url"]

    tags: list[list[str]] = []
    reply = recipe.get("reply")
    hint = recipe.get("relay_hint") or ""
    if reply:
        # NIP-10 marked e tags.
        tags.append(["e", reply["root"], hint, "root", reply["root_pubkey"]])
        if reply["parent"] != reply["root"]:
            tags.append(["e", reply["parent"], hint, "reply", reply["parent_pubkey"]])
    for pubkey in recipe.get("p") or []:
        tags.append(["p", pubkey])
    reason = spoiler_reason(content)
    if reason is not None:
        tags.append(["content-warning", reason] if reason else ["content-warning"])
    if media:
        imeta = ["imeta", f"url {media['url']}", f"m {media['m']}", f"x {media['x']}", f"size {media['size']}"]
        if media.get("dim"):
            imeta.append(f"dim {media['dim']}")
        tags.append(imeta)
    return text, tags


# -- kind 1, version 2: v1 plus a quoted post ------------------------------------
# Recipe: v1's, plus "quote": {"id", "pubkey", "link"}. The link to the quoted
# post (as the user pasted it) becomes a nostr:nevent reference, and a q tag
# (NIP-18) names the post.


def nevent_reference(event_id: str, pubkey: str, hint: str) -> str:
    return "nostr:" + nip19.nevent_encode(nip19.EventPointer(event_id, (hint,) if hint else (), pubkey))


def note_v2(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    text, tags = note_v1(event, recipe)
    quote = recipe.get("quote")
    if not quote:
        return text, tags
    hint = recipe.get("relay_hint") or ""
    reference = nevent_reference(quote["id"], quote["pubkey"], hint)
    link = quote.get("link") or ""
    if link and link in text:
        text = text.replace(link, reference, 1)
    else:
        text = f"{text}\n{reference}" if text else reference
    tags = [*tags, ["q", quote["id"], hint, quote["pubkey"]]]
    return text, tags


# -- kind 1111 (NIP-22 comment), version 1 -----------------------------------------
# For replies to anything that isn't a kind 1 note, and to comments (which
# NIP-22 says are always answered with comments). Recipe: v1's note recipe,
# with "comment": {"root", "root_kind", "root_pubkey", "parent", "parent_kind",
# "parent_pubkey"} in place of "reply".


def comment_v1(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    text, base_tags = note_v1(event, {**recipe, "reply": None, "p": []})
    c = recipe["comment"]
    hint = recipe.get("relay_hint") or ""
    tags: list[list[str]] = [
        ["E", c["root"], hint, c["root_pubkey"]],
        ["K", str(c["root_kind"])],
        ["P", c["root_pubkey"]],
        ["e", c["parent"], hint, c["parent_pubkey"]],
        ["k", str(c["parent_kind"])],
        ["p", c["parent_pubkey"]],
    ]
    for pubkey in recipe.get("p") or []:
        if pubkey != c["parent_pubkey"]:
            tags.append(["p", pubkey])
    tags += base_tags  # content-warning, imeta
    return text, tags


# -- kind 7 (NIP-25 reaction), version 1 ---------------------------------------------
# Recipe: {"kind": "reaction", "v": 1, "room_id", "event_id" (the m.reaction),
# "target", "target_pubkey", "target_kind", "relay_hint", "emoji": {"shortcode",
# "url"} | None}. The reaction's key comes from the Matrix event.

LIKE_KEYS = ("👍",)


def reaction_v1(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    key = ((event.get("content") or {}).get("m.relates_to") or {}).get("key") or ""
    emoji = recipe.get("emoji")
    if emoji:
        content = f":{emoji['shortcode']}:"
    elif key.startswith(LIKE_KEYS):
        content = "+"
    else:
        content = key
    hint = recipe.get("relay_hint") or ""
    tags = [
        ["e", recipe["target"], hint, recipe["target_pubkey"]],
        ["p", recipe["target_pubkey"]],
        ["k", str(recipe["target_kind"])],
    ]
    if emoji:
        tags.append(["emoji", emoji["shortcode"], emoji["url"]])
    return content, tags


# -- kinds 6/16 (NIP-18 repost), version 1 -------------------------------------------
# Recipe: {"kind": "repost", "v": 1, "room_id", "event_id", "target",
# "target_pubkey", "target_kind", "relay_hint"}. Content is left empty (NIP-18
# allows it): a copy of the reposted event couldn't be rebuilt once that
# event was deleted.


def repost_v1(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    hint = recipe.get("relay_hint") or ""
    tags = [["e", recipe["target"], hint], ["p", recipe["target_pubkey"]]]
    if recipe["target_kind"] != 1:
        tags.append(["k", str(recipe["target_kind"])])
    return "", tags


def repost_kind(recipe: dict[str, Any]) -> int:
    return 6 if recipe["target_kind"] == 1 else 16


# -- kind 1068 (NIP-88 poll), version 1 ---------------------------------------------
# Recipe: {"kind": "poll", "v": 1, "room_id", "event_id", "relay_hint"}. Built
# from a Matrix poll (MSC3381, stable or unstable names): the question is the
# content, each answer an option tag, single or multiple choice from
# max_selections.

POLL_START_TYPES = ("m.poll.start", "org.matrix.msc3381.poll.start")
POLL_RESPONSE_TYPES = ("m.poll.response", "org.matrix.msc3381.poll.response")


def _poll_body(content: dict[str, Any]) -> dict[str, Any]:
    return content.get("m.poll") or content.get("org.matrix.msc3381.poll.start") or {}


def _text_of(value: Any) -> str:
    """MSC1767 text in any of its shapes: a string, {"org.matrix.msc1767.text": s},
    or {"m.text": [{"body": s}]}."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("org.matrix.msc1767.text", "m.text", "body"):
            inner = value.get(key)
            if isinstance(inner, str):
                return inner
            if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                return str(inner[0].get("body") or "")
    return ""


def poll_v1(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    poll = _poll_body(event.get("content") or {})
    question = _text_of(poll.get("question")).strip()
    tags: list[list[str]] = []
    for answer in poll.get("answers") or []:
        if isinstance(answer, dict) and isinstance(answer.get("id"), str):
            tags.append(["option", answer["id"], _text_of(answer).strip()])
    multiple = int(poll.get("max_selections") or 1) > 1
    tags.append(["polltype", "multiplechoice" if multiple else "singlechoice"])
    if recipe.get("relay_hint"):
        tags.append(["relay", recipe["relay_hint"]])
    return question, tags


# -- kind 1018 (NIP-88 vote), version 1 ---------------------------------------------
# Recipe: {"kind": "vote", "v": 1, "room_id", "event_id", "poll", "poll_pubkey"}.
# The chosen answers come from the Matrix poll response.


def vote_v1(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    content = event.get("content") or {}
    response = content.get("m.selections") or (content.get("org.matrix.msc3381.poll.response") or {}).get("answers") or []
    tags = [["e", recipe["poll"]], ["p", recipe["poll_pubkey"]]]
    tags += [["response", answer] for answer in response if isinstance(answer, str)]
    return "", tags


# -- kind 5, version 1 -------------------------------------------------------


def deletion_v1(redaction: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """(content, tags) of the NIP-09 deletion a redaction becomes. The
    redaction's reason, if any, is the deletion's content."""
    reason = (redaction.get("content") or {}).get("reason")
    content = reason.strip() if isinstance(reason, str) else ""
    tags = [["e", target["id"]] for target in recipe["targets"]]
    for kind in dict.fromkeys(str(target["kind"]) for target in recipe["targets"]):
        tags.append(["k", kind])
    return content, tags


# -- hashtags (NIP-24 "t" tags), added by note v3, comment v2 and share v3 ----------
# A "#word" that starts the text or follows whitespace or an opening bracket
# (so a URL's "#fragment" isn't one), not all digits. Lowercase, as NIP-24
# asks; each once, in order; at most _MAX_HASHTAGS.

_HASHTAG_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[]))#(\w[\w-]{0,63})", re.UNICODE)
_MAX_HASHTAGS = 20


def hashtag_tags(text: str) -> list[list[str]]:
    found: list[str] = []
    for match in _HASHTAG_RE.finditer(text):
        tag = match.group(1).rstrip("-_").lower()
        if tag and not tag.isdigit() and tag not in found:
            found.append(tag)
    return [["t", tag] for tag in found[:_MAX_HASHTAGS]]


def note_v3(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v2 (v1, plus a quoted post if the recipe has one) plus hashtags."""
    text, tags = note_v2(event, recipe)
    return text, [*tags, *hashtag_tags(text)]


def note_v4(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v3; a webxdc app (NIP-DC) also gets its ``webxdc`` identifier and an
    ``alt`` in its ``imeta``. Recipe media may carry "webxdc" and "name"."""
    text, tags = note_v3(event, recipe)
    media = recipe.get("media") or {}
    if not media.get("webxdc"):
        return text, tags
    out = []
    for tag in tags:
        if tag and tag[0] == "imeta" and f"url {media['url']}" in tag:
            tag = [*tag, f"webxdc {media['webxdc']}", f"alt Webxdc app: {media.get('name') or 'app'}"]
        out.append(tag)
    return text, out


def note_v5(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v4; a webxdc app's note also says the app's name when there's no
    caption, carries its picture (``image``) in its ``imeta``, and is tagged
    #webxdc, which poster.place's gallery looks for."""
    text, tags = note_v4(event, recipe)
    media = recipe.get("media") or {}
    if not media.get("webxdc"):
        return text, tags
    if text == media["url"] and media.get("name"):
        text = f"{media['name']}\n{media['url']}"
    if media.get("image"):
        tags = [[*tag, f"image {media['image']}"] if tag and tag[0] == "imeta" and f"url {media['url']}" in tag else tag
                for tag in tags]
    if ["t", "webxdc"] not in tags:
        tags.append(["t", "webxdc"])
    return text, tags


def file_v1(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """A webxdc app as a NIP-94 file (kind 1063), as Ditto posts them: what
    Ditto shows as a game (its ``image`` the cartridge's label) and its
    gallery lists. Sent with the app's note, under the same identifier. The
    caption, if any, is its text."""
    content = event.get("content") or {}
    text = message_body(content) if has_caption(content) else ""
    text = _replace_pills_v1(text, content, recipe.get("mentions") or []).strip()
    media = recipe["media"]
    tags = [["url", media["url"]], ["m", media["m"]], ["x", media["x"]], ["ox", media["x"]], ["size", str(media["size"])],
            ["alt", f"Webxdc app: {media.get('name') or 'app'}"], ["webxdc", media["webxdc"]]]
    if media.get("image"):
        tags.append(["image", media["image"]])
    return text, tags


def comment_v2(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v1 plus hashtags."""
    text, tags = comment_v1(event, recipe)
    return text, [*tags, *hashtag_tags(text)]


def plain_links(text: str, content: dict[str, Any]) -> str:
    """Markdown links as Nostr clients can show them: "text (url)", or the
    url alone when that's all the text says. Only links the message's HTML
    has too are rewritten (Element sends the Markdown it was typed as for
    its plain text), so other brackets stay as written."""
    links = set()
    for href, inner in _LINK_RE.findall(_formatted(content)):
        url = html.unescape(href)
        if not url.startswith("https://matrix.to/"):
            links.add((html.unescape(_TAG_RE.sub("", inner)).strip(), url))

    def plain(match: re.Match[str]) -> str:
        label, url = match.group(1).strip(), match.group(2)
        if (label, url) not in links:
            return match.group(0)
        return url if label in (url, url.split("://", 1)[-1]) else f"{label} ({url})"

    return _MD_LINK_RE.sub(plain, text) if links else text


def note_v6(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v5 with Markdown links made plain (``plain_links``): Nostr notes are
    plain text, and most clients show "[a](b)" as typed."""
    text, tags = note_v5(event, recipe)
    return plain_links(text, event.get("content") or {}), tags


def note_v7(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v6; a reply to a post that isn't on Nostr (cross-posted by another
    bridge, MSC4501) starts with "⤵️ Reply to <name>'s post: <link>", the
    header the sibling bridges give replies in Matrix (``recipe["reply_to"]``)."""
    text, tags = note_v6(event, recipe)
    reply_to = recipe.get("reply_to")
    if not reply_to:
        return text, tags
    heading = f"⤵️ Reply to {reply_to['name']}'s post" if reply_to.get("name") else "⤵️ Reply to a post"
    heading = f"{heading}: {reply_to['url']}" if reply_to.get("url") else f"{heading}:"
    return f"{heading}\n\n{text}" if text else heading, tags


def note_v8(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v6 with v7's header, but the link to the post answered at the end,
    under the reply (clients show it there as a card)."""
    text, tags = note_v6(event, recipe)
    reply_to = recipe.get("reply_to")
    if not reply_to:
        return text, tags
    heading = f"⤵️ Reply to {reply_to['name']}'s post:" if reply_to.get("name") else "⤵️ Reply to a post:"
    return "\n\n".join(part for part in (heading, text, reply_to.get("url") or "") if part), tags


def comment_v3(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v2 with Markdown links made plain."""
    text, tags = comment_v2(event, recipe)
    return plain_links(text, event.get("content") or {}), tags


# -- note v9 and comment v4: MSC4501 records as their poster wrote them -------------
# A quote or a cross-posted reply (``bridge.msc4501_records``) is published
# from what its poster wrote (``social.body``), never from its body, which
# repeats the quoted post or the "⤵️ Reply to" line and the link for other
# clients. Anything else converts as in note v8 and comment v3. Same recipes.


def note_v9(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    from bridge.msc4501_records import post_view

    return note_v8(post_view(event), recipe)


def comment_v4(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    from bridge.msc4501_records import post_view

    return comment_v3(post_view(event), recipe)


# Note v10 and comment v5: custom emoji
# A Matrix custom emoji (``<img data-mx-emoticon>``) is ":name:" in the
# message's plain text. These add NIP-30 ``emoji`` tags for them, from
# ``recipe["emoji"]``: [{"alt", "shortcode", "url"}], the published images.
# "alt" is the emoji's text in the message; when it isn't ":shortcode:"
# (a name with characters NIP-30 doesn't allow), it is rewritten to that.


def with_emoji(text: str, tags: list[list[str]], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    emoji = recipe.get("emoji") or []
    for entry in emoji:
        code = f":{entry['shortcode']}:"
        if entry.get("alt") and entry["alt"] != code:
            text = text.replace(entry["alt"], code)
    return text, [*tags, *(["emoji", entry["shortcode"], entry["url"]] for entry in emoji)]


def note_v10(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    return with_emoji(*note_v9(event, recipe), recipe)


def comment_v5(event: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    return with_emoji(*comment_v4(event, recipe), recipe)


# -- kind 1 "share": reposting something that isn't on Nostr ----------------------
# A repost made in Matrix (MSC4501 ``social.relates_to`` with rel_type repost)
# of a post from another network (the fediverse or Bluesky, through their
# bridges) or plain Matrix. Nostr reposts (kind 6/16) can only point at Nostr
# events, so this is an ordinary note: the reposter's words (if any), who
# wrote the original, its text and media, and its own link (which Nostr apps
# show as a preview card).
# Built from two Matrix events: the repost record (``event``) and the
# original (``original``). Recipe: {"room_id", "event_id", "original_room",
# "original_event", "author", "media": like note's, or None}.

_PERMALINK_RE = re.compile(r"(?:https://matrix\.to/#/|matrix:)\S+")


def share_caption(record_content: dict[str, Any]) -> str:
    """What the reposter wrote. MSC4501 says whether there's any: a record
    with ``content_inline`` stands for the original alone; without it, the
    reposter's words are ``social.body``. Records that don't say (an
    MSC4501 client's own) are their body minus the permalink."""
    relation = record_content.get("org.matrix.msc4501.social.relates_to") or {}
    if relation.get("content_inline") is True:
        return ""
    social_body = record_content.get("org.matrix.msc4501.social.body")
    if relation.get("content_inline") is False and isinstance(social_body, str):
        return social_body.strip()
    body = record_content.get("body")
    if not isinstance(body, str) or record_content.get("filename") == body:
        return ""
    return _PERMALINK_RE.sub("", body).strip()


def share_v1(event: dict[str, Any], original: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    record = event.get("content") or {}
    content = original.get("content") or {}
    if content.get("msgtype") in MEDIA_MSGTYPES:
        original_text = message_body(content) if has_caption(content) else ""
    else:
        original_text = message_body(content)
    link = content.get("external_url") if isinstance(content.get("external_url"), str) else ""
    author = str(recipe.get("author") or "").strip()
    media = recipe.get("media")
    parts = [share_caption(record), f"🔁 {author}:" if author else "🔁", original_text.strip(),
             media["url"] if media else "", link]
    text = "\n\n".join(part for part in parts if part)
    tags: list[list[str]] = []
    if link:
        tags.append(["r", link])
    if media:
        imeta = ["imeta", f"url {media['url']}", f"m {media['m']}", f"x {media['x']}", f"size {media['size']}"]
        if media.get("dim"):
            imeta.append(f"dim {media['dim']}")
        tags.append(imeta)
    reason = spoiler_reason(content)
    if reason is not None:
        tags.append(["content-warning", reason] if reason else ["content-warning"])
    return text, tags


# Version 2: "🔁 reposted X's post: <link>" as the heading, so the link sits
# where "post" is (kind 1 is plain text: no markdown links), then the
# original's text and media. Same recipe as v1.


def share_v2(event: dict[str, Any], original: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    _, tags = share_v1(event, original, recipe)
    content = original.get("content") or {}
    if content.get("msgtype") in MEDIA_MSGTYPES:
        original_text = message_body(content) if has_caption(content) else ""
    else:
        original_text = message_body(content)
    link = content.get("external_url") if isinstance(content.get("external_url"), str) else ""
    author = str(recipe.get("author") or "").strip()
    heading = f"🔁 reposted {author}'s post:" if author else "🔁 reposted a post:"
    if link:
        heading = f"{heading} {link}"
    media = recipe.get("media")
    parts = [share_caption(event.get("content") or {}), heading, original_text.strip(), media["url"] if media else ""]
    return "\n\n".join(part for part in parts if part), tags


def share_v3(event: dict[str, Any], original: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v2 plus hashtags."""
    text, tags = share_v2(event, original, recipe)
    return text, [*tags, *hashtag_tags(text)]


def share_v4(event: dict[str, Any], original: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v3 with the link moved from the heading to its own last line,
    "RT: <link>", after the original's text and media."""
    _, tags = share_v1(event, original, recipe)
    content = original.get("content") or {}
    if content.get("msgtype") in MEDIA_MSGTYPES:
        original_text = message_body(content) if has_caption(content) else ""
    else:
        original_text = message_body(content)
    link = content.get("external_url") if isinstance(content.get("external_url"), str) else ""
    author = str(recipe.get("author") or "").strip()
    heading = f"🔁 reposted {author}'s post:" if author else "🔁 reposted a post:"
    media = recipe.get("media")
    parts = [share_caption(event.get("content") or {}), heading, original_text.strip(), media["url"] if media else "",
             f"RT: {link}" if link else ""]
    text = "\n\n".join(part for part in parts if part)
    return text, [*tags, *hashtag_tags(text)]


def _imeta(media: dict[str, Any]) -> list[str]:
    imeta = ["imeta", f"url {media['url']}", f"m {media['m']}", f"x {media['x']}", f"size {media['size']}"]
    if media.get("dim"):
        imeta.append(f"dim {media['dim']}")
    return imeta


def share_v5(event: dict[str, Any], original: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v4, with the reposter's words as ``bridge.msc4501_records`` reads them
    (a quote's ``social.body``, never its body) and, when a quote has media
    of its own (``recipe["own_media"]``, like "media"), that media right
    after them. Edited, the record is the edit's view (``recipe["edit"]``)."""
    from bridge.msc4501_records import classify

    _, tags = share_v1(event, original, recipe)
    record = classify(event.get("content") or {})
    caption = record.text if record.kind == "quote" else ""
    content = original.get("content") or {}
    if content.get("msgtype") in MEDIA_MSGTYPES:
        original_text = message_body(content) if has_caption(content) else ""
    else:
        original_text = message_body(content)
    link = content.get("external_url") if isinstance(content.get("external_url"), str) else ""
    author = str(recipe.get("author") or "").strip()
    heading = f"🔁 reposted {author}'s post:" if author else "🔁 reposted a post:"
    media = recipe.get("media")
    own = recipe.get("own_media")
    parts = [caption, own["url"] if own else "", heading, original_text.strip(), media["url"] if media else "",
             f"RT: {link}" if link else ""]
    text = "\n\n".join(part for part in parts if part)
    if own:
        tags = [*tags, _imeta(own)]
    return text, [*tags, *hashtag_tags(text)]


def share_v6(event: dict[str, Any], original: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v5, with an original that is itself a quote read as what its poster
    wrote (``bridge.msc4501_records.post_view``), never its Matrix fallback
    text (its own "reposted" heading, quoted text and matrix.to link)."""
    from bridge.msc4501_records import post_view

    return share_v5(event, post_view(original), recipe)


def share_v7(event: dict[str, Any], original: dict[str, Any], recipe: dict[str, Any]) -> tuple[str, list[list[str]]]:
    """v6, but an original whose text is only a Matrix permalink (a
    fediverse boost card, whose body is its link to the boosted post) is
    shared as having no text."""
    from bridge.msc4501_records import post_view

    view = post_view(original)
    content = view.get("content") or {}
    body = content.get("body")
    if isinstance(body, str) and _PERMALINK_RE.fullmatch(body.strip()):
        bare = {**content, "body": content.get("filename") or ""}
        for key in ("format", "formatted_body"):
            bare.pop(key, None)
        view = {**view, "content": bare}
    return share_v5(event, view, recipe)


SHARE_CONVERTERS = {1: share_v1, 2: share_v2, 3: share_v3, 4: share_v4, 5: share_v5, 6: share_v6, 7: share_v7}
SHARE_VERSION = 7
NOTE_VERSION = 10
COMMENT_VERSION = 5


CONVERTERS = {
    ("note", 1): note_v1,
    ("note", 2): note_v2,
    ("note", 3): note_v3,
    ("note", 4): note_v4,
    ("note", 5): note_v5,
    ("note", 6): note_v6,
    ("note", 7): note_v7,
    ("note", 8): note_v8,
    ("note", 9): note_v9,
    ("note", 10): note_v10,
    ("file", 1): file_v1,
    ("comment", 1): comment_v1,
    ("comment", 2): comment_v2,
    ("comment", 3): comment_v3,
    ("comment", 4): comment_v4,
    ("comment", 5): comment_v5,
    ("reaction", 1): reaction_v1,
    ("repost", 1): repost_v1,
    ("deletion", 1): deletion_v1,
    ("poll", 1): poll_v1,
    ("vote", 1): vote_v1,
}
EVENT_KINDS = {"file": 1063, "note": NOTE_KIND, "share": NOTE_KIND, "comment": 1111, "reaction": 7, "deletion": DELETION_KIND, "poll": 1068, "vote": 1018}


def event_kind_of(recipe: dict[str, Any]) -> int:
    if recipe.get("kind") == "repost":
        return repost_kind(recipe)
    return EVENT_KINDS[recipe["kind"]]


def edited_view(edit: dict[str, Any], original_event_id: str) -> dict[str, Any] | None:
    """What a Matrix edit (m.replace) makes of the post it edits: the
    original's id with the edit's ``m.new_content``. A note republished
    after an edit is converted from this, both when sent and when rebuilt
    (its recipe's ``edit`` names the edit event); ``None`` if it isn't one."""
    new = (edit.get("content") or {}).get("m.new_content")
    if not isinstance(new, dict) or not new:
        return None
    return {**edit, "event_id": original_event_id, "content": new}


def matrix_event_id_of(recipe: dict[str, Any]) -> str:
    """The Matrix event a recipe rebuilds from."""
    return recipe["redaction_event"] if recipe.get("kind") == "deletion" else recipe["event_id"]
