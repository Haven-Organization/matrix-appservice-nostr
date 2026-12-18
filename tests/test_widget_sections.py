"""The widget's sections: Home (browsing and importing), Profile,
Communities (including leaving), Settings and Admin."""

from __future__ import annotations

import json
import time
from functools import partial

from bridge import concord, groups
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE
from bridge.nostr import nip19
from bridge.users import bot_mxid
from bridge.widget_page import PAGE as _PAGE
from tests.test_concord import FakeCommunity
from tests.test_federation import Stranger
from tests.test_groups import FakeGroup, RELAY as GROUP_RELAY
from tests.test_ids import ids_of, message, send
from tests.test_keys import run
from tests.test_keys import widget as _widget

ADMIN = "@admin:example.org"


def widget(client, homeserver, user="@q:example.org", room="!dm:example.org"):
    """tests.test_keys.widget, keeping a GET path's own query string."""
    from urllib.parse import parse_qsl, urlsplit

    call = _widget(client, homeserver, user=user, room=room)

    def wrapped(path, body=None):
        if body is not None or "?" not in path:
            return call(path, body)
        parts = urlsplit(path)
        session = client.post("/widget/api/session", json={"access_token": "tok", "matrix_server_name": "example.org"}).json()
        return client.get(parts.path, params={**dict(parse_qsl(parts.query)), "room_id": room},
                          headers={"Authorization": f"Bearer {session['session_id']}"})

    return wrapped


def _profile(who: Stranger, name: str, **extra) -> dict:
    return who.event(0, json.dumps({"name": name, "picture": "https://img.example/a.png", **extra}))


def test_the_page_and_its_shell(client) -> None:
    response = client.get("/widget")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, must-revalidate"
    page = response.text
    for name in (_PAGE.css, _PAGE.js):
        page += client.get(f"/widget/page/{name}").text
    for part in ('id="shell"', 'id="sidebar"', 'id="content"', 'id="toast"', 'id="scroll-top-btn"',
                 'id="mobile-menu-btn"', "--accent: #662482", "nostr-bridge-sidebar-collapsed"):
        assert part in page
    assert "—" not in page  # house style: no em dashes


def test_context_and_rooms_to_choose(client, homeserver) -> None:
    call = widget(client, homeserver, room="!anywhere:example.org")
    context = call("/widget/api/context")
    assert context.headers["cache-control"] == "no-store"
    data = context.json()
    assert data["has_profile"] is False and "room" not in data and data["is_admin"] is False
    assert "wss://relay.one.example" in data["relays"]
    send(client, message("[create profile"))
    [q] = ids_of(client)
    data = call("/widget/api/context").json()
    assert data["ids"][0]["handle"] == "q@example.org" and data["ids"][0]["active"]
    assert call("/widget/api/rooms").json()["rooms"] == [{"room_id": q.profile_room_id, "name": "q@example.org", "kind": "Your profile"}]
    in_own = widget(client, homeserver, room=q.profile_room_id)
    own = in_own(f"/widget/api/room?room={q.profile_room_id}").json()
    assert own["kind"] == "profile" and own["mine"] and own["number"] == 1 and own["room_id"] == q.profile_room_id
    assert in_own(f"/widget/api/room?room=https://matrix.to/%23/{q.profile_room_id}").json() == own
    assert call("/widget/api/room?room=!anywhere:example.org").json()["kind"] == "other"
    assert call("/widget/api/room?room=!elsewhere:example.org").status_code == 403
    assert call("/widget/api/room?room=nothing").status_code == 400
    assert call("/widget/api/room?room=!a/../../x:example.org").status_code == 400


# -- Home ---------------------------------------------------------------------------------


def test_global_feed_shows_verified_posts_and_marks_imports(client, homeserver, relay_pool) -> None:
    alice = Stranger()
    relay_pool.network.append(_profile(alice, "Alice"))
    note = alice.event(1, "hello #nostr https://img.example/cat.jpg :wave:", [["emoji", "wave", "https://img.example/w.png"]])
    forged = dict(alice.event(1, "forged"), content="changed after signing")
    reply = Stranger().event(1, "nice", [["e", note["id"], "", "reply"], ["p", alice.pubkey]])
    relay_pool.network += [note, forged, reply]
    call = widget(client, homeserver)
    data = call("/widget/api/browse/feed?source=global").json()
    ids = [p["id"] for p in data["posts"]]
    assert note["id"] in ids and forged["id"] not in ids
    card = next(p for p in data["posts"] if p["id"] == note["id"])
    assert card["author"]["display_name"] == "Alice" and card["author"]["avatar_url"] == "https://img.example/a.png"
    assert card["media"] == [{"type": "image", "url": "https://img.example/cat.jpg", "full_url": "https://img.example/cat.jpg",
                              "description": "", "thumb": None}]
    assert "cat.jpg" not in card["content_html"] and 'class="hashtag"' in card["content_html"]
    assert '<img class="emoji"' in card["content_html"]
    assert card["counts"]["replies"] == 1 and card["already_imported"] is False
    assert next(p for p in data["posts"] if p["id"] == reply["id"])["in_reply_to"] == note["id"]

    assert call("/widget/api/context").json()["can_import"] is False
    refused = call("/widget/api/import", {"reference": card["nevent"]})
    assert refused.status_code == 403 and "create profile" in refused.json()["detail"]
    send(client, message("[create profile"))
    assert call("/widget/api/context").json()["can_import"] is True
    imported = call("/widget/api/import", {"reference": card["nevent"]}).json()
    assert imported["ok"] and imported["room_id"] and imported["event_id"] and imported["already"] is False
    assert (imported["room_id"], "@q:example.org") in homeserver.invites
    client.app.state.__dict__.pop("widget_browse", None)
    again = call("/widget/api/browse/feed?source=global").json()
    card = next(p for p in again["posts"] if p["id"] == note["id"])
    assert card["already_imported"] and card["matrix_event_id"] == imported["event_id"]
    assert call("/widget/api/import", {"reference": "nonsense"}).status_code == 400


def test_following_feed_relay_feed_and_reposts(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    assert call("/widget/api/browse/feed?source=following").json()["needs_id"] is True
    send(client, message("[create profile"))
    assert call("/widget/api/browse/feed?source=following").json()["no_follows"] is True
    alice, bob = Stranger(), Stranger()
    note = alice.event(1, "from alice")
    relay_pool.network += [note, bob.event(1, "from bob"), bob.event(6, json.dumps(note), [["e", note["id"]], ["p", alice.pubkey]])]
    send(client, message(f"[follow {nip19.npub_encode(bob.pubkey)}"))
    client.app.state.__dict__.pop("widget_browse", None)
    posts = call("/widget/api/browse/feed?source=following").json()["posts"]
    assert {p["content_html"] for p in posts} >= {"<p>from bob</p>", "<p>from alice</p>"}
    repost = next(p for p in posts if p["id"] == note["id"])
    assert repost["boosted_by"]["pubkey"] == bob.pubkey and repost["author"]["pubkey"] == alice.pubkey
    assert call("/widget/api/browse/feed?source=relay&relay=wss://relay.picked.example").status_code == 200
    assert call("/widget/api/browse/feed?source=relay&relay=https://nope.example").status_code == 400
    assert call("/widget/api/browse/feed?source=sideways").status_code == 400


def test_thread_account_and_search(client, homeserver, relay_pool) -> None:
    alice, bob = Stranger(), Stranger()
    root = alice.event(1, "root post", created_at=int(time.time()) - 60)
    reply = bob.event(1, f"a reply to nostr:{nip19.npub_encode(alice.pubkey)}", [["e", root["id"], "", "root"], ["p", alice.pubkey]])
    relay_pool.network += [root, reply, _profile(alice, "Alice", about="I post")]
    call = widget(client, homeserver)
    thread = call("/widget/api/browse/thread?ref=" + nip19.note_encode(reply["id"])).json()
    assert [a["id"] for a in thread["ancestors"]] == [root["id"]] and thread["post"]["id"] == reply["id"]
    assert f'data-pubkey="{alice.pubkey}">@Alice</a>' in thread["post"]["content_html"]
    assert [r["id"] for r in call("/widget/api/browse/thread?ref=" + root["id"]).json()["replies"]] == [reply["id"]]
    assert call("/widget/api/browse/thread?ref=" + "0" * 64).status_code == 404

    account = call("/widget/api/browse/account?pubkey=" + nip19.npub_encode(alice.pubkey)).json()
    assert account["display_name"] == "Alice" and "I post" in account["bio_html"] and account["is_following"] is False
    posts = call("/widget/api/browse/account/posts?pubkey=" + alice.pubkey).json()["posts"]
    assert [p["id"] for p in posts] == [root["id"]]
    assert call("/widget/api/browse/account?pubkey=bogus").status_code == 400

    found = call("/widget/api/browse/search?q=" + nip19.npub_encode(alice.pubkey)).json()
    assert [a["pubkey"] for a in found["accounts"]] == [alice.pubkey]
    assert call("/widget/api/browse/search?q=" + nip19.note_encode(root["id"])).json()["open"] == nip19.note_encode(root["id"])


# -- Profile ----------------------------------------------------------------------------------


def test_profile_edit_image_and_following(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    [q] = ids_of(client)
    call = widget(client, homeserver)
    profile = call("/widget/api/profile").json()
    assert profile["handle"] == "q@example.org" and profile["editable"] and profile["number"] == 1
    assert call("/widget/api/profile/update", {"name": "Q!", "about": "hi", "website": "https://q.example", "lud16": "q@ln.example"}).json()["ok"]
    assert homeserver.state_of(q.profile_room_id, "m.room.name") == {"name": "Q!"}
    assert homeserver.state_of(q.profile_room_id, "m.room.topic") == {"topic": "hi"}
    extra = homeserver.state_of(q.profile_room_id, "software.haven.nostr.profile_extra")
    assert extra == {"website": "https://q.example", "lud16": "q@ln.example"}
    published = [e for e, _ in relay_pool.published if e.kind == 0 and e.pubkey == q.pubkey][-1]
    assert json.loads(published.content)["name"] == "Q!"
    assert call("/widget/api/profile").json()["fields"]["about"] == "hi"
    assert call("/widget/api/profile/update", {"website": "ftp://x"}).status_code == 400

    session = client.post("/widget/api/session", json={"access_token": "tok", "matrix_server_name": "example.org"}).json()
    image = client.post("/widget/api/profile/image", params={"room_id": "!dm:example.org", "which": "avatar"},
                        content=b"\x89PNG fake", headers={"Authorization": f"Bearer {session['session_id']}", "Content-Type": "image/png"})
    assert image.status_code == 200
    assert homeserver.state_of(q.profile_room_id, "m.room.avatar")["url"].startswith("mxc://")
    refused = client.post("/widget/api/profile/image", params={"room_id": "!dm:example.org", "which": "avatar"},
                          content=b"text", headers={"Authorization": f"Bearer {session['session_id']}", "Content-Type": "text/plain"})
    assert refused.status_code == 400

    alice = Stranger()
    send(client, message(f"[follow {nip19.npub_encode(alice.pubkey)}"))
    following = call("/widget/api/following").json()["following"]
    assert [f["pubkey"] for f in following] == [alice.pubkey]
    assert call("/widget/api/import_follows", {}).json()["ok"]


# -- Settings ---------------------------------------------------------------------------------


def test_notification_settings(client, homeserver) -> None:
    send(client, message("[create profile"))
    call = widget(client, homeserver)
    data = call("/widget/api/notification_settings").json()
    keys = [s["key"] for s in data["settings"]]
    assert keys[0] == "notification_mentions" and "notify_zaps" in keys and "notify_invites" in keys
    assert all(s["value"] is True and s["label"] for s in data["settings"])
    assert call("/widget/api/notification_settings", {"key": "notify_follows", "value": False}).json()["message"] == "notify_follows is now off."
    after = {s["key"]: s["value"] for s in call("/widget/api/notification_settings").json()["settings"]}
    assert after["notify_follows"] is False and after["notify_likes"] is True
    assert call("/widget/api/notification_settings", {"key": "nonsense", "value": True}).status_code == 400
    [general] = call("/widget/api/general_settings").json()["settings"]
    assert general["key"] == "auto_decrypt_media" and general["value"] is False
    assert call("/widget/api/general_settings", {"key": "auto_decrypt_media", "value": True}).status_code == 200
    assert call("/widget/api/general_settings").json()["settings"][0]["value"] is True
    assert call("/widget/api/general_settings", {"key": "notify_likes", "value": True}).status_code == 400


def test_room_recovery_and_dm_filters(client, homeserver) -> None:
    call = widget(client, homeserver)
    assert call("/widget/api/recovery_rooms").json()["profile"] == {"room_id": None, "status": "not_created"}
    send(client, message("[create profile"))
    [q] = ids_of(client)
    rooms = call("/widget/api/recovery_rooms").json()
    assert rooms["profile"] == {"room_id": q.profile_room_id, "status": "rejoin", "identity": "q@example.org"}
    homeserver.invites.clear()
    assert call("/widget/api/rejoin_room", {"kind": "profile"}).json()["ok"]
    assert homeserver.invites == [(q.profile_room_id, "@q:example.org")]
    assert call("/widget/api/rejoin_room", {"kind": "elsewhere"}).status_code == 400

    assert call("/widget/api/dm_filters").json() == {"keywords": [], "languages": [], "require_name": False, "domains": [], "filtered": 0}
    assert call("/widget/api/dm_filters", {"keywords": ["free money"], "languages": ["en", "de"], "require_name": True,
                                           "domains": ["spam.example"]}).json()["ok"]
    assert call("/widget/api/dm_filters").json() == {"keywords": ["free money"], "languages": ["en", "de"],
                                                     "require_name": True, "domains": ["spam.example"], "filtered": 0}
    assert call("/widget/api/dm_filters", {"languages": ["english"]}).status_code == 400


# -- Communities ------------------------------------------------------------------------------


def test_leaving_a_nip29_group(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    [q] = ids_of(client)
    group = FakeGroup(relay_pool)
    send(client, message(f"[join {group.naddr()}"))
    state = run(client, groups.load, client.app, GROUP_RELAY, group.id)
    call = widget(client, homeserver)
    listed = call("/widget/api/communities").json()["groups"]
    assert [(g["name"], g["as"], g["room_id"]) for g in listed] == [("Pizza Lovers", ["q@example.org"], state.room)]
    assert call("/widget/api/communities/leave", {"type": "group", "id": "nope"}).status_code == 404
    left = call("/widget/api/communities/leave", {"type": "group", "id": state.key}).json()
    assert left["message"] == "Left Pizza Lovers as q@example.org."
    [request] = relay_pool.of_kind(groups.LEAVE_REQUEST)
    assert request.pubkey == q.pubkey and ("h", group.id) in request.tags
    assert (state.room, "@q:example.org") in homeserver.kicked
    assert run(client, groups.load, client.app, GROUP_RELAY, group.id).members == []
    assert call("/widget/api/communities").json()["groups"] == []


def test_a_communitys_images_are_for_its_members(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    community = FakeCommunity(relay_pool)
    send(client, message(f"[join {community.link()}"))
    state = run(client, concord.load, client.app, community.id)
    bot = bot_mxid(client.app.state.config)
    images = {}
    for which, event_type in (("icon", "m.room.avatar"), ("banner", PROFILE_BANNER_STATE_TYPE)):
        images[which] = which.encode()
        mxc = run(client, partial(homeserver.upload_media, images[which], "image/png", which, as_user_id=bot))
        run(client, partial(homeserver.send_state_event, state.space, event_type, {"url": mxc}, as_user_id=bot))

    def get(call, which, community_id=state.id):
        return call(f"/widget/api/communities/image?community={community_id}&which={which}")

    call = widget(client, homeserver)
    for which, data in images.items():
        response = get(call, which)
        assert response.status_code == 200 and response.content == data and response.headers["content-type"] == "image/png"
    assert get(call, "other").status_code == get(call, "icon", "nope").status_code == 404
    svg = run(client, partial(homeserver.upload_media, b"<svg/>", "image/svg+xml", "x", as_user_id=bot))
    run(client, partial(homeserver.send_state_event, state.space, "m.room.avatar", {"url": svg}, as_user_id=bot))
    assert get(call, "icon").status_code == 404
    send(client, message("[leave PosterChan"))
    assert get(call, "banner").status_code == 404


def test_leaving_a_concord_community_with_the_command(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    [q] = ids_of(client)
    community = FakeCommunity(relay_pool)
    send(client, message(f"[join {community.link()}"))
    state = run(client, concord.load, client.app, community.id)
    call = widget(client, homeserver)
    [listed] = call("/widget/api/communities").json()["concord"]
    assert listed["name"] == "PosterChan" and listed["role"] == "member" and listed["can_leave"]
    assert not listed["can_manage_links"] and [c["name"] for c in listed["channels"]] == ["general"]
    published = len(relay_pool.published)
    send(client, message("[leave PosterChan"))
    assert "Left PosterChan as q@example.org." in homeserver.sent_to("!dm:example.org")[-1]["body"]
    leaves = [e for e, _ in relay_pool.published[published:] if e.kind == concord.WRAP_KIND]
    rumors = [concord.open_wrap(e.to_dict(), state.guestbook()) for e in leaves]
    assert any(r and r["kind"] == concord.JOIN_KIND and r["content"] == "leave" and r["pubkey"] == q.pubkey for r in rumors)
    after = run(client, concord.load, client.app, community.id)
    assert q.id not in after.members and q.pubkey not in after.present
    assert (state.space, "@q:example.org") in homeserver.kicked
    assert call("/widget/api/communities").json()["concord"] == []
    send(client, message("[leave PosterChan"))
    assert "not in any" in homeserver.sent_to("!dm:example.org")[-1]["body"]


def test_owner_actions_and_the_owner_cant_leave(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    call = widget(client, homeserver)
    assert call("/widget/api/communities/create", {"name": "Bunker"}).json()["ok"]
    [listed] = call("/widget/api/communities").json()["concord"]
    assert listed["role"] == "owner" and listed["can_manage_links"] and not listed["can_leave"]
    assert call("/widget/api/communities/concord/link", {"community": listed["id"], "label": "web"}).json()["ok"]
    [link] = call("/widget/api/communities").json()["concord"][0]["links"]
    assert link["label"] == "web" and link["url"].startswith("https://armada.buzz/invite/")
    assert call("/widget/api/communities/concord/revoke", {"community": listed["id"], "number": "1"}).json()["ok"]
    assert call("/widget/api/communities").json()["concord"][0]["links"] == []
    refused = call("/widget/api/communities/leave", {"type": "concord", "id": listed["id"]})
    assert refused.status_code == 400 and "own it" in refused.json()["detail"]
    assert call("/widget/api/communities/join", {"link": ""}).status_code == 400


# -- Admin ------------------------------------------------------------------------------------


def test_admin_sections(client, homeserver) -> None:
    send(client, message("[create profile"))
    user = widget(client, homeserver)
    for path in ("/widget/api/admin/identities", "/widget/api/admin/rooms", "/widget/api/admin/backstage_space",
                 "/widget/api/admin/bans"):
        assert user(path).status_code == 403
    assert user("/widget/api/admin/backstage_space/invite", {}).status_code == 403
    assert user("/widget/api/admin/ban", {"kind": "ip", "key": "203.0.113.9"}).status_code == 403

    admin = widget(client, homeserver, user=ADMIN, room="!admin:example.org")
    [identity] = admin("/widget/api/admin/identities").json()["identities"]
    assert identity["handle"] == "q@example.org" and identity["owner_matrix_id"] == "@q:example.org"
    assert "secret" not in json.dumps(identity)
    kinds = {r["kind"] for r in admin("/widget/api/admin/rooms").json()["rooms"]}
    assert {"Profile", "Space", "Notifications"} <= kinds

    profile_room = next(r["room_id"] for r in admin("/widget/api/admin/rooms").json()["rooms"] if r["kind"] == "Profile")
    assert user("/widget/api/admin/room_invite", {"room": profile_room}).status_code == 403
    assert admin("/widget/api/admin/room_invite", {"room": profile_room}).json() == {"ok": True}
    assert (profile_room, ADMIN) in homeserver.invites
    assert admin("/widget/api/admin/room_invite", {"room": "not a room"}).status_code == 400

    assert admin("/widget/api/admin/backstage_space").json() == {"enabled": False, "room_id": None}
    assert admin("/widget/api/admin/backstage_space/invite", {}).status_code == 409

    stranger = Stranger()
    assert admin("/widget/api/admin/ban", {"kind": "pubkey", "key": nip19.npub_encode(stranger.pubkey), "duration": "1d"}).json()["ok"]
    assert admin("/widget/api/admin/ban", {"kind": "ip", "key": "not an ip"}).status_code == 400
    [ban] = admin("/widget/api/admin/bans").json()["bans"]
    assert ban["key"] == stranger.pubkey and ban["until"]
    assert admin("/widget/api/admin/unban", {"kind": "pubkey", "key": stranger.pubkey}).json()["ok"]
    assert admin("/widget/api/admin/bans").json()["bans"] == []


def test_backstage_invite_when_enabled(repository, homeserver, relay_pool) -> None:
    from bridge.config import parse_config
    from tests.conftest import make_client, raw_config

    config = parse_config(raw_config(bridge={"backstage_space_enabled": True}))
    with make_client(config, repository, homeserver, relay_pool) as client:
        admin = widget(client, homeserver, user=ADMIN)
        space = admin("/widget/api/admin/backstage_space").json()
        assert space["enabled"] and space["room_id"]
        assert admin("/widget/api/admin/backstage_space/invite", {}).json() == {"ok": True, "room_id": space["room_id"]}
        assert (space["room_id"], ADMIN) in homeserver.invites


def test_room_and_community_actions_run_their_commands(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    [q] = ids_of(client)
    call = widget(client, homeserver)
    # Joining a NIP-29 group from the widget, as "[join" does.
    group = FakeGroup(relay_pool)
    assert call("/widget/api/communities/join", {"link": group.naddr()}).json()["ok"]
    assert [g["name"] for g in call("/widget/api/communities").json()["groups"]] == ["Pizza Lovers"]
    # A community's owner makes a room they chose a channel, and invites someone.
    call("/widget/api/communities/create", {"name": "Bunker"})
    [community] = call("/widget/api/communities").json()["concord"]
    channel_room = "!channel:example.org"
    in_channel = widget(client, homeserver, room=channel_room)
    assert in_channel("/widget/api/communities/concord/channel", {"community": community["id"], "name": "lounge"}).json()["ok"]
    [listed] = call("/widget/api/communities").json()["concord"]
    assert {c["name"]: c["room_id"] for c in listed["channels"]}["lounge"] == channel_room
    stranger = Stranger()
    invited = call("/widget/api/communities/concord/invite", {"community": community["id"], "who": nip19.npub_encode(stranger.pubkey)}).json()
    assert invited["ok"] and "Invited" in invited["messages"][-1]
    # The Profile Room's actions answer in the room, as their commands do.
    in_profile = widget(client, homeserver, room=q.profile_room_id)
    assert in_profile("/widget/api/rename", {"id": "1", "new_name": "qq"}).json()["ok"]
    assert "confirm" in homeserver.sent_to(q.profile_room_id)[-1]["body"].lower()
    assert in_profile("/widget/api/rename", {"id": "1", "new_name": ""}).status_code == 400
    assert in_profile("/widget/api/delete_profile", {"id": "1"}).json()["ok"]
    assert "confirm" in homeserver.sent_to(q.profile_room_id)[-1]["body"].lower()
    before = len(homeserver.sent_to(q.profile_room_id))
    assert in_profile("/widget/api/unlink", {"id": "1"}).json()["ok"]
    assert len(homeserver.sent_to(q.profile_room_id)) > before  # it answers (asks) in the room


def test_global_reads_the_relays_asked_for(client, homeserver, monkeypatch) -> None:
    from bridge import widget_browse

    asked = []

    async def query(app, relays, filters, auth, timeout=0):
        asked.append(list(relays))
        return []

    monkeypatch.setattr(widget_browse, "_query", query)
    call = widget(client, homeserver, room="!anywhere:example.org")
    assert call("/widget/api/browse/feed?source=global").status_code == 200
    default = asked[0]
    assert default and call("/widget/api/browse/feed?source=global&relays=wss://b.example,wss://a.example/,wss://b.example").status_code == 200
    assert asked[1] == ["wss://b.example", "wss://a.example"]
    assert call("/widget/api/browse/feed?source=global&relays=https://not.a.relay").status_code == 400


# -- opened on its own, without a room ---------------------------------------------------------------


def test_without_a_room_the_answers_come_back(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver, room="")
    assert call("/widget/api/context").json()["can_import"] is False
    made = call("/widget/api/create", {"name": ""}).json()
    assert made["ok"] and any("q@example.org" in m for m in made["messages"])
    assert not homeserver.sent_to("")
    assert call("/widget/api/context").json()["can_import"] is True
    for about_a_room in ("backfill", "rename", "unlink", "delete_profile", "communities/concord/channel"):
        assert call(f"/widget/api/{about_a_room}", {}).status_code == 400, about_a_room


def test_a_room_it_is_opened_in_makes_no_difference(client, homeserver, relay_pool) -> None:
    made = widget(client, homeserver)("/widget/api/create", {"name": ""}).json()
    assert any("q@example.org" in m for m in made["messages"]) and not homeserver.sent_to("!dm:example.org")


def test_what_needs_confirming_is_asked_in_the_notifications_room(client, homeserver, relay_pool) -> None:
    from bridge import confirm

    async def ask():
        return await confirm.ask(client.app, "", action="x", user="@q:example.org", args={}, plain="Really?", rich="Really?")

    assert client.portal.call(ask) is None  # nowhere to ask
    widget(client, homeserver)("/widget/api/create", {"name": ""})
    rooms = run(client, client.app.state.repository.get_user_rooms, "@q:example.org")
    assert client.portal.call(ask)
    assert "Really?" in homeserver.sent_to(rooms.notifications_room_id)[-1]["body"]


def test_a_later_answer_goes_to_the_notifications_room(client, homeserver) -> None:
    from bridge import widget_answers
    from bridge.messages import notice

    create = widget(client, homeserver, room="")
    create("/widget/api/create", {"name": ""})
    rooms = run(client, client.app.state.repository.get_user_rooms, "@q:example.org")

    async def scenario():
        answers = widget_answers._Answers()
        answers.user, answers.answered = "@q:example.org", True
        token = widget_answers._current.set(answers)
        try:
            await notice(client.app, "", "Imported 3 follows.")
        finally:
            widget_answers._current.reset(token)

    client.portal.call(scenario)
    assert rooms.notifications_room_id and any(
        c.get("body") == "Imported 3 follows." for c in homeserver.sent_to(rooms.notifications_room_id))



# -- what the page asks about posts and accounts it loaded itself ------------------------------------


def test_what_is_known_of_posts_and_accounts(client, homeserver) -> None:
    call = widget(client, homeserver)
    answer = call("/widget/api/known/posts", {"uris": ["ab" * 32, "ab" * 32]})
    assert answer.status_code == 200 and answer.json() == {"known": {}}
    assert call("/widget/api/known/posts", {"uris": ["x"] * 201}).status_code == 400
    assert call("/widget/api/known/posts", {"uris": [5]}).status_code == 400
    account = call("/widget/api/known/account?pubkey=" + "ab" * 32).json()
    assert account == {"is_following": False, "is_blocked": False, "is_local": False, "room_id": None}
    assert call("/widget/api/known/account?pubkey=zz").status_code == 400


def test_custom_emoji_in_names_show_as_images():
    import json as _json

    from bridge.widget_browse import _name_html, author, profile_fields

    raw = {"content": _json.dumps({"name": "Bob :wave: <b>", "about": "hi :cat:"}),
           "tags": [["emoji", "wave", "https://e.example/w.png"], ["emoji", "cat", "https://e.example/c.png"],
                    ["emoji", "unused", "https://e.example/u.png"], ["emoji", "bad", "http://e.example/b.png"]]}
    fields = profile_fields(raw)
    assert fields["emoji"] == {"wave": "https://e.example/w.png", "cat": "https://e.example/c.png"}
    card = author("a" * 64, fields)
    assert card["display_name"] == "Bob :wave: <b>"
    assert card["display_name_html"] == ('Bob <img class="emoji" src="https://e.example/w.png" alt=":wave:" title=":wave:"> &lt;b&gt;')
    assert author("a" * 64, profile_fields({"content": _json.dumps({"name": "Plain"})}))["display_name_html"] is None
    assert _name_html("a :nope: b:", {"wave": "https://e.example/w.png"}) is None
    assert profile_fields(None) == {}


def test_a_thread_shows_the_replies_the_bridge_kept(client, homeserver, relay_pool, monkeypatch) -> None:
    from bridge import relay_server

    alice, bob = Stranger(), Stranger()
    root = alice.event(1, "root post", created_at=int(time.time()) - 60)
    gone = bob.event(1, "its relay is down", [["e", root["id"], "", "root"], ["p", alice.pubkey]])
    relay_pool.network += [root]
    asked: list[frozenset] = []

    async def kept(app, filters, *, limit, followed_readers=frozenset()):
        asked.append(followed_readers)
        assert filters == [{"kinds": [1, 1111], "#e": [root["id"]]}]
        return [gone, {**gone, "sig": "0" * 128, "id": "f" * 64}]

    monkeypatch.setattr(relay_server, "query_events", kept)
    call = widget(client, homeserver)
    # No ID: public replies only.
    assert [r["id"] for r in call("/widget/api/browse/thread?ref=" + root["id"]).json()["replies"]] == [gone["id"]]
    assert asked[-1] == frozenset()
    send(client, message("[create profile"))
    client.app.state.__dict__.pop("widget_browse", None)
    assert [r["id"] for r in call("/widget/api/browse/thread?ref=" + root["id"]).json()["replies"]] == [gone["id"]]
    assert asked[-1]


# -- posts that are only data ---------------------------------------------------------------------


def test_what_counts_as_jumbled() -> None:
    from bridge.widget_browse import jumbled

    data = "XA3pFjkzOS6x7htBnJJRSOeNvCNyE6h84mXP+nlBIZ/e8" * 4 + "c="
    assert jumbled(data) and jumbled(data + "?iv=" + data) and jumbled(data[:64] + "\n" + data[64:128]) and jumbled("0f" * 80)
    for text in ("", "hello", "look at this: " + "a long enough sentence to go with it " * 5 + data[:60], "a" * 300, "AAAA" * 30,
                 "nostr:" + nip19.npub_encode("ab" * 32), nip19.npub_encode("ab" * 32), "https://example.org/" + data, "ab" * 32, "lnbc" + data):
        assert not jumbled(text), text
    # JSON of encrypted data, as some programs post it.
    assert jumbled('{"iv":"yjmg79VeuhsvKT60","ct":"' + data + '"}') and jumbled('[{"ct": "' + data + '"}]')
    for text in ("{}", "[]", '{"name": "Bob", "says": "hello there"}', '["just", "words"]', "{not json " + data):
        assert jumbled(text) == text.startswith("{not"), text


def test_a_feed_leaves_out_jumbled_posts_and_asks_further_back(client, homeserver, monkeypatch) -> None:
    from bridge import widget_browse

    alice, data = Stranger(), "XA3pFjkzOS6x7htBnJJRSOeNvCNyE6h84mXP+nlBIZ/e8" * 4
    now = int(time.time())
    junk = [alice.event(1, data + str(i), created_at=now - i) for i in range(60)]
    notes = [alice.event(1, f"note {i}", created_at=now - 100 - i) for i in range(50)]
    network = [*junk, alice.event(6, json.dumps(junk[0]), [["e", junk[0]["id"]]], created_at=now - 99), *notes]
    asked = []

    async def query(app, relays, filters, auth, timeout=0):
        if filters[0].get("kinds") != widget_browse.FEED_KINDS:
            return []
        asked.append(filters[0])
        return [e for e in network if e["created_at"] <= filters[0].get("until", now)][:filters[0]["limit"]]

    monkeypatch.setattr(widget_browse, "_query", query)
    call = widget(client, homeserver)
    shown, until = [], ""
    for _ in range(4):
        page = call("/widget/api/browse/feed?source=global" + until).json()
        shown += [p["content_html"] for p in page["posts"]]
        if not page["next_until"]:
            break
        until = f"&until={page['next_until']}"
    assert shown == [f"<p>note {i}</p>" for i in range(50)]
    assert asked[0]["limit"] == widget_browse.PAGE and "until" not in asked[0] and asked[1]["until"] < now
