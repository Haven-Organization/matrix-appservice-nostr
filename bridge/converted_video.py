"""Videos Nostr apps can't play, published as MP4 (``bridge.video_conversion``).

A user's new post whose video isn't MP4 or WebM is held, converted, and
then published with the MP4. Up to ``bridge.video_conversion_max_mb``;
larger ones, and ones that can't be converted, go out as they are, with a
notice in the post's thread.

The sibling bridges sharing this server (``encrypted_media.bridges``) share
one converted copy, as they share decrypted files (``bridge.encrypted_media``):
each waits its turn (``wait_seconds`` times its place in the list), then
looks for an announcement under the post. A copy already made is used; one
being made is waited for (at most 10 minutes); one that failed means the
original goes out. With none, this bridge converts the video itself and
announces the result.

"Source mxc -> MP4" is remembered under ``video_conversion.RECORD_KEY`` in
the key-value store, so a video is converted once however often it's posted.
Edits use a known copy, or the original; they're never converted.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI

from bridge.homeserver_client import HomeserverError
from bridge.messages import notice
from bridge.tasks import run_in_background
from bridge.users import bot_mxid, is_bot
from bridge.video_conversion import (
    ANNOUNCE_TYPE,
    MP4,
    RECORD_KEY,
    convert_to_mp4,
    is_video,
    max_bytes,
    mp4_filename,
    notice_text,
    playable,
    should_convert,
)

logger = logging.getLogger(__name__)

NETWORK = "nostr"
# Set once the notice about an unconverted video is sent under a post.
NOTICE_KEY = "converted_video_notice:{}"
# How long a post waits for another bridge's conversion before going out as it is.
FALLBACK_SECONDS = 600


@dataclass(frozen=True)
class Prepared:
    """What to publish: the content, with the MP4 in place of the video when
    there is one. ``notice``: the video goes out unconverted, so say so once
    it's published (``tell``)."""

    content: dict[str, Any]
    notice: bool = False


@dataclass
class _Waiting:
    # Posts held until their video is converted, and the video's mxc, by event ID.
    posts: dict[str, tuple[dict[str, Any], str]] = field(default_factory=dict)
    # Their 10-minute fallbacks, while another bridge converts.
    fallbacks: dict[str, asyncio.TimerHandle] = field(default_factory=dict)
    # Posts being published again unconverted.
    as_is: set[str] = field(default_factory=set)
    # Conversions under way here, by source mxc: a second post of the same
    # video (an MSC4501 reply's copy, say) waits for the first.
    converting: dict[str, asyncio.Future] = field(default_factory=dict)


def _waiting(app: FastAPI) -> _Waiting:
    state = getattr(app.state, "converted_videos", None)
    if state is None:
        state = app.state.converted_videos = _Waiting()
    return state


def _source(content: dict[str, Any]) -> str | None:
    url = content.get("url")
    return url if isinstance(url, str) and url.startswith("mxc://") else None


def _info(content: dict[str, Any]) -> dict[str, Any]:
    info = content.get("info")
    return info if isinstance(info, dict) else {}


def _needs_mp4(content: dict[str, Any]) -> bool:
    return is_video(content) and _source(content) is not None and not playable(NETWORK, _info(content).get("mimetype"))


async def known_copy(app: FastAPI, source: str) -> tuple[str, dict[str, Any]] | None:
    """The MP4 made of the video at ``source``: its mxc and info."""
    stored = await app.state.repository.get_state(RECORD_KEY.format(source))
    if not stored:
        return None
    try:
        record = json.loads(stored)
    except ValueError:
        return None
    url = record.get("url") if isinstance(record, dict) else None
    if not isinstance(url, str) or not url.startswith("mxc://"):
        return None
    info = record.get("info") if isinstance(record.get("info"), dict) else {}
    return url, info


async def _remember(app: FastAPI, source: str, url: str, info: dict[str, Any]) -> None:
    await app.state.repository.set_state(RECORD_KEY.format(source), json.dumps({"url": url, "info": info}))


def _with_copy(content: dict[str, Any], url: str, info: dict[str, Any]) -> dict[str, Any]:
    changed = {k: v for k, v in content.items() if k != "file"}
    changed["url"] = url
    changed["info"] = {**{k: v for k, v in info.items() if k in ("size", "w", "h", "duration")}, "mimetype": MP4}
    return changed


async def with_known_copy(app: FastAPI, content: dict[str, Any]) -> dict[str, Any]:
    """``content`` with the MP4 of its video, if one was made already."""
    if not _needs_mp4(content):
        return content
    known = await known_copy(app, _source(content) or "")
    return _with_copy(content, *known) if known else content


async def prepare(app: FastAPI, event: dict[str, Any], content: dict[str, Any], *, edit: bool = False) -> Prepared | None:
    """What to publish of ``content`` (``event``'s media, already decrypted
    if it was encrypted). ``None``: held while its video is converted, and
    published again afterwards. ``edit``: never held, never a notice."""
    if not _needs_mp4(content):
        return Prepared(content)
    source = _source(content) or ""
    known = await known_copy(app, source)
    if known is not None:
        return Prepared(_with_copy(content, *known))
    if edit:
        return Prepared(content)
    event_id = event.get("event_id", "")
    waiting = _waiting(app)
    if event_id in waiting.as_is:
        return Prepared(content, notice=True)
    size = _info(content).get("size")
    size = size if isinstance(size, int) and not isinstance(size, bool) else None
    setting = app.state.config.bridge.video_conversion_max_mb
    mime = _info(content).get("mimetype")
    # An unknown size is checked once the video is downloaded.
    if not (should_convert(NETWORK, mime, size, setting) or (size is None and max_bytes(setting))):
        return Prepared(content, notice=True)
    if event_id not in waiting.posts:
        waiting.posts[event_id] = (event, source)
        run_in_background(app, _in_turn(app, event, content), name=f"convert video {event_id[:12]}")
    return None


async def tell(app: FastAPI, room_id: str, event_id: str) -> None:
    """The notice under a post whose video went out unconverted: once."""
    repository = app.state.repository
    key = NOTICE_KEY.format(event_id)
    if await repository.get_state(key):
        return
    await repository.set_state(key, "1")
    root = await _thread_root(app, room_id, event_id)
    await notice(app, room_id, notice_text(NETWORK), extra={"m.relates_to": {
        "rel_type": "m.thread", "event_id": root, "is_falling_back": True, "m.in_reply_to": {"event_id": event_id}}})


async def _thread_root(app: FastAPI, room_id: str, event_id: str) -> str:
    """The thread the notice goes in: the post's own thread if it is a
    reply in one (a thread can't start from an event in another), else a
    new one under the post."""
    try:
        post = await app.state.homeserver.get_event(room_id, event_id, as_user_id=bot_mxid(app.state.config))
    except HomeserverError:
        return event_id
    relation = ((post or {}).get("content") or {}).get("m.relates_to") or {}
    root = relation.get("event_id") if isinstance(relation, dict) and relation.get("rel_type") == "m.thread" else None
    return root if isinstance(root, str) and root else event_id


# Taking turns with the sibling bridges.


def _bridges(app: FastAPI) -> tuple[str, ...]:
    return app.state.config.encrypted_media.bridges


def _others(app: FastAPI) -> set[str]:
    return {b for b in _bridges(app) if not is_bot(app.state.config, b)}


def _rank(app: FastAPI) -> int:
    bridges, bot = _bridges(app), bot_mxid(app.state.config)
    return bridges.index(bot) if bot in bridges else 0


async def _announcements(app: FastAPI, room_id: str, event_id: str, source: str) -> list[dict[str, Any]]:
    """Other bridges' announcements about the post's video."""
    try:
        page = await app.state.homeserver.get_relations(room_id, event_id, ANNOUNCE_TYPE,
                                                        as_user_id=bot_mxid(app.state.config))
    except HomeserverError:
        return []
    others = _others(app)
    return [e.get("content") or {} for e in page.get("chunk") or []
            if e.get("sender") in others and (e.get("content") or {}).get("source_url") == source]


async def _announce(app: FastAPI, room_id: str, event_id: str, source: str, **fields: Any) -> None:
    """No ``url``: a conversion is under way."""
    try:
        await app.state.homeserver.send_message_event(room_id, {
            "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": event_id}, "source_url": source, **fields,
        }, as_user_id=bot_mxid(app.state.config), event_type=ANNOUNCE_TYPE)
    except HomeserverError:
        logger.warning("Could not announce the converted video of %s", source, exc_info=True)


async def _in_turn(app: FastAPI, event: dict[str, Any], content: dict[str, Any]) -> None:
    room_id, event_id = event.get("room_id", ""), event.get("event_id", "")
    source = _source(content) or ""
    try:
        rank = _rank(app)
        if rank:
            await asyncio.sleep(rank * app.state.config.encrypted_media.wait_seconds)
        if event_id not in _waiting(app).posts:
            return  # published meanwhile, with a copy announced live
        found = await _announcements(app, room_id, event_id, source)
        done = next((a for a in found if isinstance(a.get("url"), str) and a["url"].startswith("mxc://")), None)
        if done is not None:
            await _remember(app, source, done["url"], done.get("info") if isinstance(done.get("info"), dict) else {})
            await _publish(app, event_id)
        elif any(a.get("failed") is True for a in found):
            await _publish(app, event_id, as_is=True)
        elif found:
            # Another bridge is converting it: its announcement publishes the post.
            _wait_for_sibling(app, event_id)
        else:
            await _convert(app, room_id, event_id, content, source)
    except Exception:
        logger.exception("Converting the video of %s failed", event_id)
        await _publish(app, event_id, as_is=True)


def _wait_for_sibling(app: FastAPI, event_id: str) -> None:
    waiting = _waiting(app)
    if event_id not in waiting.posts or event_id in waiting.fallbacks:
        return
    waiting.fallbacks[event_id] = asyncio.get_running_loop().call_later(
        FALLBACK_SECONDS, lambda: run_in_background(app, _publish(app, event_id, as_is=True), name="video fallback"))


async def _convert(app: FastAPI, room_id: str, event_id: str, content: dict[str, Any], source: str) -> None:
    converting = _waiting(app).converting
    if source in converting:
        await asyncio.shield(converting[source])
        await _publish(app, event_id, as_is=await known_copy(app, source) is None)
        return
    converting[source] = asyncio.get_running_loop().create_future()
    try:
        await _convert_once(app, room_id, event_id, content, source)
    finally:
        future = converting.pop(source)
        if not future.done():
            future.set_result(None)


async def _convert_once(app: FastAPI, room_id: str, event_id: str, content: dict[str, Any], source: str) -> None:
    info = _info(content)
    size = info.get("size") if isinstance(info.get("size"), int) and not isinstance(info.get("size"), bool) else None
    setting = app.state.config.bridge.video_conversion_max_mb
    if size is not None and _others(app):
        await _announce(app, room_id, event_id, source)
    try:
        download = await app.state.homeserver.download_media(source)
    except HomeserverError:
        download = None
    if download is None:
        logger.warning("Could not download the video %s to convert it", source)
        await _announce(app, room_id, event_id, source, failed=True)
        await _publish(app, event_id, as_is=True)
        return
    if size is None:
        if not should_convert(NETWORK, info.get("mimetype"), len(download.content), setting):
            await _publish(app, event_id, as_is=True)  # too large
            return
        if _others(app):
            await _announce(app, room_id, event_id, source)
    converted = await convert_to_mp4(download.content)
    url = None
    if converted is not None:
        name = content.get("filename") if isinstance(content.get("filename"), str) else content.get("body")
        try:
            url = await app.state.homeserver.upload_media(converted.data, MP4, mp4_filename(str(name or "")),
                                                          as_user_id=bot_mxid(app.state.config))
        except HomeserverError:
            logger.warning("Could not upload the converted video of %s", source, exc_info=True)
    if converted is None or url is None:
        await _announce(app, room_id, event_id, source, failed=True)
        await _publish(app, event_id, as_is=True)
        return
    await _remember(app, source, url, converted.info())
    await _announce(app, room_id, event_id, source, url=url, info=converted.info())
    logger.info("Converted the video of %s to %s", event_id, url)
    await _publish(app, event_id)


async def _publish(app: FastAPI, event_id: str, *, as_is: bool = False) -> None:
    """The held post handled again: with the MP4 now known, or (``as_is``)
    with its original video and the notice. Only once, and never a post
    that's already out."""
    from bridge.appservice_routes import handle_event

    waiting = _waiting(app)
    held = waiting.posts.pop(event_id, None)
    fallback = waiting.fallbacks.pop(event_id, None)
    if fallback is not None:
        fallback.cancel()
    if held is None or await app.state.repository.get_event_by_matrix_event(event_id) is not None:
        return
    if as_is:
        waiting.as_is.add(event_id)
    try:
        await handle_event(SimpleNamespace(app=app), held[0])
    except Exception:
        logger.exception("Publishing %s after converting its video failed", event_id)
    finally:
        waiting.as_is.discard(event_id)


async def on_announce(app: FastAPI, event: dict[str, Any]) -> None:
    """A sibling bridge's announcement: its copy remembered, and a post
    waiting for it published."""
    sender = event.get("sender", "")
    if sender not in _bridges(app) or is_bot(app.state.config, sender):
        return
    content = event.get("content") or {}
    relation = content.get("m.relates_to") or {}
    post_id, source, url = relation.get("event_id"), content.get("source_url"), content.get("url")
    if relation.get("rel_type") != ANNOUNCE_TYPE or not isinstance(post_id, str) or not isinstance(source, str):
        return
    if isinstance(url, str) and url.startswith("mxc://"):
        await _remember(app, source, url, content.get("info") if isinstance(content.get("info"), dict) else {})
    held = _waiting(app).posts.get(post_id)
    if held is None or held[1] != source:
        return
    if isinstance(url, str) and url.startswith("mxc://"):
        await _publish(app, post_id)
    elif content.get("failed") is True:
        await _publish(app, post_id, as_is=True)

