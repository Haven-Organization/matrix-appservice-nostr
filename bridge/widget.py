"""The bridge's room widget: a small web app any widget-capable client
(Element, ...) shows in a room, with the same layout and sections as the
sibling bridges' widgets (the page itself is ``bridge.widget_page``):

- Home: browsing Nostr (``bridge.widget_browse``) and importing posts.
- Profile: the user's IDs, editing their profiles, who they follow.
- Communities: their Concord communities and NIP-29 groups.
- Settings: what the room they're in is for, getting back into their
  rooms, DM filters, and keys: importing an existing one (``nsec``, or
  ``ncryptsec`` with its password), connecting a remote signer
  (``bunker://``), and exporting one. Keys never go through a room
  message; they travel only over HTTPS, between the page and the bridge.
- Admin: third-party access and bans, every ID and bridge room, the
  backstage space, and the bridge's settings (``bridge.bridge_settings``).

Nothing the page's URL says is trusted. The page asks its client for a
Matrix OpenID token, which the homeserver itself vouches for, and trades
it for a session, which every call needs. The page is the same wherever
it is opened; what is about a room asks the user to choose one, which they
have to be joined to. Actions run the same handlers as the commands, whose
answers the page shows. Admin calls check admin status on every request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from bridge import domains
from bridge.additional_domains import is_local_server
from bridge import ids, keys
from bridge.admins import is_admin
from bridge.homeserver_client import HomeserverError
from bridge.nostr import nip19
from bridge.users import bot_mxid, local_servers_text
from bridge import widget_outsiders, widget_prefs
from bridge.widget_answers import AnsweringRoute, asked_by, needs_room, room_in
from bridge.widget_limits import limit
from bridge.widget_page import PAGE as _PAGE
from bridge.widget_ui import API_MIN, API_VERSION, add_bundle_routes, font_response

logger = logging.getLogger(__name__)

# Reading, and keeping the browse list, are for anyone who may open the widget.
_OPEN_TO_ALL = ("/widget/api/session", "/widget/api/browse/", "/widget/api/known/", "/widget/api/prefs")
# What a third party may do at shadow tier, as with the commands
# (``commands._third_party_refused``); anything not named here takes a full grant.
_SHADOW_TIER = frozenset(f"/widget/api/{name}" for name in (
    "follow", "unfollow", "block", "import", "import_follows", "switch", "rejoin_room", "general_settings",
    "notification_settings", "communities/join", "communities/leave",
    # The posts' buttons: what reacting and replying in Matrix does. Repost
    # and quote check for a Profile Room themselves (post/prepare). A grant
    # for the user or their homeserver, never a room's (asked with no room).
    "post/mine", "post/prepare", "post/react", "post/reply", "post/own", "post/edit", "post/delete",
))


async def require_grant(request: Request) -> None:
    """Every action here is one a command does, so it is for whom the
    command is: a user of this homeserver, or a third party with a grant
    for it. Checked for all of them in one place, as the handlers they
    share don't check."""
    from bridge import shadow_ids

    path = request.url.path
    if request.method in ("GET", "HEAD", "OPTIONS") or path.startswith(_OPEN_TO_ALL):
        return
    user = user_of_session(request.headers.get("authorization", "").removeprefix("Bearer ").strip())
    if user is None:
        return  # refused by the route itself
    config = request.app.state.config
    # Taking an ID down is always up to its owner.
    if not shadow_ids.is_third_party(config, user) or path == "/widget/api/delete_profile":
        return
    tier = await shadow_ids.resolve_third_party_tier(request.app, user) if config.bridge.third_party_access else None
    if tier is None:
        raise HTTPException(403, f"This is only for users of {local_servers_text(config)}.")
    if tier == shadow_ids.MATRIX_ONLY:
        # Read-only: browsing (the GETs and _OPEN_TO_ALL above) and delete_profile.
        raise HTTPException(403, shadow_ids.MATRIX_ONLY_REFUSAL)
    if tier != "full" and path not in _SHADOW_TIER:
        raise HTTPException(403, "Your access to this bridge doesn't include that.")


# About the room they name, which the user chose, or asked to be confirmed there.
_ROOM_ACTIONS = frozenset(f"/widget/api/{name}" for name in ("backfill", "rename", "unlink", "delete_profile", "communities/concord/channel"))


async def require_room(request: Request) -> None:
    await needs_room(request, _ROOM_ACTIONS)


router = APIRouter(dependencies=[Depends(require_grant), Depends(require_room)], route_class=AnsweringRoute)

# A widget session lasts while it's used: each use (and an open widget's
# ping every few minutes) pushes its end back, up to a day after the last.
# Sessions are kept in bridge_state, under a hash of the token, so a
# restart doesn't sign anyone out.
_SESSION_TTL = 24 * 3600
_PERSIST_EVERY = 600  # seconds an expiry may move before it's written again
_SESSION_KEY = "widget:session:{}"
_sessions: dict[str, tuple[str, float]] = {}  # token hash -> (user, expires)
_persisted: dict[str, float] = {}
_persist: Any = None  # set by load_sessions: writes (hash, user, expires) or (hash, None, 0) to delete
# scrypt cost an imported ncryptsec may ask for: 2^18 (256 MB). Higher costs
# would let one paste tie up the server's memory.
_MAX_IMPORT_LOG_N = 18


def _hash(session_id: str) -> str:
    import hashlib

    return hashlib.sha256(session_id.encode()).hexdigest()


async def load_sessions(app: Any) -> None:
    """The sessions kept from before a restart, and keeping new ones."""

    repository = app.state.repository
    now = time.time()
    for key, value in await repository.list_state(_SESSION_KEY.format("")):
        digest = key.rsplit(":", 1)[1]
        try:
            user, expires = json.loads(value)
        except (ValueError, TypeError):
            continue
        if expires > now:
            _sessions[digest] = (user, expires)
            _persisted[digest] = expires
        else:
            await repository.delete_state(key)

    def persist(digest: str, user: str | None, expires: float) -> None:
        async def write() -> None:
            try:
                if user is None:
                    await repository.delete_state(_SESSION_KEY.format(digest))
                else:
                    await repository.set_state(_SESSION_KEY.format(digest), json.dumps([user, expires]))
            except Exception:
                logger.info("Could not keep a widget session", exc_info=True)

        try:
            asyncio.get_running_loop().create_task(write())
        except RuntimeError:
            return False  # not on the server's loop: written next time
        return True

    global _persist
    _persist = persist


# Sessions of users of other homeservers: short, and not kept through a
# restart. Those without a grant here are outsiders.
_foreign: set[str] = set()
_outsiders: set[str] = set()
_FOREIGN_TTL = 3600


def _keep(digest: str, user: str, expires: float) -> None:
    if digest in _foreign:
        return
    _sessions[digest] = (user, expires)
    if _persist is not None and expires - _persisted.get(digest, 0) >= _PERSIST_EVERY:
        if _persist(digest, user, expires):
            _persisted[digest] = expires


def _new_session(user: str, *, foreign: bool = False, outsider: bool = False) -> str:
    now = time.time()
    for digest, (_u, expires) in list(_sessions.items()):
        if expires < now:
            del _sessions[digest]
            _persisted.pop(digest, None)
            if _persist is not None:
                _persist(digest, None, 0)
    _foreign.intersection_update(_sessions)
    _outsiders.intersection_update(_sessions)
    if outsider and len(_outsiders) >= widget_outsiders.MAX_SESSIONS:
        raise HTTPException(429, "Too many users of other homeservers are signed in right now. Try again later.")
    session_id = secrets.token_urlsafe(32)
    if foreign:
        digest = _hash(session_id)
        _sessions[digest] = (user, now + _FOREIGN_TTL)
        _foreign.add(digest)
        if outsider:
            _outsiders.add(digest)
        return session_id
    _keep(_hash(session_id), user, now + _SESSION_TTL)
    return session_id


def _entry_user(digest: str) -> str | None:
    entry = _sessions.get(digest)
    now = time.time()
    if entry is None or now > entry[1]:
        return None
    _keep(digest, entry[0], now + _SESSION_TTL)
    return entry[0]


def user_of_session(session_id: str) -> str | None:
    """The Matrix user a widget session belongs to, if it's still valid
    (and, being used, it lasts longer). Not an outsider's, which is good
    for little (``widget_outsiders``)."""
    digest = _hash(session_id or "")
    return None if digest in _outsiders else _entry_user(digest)


def _session_user(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Missing session; reload the widget.")
    digest = _hash(auth[7:].strip())
    user = _entry_user(digest)
    if user is None:
        raise HTTPException(401, "Session expired; reload the widget.")
    if digest in _outsiders:
        widget_outsiders.check(request, user)
    limit(request, user)
    asked_by(user)
    return user


def _is_outsider(request: Request) -> bool:
    return _hash(request.headers.get("authorization", "")[7:].strip()) in _outsiders


async def _member(request: Request, room_id: str) -> str:
    """The session's user, provided they are joined to ``room_id``, the
    room they chose."""
    user = _session_user(request)
    if room_in(room_id) != room_id:
        raise HTTPException(400, "That isn't a room.")
    try:
        member = await request.app.state.homeserver.get_room_state(
            room_id, "m.room.member", user, as_user_id=bot_mxid(request.app.state.config)
        )
    except HomeserverError:
        member = None
    if (member or {}).get("membership") != "join":
        from bridge.domain_bots import acting_bot

        raise HTTPException(403, f"You and {await acting_bot(request.app, room_id)} both need to be in that room.")
    return user


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "That isn't a request.")
    return body


def _rate_limit_keys(request: Request, user: str) -> None:
    """Key imports and exports per user: a password-protected key costs
    real work to open, and nobody needs more than a few tries."""
    store = _attempts(request)
    now = time.monotonic()
    attempts = [t for t in store.get(user, []) if now - t < 600]
    if len(attempts) >= 10:
        raise HTTPException(429, "Too many attempts; wait a few minutes.")
    attempts.append(now)
    store[user] = attempts


def _attempts(request: Request) -> dict[str, list[float]]:
    state = request.app.state
    if not hasattr(state, "key_attempts"):
        state.key_attempts = {}
    return state.key_attempts


async def _own_id(request: Request, user: str, reference: Any):
    if not isinstance(reference, (str, int)):
        raise HTTPException(400, "Which ID?")
    found = await ids.find_own_id(request.app, user, str(reference))
    if found is None:
        raise HTTPException(404, "You don't have that ID.")
    return found


# -- sign-in -----------------------------------------------------------------------


@router.post("/widget/api/session")
async def session(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    token = body.get("access_token") if isinstance(body, dict) else None
    server = body.get("matrix_server_name") if isinstance(body, dict) else None
    config = request.app.state.config
    if not isinstance(token, str) or not token or not isinstance(server, str):
        raise HTTPException(403, "Could not verify who you are.")
    # Any of this homeserver's server names is verified by it, as its own.
    foreign = not is_local_server(config, server)
    outsider = read_only = False
    if not foreign:
        host = None if server.lower() == config.homeserver.server_name.lower() else server.lower()
        user = await request.app.state.homeserver.verify_openid_token(token, host=host)
        if user is None or ":" not in user or not is_local_server(config, user.split(":", 1)[1]):
            raise HTTPException(403, "Could not verify who you are with the homeserver.")
    elif config.bridge.widget_other_homeservers:
        from bridge import shadow_ids

        user = await widget_outsiders.verify(request, server, token)
        tier = await shadow_ids.resolve_third_party_tier(request.app, user) if config.bridge.third_party_access else None
        outsider = tier is None
        read_only = tier == shadow_ids.MATRIX_ONLY
    else:
        raise HTTPException(403, f"This widget only works for accounts on {local_servers_text(config)}.")
    session_id = _new_session(user, foreign=foreign, outsider=outsider)
    return JSONResponse({
        "session_id": session_id, "matrix_user_id": user, "outsider": outsider,
        # Matrix-only access: signed in to browse, but every action is refused.
        "read_only": read_only, "api": API_VERSION, "api_min": API_MIN,
    })


@router.get("/widget/api/ping")
async def ping(request: Request) -> dict[str, bool]:
    """An open widget checking in, so its session lasts while it's open."""
    _session_user(request)
    return {"ok": True}


# -- what the page shows --------------------------------------------------------------


async def _profile_fields(app, nostr_id) -> dict[str, str]:
    """An ID's profile as it's published (its kind 0), rebuilt from the
    index: name, about, picture and banner URLs and so on."""
    from bridge.event_sources import rebuild
    from bridge.remote import parse_profile

    row = await app.state.repository.get_latest_event(nostr_id.pubkey, 0)
    if row is None:
        return {}
    try:
        rebuilt = await rebuild(app, row)
    except Exception:
        logger.info("Could not rebuild the profile of %s", nostr_id.name, exc_info=True)
        return {}
    return parse_profile(rebuilt.event) if rebuilt.status == "ok" else {}


def _https(url: str | None) -> str | None:
    return url if isinstance(url, str) and url.startswith("https://") else None


async def _room_kind(app, user: str, room_id: str, owned) -> dict[str, Any]:
    """What a room is to the bridge, for the actions there are for it."""
    from bridge import communities

    repository = app.state.repository
    profile = await repository.get_id_for_profile_room(room_id)
    if profile is not None:
        return {"kind": "profile", "id": profile.name, "mine": profile.matrix_user_id == user,
                "number": ids.id_number(owned, profile) if profile.matrix_user_id == user else None}
    remote = await repository.get_remote_account_for_room(room_id)
    if remote is not None:
        following = [i.name for i in owned if remote.pubkey in await repository.list_follows(i.id)]
        blocked = [i.name for i in owned if remote.pubkey in await repository.list_blocks(i.id)]
        try:
            name = (await app.state.homeserver.get_profile(remote.ghost_user_id)).get("displayname")
        except HomeserverError:
            name = None
        return {"kind": "remote", "pubkey": remote.pubkey, "npub": nip19.npub_encode(remote.pubkey),
                "nip05": remote.nip05, "name": name, "following": following, "blocked": blocked}
    dm = await repository.get_dm_room_info(room_id)
    if dm is not None:
        return {"kind": "dm", "pubkey": dm[1], "npub": nip19.npub_encode(dm[1])}
    rooms = await repository.get_user_rooms(user)
    if room_id in (rooms.notifications_room_id, rooms.space_room_id):
        return {"kind": "notifications" if room_id == rooms.notifications_room_id else "space"}
    found = await communities.find(app, user, "", room_id)
    if found is not None:
        kind, target = found
        return {"kind": "community" if kind == "concord" else "group", "type": kind,
                "community_id": target.id if kind == "concord" else target.key,
                "name": target.name or target.id}
    return {"kind": "other"}


async def _default_profile(app, user: str, owned) -> dict[str, Any]:
    """What a bare "create profile" would give the user, and whether they
    may: ``access`` is "eligible", "shadow" (a third party whose grant
    doesn't include a profile), "matrix-only" (one with no Nostr identity
    at all: ``problem`` says so, which the shared page shows as it is),
    "not_enabled" (this server leaves them out) or "none"."""
    from bridge import shadow_ids

    config = app.state.config
    access = "eligible" if ids.user_allowed(config, user) else "not_enabled"
    if shadow_ids.is_third_party(config, user):
        tier = await shadow_ids.resolve_third_party_tier(app, user) if config.bridge.third_party_access else None
        access = {"full": access, "shadow": "shadow", shadow_ids.MATRIX_ONLY: shadow_ids.MATRIX_ONLY}.get(tier or "", "none")
    local, _, server = user.removeprefix("@").partition(":")
    name = shadow_ids.default_id_name(config, user)
    if len(owned) == 1 and not owned[0].profile_room_id:
        name = owned[0].name  # the shadow ID it would upgrade
    shown = None
    if access != "none":  # no asking other homeservers for those who only browse
        try:
            shown = (await app.state.homeserver.get_profile(user)).get("displayname")
        except HomeserverError:
            pass
    no_identity = access in ("none", shadow_ids.MATRIX_ONLY)
    answer = {
        "access": access, "handle": f"{local}@{server}" if no_identity else domains.handle(config, name),
        "display_name": shown or local, "custom": access == "eligible",
    }
    if access == shadow_ids.MATRIX_ONLY:
        answer["problem"] = shadow_ids.MATRIX_ONLY_REFUSAL
    # For the combined Create Profile (bridge.create_profile): the user's
    # global Matrix profile, the bot to invite into a room to adopt, and the
    # flag the shared page checks for it.
    from bridge.create_profile import link_bot
    from bridge.profile_sync import global_profile

    answer["matrix"] = await global_profile(app, user) if access == "eligible" else None
    answer["link_bot"] = await link_bot(app, user)
    answer["create_v2"] = True
    # Sibling bridges' bots, trusted to grant the bot power in a room.
    answer["sibling_bots"] = list(config.appservice.other_bot_users)
    return answer


# -- kept for the user (bridge.widget_prefs) ------------------------------------------

_PREFS = frozenset(("relays",))  # the relay list
_PREFS_KEY = "widget_prefs:{}"


@router.get("/widget/api/prefs")
async def get_prefs(request: Request) -> JSONResponse:
    user = _session_user(request)
    kept = widget_prefs.load(await request.app.state.repository.get_state(_PREFS_KEY.format(user)))
    return JSONResponse(widget_prefs.answer(kept, _PREFS))


@router.put("/widget/api/prefs")
async def put_prefs(request: Request) -> JSONResponse:
    user = _session_user(request)
    repository = request.app.state.repository
    key = _PREFS_KEY.format(user)
    stored = await widget_prefs.change(request, widget_prefs.load(await repository.get_state(key)), _PREFS)
    if stored is None:
        await repository.delete_state(key)
    else:
        await repository.set_state(key, stored)
    return JSONResponse({"ok": True})


_AVATAR_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif")


@router.get("/widget/api/my_avatar")
async def my_avatar(request: Request) -> Response:
    """The user's Matrix avatar, for the page to show what their profile
    would look like."""
    return await _profile_image(request, "avatar_url", "No avatar")


async def _profile_image(request: Request, field: str, missing: str) -> Response:
    """One of the user's global Matrix profile images, for the page to
    show what their profile would look like."""
    user = _session_user(request)
    homeserver = request.app.state.homeserver
    try:
        mxc = str((await homeserver.get_profile(user)).get(field) or "")
        download = await homeserver.download_media(mxc) if mxc.startswith("mxc://") else None
    except HomeserverError:
        download = None
    if download is None or download.content_type.split(";", 1)[0].strip().lower() not in _AVATAR_TYPES:
        raise HTTPException(404, missing)
    return Response(download.content, media_type=download.content_type, headers={
        "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff",
    })


@router.get("/widget/api/my_banner")
async def my_banner(request: Request) -> Response:
    """The user's global Matrix banner (MSC4133 ``chat.commet.profile_banner``)."""
    from bridge.profile_sync import GLOBAL_BANNER_FIELD

    return await _profile_image(request, GLOBAL_BANNER_FIELD, "No banner")


@router.get("/widget/api/context")
async def context(request: Request) -> JSONResponse:
    from bridge.importing import may_import
    from bridge.shadow_ids import effective_tier
    from bridge.widget_actions import profile_room

    user = _session_user(request)
    app = request.app
    repository = app.state.repository
    config = app.state.config
    owned = await repository.list_ids_for_user(user)
    active = await ids.active_id(app, user)
    id_list = []
    for n, i in enumerate(owned, start=1):
        fields = await _profile_fields(app, i)
        id_list.append({
            "number": n,
            "name": domains.local_part(i.name),
            "handle": domains.handle(config, i.name),
            "npub": nip19.npub_encode(i.pubkey),
            "pubkey": i.pubkey,
            "active": active is not None and active.id == i.id,
            "key": {"generated": "held by the bridge", "imported": "imported, held by the bridge", "bunker": "in your remote signer"}.get(i.key_origin, i.key_origin),
            "key_origin": i.key_origin,
            "exportable": i.key_origin != "bunker",
            "profile_room": i.profile_room_id,
            "tier": await effective_tier(app, i),
            "followers": await repository.count_followers(i.id),
            "display_name": fields.get("name") or i.name,
            "avatar_url": _https(fields.get("picture")),
        })
    admin = not _is_outsider(request) and await is_admin(config, app.state.homeserver, user)
    return JSONResponse({
        "user": user, "domain": domains.user_domain(config, user), "prefix": config.appservice.command_prefix,
        "ids": id_list, "admin": admin, "is_admin": admin,
        "has_profile": bool(owned), "can_import": await may_import(app, user),
        # Where the post buttons' reposts go: the Active ID's Profile Room.
        "profile_room": await profile_room(app, user),
        "profile": await _default_profile(app, user, owned), "max_ids": config.bridge.max_ids_per_user,
        "web_viewer_url": config.nostr.web_viewer_url,
        "relays": _browse().configured_relays(app),
        # What the page reads besides, when it loads from relays itself.
        "discovery_relays": list(config.nostr.discovery_relays), "search_relays": list(config.nostr.search_relays),
        "backfill_default": config.nostr.backfill_on_follow or 20,
    }, headers={"Cache-Control": "no-store"})


# -- rooms ---------------------------------------------------------------------------


@router.get("/widget/api/rooms")
async def rooms_to_choose(request: Request) -> JSONResponse:
    """The bridged rooms the user can choose from, for what is about one.
    Whether they are in it is checked once it is chosen."""
    user = _session_user(request)
    repository = request.app.state.repository
    config = request.app.state.config
    rooms: list[dict[str, str]] = []
    followed: dict[str, None] = {}
    for nostr_id in await repository.list_ids_for_user(user):
        if nostr_id.profile_room_id:
            rooms.append({"room_id": nostr_id.profile_room_id, "name": domains.handle(config, nostr_id.name), "kind": "Your profile"})
        followed.update(dict.fromkeys(await repository.list_follows(nostr_id.id)))
    for pubkey in followed:
        remote = await repository.get_remote_account(pubkey)
        if remote is not None and remote.room_id:
            rooms.append({"room_id": remote.room_id, "name": remote.nip05 or nip19.npub_encode(pubkey)[:16] + "…",
                          "kind": "Account you follow"})
    return JSONResponse({"rooms": rooms}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/room")
async def room_chosen(request: Request, room: str) -> JSONResponse:
    """A room the user chose, by its ID, address or a link to it."""
    _session_user(request)
    homeserver = request.app.state.homeserver
    room_id = room_in(room)
    if room_id is None:
        raise HTTPException(400, "That isn't a room's ID, address or link.")
    if room_id.startswith("#"):
        try:
            room_id = await homeserver.resolve_room_alias(room_id)
        except HomeserverError as exc:
            raise HTTPException(404, "There is no room with that address.") from exc
    user = await _member(request, room_id)
    try:
        named = await homeserver.get_room_state(room_id, "m.room.name", as_user_id=bot_mxid(request.app.state.config))
    except HomeserverError:
        named = None
    owned = await request.app.state.repository.list_ids_for_user(user)
    details = await _room_kind(request.app, user, room_id, owned)
    return JSONResponse({**details, "room_id": room_id, "name": str((named or {}).get("name") or "") or details.get("name") or room_id},
                        headers={"Cache-Control": "no-store"})


async def _room(request: Request, body: dict[str, Any]) -> tuple[str, str]:
    """The session's user, and the room they chose, for what is about one."""
    room_id = body.get("room_id")
    if not isinstance(room_id, str) or not room_id:
        raise HTTPException(400, "Choose the room this is about.")
    return await _member(request, room_id), room_id


# -- ordinary actions (what the command handlers answer is shown by the page) -----------------------


async def _command(request: Request, handler, arguments) -> JSONResponse:
    body = await _body(request)
    user = _session_user(request)
    await handler(request.app, "", user, *arguments(body))
    return JSONResponse({"ok": True})


@router.post("/widget/api/switch")
async def switch(request: Request) -> JSONResponse:
    from bridge.commands import _handle_id

    return await _command(request, _handle_id, lambda b: [str(b.get("id", "")) or "list"])


@router.post("/widget/api/create")
async def create(request: Request) -> JSONResponse:
    from bridge.commands import _handle_create

    return await _command(request, _handle_create, lambda b: [f"profile {b.get('name') or ''}".strip()])


_UPLOAD_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_UPLOAD_MAX_BYTES = 10 * 1024 * 1024


@router.post("/widget/api/upload_image")
async def upload_image(request: Request) -> JSONResponse:
    """An image for a profile being made (its avatar or banner), uploaded
    to the homeserver as the bot, for hosts that won't upload for the page."""
    from bridge.create_profile import may_create

    user = _session_user(request)
    app = request.app
    if not await may_create(app, user) and not any(
            i.profile_room_id for i in await app.state.repository.list_ids_for_user(user)):
        raise HTTPException(403, "This is only for users who may have a profile.")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in _UPLOAD_TYPES:
        raise HTTPException(415, "Images must be PNG, JPEG, GIF or WebP.")
    data = await request.body()
    if not data or len(data) > _UPLOAD_MAX_BYTES:
        raise HTTPException(413, "Images can be at most 10 MB.")
    try:
        mxc = await app.state.homeserver.upload_media(data, content_type, "profile", as_user_id=bot_mxid(app.state.config))
    except HomeserverError as exc:
        raise HTTPException(502, "The homeserver refused that image; try again.") from exc
    return JSONResponse({"mxc": mxc})


@router.post("/widget/api/new_profile")
async def new_profile(request: Request) -> JSONResponse:
    """The combined Create Profile (``bridge.create_profile``)."""
    from bridge import create_profile

    body = await _body(request)
    user = _session_user(request)
    choice = create_profile.parse(body)
    return JSONResponse(await create_profile.new_profile(request.app, user, choice))


@router.post("/widget/api/profile_sync_now")
async def profile_sync_now(request: Request) -> JSONResponse:
    """The caller's Profile Room set again from its stored profile values
    and sync, after the bot was given the power it lacked."""
    from bridge.create_profile import sync_now

    body = await _body(request)
    user = _session_user(request)
    room_id = body.get("room_id") or ""
    if not isinstance(room_id, str):
        raise HTTPException(400, "room_id must be text.")
    return JSONResponse(await sync_now(request.app, user, room_id))


@router.post("/widget/api/profile_sync")
async def profile_sync_switch(request: Request) -> JSONResponse:
    """Profile sync on or off for one of the caller's Profile Rooms."""
    from bridge.create_profile import set_sync

    body = await _body(request)
    user = _session_user(request)
    room_id, on = body.get("room_id"), body.get("on")
    if not isinstance(room_id, str) or not isinstance(on, bool):
        raise HTTPException(400, "Expected room_id and on.")
    return JSONResponse(await set_sync(request.app, user, room_id, on))


@router.post("/widget/api/follow")
async def follow(request: Request) -> JSONResponse:
    from bridge.commands import _handle_follow

    return await _command(request, _handle_follow, lambda b: [str(b.get("account", ""))])


@router.post("/widget/api/unfollow")
async def unfollow(request: Request) -> JSONResponse:
    from bridge.commands import _handle_unfollow

    return await _command(request, _handle_unfollow, lambda b: [str(b.get("account", ""))])


@router.post("/widget/api/block")
async def block(request: Request) -> JSONResponse:
    from bridge.commands import _handle_block

    body = await _body(request)
    user = _session_user(request)
    await _handle_block(request.app, "", user, str(body.get("account", "")), blocked=bool(body.get("block", True)))
    return JSONResponse({"ok": True})


@router.post("/widget/api/backfill")
async def backfill(request: Request) -> JSONResponse:
    from bridge.commands import _handle_backfill

    body = await _body(request)
    user, room_id = await _room(request, body)
    await _handle_backfill(request.app, room_id, user, str(body.get("count", "20")))
    return JSONResponse({"ok": True})


@router.post("/widget/api/dm")
async def dm(request: Request) -> JSONResponse:
    from bridge.commands import _handle_dm

    return await _command(request, _handle_dm, lambda b: [str(b.get("account", ""))])


# -- admin: third-party access (as matrix-appservice-activitypub's Access tab) ---------


async def _admin(request: Request) -> str:
    """Checked on every admin call, not only by hiding the section: nothing
    stops a request straight at an endpoint."""
    user = _session_user(request)
    if not await is_admin(request.app.state.config, request.app.state.homeserver, user):
        raise HTTPException(403, "Only a bridge admin can do that.")
    return user


@router.get("/widget/api/admin/grants")
async def admin_grants(request: Request) -> JSONResponse:
    """Every grant, as "[allowed" lists them. Checked here as well as by
    hiding the card: nothing stops a request straight at this endpoint."""
    await _admin(request)
    grants = await request.app.state.repository.list_third_party_allows()
    return JSONResponse({
        "third_party_access": request.app.state.config.bridge.third_party_access,
        "grants": [{"rule_type": g.rule_type, "value": g.value, "tier": g.tier, "granted_by": g.granted_by,
                    "granted_at": g.granted_at, "domain": g.domain} for g in grants],
        "domains": domains.all_domains(request.app.state.config),
    }, headers={"Cache-Control": "no-store"})


def _grant_argument(body: dict[str, Any], *, with_tier: bool, config: Any = None) -> str:
    """``config`` given: ``domain`` in the body is allowed (an mxid or
    homeserver grant choosing where new IDs go) and checked."""
    from bridge.commands import _ALLOW_RULE_TYPES

    rule_type, value, tier = body.get("rule_type"), body.get("value"), body.get("tier")
    if rule_type not in _ALLOW_RULE_TYPES or not isinstance(value, str) or not value.strip() or " " in value.strip():
        raise HTTPException(400, f"rule_type must be one of {', '.join(_ALLOW_RULE_TYPES)}, and a value is required.")
    argument = f"{rule_type} {value.strip()}"
    if with_tier and rule_type != "room" and isinstance(tier, str) and tier.strip():
        argument += f" {tier.strip()}"
    domain = body.get("domain")
    if config is not None and isinstance(domain, str) and domain.strip():
        domain = domain.strip().lower().rstrip(".")
        if rule_type == "room":
            raise HTTPException(400, "A room grant can't choose a domain.")
        if not domains.is_ours(config, domain):
            raise HTTPException(400, f"{domain} isn't one of this bridge's domains ({', '.join(domains.all_domains(config))}).")
        argument += f" domain {domain}"
    return argument


@router.post("/widget/api/admin/allow")
async def admin_allow(request: Request) -> JSONResponse:
    """The same as "[allow" (a homeserver asks for its confirm in the
    notifications room)."""
    from bridge.commands import _handle_allow

    body = await _body(request)
    user = await _admin(request)
    await _handle_allow(request.app, "", user, _grant_argument(body, with_tier=True, config=request.app.state.config))
    return JSONResponse({"ok": True})


@router.post("/widget/api/admin/disallow")
async def admin_disallow(request: Request) -> JSONResponse:
    from bridge.commands import _handle_disallow

    body = await _body(request)
    user = await _admin(request)
    await _handle_disallow(request.app, "", user, _grant_argument(body, with_tier=False))
    return JSONResponse({"ok": True})


@router.post("/widget/api/admin/revoke")
async def admin_revoke(request: Request) -> JSONResponse:
    """Delete one grant row outright, whatever its tier (a ban included), for
    the Access list's Revoke/Unban button. Unlike disallow, an mxid row is
    removed rather than turned into a ban. IDs made under it stay."""
    from bridge import shadow_ids
    from bridge.commands import _ALLOW_RULE_TYPES

    body = await _body(request)
    await _admin(request)
    rule_type, value = body.get("rule_type"), body.get("value")
    if rule_type not in _ALLOW_RULE_TYPES or not isinstance(value, str) or not value.strip():
        raise HTTPException(400, f"rule_type must be one of {', '.join(_ALLOW_RULE_TYPES)}, and a value is required.")
    await request.app.state.repository.remove_third_party_allow(rule_type, value.strip())
    await shadow_ids.load_grant_domains(request.app)
    return JSONResponse({"ok": True})


# -- keys ------------------------------------------------------------------------------


def _check_ncryptsec_cost(key: str) -> None:
    if key.strip().startswith("ncryptsec1"):
        try:
            _hrp, data = nip19.bech32_decode(key.strip())
        except nip19.Nip19Error as exc:
            raise HTTPException(400, f"That key couldn't be read: {exc}") from exc
        if len(data) > 1 and data[1] > _MAX_IMPORT_LOG_N:
            raise HTTPException(400, "That key's password protection is stronger than this server allows importing; "
                                     "export it again with a lower strength (log_n 16).")


async def _material(request: Request, body: dict[str, Any]) -> keys.KeyMaterial:
    if body.get("uri"):
        return await keys.from_bunker(request.app, str(body["uri"]))
    key = str(body.get("key") or "")
    _check_ncryptsec_cost(key)
    secret = await asyncio.to_thread(keys.decode_secret, key, body.get("password") or None)
    return keys.from_secret(secret)


@router.post("/widget/api/key/import")
async def import_key(request: Request) -> JSONResponse:
    """Create an ID from an existing key, or give an ID a different key.
    ``key`` (nsec/ncryptsec/hex, with ``password``) or ``uri`` (bunker://)."""
    from bridge.commands import _finish_creating

    body = await _body(request)
    user = _session_user(request)
    _rate_limit_keys(request, user)
    app = request.app
    config = app.state.config
    try:
        material = await _material(request, body)
    except keys.KeyProblem as exc:
        from bridge.nostr.nip46 import AuthUrlNeeded

        cause = exc.__cause__
        if isinstance(cause, AuthUrlNeeded):
            return JSONResponse({"ok": False, "auth_url": cause.url, "message": str(exc)})
        raise HTTPException(400, str(exc)) from exc
    if body.get("mode") == "replace":
        target = await _own_id(request, user, body.get("id"))
        if str(body.get("confirm", "")).strip().lower() not in (target.name, domains.local_part(target.name)):
            raise HTTPException(400, f'Type "{domains.local_part(target.name)}" to confirm replacing its key.')
        try:
            updated = await keys.replace_key(app, target, material)
        except keys.KeyProblem as exc:
            raise HTTPException(400, str(exc)) from exc
        message = f"{domains.handle(config, updated.name)} now uses {nip19.npub_encode(updated.pubkey)}."
    else:
        name = domains.requested(config, user, str(body.get("name") or ""))
        if not name:
            raise HTTPException(400, "Give the new ID a name.")
        limit = await ids.limit_problem(app, user, is_admin=await is_admin(config, app.state.homeserver, user))
        if limit is not None:
            raise HTTPException(400, limit.message)
        try:
            created = await keys.create_with_key(app, user, name, material)
        except (ids.IdRejected, keys.KeyProblem) as exc:
            raise HTTPException(400, str(exc)) from exc
        profile_event = await keys.existing_profile(app, material.pubkey)
        await _finish_creating(app, "", user, created, profile_event=profile_event)
        updated = await app.state.repository.get_id(created.id) or created
        message = f"Created {domains.handle(config, updated.name)} with your key."
    follows = bool(body.get("import_follows"))
    posts = min(int(body.get("import_posts") or 0), 100)
    if follows or posts:
        from bridge.messages import notice
        from bridge.tasks import run_in_background

        async def bring_in() -> None:
            summary = await keys.import_history(app, updated, follows=follows, posts=posts)
            await notice(app, "", f"{domains.handle(config, updated.name)}: {summary}.")

        run_in_background(app, bring_in(), name=f"import history {updated.id}")
        message += " Bringing in your follows and posts in the background."
    return JSONResponse({"ok": True, "message": message})


@router.post("/widget/api/key/export")
async def export_key(request: Request) -> JSONResponse:
    body = await _body(request)
    user = _session_user(request)
    _rate_limit_keys(request, user)
    target = await _own_id(request, user, body.get("id"))
    password = str(body.get("password") or "") or None
    try:
        exported = await keys.export_key(request.app, target, password)
    except keys.KeyProblem as exc:
        raise HTTPException(400, str(exc)) from exc
    logger.info("%s exported the key of %s", user, target.name)
    return JSONResponse({"ok": True, "key": exported, "encrypted": bool(password)})


@router.get("/widget")
async def page() -> HTMLResponse:
    return _PAGE.response()


@router.get("/widget/page/{name}")
async def widget_file(request: Request, name: str) -> Response:
    """The page's styles and script."""
    return _PAGE.file_response(request, name)


@router.get("/widget/icon")
async def widget_icon(request: Request) -> Response:
    """The bot's avatar, as the page's icon. Fetched here because the
    homeserver URL the bridge uses is usually not one a browser can reach."""
    mxc = request.app.state.config.appservice.bot_avatar_mxc
    if not mxc:
        raise HTTPException(404, "No bot avatar configured")
    try:
        download = await request.app.state.homeserver.download_media(mxc)
    except HomeserverError as exc:
        raise HTTPException(502, "Could not fetch the bot's avatar") from exc
    if download is None:
        raise HTTPException(404, "No bot avatar")
    return Response(content=download.content, media_type=download.content_type, headers={"Cache-Control": "max-age=86400"})


@router.get("/widget/font/{name}")
async def widget_font(name: str) -> FileResponse:
    return font_response(name)


# What a bundled copy's loader gets the current page from (config.json "live").
add_bundle_routes(router, _PAGE, "nostr")


from bridge.widget_api import router as _more  # noqa: E402  (the rest of the widget's API)
from bridge.widget_actions import router as _post_buttons  # noqa: E402  (the posts' buttons)

router.include_router(_more)
router.include_router(_post_buttons)


def _browse():
    from bridge import widget_browse

    return widget_browse
