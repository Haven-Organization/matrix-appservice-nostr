"""The widget's post buttons (``bridge.widget_actions``): what the user
already did to posts, bringing a post in without an invite, likes and
reactions straight to Nostr, replies the bot carries for the user, and
editing and deleting the user's own posts."""

from __future__ import annotations

import io
import json

import pytest
from fastapi import HTTPException
from PIL import Image

from bridge import shadow_ids
from bridge.nostr import nip19
from bridge.users import bot_mxid
from bridge.widget import _new_session
from bridge.widget_actions import _acting
from tests.conftest import settle
from tests.test_federation import Stranger, run
from tests.test_ids import ids_of, message, send
from tests.test_keys import widget

Q = "@q:example.org"
RELATION = "org.matrix.msc4501.social.relates_to"
REPOST = "org.matrix.msc4501.social.repost"


def _a_post(relay_pool, text="hello from nostr"):
    alice = Stranger()
    relay_pool.network.append(alice.event(0, json.dumps({"name": "Alice"})))
    note = alice.event(1, text)
    relay_pool.network.append(note)
    return alice, note


def _nevent(note):
    return nip19.nevent_encode(nip19.EventPointer(note["id"], (), note["pubkey"], 1))


def test_mine_starts_empty_and_checks_its_input(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    _alice, note = _a_post(relay_pool)
    answer = call("/widget/api/post/mine", {"uris": [note["id"], note["id"], "not-an-id"]})
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    assert answer.json() == {"posts": {note["id"]: {"like": None, "repost": None, "reactions": [], "reacts": True}}}
    assert call("/widget/api/post/mine", {"uris": ["ab" * 32] * 101}).status_code == 400
    assert call("/widget/api/post/mine", {"uris": [5]}).status_code == 400
    assert call("/widget/api/post/prepare", {"uri": note["id"], "purpose": "boost"}).status_code == 400
    assert call("/widget/api/post/prepare", {"uri": "https://example.org/x", "purpose": "reply"}).status_code == 400
    assert call("/widget/api/post/react", {"uri": note["id"], "key": "🔁"}).status_code == 400
    assert call("/widget/api/post/reply", {"uri": note["id"], "content": {"body": "  "}}).status_code == 400


def test_prepare_imports_without_an_invite_and_needs_a_profile_to_repost(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    _alice, note = _a_post(relay_pool)
    refused = call("/widget/api/post/prepare", {"uri": note["id"], "purpose": "repost", "nevent": _nevent(note)})
    assert refused.status_code == 403 and "create profile" in refused.json()["detail"]
    assert call("/widget/api/context").json()["profile_room"] is None

    send(client, message("[create profile"))
    [q] = ids_of(client)
    assert call("/widget/api/context").json()["profile_room"] == q.profile_room_id
    invites = len(homeserver.invites)
    prepared = call("/widget/api/post/prepare", {"uri": note["id"], "purpose": "quote", "nevent": _nevent(note)}).json()
    assert prepared["room_id"] and prepared["event_id"] and prepared["thread_root"] == prepared["event_id"]
    assert prepared["member"] is False and prepared["profile_room"] == q.profile_room_id
    assert prepared["via"] == ["example.org"] and prepared["content"]["body"]
    assert prepared["sender"] != bot_mxid(client.app.state.config)
    assert not [i for i in homeserver.invites[invites:] if i[1] == Q]  # never invited
    # Asked again: the same event, not a second import.
    again = call("/widget/api/post/prepare", {"uri": note["id"], "purpose": "repost"}).json()
    assert (again["room_id"], again["event_id"]) == (prepared["room_id"], prepared["event_id"])
    mine = call("/widget/api/post/mine", {"uris": [note["id"]]}).json()["posts"][note["id"]]
    assert mine["room_id"] == prepared["room_id"] and mine["event_id"] == prepared["event_id"] and mine["member"] is False

    # A repost record in the Profile Room (what the widget sends): a Nostr
    # repost, which the widget undoes by redacting the record.
    relation = {"rel_type": REPOST, "event_id": prepared["event_id"], "room_id": prepared["room_id"]}
    permalink = f"https://matrix.to/#/{prepared['room_id']}/{prepared['event_id']}"
    record = homeserver._store(q.profile_room_id, "m.room.message",
                               {"msgtype": "m.text", "body": permalink, RELATION: relation}, Q)
    send(client, record)
    [repost] = relay_pool.of_kind(6)
    assert repost.pubkey == q.pubkey
    mine = call("/widget/api/post/mine", {"uris": [note["id"]]}).json()["posts"][note["id"]]
    assert mine["repost"] == {"events": [{"room_id": q.profile_room_id, "event_id": record["event_id"]}]}


def test_likes_and_reactions_straight_to_nostr(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    alice, note = _a_post(relay_pool)
    # No ID yet: a shadow one is made to like with.
    assert call("/widget/api/post/react", {"uri": note["id"], "key": "👍🏽", "nevent": _nevent(note)}).json() == {"ok": True}
    [q] = ids_of(client)
    [like] = relay_pool.of_kind(7)
    assert like.pubkey == q.pubkey and like.content == "+"
    assert ["e", note["id"], "wss://nostr.example.org", alice.pubkey] in [list(t) for t in like.tags]
    assert ["p", alice.pubkey] in [list(t) for t in like.tags]
    # Liked twice is liked once.
    call("/widget/api/post/react", {"uri": note["id"], "key": "👍"})
    assert len(relay_pool.of_kind(7)) == 1

    call("/widget/api/post/react", {"uri": note["id"], "key": "🎉"})
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(image, "PNG")
    homeserver.media["mxc://example.org/party"] = (image.getvalue(), "image/png")
    custom = call("/widget/api/post/react", {"uri": note["id"], "key": "mxc://example.org/party", "shortcode": ":party:"})
    assert custom.status_code == 200
    reactions = relay_pool.of_kind(7)
    assert [r.content for r in reactions][1:] == ["🎉", ":party:"]
    assert any(t[0] == "emoji" and t[1] == "party" for t in reactions[2].tags)
    mine = call("/widget/api/post/mine", {"uris": [note["id"]]}).json()["posts"][note["id"]]
    assert mine["like"] == {"events": []}
    assert {"key": "🎉", "events": []} in mine["reactions"]
    assert {"key": "mxc://example.org/party", "events": []} in mine["reactions"]
    assert "room_id" not in mine  # it stays out of Matrix

    # Served by the bridge's relay as signed.
    row = client.portal.call(client.app.state.repository.get_event, like.id)
    assert row is not None and row.room_id is None

    # Undone: a deletion of each, and the bridge forgets them.
    call("/widget/api/post/react", {"uri": note["id"], "key": "👍", "undo": True})
    [deletion] = relay_pool.of_kind(5)
    assert deletion.pubkey == q.pubkey and ["e", like.id] in [list(t) for t in deletion.tags]
    assert client.portal.call(client.app.state.repository.get_event, like.id) is None
    mine = call("/widget/api/post/mine", {"uris": [note["id"]]}).json()["posts"][note["id"]]
    assert mine["like"] is None and {"key": "🎉", "events": []} in mine["reactions"]
    call("/widget/api/post/react", {"uri": note["id"], "key": "🎉", "undo": True})
    assert len(relay_pool.of_kind(5)) == 2


def test_a_like_in_matrix_is_one_to_redact(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    send(client, message("[create profile"))
    _alice, note = _a_post(relay_pool)
    prepared = call("/widget/api/post/prepare", {"uri": note["id"], "purpose": "quote", "nevent": _nevent(note)}).json()
    homeserver._room(prepared["room_id"])["members"].add(Q)
    homeserver._store(prepared["room_id"], "m.room.member", {"membership": "join"}, Q, Q)
    reaction = homeserver._store(prepared["room_id"], "m.reaction",
                                 {"m.relates_to": {"rel_type": "m.annotation", "event_id": prepared["event_id"], "key": "👍"}}, Q)
    send(client, reaction)
    assert len(relay_pool.of_kind(7)) == 1
    mine = call("/widget/api/post/mine", {"uris": [note["id"]]}).json()["posts"][note["id"]]
    assert mine["member"] is True
    assert mine["like"] == {"events": [{"room_id": prepared["room_id"], "event_id": reaction["event_id"]}]}
    # Not something /post/react takes back: it's the Matrix reaction's.
    call("/widget/api/post/react", {"uri": note["id"], "key": "👍", "undo": True})
    assert relay_pool.of_kind(5) == []


def test_a_reply_the_bot_carries_goes_out_as_the_users(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    alice, note = _a_post(relay_pool)
    answer = call("/widget/api/post/reply", {"uri": note["id"], "nevent": _nevent(note),
                                             "content": {"body": "nice one", "formatted_body": "<b>nice</b> one"}})
    assert answer.status_code == 200
    room_id, event_id = answer.json()["room_id"], answer.json()["event_id"]
    [q] = ids_of(client)  # a shadow ID, made for it
    carried = homeserver._room(room_id)["events"][event_id]
    assert carried["sender"] == bot_mxid(client.app.state.config)
    content = carried["content"]
    assert content["body"] == "nice one" and content["formatted_body"] == "<b>nice</b> one"
    assert content["m.relates_to"]["rel_type"] == "m.thread" and content["m.relates_to"]["is_falling_back"] is False
    assert content["com.beeper.per_message_profile"]["id"] == Q
    [reply] = [e for e in relay_pool.of_kind(1) if e.pubkey == q.pubkey]
    assert "nice one" in reply.content and any(t[0] == "e" and t[1] == note["id"] for t in reply.tags)
    assert ["p", alice.pubkey] in [list(t) for t in reply.tags]
    assert (room_id, Q) not in homeserver.invites


def test_a_carried_reply_can_bring_a_file(client, homeserver, relay_pool) -> None:
    call = widget(client, homeserver)
    _alice, note = _a_post(relay_pool)
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, "PNG")
    homeserver.media["mxc://example.org/pic"] = (image.getvalue(), "image/png")
    media = {"msgtype": "m.image", "url": "mxc://example.org/pic", "filename": "pic.png",
             "info": {"mimetype": "image/png", "size": len(image.getvalue()), "w": 8, "h": 8, "evil": {"x": 1}}}
    refused = call("/widget/api/post/reply", {"uri": note["id"], "content": {"body": "", "media": dict(media, url="https://x")}})
    assert refused.status_code == 400
    answer = call("/widget/api/post/reply", {"uri": note["id"], "nevent": _nevent(note),
                                             "content": {"body": "look", "media": media}}).json()
    carried = homeserver._room(answer["room_id"])["events"][answer["event_id"]]["content"]
    assert carried["msgtype"] == "m.image" and carried["url"] == "mxc://example.org/pic" and carried["body"] == "look"
    assert carried["filename"] == "pic.png" and "evil" not in carried["info"]
    [q] = ids_of(client)
    [reply] = [e for e in relay_pool.of_kind(1) if e.pubkey == q.pubkey]
    assert "look" in reply.content and any(t[0] == "imeta" for t in reply.tags)


def test_a_shadow_grant_opens_the_buttons_but_a_rooms_never_does(client, homeserver, relay_pool) -> None:
    """Other homeservers' users: a grant for their user or their homeserver
    opens the post buttons; a grant for one room never does, even to
    someone who already has an ID from it."""
    app = client.app
    repository = app.state.repository
    _alice, note = _a_post(relay_pool)
    room = "!dm:example.org"
    roomer, alice, carol = "@dave:fourth.org", "@alice:other.org", "@carol:third.org"

    async def grants():
        now = "2026-01-01T00:00:00Z"
        await repository.add_third_party_allow("room", room, "shadow", granted_by="@admin:example.org", now=now)
        await repository.add_third_party_allow("mxid", alice, "shadow", granted_by="@admin:example.org", now=now)
        await repository.add_third_party_allow("homeserver", "third.org", "shadow", granted_by="@admin:example.org", now=now)

    run(client, grants)

    def post(user, path, body):
        headers = {"Authorization": "Bearer " + _new_session(user, foreign=True)}
        return client.post(f"/widget/api/post/{path}", json={"room_id": room, **body}, headers=headers)

    # The room's grant gives an ID in that room (a reply or reaction there)...
    made = run(client, shadow_ids.ensure_shadow_id, app, roomer, room).nostr_id
    assert made is not None
    # ...but never the widget's buttons, which ask with no room.
    for path, body in (("mine", {"uris": [note["id"]]}), ("prepare", {"uri": note["id"], "purpose": "reply"}),
                       ("react", {"uri": note["id"], "key": "👍", "nevent": _nevent(note)}),
                       ("reply", {"uri": note["id"], "content": {"body": "hi"}, "nevent": _nevent(note)}),
                       ("own", {"uri": note["id"]}), ("edit", {"uri": note["id"], "content": {"body": "x"}}),
                       ("delete", {"uri": note["id"]})):
        refused = post(roomer, path, body)
        assert refused.status_code == 403 and "only for users of" in refused.json()["detail"], path
    with pytest.raises(HTTPException) as caught:
        run(client, _acting, app, roomer)
    assert caught.value.status_code == 403
    assert not [e for e in relay_pool.of_kind(7) + relay_pool.of_kind(1) if e.pubkey == made.pubkey]

    # A grant for the user, or for their homeserver: they may.
    for user in (alice, carol):
        answer = post(user, "react", {"uri": note["id"], "key": "👍", "nevent": _nevent(note)})
        assert answer.status_code == 200, answer.text
        settle(client)
        [mine] = run(client, repository.list_ids_for_user, user)
        assert any(e.pubkey == mine.pubkey for e in relay_pool.of_kind(7))
        assert post(user, "mine", {"uris": [note["id"]]}).json()["posts"][note["id"]]["like"] == {"events": []}



def _carried_reply(call, relay_pool, note, text="nice one"):
    answer = call("/widget/api/post/reply", {"uri": note["id"], "nevent": _nevent(note), "content": {"body": text}}).json()
    [reply] = [e for e in relay_pool.of_kind(1) if e.content.startswith(text)]
    return answer["room_id"], answer["event_id"], reply


def test_a_reply_the_bot_carried_is_edited_and_deleted_as_the_users(client, homeserver, relay_pool) -> None:
    from bridge.event_sources import rebuild

    call = widget(client, homeserver)
    repository = client.app.state.repository
    _alice, note = _a_post(relay_pool)
    room_id, event_id, reply = _carried_reply(call, relay_pool, note)
    [q] = ids_of(client)
    mine = call("/widget/api/post/mine", {"uris": [reply.id, note["id"]]}).json()["posts"]
    assert mine[reply.id]["own"] == "bridge" and "own" not in mine[note["id"]]
    own = call("/widget/api/post/own", {"uri": reply.id}).json()
    assert own == {"room_id": room_id, "event_id": event_id, "uri": reply.id, "by": "bridge", "body": "nice one",
                   "media": None, "editable": True}

    assert call("/widget/api/post/edit", {"uri": reply.id, "content": {"body": "  "}}).status_code == 400
    edited = call("/widget/api/post/edit", {"uri": reply.id, "content": {"body": "nicer one", "formatted_body": "<i>nicer</i> one"}})
    assert edited.status_code == 200, edited.text
    edit = homeserver._room(room_id)["events"][edited.json()["event_id"]]
    assert edit["sender"] == bot_mxid(client.app.state.config)
    assert edit["content"]["m.relates_to"] == {"rel_type": "m.replace", "event_id": event_id}
    assert edit["content"]["m.new_content"]["body"] == "nicer one"
    assert edit["content"]["m.new_content"]["com.beeper.per_message_profile"]["id"] == Q
    # On Nostr as an edit of the user's own: the old reply deleted, a new one
    # by the same ID, still answering the post.
    [deletion] = relay_pool.of_kind(5)
    assert deletion.pubkey == q.pubkey and ("e", reply.id) in deletion.tags
    new = relay_pool.of_kind(1)[-1]
    assert new.pubkey == q.pubkey and new.content.startswith("nicer one") and any(t[0] == "e" and t[1] == note["id"] for t in new.tags)
    assert run(client, rebuild, client.app, run(client, repository.get_event, new.id)).status == "ok"
    # The old uri is gone; the Matrix event still names it, with its words now.
    assert call("/widget/api/post/own", {"uri": reply.id}).status_code == 404
    named = {"room_id": room_id, "event_id": event_id}
    now = call("/widget/api/post/own", named).json()
    assert now["uri"] == new.id and now["body"] == "nicer one" and now["formatted_body"] == "<i>nicer</i> one"

    deleted = call("/widget/api/post/delete", named)
    assert deleted.status_code == 200, deleted.text
    assert (room_id, event_id, bot_mxid(client.app.state.config)) in homeserver.redactions
    assert ("e", new.id) in relay_pool.of_kind(5)[-1].tags and relay_pool.of_kind(5)[-1].pubkey == q.pubkey
    assert run(client, repository.get_event, new.id) is None
    assert call("/widget/api/post/own", named).status_code == 404


def test_only_the_users_own_posts_and_the_bridge_only_changes_its_own(client, homeserver, relay_pool) -> None:
    from bridge.profile_posts import maybe_handle_edit
    from tests.test_federation import local_post

    q, _message, posted = local_post(client, homeserver, relay_pool, "my own post")
    call = widget(client, homeserver)
    _alice, note = _a_post(relay_pool)
    # Sent by the user: the widget changes it through their client.
    assert call("/widget/api/post/mine", {"uris": [posted.id]}).json()["posts"][posted.id]["own"] == "user"
    own = call("/widget/api/post/own", {"uri": posted.id}).json()
    assert own["by"] == "user" and own["body"] == "my own post" and own["editable"] is True
    assert call("/widget/api/post/edit", {"uri": posted.id, "content": {"body": "x"}}).status_code == 409
    assert call("/widget/api/post/delete", {"uri": posted.id}).status_code == 409
    assert relay_pool.of_kind(5) == []
    # Someone else's: not the user's to change.
    assert call("/widget/api/post/own", {"uri": note["id"]}).status_code == 404
    assert call("/widget/api/post/delete", {"uri": note["id"]}).status_code == 404
    assert call("/widget/api/post/own", {"room_id": q.profile_room_id, "event_id": "nope"}).status_code == 400
    # A reply the bot carried for another user isn't this one's.
    bob = widget(client, homeserver, user="@bob:example.org")
    _room, _event, theirs = _carried_reply(bob, relay_pool, note, "bob says")
    assert call("/widget/api/post/own", {"uri": theirs.id}).status_code == 404
    assert call("/widget/api/post/delete", {"uri": theirs.id}).status_code == 404
    # An edit from the homeserver never counts the bot's reply as the user's:
    # only the widget's route asks for that.
    room_id, event_id, reply = _carried_reply(call, relay_pool, note, "carried")
    fake = {"type": "m.room.message", "sender": Q, "room_id": room_id, "event_id": "$fake",
            "content": {"msgtype": "m.text", "body": "* hijacked", "m.new_content": {"msgtype": "m.text", "body": "hijacked"},
                        "m.relates_to": {"rel_type": "m.replace", "event_id": event_id}}}

    class _Request:
        app = client.app

    assert run(client, maybe_handle_edit, _Request(), fake) is True
    settle(client)
    assert relay_pool.of_kind(5) == [] and not [e for e in relay_pool.of_kind(1) if "hijacked" in e.content]
    assert run(client, client.app.state.repository.get_event, reply.id) is not None
