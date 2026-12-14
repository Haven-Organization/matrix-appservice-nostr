"""Like, repost, reply and reaction counts of mirrored posts, as the relays
have them, as matrix-appservice-activitypub and -atproto keep them.

A mirrored post's Matrix reactions only show what Matrix users did; the
relays have everyone's. Those numbers are kept in a hidden
``COUNTS_EVENT_TYPE`` event the bot sends with an ``m.reference`` relation
to the mirrored post, the newest one being current. Clients don't show the
type; a reader asks for the post's newest one
(``/relations/{post}/m.reference/software.haven.post_counts?dir=b&limit=1``).

Content: ``likes`` (a "+" or empty kind 7), ``reposts`` (kinds 6 and 16),
``replies``, ``reactions`` (a list of ``{"key", "count"}`` for every other
kind 7, "-" included, with ``"mxc"`` for a custom emoji's image),
``source`` (``"relays"``) and ``fetched_at`` (Unix ms).

- **A sample, not a total.** No Nostr server knows how many people liked a
  post: the numbers are a tally of what the publish and fallback relays and
  the author's own relays return (``bridge.widget_browse.post_tally``),
  each event counted once and each author's repost, like or reaction once.
  Every event's signature is checked first.
- **When.** Once when a post is imported (``[import``, ``[backfill``, a
  conversation, quote or repost brought in), and again each time a local
  user reacts to, reposts, replies to or quotes it, or takes a reaction or
  repost back, at most once per ``bridge.post_counts_refresh_seconds`` per
  post. An interaction inside that wait is picked up by one refresh at its
  end. An interaction's refresh waits ``SETTLE_SECONDS`` first, for the
  relays to have what was just sent. A brand new post arriving live from a subscription isn't asked
  about: it has nothing to count yet.
- **Net of what Matrix shows.** The post's own Matrix reactions already
  show some of the same people: a reaction a ghost mirrored in from a
  kind 7, and a local user's 👍, emoji or 🔁 the bridge signed and
  published. Each Matrix reaction that stands for a Nostr event
  (``repository.get_event_by_matrix_event``) has that event left out of
  the tally, exactly, whether or not a relay returned it; a Matrix
  reaction the bridge never sent has none and stays out of the count
  anyway. Reposts shown as an MSC4501 repost record of the post instead
  (a followed reposter's card, a local user's repost made from a record)
  are left out the same way (``reposts_shown_in_matrix``), and the same
  person's same reaction or repost is left out however it was made, as
  the tally counts each person once. ``matrix_excluded`` lists the
  numbers this applies to, so a
  client shows Matrix's count plus this one. Replies aren't netted yet.
- **Only what's worth storing.** Nothing is sent while a post has no
  counts at all, nor when they haven't changed since the last event.

``bridge.post_counts`` off turns all of it off. No database state: the
cooldown is kept in memory, and after a restart read back from the newest
event's ``fetched_at``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import FastAPI

logger = logging.getLogger(__name__)

COUNTS_EVENT_TYPE = "software.haven.post_counts"

_NUMBER_FIELDS = ("likes", "reposts", "replies")
# The numbers netted against the post's Matrix reactions.
MATRIX_EXCLUDED = ["likes", "reposts", "reactions"]
# Kinds a Matrix reaction on a post can stand for.
_REACTION_KINDS = frozenset({6, 7, 16})
# At most this many emoji reactions kept per post, the most used first.
_MAX_REACTIONS = 30
_MAX_RELAYS = 10
# Kinds a count is kept for: posts, not reactions or reposts of them.
_COUNTED_KINDS = frozenset({1, 20, 21, 22, 1063, 1111, 30023, 34235, 34236})

# Nostr event id -> time.monotonic() of the last refresh started.
_last_refresh: dict[str, float] = {}
# Posts with a refresh already waiting for their cooldown to end.
_waiting: set[str] = set()
# Kept apart from app.state.background_tasks, so a test draining those
# doesn't wait out a cooldown.
_RUNNING: set[asyncio.Task] = set()
# How long an interaction's refresh waits first: the reaction or repost
# just signed takes a moment to reach the relays.
SETTLE_SECONDS = 15.0
# Relays are asked about a few posts at a time, so a backfill doesn't fire
# dozens of queries at once.
_FETCHING = asyncio.Semaphore(3)


def _in_background(coroutine: Any) -> None:
    task = asyncio.create_task(coroutine)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


def _enabled(config: Any) -> bool:
    return bool(getattr(config.bridge, "post_counts", True))


def _cooldown(config: Any) -> float:
    return float(getattr(config.bridge, "post_counts_refresh_seconds", 300))


async def _relays_for(app: FastAPI, pubkey: str) -> list[str]:
    from bridge import remote as remotes
    from bridge.widget_browse import _relays, configured_relays

    remote = await app.state.repository.get_remote_account(pubkey)
    return _relays(
        configured_relays(app), remotes.write_relays_for(app, remote), remotes.inbox_relays_for(app, remote)
    )[:_MAX_RELAYS]


async def shown_in_matrix(app: FastAPI, room_id: str, matrix_event_id: str, bot: str) -> set[Any]:
    """The Nostr reactions and reposts the post's Matrix event's reactions
    already show (a reaction on a post's own event is to that post):
    ghosts' mirrored ones and local users' signed ones, by Nostr event id
    and as (pubkey, reaction) pairs, a repost's reaction being "repost"
    and a like's "+"."""
    from bridge.homeserver_client import HomeserverError

    repository = app.state.repository
    shown: set[str] = set()
    token = None
    for _ in range(10):
        try:
            page = await app.state.homeserver.get_relations(
                room_id, matrix_event_id, "m.annotation", as_user_id=bot, from_token=token
            )
        except HomeserverError:
            break
        for event in page.get("chunk") or []:
            if event.get("type") != "m.reaction" or not isinstance(event.get("event_id"), str):
                continue
            row = await repository.get_event_by_matrix_event(event["event_id"], include_copies=False)
            if row is None or row.kind not in _REACTION_KINDS:
                continue
            shown.add(row.id)
            # Also the same person's same reaction made another way (from a
            # Nostr app before reacting here): the tally counts each person
            # once per reaction, so one shown in Matrix covers them all.
            if row.kind in (6, 16):
                shown.add((row.pubkey, "repost"))
            else:
                content = event.get("content") or {}
                key = (content.get("m.relates_to") or {}).get("key")
                if isinstance(key, str) and key.startswith("mxc://"):
                    shortcode = content.get("shortcode") or content.get("com.beeper.reaction.shortcode")
                    key = f":{shortcode.strip(':')}:" if isinstance(shortcode, str) and shortcode.strip(":") else None
                elif isinstance(key, str):
                    bare = key.replace("\ufe0f", "")
                    for tone in "\U0001F3FB\U0001F3FC\U0001F3FD\U0001F3FE\U0001F3FF":
                        bare = bare.replace(tone, "")
                    key = "+" if bare == "👍" else key
                if key:
                    shown.add((row.pubkey, key))
        token = page.get("next_batch")
        if not token:
            break
    return shown


# The most reposts of one post checked for a Matrix copy per refresh.
_REPOSTS_CHECKED = 200


async def reposts_shown_in_matrix(app: FastAPI, post_id: str, room_id: str, matrix_event_id: str, bot: str) -> set[Any]:
    """The reposts (kinds 6 and 16) of ``post_id`` that Matrix shows as an
    MSC4501 repost record of its Matrix event, or as a 🔁 on it: a followed
    reposter's card, and a local user's repost made from a record or a 🔁.
    By Nostr event id and as (pubkey, "repost"). A repost with no Matrix
    event (made only on Nostr, or from the widget) isn't shown, so it
    stays in."""
    from bridge.homeserver_client import HomeserverError
    from bridge.msc4501_records import REPOST_REL_TYPE, relation_of
    from bridge.notes import is_redacted

    repository = app.state.repository
    # A card is only kept for readers following the reposter: ask as every
    # local account, which between them follow everyone with a card.
    readers = frozenset(i.pubkey for i in await repository.list_all_ids())
    rows = await repository.query_events(
        {"kinds": [6, 16], "#e": [post_id]}, limit=_REPOSTS_CHECKED, now=int(time.time()),
        dm_readers=frozenset(), followed_readers=readers,
    )
    shown: set[Any] = set()
    for row in rows:
        if not row.room_id or not row.matrix_event_id or (row.pubkey, "repost") in shown:
            continue
        try:
            event = await app.state.homeserver.get_event(row.room_id, row.matrix_event_id, as_user_id=bot)
        except HomeserverError:
            continue
        if not event or is_redacted(event):
            continue
        content = event.get("content") or {}
        reaction = content.get("m.relates_to") or {}
        relation = relation_of(content) or {}
        if (
            (event.get("type") == "m.reaction" and reaction.get("event_id") == matrix_event_id
             and isinstance(reaction.get("key"), str) and reaction["key"].replace("\ufe0f", "") == "🔁")
            or (relation.get("rel_type") == REPOST_REL_TYPE and relation.get("event_id") == matrix_event_id)
        ):
            shown.add(row.id)
            shown.add((row.pubkey, "repost"))
    return shown


async def fetch_counts(app: FastAPI, post_id: str, pubkey: str, exclude: frozenset[str] | set[str] = frozenset()) -> dict[str, Any] | None:
    """The post's counts as the relays have them, less the events
    ``exclude`` names, or None if no relay answered at all."""
    from bridge.inbound import _emoji_mxc
    from bridge.users import bot_mxid
    from bridge.widget_browse import post_tally

    relays = await _relays_for(app, pubkey)
    if not relays:
        return None
    entry = (await post_tally(app, [post_id], relays, verify=True, exclude=exclude)).get(post_id)
    if entry is None:
        return None
    counts: dict[str, Any] = {k: entry[k] for k in _NUMBER_FIELDS}
    reactions = []
    for key, count in sorted(entry["reactions"].items(), key=lambda kv: -kv[1])[:_MAX_REACTIONS]:
        item: dict[str, Any] = {"key": key, "count": count}
        url = entry["emoji"].get(key)
        if url:
            try:
                mxc = await _emoji_mxc(app, url, bot_mxid(app.state.config))
            except Exception:
                logger.info("Could not copy the custom emoji %s", url, exc_info=True)
                mxc = None
            if mxc:
                item["mxc"] = mxc
        reactions.append(item)
    if reactions:
        counts["reactions"] = reactions
    return counts


# -- keeping the event current ----------------------------------------------------------------


def _comparable(content: dict | None) -> dict[str, Any]:
    content = content or {}
    return {k: content[k] for k in (*_NUMBER_FIELDS, "reactions", "matrix_excluded") if k in content}


def _worth_storing(counts: dict[str, Any]) -> bool:
    return any(counts.get(k) for k in _NUMBER_FIELDS) or bool(counts.get("reactions"))


async def _refresh(app: FastAPI, post_id: str, *, interaction: bool) -> None:
    from bridge.homeserver_client import HomeserverError
    from bridge.users import bot_mxid

    config = app.state.config
    homeserver = app.state.homeserver
    row = await app.state.repository.get_event(post_id)
    if row is None or not row.room_id or not row.matrix_event_id or row.kind not in _COUNTED_KINDS:
        return
    if await app.state.repository.get_id_by_pubkey(row.pubkey) is not None:
        return  # one of ours: its reactions come to this bridge anyway
    bot = bot_mxid(config)
    try:
        latest = await homeserver.latest_relation(
            row.room_id, row.matrix_event_id, "m.reference", COUNTS_EVENT_TYPE, as_user_id=bot
        )
    except HomeserverError:
        latest = None
    previous = (latest or {}).get("content") if (latest or {}).get("sender") == bot else None
    fetched_at = (previous or {}).get("fetched_at")
    if not interaction and isinstance(fetched_at, (int, float)) and time.time() * 1000 - fetched_at < _cooldown(config) * 1000:
        return  # refreshed recently, before a restart
    shown = await shown_in_matrix(app, row.room_id, row.matrix_event_id, bot)
    shown |= await reposts_shown_in_matrix(app, post_id, row.room_id, row.matrix_event_id, bot)
    async with _FETCHING:
        counts = await fetch_counts(app, post_id, row.pubkey, shown)
    if counts is None:
        return
    counts["matrix_excluded"] = MATRIX_EXCLUDED
    if _comparable(counts) == _comparable(previous):
        return
    if previous is None and not _worth_storing(counts):
        return
    content = {
        **counts,
        "source": "relays",
        "fetched_at": int(time.time() * 1000),
        "m.relates_to": {"rel_type": "m.reference", "event_id": row.matrix_event_id},
    }
    try:
        await homeserver.send_message_event(row.room_id, content, as_user_id=bot, event_type=COUNTS_EVENT_TYPE)
    except HomeserverError:
        logger.warning("Could not store the counts of %s", post_id, exc_info=True)


async def _run(app: FastAPI, post_id: str, *, interaction: bool, delay: float = 0) -> None:
    if delay > 0:
        await asyncio.sleep(delay)
    try:
        await _refresh(app, post_id, interaction=interaction)
    except Exception:
        logger.exception("Refreshing the counts of %s failed", post_id)


async def _after_cooldown(app: FastAPI, post_id: str, delay: float) -> None:
    await asyncio.sleep(delay)
    _waiting.discard(post_id)
    _last_refresh[post_id] = time.monotonic()
    await _run(app, post_id, interaction=True)


def refresh_counts(app: FastAPI, post_id: str | None, *, interaction: bool = True) -> None:
    """Fetch and store the counts of the mirrored post ``post_id`` (a Nostr
    event id), in the background. ``interaction``: a local user just acted
    on it, so it's refreshed even if the newest event is recent (the
    in-memory cooldown still applies); False on import."""
    config = app.state.config
    if not post_id or not _enabled(config):
        return
    now = time.monotonic()
    if len(_last_refresh) > 10000:
        for key in [k for k, at in _last_refresh.items() if now - at > _cooldown(config)]:
            del _last_refresh[key]
    wait = _cooldown(config) - (now - _last_refresh.get(post_id, float("-inf")))
    if wait > 0:
        if interaction and post_id not in _waiting:
            _waiting.add(post_id)
            _in_background(_after_cooldown(app, post_id, wait))
        return
    _last_refresh[post_id] = now
    _in_background(_run(app, post_id, interaction=interaction, delay=SETTLE_SECONDS if interaction else 0))
