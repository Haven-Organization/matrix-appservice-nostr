"""The widget's combined Create Profile (bridge.create_profile): context
fields, dry runs, a new Profile Room, adopting an existing room, and the
image endpoints."""

from __future__ import annotations

import itertools

from bridge import profile_sync
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE, SOCIAL_PROFILE_USER_ID_STATE_TYPE
from tests.conftest import settle

Q = "@q:example.org"
BOT = "@nostrbot:example.org"
_n = itertools.count(1)


def run(client, fn, *args, **kwargs):
    async def call():
        return await fn(*args, **kwargs)

    return client.portal.call(call)


def widget(client, homeserver, user=Q):
    token = f"tok{next(_n)}"
    homeserver.openid_tokens[token] = user
    session = client.post("/widget/api/session", json={"access_token": token, "matrix_server_name": "example.org"}).json()
    headers = {"Authorization": f"Bearer {session['session_id']}"}

    class Call:
        def get(self, path):
            return client.get(path, headers=headers)

        def post(self, path, body):
            response = client.post(path, json=body, headers=headers)
            settle(client)
            return response

        def raw(self, path, data, content_type):
            return client.post(path, content=data, headers={**headers, "Content-Type": content_type})

    return Call()


def body(**fields):
    return {"custom_id": "", "room_id": "", "sync": False, "display_name": None, "bio": None,
            "avatar_mxc": None, "banner_mxc": None, **fields}


def global_profile(homeserver, user=Q, *, name="Q Global", avatar="mxc://example.org/gav", banner="mxc://example.org/gban"):
    profile = {"displayname": name}
    if avatar:
        profile["avatar_url"] = avatar
        homeserver.media[avatar] = (b"\x89PNG avatar", "image/png")
    if banner:
        profile[profile_sync.GLOBAL_BANNER_FIELD] = banner
        homeserver.media[banner] = (b"\x89PNG banner", "image/png")
    homeserver.profiles[user] = profile


def own_room(homeserver, owner=Q, *, marked_for=Q, bot_level=None, levels=None, joined=True, space=False):
    """A room ``owner`` made themselves, marked (MSC4501) as ``marked_for``'s profile."""
    room = run_sync_create(homeserver, owner, bot_level, levels, marked_for, space)
    if joined:
        homeserver._store(room, "m.room.member", {"membership": "join"}, owner, owner)
    homeserver._store(room, "m.room.name", {"name": "Old room name"}, owner, "")
    return room


def run_sync_create(homeserver, owner, bot_level, levels, marked_for, space):
    import asyncio

    users = {owner: 100, **({BOT: bot_level} if bot_level is not None else {})}
    initial = [{"type": SOCIAL_PROFILE_USER_ID_STATE_TYPE, "content": {"user_id": marked_for}}] if marked_for else []
    room = asyncio.run(homeserver.create_room(as_user_id=owner, power_level_users=users, power_level_events=levels,
                                              room_type="m.space" if space else None, initial_state=initial))
    homeserver.created.pop()
    return room


def ids_of(client, user=Q):
    return run(client, client.app.state.repository.list_ids_for_user, user)


# Context


def test_context_offers_the_combined_create(client, homeserver) -> None:
    global_profile(homeserver)
    profile = widget(client, homeserver).get("/widget/api/context").json()["profile"]
    assert profile["create_v2"] is True
    assert profile["link_bot"] == BOT
    assert profile["matrix"] == {"display_name": "Q Global", "avatar_mxc": "mxc://example.org/gav",
                                 "banner_mxc": "mxc://example.org/gban"}


def test_context_hides_the_global_profile_from_those_who_cannot_create(repository, homeserver, relay_pool) -> None:
    from bridge.config import parse_config
    from tests.conftest import make_client, raw_config

    config = parse_config(raw_config(bridge={"id_allowed_users": ["@admin:example.org"]}))
    global_profile(homeserver)
    with make_client(config, repository, homeserver, relay_pool) as client:
        call = widget(client, homeserver)
        assert call.get("/widget/api/context").json()["profile"]["matrix"] is None
        answer = call.post("/widget/api/new_profile", body(dry_run=True)).json()
        assert answer["ok"] is False and "hasn't enabled" in answer["message"]
        assert call.raw("/widget/api/upload_image", b"\x89PNG", "image/png").status_code == 403


def test_my_banner(client, homeserver) -> None:
    call = widget(client, homeserver)
    assert call.get("/widget/api/my_banner").status_code == 404
    global_profile(homeserver)
    response = call.get("/widget/api/my_banner")
    assert response.status_code == 200 and response.content == b"\x89PNG banner"


def test_upload_image(client, homeserver) -> None:
    call = widget(client, homeserver)
    assert call.raw("/widget/api/upload_image", b"text", "text/plain").status_code == 415
    assert call.raw("/widget/api/upload_image", b"x" * (10 * 1024 * 1024 + 1), "image/png").status_code == 413
    response = call.raw("/widget/api/upload_image", b"\x89PNG", "image/png")
    assert response.status_code == 200
    mxc = response.json()["mxc"]
    assert homeserver.media[mxc] == (b"\x89PNG", "image/png")


# Dry run and refusals


def test_dry_run_changes_nothing(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    room = own_room(homeserver, bot_level=100)
    for request in (body(dry_run=True), body(dry_run=True, room_id=room, sync=True)):
        assert call.post("/widget/api/new_profile", request).json() == {"ok": True, "message": "Ready."}
    assert ids_of(client) == []
    assert homeserver.created == [] and homeserver.joined == []
    assert relay_pool.published == []


def test_dry_run_reports_a_bad_name(client, homeserver) -> None:
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(dry_run=True, custom_id="no spaces!")).json()
    assert answer["ok"] is False and "Couldn't create" in answer["message"]
    assert ids_of(client) == []


def test_malformed_requests(client, homeserver) -> None:
    call = widget(client, homeserver)
    assert call.post("/widget/api/new_profile", body(room_id="#alias:example.org")).status_code == 400
    assert call.post("/widget/api/new_profile", body(avatar_mxc="https://example.org/a.png")).status_code == 400
    assert call.post("/widget/api/new_profile", body(sync="yes")).status_code == 400


# A new Profile Room


def test_new_room_with_sync(client, homeserver, relay_pool) -> None:
    global_profile(homeserver)
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(sync=True, bio="Hello", display_name="ignored")).json()
    assert answer["ok"] is True, answer
    (nostr_id,) = ids_of(client)
    room = nostr_id.profile_room_id
    assert answer["room_id"] == room
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Global"}
    assert homeserver.state_of(room, "m.room.avatar") == {"url": "mxc://example.org/gav"}
    assert homeserver.state_of(room, PROFILE_BANNER_STATE_TYPE) == {"url": "mxc://example.org/gban"}
    assert homeserver.state_of(room, "m.room.topic") == {"topic": "Hello"}
    record = run(client, profile_sync.load, client.app, room)
    assert record == {"on": True, "display_name": "Q Global", "avatar_mxc": "mxc://example.org/gav",
                      "banner_mxc": "mxc://example.org/gban"}
    assert 0 in relay_pool.kinds()  # the profile went out


def test_new_room_with_own_values(client, homeserver) -> None:
    global_profile(homeserver)
    call = widget(client, homeserver)
    answer = call.post("/widget/api/new_profile", body(custom_id="qq", display_name="Custom", banner_mxc="mxc://example.org/b2")).json()
    assert answer["ok"] is True, answer
    (nostr_id,) = ids_of(client)
    assert nostr_id.name == "qq"
    room = nostr_id.profile_room_id
    assert homeserver.state_of(room, "m.room.name") == {"name": "Custom"}
    # Left out: the bridge's default, the Matrix avatar for a first ID.
    assert homeserver.state_of(room, "m.room.avatar") == {"url": "mxc://example.org/gav"}
    assert homeserver.state_of(room, PROFILE_BANNER_STATE_TYPE) == {"url": "mxc://example.org/b2"}
    assert homeserver.state_of(room, "m.room.topic") is None
    assert run(client, profile_sync.load, client.app, room) == {"on": False}
    # Created rooms: the bot made it (100), the owner gets 99.
    assert homeserver.state_of(room, "m.room.power_levels")["users"] == {BOT: 100, Q: 99}


def test_shadow_id_upgrades_in_place(client, homeserver) -> None:
    from bridge import shadow_ids

    made = run(client, shadow_ids._make_shadow_id, client.app, Q)
    assert made is not None and made.profile_room_id is None
    answer = widget(client, homeserver).post("/widget/api/new_profile", body()).json()
    assert answer["ok"] is True, answer
    (nostr_id,) = ids_of(client)
    assert nostr_id.id == made.id and nostr_id.pubkey == made.pubkey and nostr_id.profile_room_id
    # Again: it already has its room.
    again = widget(client, homeserver).post("/widget/api/new_profile", body()).json()
    assert again["ok"] is False and "already yours" in again["message"]


# Adopting an existing room


def test_adopt_with_sync(client, homeserver) -> None:
    global_profile(homeserver)
    room = own_room(homeserver, bot_level=100)
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(room_id=room, sync=True, bio="About me")).json()
    assert answer["ok"] is True and "needs_power" not in answer, answer
    (nostr_id,) = ids_of(client)
    assert nostr_id.profile_room_id == room
    assert (room, BOT) in homeserver.joined and BOT in homeserver._room(room)["members"]
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Global"}
    assert homeserver.state_of(room, "m.room.avatar") == {"url": "mxc://example.org/gav"}
    assert homeserver.state_of(room, PROFILE_BANNER_STATE_TYPE) == {"url": "mxc://example.org/gban"}
    assert homeserver.state_of(room, "m.room.topic") == {"topic": "About me"}
    # Already marked: not sent again.
    assert len(homeserver.messages(room, SOCIAL_PROFILE_USER_ID_STATE_TYPE)) == 1
    assert run(client, profile_sync.load, client.app, room)["on"] is True
    # The adopted room's power levels are left as they were.
    assert homeserver.state_of(room, "m.room.power_levels")["users"] == {Q: 100, BOT: 100}


def test_adopt_without_sync_leaves_null_fields(client, homeserver) -> None:
    room = own_room(homeserver, bot_level=100)
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(room_id=room, avatar_mxc="mxc://example.org/new")).json()
    assert answer["ok"] is True, answer
    assert homeserver.state_of(room, "m.room.name") == {"name": "Old room name"}
    assert homeserver.state_of(room, "m.room.avatar") == {"url": "mxc://example.org/new"}
    assert homeserver.state_of(room, "m.room.topic") is None


def test_adopt_refuses_someone_elses_room(client, homeserver) -> None:
    for marked in ("@someone:example.org", None):
        room = own_room(homeserver, marked_for=marked, bot_level=100)
        answer = widget(client, homeserver).post("/widget/api/new_profile", body(room_id=room)).json()
        assert answer["ok"] is False and "isn't marked as your profile room" in answer["message"]
        assert BOT not in homeserver._room(room)["members"]  # left again
    assert ids_of(client) == []


def test_adopt_refuses_spaces_and_rooms_without_the_user(client, homeserver) -> None:
    space = own_room(homeserver, bot_level=100, space=True)
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(room_id=space)).json()
    assert answer["ok"] is False and "space" in answer["message"]
    absent = own_room(homeserver, bot_level=100, joined=False)
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(room_id=absent)).json()
    assert answer["ok"] is False and "need to be in" in answer["message"]
    assert BOT not in homeserver._room(space)["members"] and BOT not in homeserver._room(absent)["members"]
    assert ids_of(client) == []


def test_adopt_refuses_a_bridge_room_without_joining(client, homeserver) -> None:
    call = widget(client, homeserver)
    assert call.post("/widget/api/new_profile", body(custom_id="first")).json()["ok"] is True
    (first,) = ids_of(client)
    answer = call.post("/widget/api/new_profile", body(custom_id="second", room_id=first.profile_room_id)).json()
    assert answer["ok"] is False and "already the Profile Room" in answer["message"]
    assert BOT in homeserver._room(first.profile_room_id)["members"]  # never left


def test_adopt_reports_needed_power_then_sync_now(client, homeserver) -> None:
    global_profile(homeserver)
    room = own_room(homeserver)  # the bot has no power there
    call = widget(client, homeserver)
    answer = call.post("/widget/api/new_profile", body(room_id=room, sync=True, bio="Bio")).json()
    assert answer["ok"] is True, answer
    assert set(answer["needs_power"]) == {"m.room.name", "m.room.avatar", PROFILE_BANNER_STATE_TYPE, "m.room.topic"}
    (nostr_id,) = ids_of(client)
    assert nostr_id.profile_room_id == room  # linked all the same
    assert homeserver.state_of(room, "m.room.name") == {"name": "Old room name"}
    # The widget raises the bot's level; then everything is applied.
    homeserver.state_of(room, "m.room.power_levels")["users"][BOT] = 50
    again = call.post("/widget/api/profile_sync_now", {"room_id": room}).json()
    assert again["ok"] is True and "needs_power" not in again, again
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Global"}
    assert homeserver.state_of(room, "m.room.topic") == {"topic": "Bio"}
    assert homeserver.state_of(room, PROFILE_BANNER_STATE_TYPE) == {"url": "mxc://example.org/gban"}
    assert "pending" not in run(client, profile_sync.load, client.app, room)


def test_never_sets_what_the_owner_could_not(client, homeserver) -> None:
    global_profile(homeserver)
    room = own_room(homeserver, bot_level=100, levels={PROFILE_BANNER_STATE_TYPE: 100})
    # The owner is only a moderator there: enough for the name, topic and avatar, not the banner.
    homeserver.state_of(room, "m.room.power_levels")["users"][Q] = 50
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(room_id=room, sync=True, bio="Bio")).json()
    assert answer["ok"] is True and "needs_power" not in answer, answer
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Global"}
    assert homeserver.state_of(room, "m.room.avatar") == {"url": "mxc://example.org/gav"}
    assert homeserver.state_of(room, PROFILE_BANNER_STATE_TYPE) is None
    assert homeserver.state_of(room, "m.room.topic") == {"topic": "Bio"}
    # Not recorded as applied: tried again once they may.
    record = run(client, profile_sync.load, client.app, room)
    assert "banner_mxc" not in record and record["display_name"] == "Q Global"


def test_adopt_refuses_a_room_the_user_does_not_control(client, homeserver) -> None:
    room = own_room(homeserver, bot_level=100, levels={"m.room.name": 100})
    homeserver.state_of(room, "m.room.power_levels")["users"][Q] = 50
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(room_id=room, sync=True)).json()
    assert answer["ok"] is False and "need to be an admin of this room" in answer["message"]
    assert BOT not in homeserver._room(room)["members"]  # left again
    assert ids_of(client) == []
    assert homeserver.state_of(room, "m.room.name") == {"name": "Old room name"}


def test_sync_now_only_for_own_rooms(client, homeserver) -> None:
    call = widget(client, homeserver)
    assert call.post("/widget/api/profile_sync_now", {}).json()["ok"] is False
    assert call.post("/widget/api/profile_sync_now", {"room_id": "!nope:example.org"}).json()["ok"] is False
