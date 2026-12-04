"""Making Matrix media public for Nostr, without storing it anywhere else.

Nostr events carry plain URLs, so a local user's avatar or post image has
to be fetchable by anyone. The bridge serves such files at
``<relay http base>/<sha256>.<ext>``, the Blossom (BUD-01) URL shape, so
Blossom-aware clients can also find them by hash. The bytes stay in the
Matrix media repository: the ``blobs`` table only maps a hash to its
``mxc://`` URI (see ``bridge.media_routes``).

Images are cleaned before they're published. A photo's EXIF block often
holds GPS coordinates, and a Matrix room may be private where a Nostr
profile or post never is. So an image with metadata, in a format clients
can't be counted on to show, or too large, is re-encoded (rotation
applied, metadata dropped). The re-encoded file is uploaded back into
Matrix, so its bytes and hash are fixed from then on: running an encoder
again later couldn't promise the same bytes.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import FastAPI
from PIL import Image, ImageOps

from bridge.homeserver_client import HomeserverError
from bridge.repository import Blob
from bridge.users import bot_mxid

logger = logging.getLogger(__name__)

# Profile pictures and banners: small enough for every client to load
# quickly, large enough to look sharp.
PROFILE_IMAGE_MAX_BYTES = 1_000_000
# Custom emoji are often animated GIFs over a megabyte; flattening one to a
# still frame loses what it's for.
EMOJI_IMAGE_MAX_BYTES = 5_000_000

_PASSTHROUGH_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}
EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "video/quicktime": "mov",
    "application/pdf": "pdf",
    "image/svg+xml": "svg",
}

# (longest side in pixels, JPEG quality), tried in order until the result
# fits. The first step keeps full resolution.
_REENCODE_STEPS = ((None, 90), (2000, 85), (2000, 75), (1600, 75), (1280, 70), (1024, 65), (800, 60), (600, 50))


@dataclass(frozen=True)
class PreparedImage:
    data: bytes
    mime_type: str
    width: int
    height: int
    # False: `data` is the original file, untouched.
    reencoded: bool


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)


def _prepare_image(data: bytes, max_bytes: int) -> PreparedImage | None:
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception:  # Pillow raises a wide assortment for bad input
        logger.info("Could not decode image", exc_info=True)
        return None
    mime_type = _PASSTHROUGH_FORMATS.get(image.format or "")
    has_metadata = bool(image.getexif()) or "exif" in image.info or "xmp" in image.info
    animated = getattr(image, "is_animated", False)
    if mime_type and len(data) <= max_bytes and (not has_metadata or animated):
        # Animated images keep their frames; Pillow can't re-encode every
        # animation faithfully, and GIF/WebP animations rarely carry GPS.
        return PreparedImage(data, mime_type, image.width, image.height, reencoded=False)
    if animated:
        shrunk = _shrink_animation(image, max_bytes)
        if shrunk is not None:
            return shrunk

    image = ImageOps.exif_transpose(image)
    if _has_alpha(image):
        # Keep transparency (an avatar's round cut-out, a logo): PNG, if
        # that fits.
        rgba = image.convert("RGBA")
        buffer = io.BytesIO()
        rgba.save(buffer, format="PNG", optimize=True)
        if buffer.tell() <= max_bytes:
            return PreparedImage(buffer.getvalue(), "image/png", rgba.width, rgba.height, reencoded=True)
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
    else:
        image = image.convert("RGB")
    for longest_side, quality in _REENCODE_STEPS:
        candidate = image
        if longest_side is not None and max(image.size) > longest_side:
            candidate = image.copy()
            candidate.thumbnail((longest_side, longest_side), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        candidate.save(buffer, format="JPEG", quality=quality, optimize=True)
        if buffer.tell() <= max_bytes:
            return PreparedImage(buffer.getvalue(), "image/jpeg", candidate.width, candidate.height, reencoded=True)
    return None


def _shrink_animation(image: Image.Image, max_bytes: int) -> PreparedImage | None:
    """An animation too big to pass through, made smaller as an animated
    GIF (frames, timings and loop kept), or ``None`` if it won't fit."""
    from PIL import ImageSequence

    try:
        frames = [(frame.convert("RGBA"), frame.info.get("duration", image.info.get("duration", 100)))
                  for frame in ImageSequence.Iterator(image)]
    except Exception:
        logger.info("Could not read an animation's frames", exc_info=True)
        return None
    for side in (512, 384, 256, 192, 128):
        resized = []
        for frame, _duration in frames:
            copy = frame.copy()
            copy.thumbnail((side, side), Image.Resampling.LANCZOS)
            resized.append(copy)
        buffer = io.BytesIO()
        resized[0].save(buffer, format="GIF", save_all=True, append_images=resized[1:],
                        duration=[d for _f, d in frames], loop=image.info.get("loop", 0), disposal=2, optimize=True)
        if buffer.tell() <= max_bytes:
            return PreparedImage(buffer.getvalue(), "image/gif", resized[0].width, resized[0].height, reencoded=True)
    return None


async def prepare_image(data: bytes, *, max_bytes: int) -> PreparedImage | None:
    """``data`` cleaned and sized for publishing, or ``None`` if it isn't
    a decodable image or can't be made small enough."""
    return await asyncio.to_thread(_prepare_image, data, max_bytes)


def blob_url(base: str, sha256: str, mime_type: str) -> str:
    extension = EXTENSIONS.get(mime_type)
    return f"{base}/{sha256}.{extension}" if extension else f"{base}/{sha256}"


@dataclass(frozen=True)
class PublishedImage:
    """An image now served publicly: its URL, and what an ``imeta`` tag or
    profile needs to know about it."""

    url: str
    sha256: str
    mime_type: str
    size: int
    width: int
    height: int
    mxc: str


async def publish_matrix_image(app: FastAPI, mxc: str, *, max_bytes: int, base: str = "") -> PublishedImage | None:
    """Make the Matrix image at ``mxc`` publicly fetchable. Returns ``None``
    if it can't be downloaded or isn't a usable image."""
    homeserver = app.state.homeserver
    try:
        download = await homeserver.download_media(mxc)
    except HomeserverError:
        logger.warning("Could not download %s", mxc, exc_info=True)
        return None
    if download is None:
        return None
    image = await prepare_image(download.content, max_bytes=max_bytes)
    if image is None:
        return None
    stored_mxc = mxc
    if image.reencoded:
        extension = EXTENSIONS.get(image.mime_type, "bin")
        try:
            stored_mxc = await homeserver.upload_media(
                image.data, image.mime_type, f"image.{extension}", as_user_id=bot_mxid(app.state.config)
            )
        except HomeserverError:
            logger.warning("Could not store the cleaned copy of %s", mxc, exc_info=True)
            return None
    sha256 = hashlib.sha256(image.data).hexdigest()
    await app.state.repository.put_blob(
        Blob(sha256, stored_mxc, image.mime_type, len(image.data), datetime.now(timezone.utc).isoformat())
    )
    return PublishedImage(
        url=blob_url(base or app.state.config.nostr.relay_http_base, sha256, image.mime_type),
        sha256=sha256,
        mime_type=image.mime_type,
        size=len(image.data),
        width=image.width,
        height=image.height,
        mxc=stored_mxc,
    )


# -- media in posts --------------------------------------------------------------

# Images in posts may be bigger than profile pictures: they're shown large.
POST_IMAGE_MAX_BYTES = 5_000_000


class MediaProblem(Exception):
    """A file that can't be published; the message is safe to show."""


class EncryptedMedia(MediaProblem):
    """The file is end-to-end encrypted and has no decrypted copy yet: not a
    refusal, a question for its sender (bridge.encrypted_media.hold)."""

    def __init__(self) -> None:
        super().__init__("it's end-to-end encrypted, and the bridge can't read encrypted files")


def format_size(size: int) -> str:
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("kB", 1 << 10)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size} bytes"


async def publish_matrix_media(app: FastAPI, content: dict, base: str = "") -> PublishedImage:
    """Make the file a media message carries publicly fetchable. Images are
    cleaned (``publish_matrix_image``); video, audio and other files are
    served as they are. Raises ``MediaProblem``."""
    if "file" in content and not isinstance(content.get("url"), str):
        from bridge.encrypted_media import encrypted_file

        if encrypted_file(content) is not None:
            raise EncryptedMedia()
        raise MediaProblem("it's end-to-end encrypted, and the bridge can't read encrypted files")
    mxc = content.get("url")
    if not isinstance(mxc, str) or not mxc.startswith("mxc://"):
        raise MediaProblem("it has no file attached")
    limit = app.state.config.nostr.max_media_mb * 1024 * 1024
    info = content.get("info") if isinstance(content.get("info"), dict) else {}
    declared = info.get("size")
    if isinstance(declared, int) and declared > limit:
        raise MediaProblem(f"it's {format_size(declared)}, more than the {format_size(limit)} this server allows")

    if content.get("msgtype") == "m.image":
        image = await publish_matrix_image(app, mxc, max_bytes=min(POST_IMAGE_MAX_BYTES, limit), base=base)
        if image is not None:
            return image
        # Not an image Pillow can read (an SVG, say): publish it as a file.

    try:
        download = await app.state.homeserver.download_media(mxc)
    except HomeserverError as exc:
        raise MediaProblem("the file couldn't be fetched from the homeserver") from exc
    if download is None:
        raise MediaProblem("the file couldn't be found on the homeserver")
    if len(download.content) > limit:
        raise MediaProblem(
            f"it's {format_size(len(download.content))}, more than the {format_size(limit)} this server allows"
        )
    mime_type = info.get("mimetype") if isinstance(info.get("mimetype"), str) else None
    mime_type = (mime_type or download.content_type or "application/octet-stream").split(";")[0].strip().lower()
    sha256 = hashlib.sha256(download.content).hexdigest()
    await app.state.repository.put_blob(
        Blob(sha256, mxc, mime_type, len(download.content), datetime.now(timezone.utc).isoformat())
    )
    width, height = info.get("w"), info.get("h")
    return PublishedImage(
        url=blob_url(base or app.state.config.nostr.relay_http_base, sha256, mime_type),
        sha256=sha256,
        mime_type=mime_type,
        size=len(download.content),
        width=width if isinstance(width, int) else 0,
        height=height if isinstance(height, int) else 0,
        mxc=mxc,
    )
