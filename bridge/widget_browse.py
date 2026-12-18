"""Browsing Nostr in the widget's Home section: feeds, threads, profiles
and search, fetched live from relays.

Nothing here is stored: like everything the bridge's relay serves (see
``bridge.event_sources``), event content stays out of the database. Results
are kept in memory for a minute (feeds) or ten (profiles), as the Games
widget keeps its catalog, so scrolling back and forth doesn't ask relays
again. Every event is verified before it's shown.

Relays that require NIP-42 authentication even to read work transparently:
queries authenticate as the user's Active identity, as the bridge does for
groups.

Posts come out in the shape the widget's post cards take, the same as
matrix-appservice-activitypub's browse cards: author, content as HTML,
media, counts, repost and reply lines, and whether (and where) the post is
already in Matrix. The page makes the same ones itself when it loads from
relays directly (``widget_direct.js``): keep the two alike.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI

from bridge.nostr import event as nostr_event
from bridge.nostr import nip19
from bridge.nostr.relay_pool import normalize_relay_url

logger = logging.getLogger(__name__)

FEED_KINDS = [1, 6]
PAGE = 30
_ROUNDS = 4  # how often a feed page asks further back when jumbled posts fill it
FEED_SECONDS = 60.0
PROFILE_SECONDS = 600.0
_TIMEOUT = 8.0
_COUNT_TIMEOUT = 4.0
# How long to wait for the slower half of the relays.
_PATIENCE = 1.0
_MAX_AUTHORS = 500
_MAX_RELAYS = 10
_MAX_ANCESTORS = 10
_CACHE_ENTRIES = 300

_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_NOSTR_RE = re.compile(r"(?:nostr:)?((?:npub|nprofile|note|nevent|naddr)1[02-9ac-hj-np-z]{20,})")
_SHORTCODE_RE = re.compile(r":([a-zA-Z0-9_-]+):")
_HASHTAG_RE = re.compile(r"(?<![\w&/])#(\w{1,64})")
_TOKEN_RE = re.compile(f"{_URL_RE.pattern}|{_NOSTR_RE.pattern}|{_SHORTCODE_RE.pattern}|{_HASHTAG_RE.pattern}")
_TRAILING = ".,;:!?)]}'\""
EVENT_REF_RE = re.compile(r"\b((?:nevent|note|naddr)1[02-9ac-hj-np-z]+)", re.IGNORECASE)


class BrowseProblem(Exception):
    """Why something couldn't be shown; safe to show."""


# -- cache ------------------------------------------------------------------------------------


def _cache(app: FastAPI) -> dict[str, Any]:
    return app.state.__dict__.setdefault("widget_browse", {"feeds": {}, "profiles": {}})


def _cached(store: dict[Any, tuple[float, Any]], key: Any, seconds: float) -> Any:
    entry = store.get(key)
    if entry is not None and time.time() - entry[0] < seconds:
        return entry[1]
    return None


def _keep(store: dict[Any, tuple[float, Any]], key: Any, value: Any) -> None:
    store[key] = (time.time(), value)
    if len(store) > _CACHE_ENTRIES:
        for old in sorted(store, key=lambda k: store[k][0])[: len(store) - _CACHE_ENTRIES]:
            store.pop(old, None)


# -- relays ------------------------------------------------------------------------------------


def _relays(*groups: Any) -> list[str]:
    out: list[str] = []
    for group in groups:
        for url in group or ():
            if isinstance(url, str) and url.startswith(("wss://", "ws://")):
                out.append(normalize_relay_url(url))
    return list(dict.fromkeys(out))


def configured_relays(app: FastAPI) -> list[str]:
    """The relays the Global feed reads, and the relay picker starts with."""
    nostr = app.state.config.nostr
    return _relays(nostr.publish_relays, nostr.fallback_relays)


def check_relay(url: str) -> str:
    from bridge.config import ConfigError, _relay_url

    try:
        return normalize_relay_url(_relay_url(url, "relay"))
    except ConfigError as exc:
        raise BrowseProblem("That isn't a relay address (wss://…).") from exc


async def _query(app: FastAPI, relays: list[str], filters: list[dict[str, Any]], auth: str | None,
                 timeout: float = _TIMEOUT) -> list[dict[str, Any]]:
    if not relays:
        return []
    try:
        return await app.state.relay_pool.query(relays, filters, timeout=timeout, auth_pubkey=auth, patience=_PATIENCE)
    except Exception:
        logger.info("Browsing query failed", exc_info=True)
        return []


def _verified(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = {}
    for raw in events:
        if not isinstance(raw, dict):
            continue
        try:
            nostr_event.verify(raw)
        except (nostr_event.InvalidEvent, ValueError, KeyError, TypeError):
            continue
        out.setdefault(raw["id"], raw)
    return list(out.values())


# -- profiles -----------------------------------------------------------------------------------


def profile_fields(raw: dict[str, Any] | None) -> dict[str, Any]:
    """``bridge.remote.parse_profile``'s fields, plus ``emoji``: the
    profile's NIP-30 custom emoji its name or about uses."""
    from bridge.remote import parse_profile

    fields: dict[str, Any] = parse_profile(raw)
    text = (fields.get("name") or "") + " " + (fields.get("about") or "")
    emoji = {code: url for code, url in _emoji(raw or {}).items() if f":{code}:" in text}
    if emoji:
        fields["emoji"] = emoji
    return fields


async def profiles(app: FastAPI, pubkeys: list[str], relays: list[str], auth: str | None = None) -> dict[str, dict[str, Any]]:
    """Kind 0 fields (``profile_fields``) of ``pubkeys``, from the cache or
    the discovery relays and ``relays``."""
    store = _cache(app)["profiles"]
    out: dict[str, dict[str, str]] = {}
    missing = []
    for pubkey in dict.fromkeys(pubkeys):
        cached = _cached(store, pubkey, PROFILE_SECONDS)
        if cached is not None:
            out[pubkey] = cached
        else:
            missing.append(pubkey)
    if missing:
        config = app.state.config
        found = await _query(app, _relays(config.nostr.discovery_relays, relays)[:_MAX_RELAYS],
                             [{"kinds": [0], "authors": missing[:_MAX_AUTHORS]}], auth)
        newest: dict[str, dict[str, Any]] = {}
        for raw in _verified(found):
            if raw.get("kind") == 0 and raw["created_at"] > newest.get(raw["pubkey"], {}).get("created_at", -1):
                newest[raw["pubkey"]] = raw
        for pubkey in missing:
            fields = profile_fields(newest.get(pubkey))
            _keep(store, pubkey, fields)
            if not fields:  # maybe only on a relay that wasn't waited for: look again soon
                store[pubkey] = (time.time() - PROFILE_SECONDS + FEED_SECONDS, fields)
            out[pubkey] = fields
    return out


def _short(pubkey: str) -> str:
    npub = nip19.npub_encode(pubkey)
    return f"{npub[:12]}…{npub[-6:]}"


def _name_html(name: str, emoji: dict[str, str]) -> str | None:
    """``name`` as HTML with its custom emoji as images, or None if it has none."""
    if not emoji or not any(f":{code}:" in name for code in emoji):
        return None

    def image(match: re.Match) -> str:
        url = emoji.get(match.group(1))
        token = html.escape(match.group(0), quote=True)
        return f'<img class="emoji" src="{html.escape(url, quote=True)}" alt="{token}" title="{token}">' if url else token

    return "".join(image(m) if m.group(1) else html.escape(m.group(0))
                   for m in re.finditer(r":([a-zA-Z0-9_-]+):|[^:]+|:", name))


def author(pubkey: str, fields: dict[str, Any]) -> dict[str, Any]:
    name = fields.get("name") or fields.get("nip05") or _short(pubkey)
    return {
        "pubkey": pubkey, "npub": nip19.npub_encode(pubkey),
        "display_name": name, "display_name_html": _name_html(name, fields.get("emoji") or {}),
        "handle": fields.get("nip05") or _short(pubkey),
        "avatar_url": fields.get("picture") if (fields.get("picture") or "").startswith("https://") else None,
    }


# -- rendering ----------------------------------------------------------------------------------


def _emoji(raw: dict[str, Any]) -> dict[str, str]:
    return {t[1]: t[2] for t in raw.get("tags") or []
            if isinstance(t, list) and len(t) >= 3 and t[0] == "emoji" and str(t[2]).startswith("https://")}


def _mentioned(raw: dict[str, Any]) -> list[str]:
    out = []
    for match in _NOSTR_RE.finditer(raw.get("content") or ""):
        try:
            decoded = nip19.decode(match.group(1))
        except (nip19.Nip19Error, ValueError):
            continue
        if isinstance(decoded, nip19.Profile):
            out.append(decoded.pubkey)
        elif match.group(1).startswith("npub1") and isinstance(decoded, str):
            out.append(decoded)
    return out


def content_html(app: FastAPI, raw: dict[str, Any], names: dict[str, dict[str, str]], skip: set[str]) -> str:
    """A post's text as safe HTML: links, mentions (which open the account
    in the widget), event references, hashtags and custom emoji. Media URLs
    in ``skip`` are left out: they're shown as media."""
    text = raw.get("content") or ""
    if raw.get("kind") == 30023:
        title = next((t[1] for t in raw.get("tags") or [] if len(t) >= 2 and t[0] == "title"), "")
        text = (title + "\n\n" if title else "") + text[:1000]
    emoji = _emoji(raw)
    viewer = app.state.config.nostr.web_viewer_url
    out: list[str] = []
    last = 0
    for match in _TOKEN_RE.finditer(text):
        out.append(html.escape(text[last:match.start()]))
        last = match.end()
        token = match.group(0)
        if token.startswith(("http://", "https://")):
            url = token.rstrip(_TRAILING)
            rest = token[len(url):]
            if url not in skip:
                out.append(f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">{html.escape(url)}</a>')
            out.append(html.escape(rest))
        elif token.startswith(":") and token.endswith(":"):
            name = token[1:-1]
            if name in emoji:
                out.append(f'<img class="emoji" src="{html.escape(emoji[name], quote=True)}" alt="{html.escape(token, quote=True)}" '
                           f'title="{html.escape(token, quote=True)}">')
            else:
                out.append(html.escape(token))
        elif token.startswith("#"):
            out.append(f'<span class="hashtag">{html.escape(token)}</span>')
        else:
            bech = _NOSTR_RE.match(token).group(1)
            try:
                decoded = nip19.decode(bech)
            except (nip19.Nip19Error, ValueError):
                out.append(html.escape(token))
                continue
            pubkey = decoded.pubkey if isinstance(decoded, nip19.Profile) else (
                decoded if bech.startswith("npub1") and isinstance(decoded, str) else None)
            if pubkey:
                label = (names.get(pubkey) or {}).get("name") or _short(pubkey)
                out.append(f'<a href="{html.escape(viewer + nip19.npub_encode(pubkey), quote=True)}" target="_blank" '
                           f'rel="noopener" data-pubkey="{pubkey}">@{html.escape(label)}</a>')
            else:
                out.append(f'<a href="{html.escape(viewer + bech, quote=True)}" target="_blank" rel="noopener" '
                           f'data-ref="{html.escape(bech, quote=True)}">{html.escape(bech[:16])}…</a>')
    out.append(html.escape(text[last:]))
    return "<p>" + "".join(out).strip().replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"


def _media(raw: dict[str, Any]) -> list[dict[str, Any]]:
    from bridge.render import attachments_of

    media = []
    for attachment in attachments_of(raw):
        family = attachment.family
        if family not in ("image", "video", "audio") or not attachment.url.startswith("https://"):
            continue
        media.append({"type": family, "url": attachment.url, "full_url": attachment.url,
                      "description": attachment.alt or "", "thumb": attachment.thumb})
    return media


def _iso(seconds: int) -> str:
    return datetime.fromtimestamp(int(seconds), timezone.utc).isoformat()


def _reply_parent(raw: dict[str, Any]) -> str | None:
    from bridge.inbound import reply_targets

    if raw.get("kind") not in (1, 1111):
        return None
    parent, _root = reply_targets(raw)
    return parent


def _embedded(raw: dict[str, Any]) -> dict[str, Any] | None:
    """The post a repost (kind 6) carries, if it carries a valid one."""
    try:
        inner = json.loads(raw.get("content") or "")
    except ValueError:
        return None
    verified = _verified([inner]) if isinstance(inner, dict) else []
    return verified[0] if verified else None


async def cards(app: FastAPI, events: list[dict[str, Any]], relays: list[str], auth: str | None,
                *, counts: bool = True) -> list[dict[str, Any]]:
    """Post cards for verified events (reposts unwrapped), newest first as
    given. ``relays``: where to look for missing reposted posts, profiles
    and counts."""
    repository = app.state.repository
    shown: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    want: list[str] = []
    for raw in events:
        if raw.get("kind") == 6:
            inner = _embedded(raw)
            if inner is None:
                target = next((t[1] for t in raw.get("tags") or [] if len(t) >= 2 and t[0] == "e"), None)
                if target:
                    want.append(target)
                    shown.append(({"_missing": target}, raw))
                continue
            shown.append((inner, raw))
        else:
            shown.append((raw, None))
    if want:
        fetched = {e["id"]: e for e in _verified(await _query(app, relays, [{"ids": want}], auth))}
        shown = [((fetched.get(post["_missing"]) if "_missing" in post else post), booster) for post, booster in shown]
        shown = [(post, booster) for post, booster in shown if post is not None]
    seen: set[str] = set()
    unique = []
    for post, booster in shown:
        if post["id"] in seen:
            continue
        seen.add(post["id"])
        unique.append((post, booster))
    pubkeys = []
    for post, booster in unique:
        pubkeys += [post["pubkey"], *_mentioned(post)] + ([booster["pubkey"]] if booster else [])
    async def count() -> dict[str, dict[str, Any]]:
        return await _counts(app, [p["id"] for p, _ in unique], relays, auth) if counts and unique else {}

    names, tallies = await asyncio.gather(profiles(app, pubkeys, relays, auth), count())
    parents = [pid for p, _ in unique if (pid := _reply_parent(p))]
    parent_authors: dict[str, str] = {}
    for p, _ in unique:
        if p["id"] in parents:
            parent_authors[p["id"]] = p["pubkey"]
    viewer = app.state.config.nostr.web_viewer_url
    out = []
    for post, booster in unique:
        media = _media(post)
        skip = {m["url"] for m in media}
        parent = _reply_parent(post)
        row = await repository.get_event(post["id"])
        imported = row is not None and bool(row.room_id and row.matrix_event_id)
        nevent = nip19.nevent_encode(nip19.EventPointer(post["id"], tuple(relays[:2]), post["pubkey"], post.get("kind")))
        hint_author = next((t[1] for t in post.get("tags") or [] if len(t) >= 2 and t[0] == "p"), None)
        hint = (names.get(parent_authors.get(parent) or hint_author or "") or {}) if parent else {}
        card = {
            "id": post["id"], "uri": post["id"], "nevent": nevent, "kind": post.get("kind"),
            "url": viewer + nevent, "instance": "the web",
            "created_at": _iso(post["created_at"]),
            "author": author(post["pubkey"], names.get(post["pubkey"]) or {}),
            "content_html": content_html(app, post, names, skip),
            "media": media,
            "counts": {k: v for k, v in tallies.get(post["id"], {"replies": 0, "reposts": 0, "reactions": 0}).items() if k != "shown"},
            "reactions": (tallies.get(post["id"]) or {}).get("shown", []),
            "in_reply_to": parent,
            "reply_hint_display_name": hint.get("name"),
            "reply_hint_display_name_html": _name_html(hint.get("name") or "", hint.get("emoji") or {}),
            "boosted_by": author(booster["pubkey"], names.get(booster["pubkey"]) or {}) if booster else None,
            "already_imported": imported,
            "matrix_room_id": row.room_id if imported else None,
            "matrix_event_id": row.matrix_event_id if imported else None,
        }
        out.append(card)
    return out


COUNT_KINDS = [1, 6, 7, 16, 1111]


def tally(events: list[Any], ids: list[str]) -> dict[str, dict[str, Any]]:
    """What relay events say about the posts ``ids``: per post, ``replies``,
    ``reposts``, ``likes`` (a "+" or empty kind 7), ``reactions`` (every
    other kind 7 content, "-" included, to its count) and ``emoji`` (a
    custom emoji reaction's image, by ``:shortcode:``). Each event counts
    once however many relays had it, and each author's repost, like or
    reaction once per post."""
    from bridge.inbound import reply_targets

    tallies: dict[str, dict[str, Any]] = {
        i: {"replies": 0, "reposts": 0, "likes": 0, "reactions": {}, "emoji": {}} for i in ids
    }
    seen: set[str] = set()
    acted: set[tuple[Any, ...]] = set()
    for raw in events:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or raw["id"] in seen:
            continue
        seen.add(raw["id"])
        kind = raw.get("kind")
        tags = [t for t in raw.get("tags") or [] if isinstance(t, list) and len(t) >= 2]
        targets = [t[1] for t in tags if t[0] == "e"]
        if kind in (1, 1111):
            parent, _root = reply_targets(raw)
            if parent in tallies:
                tallies[parent]["replies"] += 1
            continue
        if kind in (6, 16):
            target, key = (targets[0] if targets else None), None
        elif kind == 7:
            target = targets[-1] if targets else None
            key = str(raw.get("content") or "").strip() or "+"
        else:
            continue
        if target not in tallies:
            continue
        mark = (target, raw.get("pubkey"), kind in (6, 16), key)
        if mark in acted:
            continue
        acted.add(mark)
        entry = tallies[target]
        if key is None:
            entry["reposts"] += 1
        elif key == "+":
            entry["likes"] += 1
        else:
            key = key[:64]
            entry["reactions"][key] = entry["reactions"].get(key, 0) + 1
            if key.startswith(":") and key.endswith(":") and len(key) > 2:
                url = next((t[2] for t in tags if t[0] == "emoji" and len(t) >= 3 and t[1] == key[1:-1]), None)
                if isinstance(url, str) and url.startswith("https://"):
                    entry["emoji"].setdefault(key, url)
    return tallies


async def post_tally(app: FastAPI, ids: list[str], relays: list[str], auth: str | None = None, *,
                     verify: bool = False, exclude: frozenset[str] | set[str] = frozenset()) -> dict[str, dict[str, Any]]:
    """``tally`` of what ``relays`` have on the posts ``ids``. ``verify``:
    check every event's signature first, for counts that are kept.
    ``exclude``: event ids, and (pubkey, reaction) pairs (a reaction's
    content, "+" for a like, or "repost"), left out of the tally."""
    found = await _query(app, relays, [{"kinds": COUNT_KINDS, "#e": ids, "limit": 1000}], auth, timeout=_COUNT_TIMEOUT)
    if verify:
        found = _verified(found)
    if exclude:
        def excluded(raw: Any) -> bool:
            if not isinstance(raw, dict):
                return False
            if raw.get("id") in exclude:
                return True
            kind = raw.get("kind")
            if kind in (6, 16):
                return (raw.get("pubkey"), "repost") in exclude
            if kind == 7:
                return (raw.get("pubkey"), str(raw.get("content") or "").strip() or "+") in exclude
            return False

        found = [raw for raw in found if not excluded(raw)]
    return tally(found, ids)


async def _counts(app: FastAPI, ids: list[str], relays: list[str], auth: str | None) -> dict[str, dict[str, Any]]:
    tallies = await post_tally(app, ids, relays, auth)
    return {
        i: {"replies": t["replies"], "reposts": t["reposts"], "reactions": t["likes"] + sum(t["reactions"].values()),
            "shown": reaction_pills(t)}
        for i, t in tallies.items()
    }


def reaction_pills(tally: dict[str, Any]) -> list[dict[str, Any]]:
    """A post's emoji reactions (likes and dislikes aside), most first, as
    the widget shows them under it: ``{name, url, count}``, a custom one
    (NIP-30) by its shortcode and image."""
    pills = []
    for key, count in tally.get("reactions", {}).items():
        if key in ("-", "+"):
            continue
        url = tally.get("emoji", {}).get(key)
        if key.startswith(":") and key.endswith(":") and len(key) > 2:
            if not url:
                continue  # a shortcode with no image: nothing to show
            pills.append({"name": key[1:-1], "url": url, "count": count})
        else:
            pills.append({"name": key, "url": None, "count": count})
    pills.sort(key=lambda p: -p["count"])
    return pills[:20]


# -- feeds --------------------------------------------------------------------------------------


async def _following_relays(app: FastAPI, authors: list[str]) -> list[str]:
    repository = app.state.repository
    relays: list[str] = []
    for pubkey in authors[:_MAX_AUTHORS]:
        remote = await repository.get_remote_account(pubkey)
        if remote is not None:
            relays += list(remote.write_relays[:2])
    counted: dict[str, int] = {}
    for relay in _relays(relays):
        counted[relay] = relays.count(relay)
    busiest = sorted(counted, key=lambda r: -counted[r])[:6]
    return _relays(busiest, app.state.config.nostr.fallback_relays)[:_MAX_RELAYS]


_WORD = re.compile(r"[A-Za-z0-9+/_=?-]{40,}")
_REFERENCE = re.compile(r"(?:npub|nsec|note|nevent|nprofile|naddr|nrelay|lnbc|lnurl|cashu|creq|bc1)", re.IGNORECASE)


def _json_strings(text: str) -> list[str] | None:
    """The strings in a text that is all a JSON object or list (keys left
    out), or None if it isn't one."""
    text = text.strip()
    if not text.startswith(("{", "[")):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, (dict, list)):
        return None
    found: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            found.append(v)
        elif isinstance(v, dict):
            for item in v.values():
                walk(item)
        elif isinstance(v, list):
            for item in v:
                walk(item)

    walk(value)
    return found


def jumbled(text: str) -> bool:
    """Whether a text is data rather than a post: nearly all of it long
    random-looking words (base64, hex), as programs that use relays to pass
    encrypted messages post it, or JSON of such (``{"iv": ..., "ct": ...}``).
    widget_direct.js has the same."""
    data = _json_strings(text)
    if data is not None:
        return bool(data) and jumbled(" ".join(data))
    odd = total = 0
    for word in text.split():
        total += len(word)
        if not _WORD.fullmatch(word) or _REFERENCE.match(word):
            continue
        if not re.search(r"[0-9]", word) or not re.search(r"[A-Za-z]", word):
            continue
        mixed = re.search(r"[a-z]", word) and re.search(r"[A-Z]", word)
        if mixed or (len(word) >= 128 and re.fullmatch(r"[0-9a-fA-F]+", word)):
            odd += len(word)
    return total > 0 and odd >= total * 0.8


def _readable(raw: dict[str, Any]) -> bool:
    text = raw.get("content") or ""
    if raw.get("kind") == 6:
        try:
            text = json.loads(text)["content"]
        except (ValueError, KeyError, TypeError):
            return True
    return not (isinstance(text, str) and jumbled(text))


async def feed(app: FastAPI, *, source: str, relay: str = "", until: int | None = None,
               active=None, relays: list[str] | None = None) -> dict[str, Any]:
    """One page of a feed: ``source`` "following" (``active``'s follows),
    "global" (``relays``, or the configured ones) or "relay" (``relay``).
    ``until``: the cursor from the previous page. Jumbled posts are left
    out, asking further back when they fill a page."""
    auth = active.pubkey if active is not None else None
    base: dict[str, Any] = {"kinds": FEED_KINDS}
    if source == "following":
        if active is None:
            return {"posts": [], "next_until": None, "needs_id": True}
        authors = list(await app.state.repository.list_follows(active.id))
        if not authors:
            return {"posts": [], "next_until": None, "no_follows": True}
        relays = await _following_relays(app, authors)
        base["authors"] = authors[:_MAX_AUTHORS]
    elif source == "relay":
        relays = [check_relay(relay)]
    else:
        chosen = list(dict.fromkeys(check_relay(r) for r in (relays or ())[:_MAX_RELAYS]))
        relays = chosen or configured_relays(app)[:_MAX_RELAYS]
    key = (source, tuple(relays), until or 0, auth if source == "following" else None)
    store = _cache(app)["feeds"]
    cached = _cached(store, key, FEED_SECONDS)
    if cached is not None:
        return cached
    events: list[dict[str, Any]] = []
    cursor = int(until) if until else None
    for turn in range(_ROUNDS):
        size = 100 if turn else PAGE
        asked = {**base, "limit": size, **({"until": cursor} if cursor else {})}
        found = sorted(_verified(await _query(app, relays, [asked], auth)), key=lambda e: -e["created_at"])[:size]
        if source == "following":
            wanted = set(authors)
            found = [e for e in found if e["pubkey"] in wanted]
        if turn and not found:
            break  # perhaps only a relay that didn't answer: the next page asks again
        cursor = found[-1]["created_at"] - 1 if len(found) >= PAGE // 2 else None
        events += [e for e in found if _readable(e)]
        if cursor is None or len(events) >= PAGE // 2:
            break
    if len(events) > PAGE:
        events = events[:PAGE]
        cursor = events[-1]["created_at"] - 1
    result = {"posts": await cards(app, events, relays, auth), "next_until": cursor, "relays": relays}
    _keep(store, key, result)
    return result


# -- threads ------------------------------------------------------------------------------------


async def _resolve_event(app: FastAPI, reference: str, auth: str | None) -> dict[str, Any] | None:
    from bridge.inbound import fetch_event

    reference = reference.strip()
    if re.fullmatch(r"[0-9a-f]{64}", reference):
        return await fetch_event(app, reference, patience=_PATIENCE)
    match = EVENT_REF_RE.search(reference)
    if match is None:
        raise BrowseProblem("Give a link to a Nostr post, or its nevent, note or naddr.")
    try:
        decoded = nip19.decode(match.group(1).lower())
    except (nip19.Nip19Error, ValueError) as exc:
        raise BrowseProblem(f"That post reference isn't valid ({exc}).") from exc
    if isinstance(decoded, str):
        return await fetch_event(app, decoded, patience=_PATIENCE)
    if isinstance(decoded, nip19.EventPointer):
        return await fetch_event(app, decoded.id, hints=list(decoded.relays), author=decoded.author,
                                 patience=_PATIENCE)
    if isinstance(decoded, nip19.Address):
        remote = await app.state.repository.get_remote_account(decoded.pubkey)
        from bridge.remote import write_relays_for

        relays = _relays(decoded.relays, write_relays_for(app, remote), app.state.config.nostr.fallback_relays)
        found = _verified(await _query(app, relays, [{"kinds": [decoded.kind], "authors": [decoded.pubkey],
                                                       "#d": [decoded.identifier]}], auth))
        found = [e for e in found if e["pubkey"] == decoded.pubkey]
        return max(found, key=lambda e: e["created_at"]) if found else None
    raise BrowseProblem("That's not a post reference.")


async def thread(app: FastAPI, reference: str, active=None) -> dict[str, Any]:
    """A post with its ancestors (up to the root, as far as relays have
    them) and its direct replies."""
    from bridge.inbound import fetch_event
    from bridge.remote import write_relays_for

    auth = active.pubkey if active is not None else None
    post = await _resolve_event(app, reference, auth)
    if post is None:
        raise BrowseProblem("I couldn't find that post on any relay I tried.")
    remote = await app.state.repository.get_remote_account(post["pubkey"])
    relays = _relays(write_relays_for(app, remote), configured_relays(app))[:_MAX_RELAYS]
    asking = asyncio.ensure_future(
        _query(app, relays, [{"kinds": [1, 1111], "#e": [post["id"]], "limit": 100}], auth))
    ancestors: list[dict[str, Any]] = []
    current = post
    while len(ancestors) < _MAX_ANCESTORS:
        parent_id = _reply_parent(current)
        if not parent_id:
            break
        hints = [t[2] for t in current.get("tags") or [] if len(t) >= 3 and t[0] == "e" and t[1] == parent_id and t[2]]
        parent = await fetch_event(app, parent_id, hints=hints, patience=_PATIENCE)
        if parent is None:
            break
        ancestors.insert(0, parent)
        current = parent
    # And every reply the bridge has kept: those whose relay is gone, or
    # slow, still show. Followed accounts' too for a user of the bridge
    # (they are in Matrix for them already), as post_counts reads them.
    from bridge.relay_server import query_events

    readers = frozenset(i.pubkey for i in await app.state.repository.list_all_ids()) if active is not None else frozenset()
    try:
        kept = await query_events(app, [{"kinds": [1, 1111], "#e": [post["id"]]}], limit=100, followed_readers=readers)
    except Exception:
        logger.info("Could not read the bridge's own replies to %s", post["id"], exc_info=True)
        kept = []
    found = _verified([*(await asking), *kept])
    replies = sorted((e for e in found if _reply_parent(e) == post["id"]), key=lambda e: e["created_at"])
    rendered = await cards(app, [*ancestors, post, *replies], relays, auth)
    by_id = {c["id"]: c for c in rendered}
    return {
        "ancestors": [by_id[e["id"]] for e in ancestors if e["id"] in by_id],
        "post": by_id.get(post["id"]),
        "replies": [by_id[e["id"]] for e in replies if e["id"] in by_id],
    }


# -- accounts -----------------------------------------------------------------------------------


async def _write_relays(app: FastAPI, pubkey: str, auth: str | None) -> list[str]:
    remote = await app.state.repository.get_remote_account(pubkey)
    if remote is not None and remote.write_relays:
        return list(remote.write_relays)
    store = _cache(app)["profiles"]
    cached = _cached(store, ("relays", pubkey), PROFILE_SECONDS)
    if cached is not None:
        return cached
    config = app.state.config
    found = [e for e in _verified(await _query(app, _relays(config.nostr.discovery_relays, config.nostr.fallback_relays),
                                               [{"kinds": [10002], "authors": [pubkey]}], auth))
             if e["pubkey"] == pubkey]
    relays: list[str] = []
    if found:
        newest = max(found, key=lambda e: e["created_at"])
        relays = [t[1] for t in newest.get("tags") or []
                  if len(t) >= 2 and t[0] == "r" and (len(t) < 3 or t[2] == "write")]
    relays = _relays(relays)[:6]
    _keep(store, ("relays", pubkey), relays)
    if not relays:
        store["relays", pubkey] = (time.time() - PROFILE_SECONDS + FEED_SECONDS, relays)
    return relays


async def known_account(app: FastAPI, pubkey: str, active=None) -> dict[str, Any]:
    """How the user relates to an account, and its room here."""
    repository = app.state.repository
    local = await repository.get_id_by_pubkey(pubkey)
    remote = await repository.get_remote_account(pubkey)
    following = blocked = False
    if active is not None:
        following = pubkey in await repository.list_follows(active.id)
        blocked = pubkey in await repository.list_blocks(active.id)
    return {
        "is_following": following, "is_blocked": blocked, "is_local": local is not None,
        "room_id": (local.profile_room_id if local is not None else (remote.room_id if remote else None)),
    }


async def account(app: FastAPI, pubkey: str, active=None) -> dict[str, Any]:
    """A Nostr account's profile, and how the user relates to it."""
    auth = active.pubkey if active is not None else None
    relays = _relays(await _write_relays(app, pubkey, auth), app.state.config.nostr.fallback_relays)
    fields = (await profiles(app, [pubkey], relays, auth)).get(pubkey) or {}
    card = author(pubkey, fields)
    about = fields.get("about") or ""
    return {
        **card,
        "banner_url": fields.get("banner") if (fields.get("banner") or "").startswith("https://") else None,
        "bio_html": content_html(app, {"content": about, "kind": 0, "tags": [["emoji", code, url] for code, url in (fields.get("emoji") or {}).items()]},
                                 {}, set()) if about else "",
        "website": fields.get("website") or "", "lud16": fields.get("lud16") or "",
        "url": app.state.config.nostr.web_viewer_url + nip19.npub_encode(pubkey),
        **await known_account(app, pubkey, active),
        "relays": relays,
    }


async def account_posts(app: FastAPI, pubkey: str, until: int | None = None, active=None) -> dict[str, Any]:
    auth = active.pubkey if active is not None else None
    relays = _relays(await _write_relays(app, pubkey, auth), app.state.config.nostr.fallback_relays)[:_MAX_RELAYS]
    base: dict[str, Any] = {"kinds": FEED_KINDS, "authors": [pubkey], "limit": 20}
    if until:
        base["until"] = int(until)
    key = ("author", pubkey, until or 0)
    store = _cache(app)["feeds"]
    cached = _cached(store, key, FEED_SECONDS)
    if cached is not None:
        return cached
    events = sorted((e for e in _verified(await _query(app, relays, [base], auth)) if e["pubkey"] == pubkey),
                    key=lambda e: -e["created_at"])[:20]
    oldest = min((e["created_at"] for e in events), default=None)
    result = {"posts": await cards(app, events, relays, auth),
              "next_until": (oldest - 1) if oldest and len(events) >= 10 else None}
    _keep(store, key, result)
    return result


async def search(app: FastAPI, query: str, active=None) -> dict[str, Any]:
    """Accounts (an npub, nprofile, name@domain or profile link; otherwise
    NIP-50 search) and posts (NIP-50 search). A post reference comes back
    as ``open`` for the widget to open its thread."""
    from bridge.follows import ReferenceError as NotAnAccount
    from bridge.follows import resolve_reference

    query = query.strip()
    if not query:
        return {"accounts": [], "posts": []}
    if EVENT_REF_RE.search(query):
        return {"open": EVENT_REF_RE.search(query).group(1), "accounts": [], "posts": []}
    auth = active.pubkey if active is not None else None
    if not re.search(r"\s", query):
        try:
            reference = await resolve_reference(app, query)
        except NotAnAccount:
            reference = None
        except Exception:
            logger.info("Account lookup failed for the widget", exc_info=True)
            reference = None
        if reference is not None:
            fields = (await profiles(app, [reference.pubkey], list(reference.relays), auth)).get(reference.pubkey) or {}
            return {"accounts": [author(reference.pubkey, fields)], "posts": []}
    relays = _relays(app.state.config.nostr.search_relays)
    found = _verified(await _query(app, relays, [{"kinds": [0], "search": query, "limit": 20},
                                                 {"kinds": [1], "search": query, "limit": 20}], auth))
    accounts = []
    for raw in sorted((e for e in found if e.get("kind") == 0), key=lambda e: -e["created_at"]):
        if any(a["pubkey"] == raw["pubkey"] for a in accounts):
            continue
        fields = profile_fields(raw)
        _keep(_cache(app)["profiles"], raw["pubkey"], fields)
        accounts.append(author(raw["pubkey"], fields))
    notes = sorted((e for e in found if e.get("kind") == 1 and _readable(e)), key=lambda e: -e["created_at"])
    return {"accounts": accounts, "posts": await cards(app, notes, relays, auth, counts=False)}
