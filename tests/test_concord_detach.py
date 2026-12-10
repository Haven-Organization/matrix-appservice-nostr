"""``[concord detach``: a bridge admin takes a Concord community off the
bridge for everyone, and a new invite brings it back in the same rooms."""

from __future__ import annotations

import json
import time

from bridge import communities, concord
from bridge.nostr import nip19, nip59
from bridge.remote import ghost_user_id
from bridge.users import bot_mxid
from tests.test_concord import joined
from tests.test_federation import Stranger, command, post, run, transact
from tests.test_ids import ids_of, message, send

ADMIN = "@admin:example.org"
BRONZE = "@bronze:kitsunemimi.example"


def _asked(homeserver, room):
    ask = homeserver.sent_to(room)[-1]
    ask_id = next(e for e in homeserver.rooms[room]["events"].values() if e["content"] is ask)["event_id"]
    return ask, ask_id


def _crowded(client, homeserver, relay_pool):
    """A joined community with q (full ID), ann (full ID, joined by
    talking), bronze (a third party in through a room grant, shadow ID)
    and bob (an ID on a remote signer)."""
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    send(client, message("[create profile", sender="@ann:example.org", room="!anndm:example.org"))
    [ann] = ids_of(client, "@ann:example.org")
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hi from ann"}, sender="@ann:example.org")
    command(client, "[allow room", sender=ADMIN, room=room)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hi from bronze"}, sender=BRONZE)
    [bronze] = ids_of(client, BRONZE)
    send(client, message("[create profile", sender="@bob:example.org", room="!bobdm:example.org"))
    [bob] = ids_of(client, "@bob:example.org")
    run(client, client.app.state.repository.replace_key, bob.id, pubkey=bob.pubkey, secret_key=None,
        key_origin="bunker", bunker_uri="bunker://x", client_key=None)
    state = run(client, concord.load, client.app, community.id)
    state.members.append(bob.id)
    run(client, concord.save, client.app, state)
    state = run(client, concord.load, client.app, community.id)
    assert {q.id, ann.id, bronze.id, bob.id} <= set(state.members)
    return q, ann, bronze, bob, community, alice, state, room


def _detach(client, homeserver, room, argument=""):
    send(client, message(f"[concord detach{' ' + argument if argument else ''}", sender=ADMIN, room=room))
    ask, ask_id = _asked(homeserver, room)
    assert ask["body"].startswith("⚠️ Detach the Concord community PosterChan from this bridge, for everyone?")
    send(client, message("confirm", sender=ADMIN, room=room, reply_to=ask_id))


def test_detach_needs_an_admin_and_a_confirm(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    send(client, message("[concord detach", room=room))
    assert homeserver.sent_to(room)[-1]["body"].startswith("Only a bridge admin can detach a community")
    # Named from anywhere, any case; asked, nothing done yet.
    send(client, message("[concord detach postERchan", sender=ADMIN, room="!admindm:example.org"))
    ask, ask_id = _asked(homeserver, "!admindm:example.org")
    assert "Reply \"confirm\"" in ask["body"] and "Nobody is taken out of the Matrix rooms" in ask["body"]
    assert not run(client, concord.load, client.app, community.id).removed
    # Only the admin who asked can confirm it.
    send(client, message("confirm", room="!admindm:example.org", reply_to=ask_id))
    assert not run(client, concord.load, client.app, community.id).removed
    send(client, message("confirm", sender=ADMIN, room="!admindm:example.org", reply_to=ask_id))
    assert run(client, concord.load, client.app, community.id).removed
    assert homeserver.sent_to("!admindm:example.org")[-1]["body"].startswith("Detached PosterChan: 1 identity left it")
    # Confirming again changes nothing.
    send(client, message("confirm", sender=ADMIN, room="!admindm:example.org", reply_to=ask_id))
    assert "isn't bridged any more" in homeserver.sent_to("!admindm:example.org")[-1]["body"]
    # Not found by name any more.
    send(client, message("[concord detach PosterChan", sender=ADMIN, room="!admindm:example.org"))
    assert homeserver.sent_to("!admindm:example.org")[-1]["body"] == 'No community called "PosterChan" is bridged here.'


def test_a_community_owned_here_cant_be_detached(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    send(client, message("[concord create Bunker"))
    [community] = run(client, concord.all_communities, client.app)
    send(client, message("[concord detach", sender=ADMIN, room=community.space))
    body = homeserver.sent_to(community.space)[-1]["body"]
    assert body.startswith("Can't detach it: Bunker was made here and its owner, q@example.org, is an identity")
    assert not run(client, concord.load, client.app, community.id).removed


def test_detach_leaves_for_everyone_and_unbridges_the_rooms(client, homeserver, relay_pool) -> None:
    q, ann, bronze, bob, community, alice, state, room = _crowded(client, homeserver, relay_pool)
    # A disappearing message's timer and a Direct Invite waiting, both for it.
    run(client, client.app.state.repository.set_state, concord._EXPIRY.format(int(time.time()) - 1, "$gone"), room)
    run(client, client.app.state.repository.set_state, concord._DIRECT.format(q.id, community.id),
        json.dumps({"bundle": community.bundle, "from": alice.pubkey, "at": int(time.time())}))
    published = len(relay_pool.published)
    kicked = len(homeserver.kicked)
    _detach(client, homeserver, room)
    # A Leave on the Guestbook from each ID whose key the bridge holds; bob's
    # remote signer is skipped.
    guestbook = community.guestbook()
    leaves = [concord.open_wrap(e.to_dict(), guestbook) for e, _ in relay_pool.published[published:]
              if e.pubkey == guestbook.pk]
    assert {r["pubkey"] for r in leaves} == {q.pubkey, ann.pubkey, bronze.pubkey}
    assert all(r["content"] == "leave" and r["kind"] == concord.JOIN_KIND for r in leaves)
    # Nobody kicked from the Matrix rooms.
    assert len(homeserver.kicked) == kicked
    # A notice in the Space and the channel room.
    for target in (state.space, room):
        assert any("no longer bridged to the Concord community PosterChan" in c.get("body", "")
                   for c in homeserver.sent_to(target))
    summary = homeserver.sent_to(room)[-1]["body"]
    assert summary.startswith("Detached PosterChan: 3 identities left it on Nostr (1 more couldn't sign one")
    assert "2 rooms no longer bridged, 1 room grant removed" in summary
    # Its rooms unmapped, the community removed and emptied, nothing followed.
    assert run(client, client.app.state.repository.get_state, concord._ROOM.format(room)) is None
    after = run(client, concord.load, client.app, community.id)
    assert after.removed and after.detached["by"] == ADMIN and after.members == [] and after.present == []
    assert concord.planes(after) == {}
    assert not [a for a, (cid, _p, _k) in run(client, concord.addresses, client.app).items() if cid == community.id]
    desired = run(client, client.app.state.feeds._desired)
    assert not [name for (_relay, name) in desired if name == f"concord:{community.id[:16]}"]
    # The room grant is gone; the timers and invites for it too.
    grants = run(client, client.app.state.repository.list_third_party_allows)
    assert not [g for g in grants if g.rule_type == "room" and g.value == room]
    assert run(client, client.app.state.repository.list_state, "concord:exp:") == []
    assert run(client, client.app.state.repository.list_state, "concord:direct:") == []


def test_nothing_goes_out_or_comes_in_after_a_detach(client, homeserver, relay_pool) -> None:
    q, ann, bronze, bob, community, alice, state, room = _crowded(client, homeserver, relay_pool)
    original = homeserver.messages(room)[-1]
    _detach(client, homeserver, room)
    repository = client.app.state.repository
    published = len(relay_pool.published)

    def ghosts_said():
        return len([m for m in homeserver.messages(room) if m["sender"].startswith("@nostr_")])

    shown = ghosts_said()
    # Messages from a local user, another local one, the room-grant guest, a
    # local user with no ID and a third party with no ID: none goes out, and
    # nobody gets an ID for it.
    for sender in ("@q:example.org", "@ann:example.org", BRONZE, "@cat:example.org", "@silver:kitsunemimi.example"):
        post(client, homeserver, room, {"msgtype": "m.text", "body": f"still here? ({sender})"}, sender=sender)
    reaction = homeserver._store(room, "m.reaction", {"m.relates_to": {
        "rel_type": "m.annotation", "event_id": original["event_id"], "key": "👍"}}, "@q:example.org")
    transact(client, reaction)
    transact(client, {"type": "m.room.redaction", "event_id": "$red", "room_id": room, "sender": "@q:example.org",
                      "redacts": original["event_id"], "content": {}})
    transact(client, homeserver._store(room, "m.reaction", {"m.relates_to": {
        "rel_type": "m.annotation", "event_id": original["event_id"], "key": "🔥"}}, BRONZE))
    assert len(relay_pool.published) == published
    assert len(ids_of(client, BRONZE)) == 1
    for nobody in ("@cat:example.org", "@silver:kitsunemimi.example"):
        assert run(client, repository.list_ids_for_user, nobody) == []
    assert run(client, concord.load, client.app, community.id).members == []
    # Nobody is told to join it either.
    assert not [c for c in homeserver.sent_to(room)
                if "Join the community first" in c.get("body", "") or "You're no longer in" in c.get("body", "")]
    # What comes from the community isn't shown or folded in.
    said, _ = community.say(alice, 9, "anyone there?")
    run(client, concord.receive, client.app, said)
    run(client, concord.receive, client.app, community.sign_in(Stranger()))
    assert ghosts_said() == shown
    assert all(m["content"].get("body") != "anyone there?" for m in homeserver.messages(room))
    assert run(client, concord.load, client.app, community.id).present == []
    # Startup refresh, catching up on rotations and expiry: nothing for it.
    created = len(homeserver.created)
    relay_pool.network.extend(community.refound([alice.pubkey]))
    run(client, concord.refresh_all, client.app)
    after = run(client, concord.load, client.app, community.id)
    run(client, concord.catch_up, client.app, after)
    assert after.epoch == 0 and len(homeserver.created) == created
    assert run(client, concord.expire_due, client.app) == 0
    assert len(relay_pool.published) == published


def test_a_detached_community_is_gone_from_commands_and_lists(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    _detach(client, homeserver, room)
    published = len(relay_pool.published)

    def said(argument, where=room):
        send(client, message(argument, room=where))
        return homeserver.sent_to(where)[-1]["body"]

    assert said("[concord rename lobby").startswith("Usage:")
    assert said("[concord topic").startswith('Run "[concord topic" in a channel')
    assert said("[concord move general in PosterChan", "!other:example.org") == "You aren't in any Concord community here."
    assert said("[concord channel extra in PosterChan", "!other:example.org").startswith("You don't manage the channels")
    stranger = Stranger()
    assert said(f"[concord invite {nip19.npub_encode(stranger.pubkey)}").startswith("You're not in a community I can invite")
    assert said("[concord link").startswith("You don't own a community made here")
    assert said("[concord links").startswith("You don't own a community made here")
    assert said("[concord revoke 1").startswith("You don't own a community made here")
    assert said("[leave") == "You're not in any Concord community or NIP-29 group."
    # Inviting a ghost to its Space sends no Direct Invite.
    send(client, {"type": "m.room.member", "event_id": "$inv1", "room_id": state.space, "sender": "@q:example.org",
                  "state_key": ghost_user_id(client.app, stranger.pubkey), "content": {"membership": "invite"}})
    assert len(relay_pool.published) == published
    # The widget doesn't list it as joined.
    assert run(client, communities.list_for, client.app, "@q:example.org")["concord"] == []
    assert run(client, communities.find, client.app, "@q:example.org", "PosterChan") is None
    # A Direct Invite to it isn't offered, and one accepted in another app isn't joined.
    [q] = ids_of(client)
    inviter = Stranger()
    rumor = nip59.make_rumor(inviter.pubkey, 3313, json.dumps(community.bundle), [], int(time.time()))
    assert not run(client, concord.receive_direct_invite, client.app, q, inviter.pubkey, rumor)
    assert run(client, client.app.state.repository.list_state, "concord:direct:") == []
    run(client, client.app.state.repository.set_state, concord._DIRECT.format(q.id, community.id),
        json.dumps({"bundle": community.bundle, "from": inviter.pubkey, "at": int(time.time())}))
    secret = run(client, client.app.state.signer.secret_key, q.pubkey)
    from types import SimpleNamespace

    relay_pool.network.append(community.sign_in(SimpleNamespace(secret=secret)))
    assert run(client, concord.check_direct_invites, client.app) == 0
    assert run(client, concord.load, client.app, community.id).removed


def test_a_new_invite_brings_it_back_in_the_same_rooms(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    _detach(client, homeserver, room)
    # Only a bridge admin brings it back.
    send(client, message(f"[join {community.link()}"))
    assert "only a bridge admin can bring it back" in homeserver.sent_to("!dm:example.org")[-1]["body"]
    assert run(client, concord.load, client.app, community.id).removed
    send(client, message("[create profile", sender=ADMIN, room="!admindm:example.org"))
    created = len(homeserver.created)
    send(client, message(f"[join {community.link()}", sender=ADMIN, room="!admindm:example.org"))
    back = run(client, concord.load, client.app, community.id)
    assert not back.removed and not back.detached
    assert back.space == state.space and back.channels[community.general]["room"] == room
    # No new Space or channel room (only the admin's own bridge Space).
    assert [r["name"] for r in homeserver.created[created:]] == ["Nostr"]
    mapped = run(client, client.app.state.repository.get_state, concord._ROOM.format(room))
    assert mapped == f"{community.id}|{community.general}"
    assert concord.planes(back)
    # Messages flow again, both ways: q joins by talking, as before.
    published = len(relay_pool.published)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "back again"})
    wraps = [e for e, _ in relay_pool.published[published:] if e.pubkey == community.channel().pk]
    assert concord.open_wrap(wraps[-1].to_dict(), community.channel())["content"] == "back again"
    assert q.id in run(client, concord.load, client.app, community.id).members
    hello, _ = community.say(alice, 9, "welcome back")
    run(client, concord.receive, client.app, hello)
    assert homeserver.messages(room)[-1]["content"]["body"] == "welcome back"


def test_a_gone_room_is_made_again_on_rebridging(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    _detach(client, homeserver, room)
    homeserver._room(room)["members"].discard(bot_mxid(client.app.state.config))  # the bot was kicked meanwhile
    send(client, message("[create profile", sender=ADMIN, room="!admindm:example.org"))
    send(client, message(f"[join {community.link()}", sender=ADMIN, room="!admindm:example.org"))
    back = run(client, concord.load, client.app, community.id)
    new_room = back.channels[community.general]["room"]
    assert back.space == state.space and new_room != room
    assert run(client, client.app.state.repository.get_state, concord._ROOM.format(room)) is None
    assert run(client, client.app.state.repository.get_state, concord._ROOM.format(new_room))


def test_detach_names_a_room_from_anywhere_and_never_lists_communities(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    dm = "!admindm:example.org"
    # Outside its rooms with nothing named: how to name one, no list.
    send(client, message("[concord detach", sender=ADMIN, room=dm))
    body = homeserver.sent_to(dm)[-1]["body"]
    assert body.startswith("This isn't a room of a bridged Concord community.") and "PosterChan" not in body
    # A room that isn't one of its rooms.
    send(client, message("[concord detach !elsewhere:example.org", sender=ADMIN, room=dm))
    assert homeserver.sent_to(dm)[-1]["body"].startswith("!elsewhere:example.org isn't a room of a bridged")
    # An alias that doesn't resolve.
    send(client, message("[concord detach #nowhere:example.org", sender=ADMIN, room=dm))
    assert homeserver.sent_to(dm)[-1]["body"].startswith("Couldn't resolve #nowhere:example.org")
    # Its channel room by ID, its Space by alias, and a matrix.to link.
    homeserver.aliases["#posterchan:example.org"] = state.space
    for target in (room, "#posterchan:example.org", f"https://matrix.to/#/{room}?via=example.org"):
        send(client, message(f"[concord detach {target}", sender=ADMIN, room=dm))
        ask, ask_id = _asked(homeserver, dm)
        assert ask["body"].startswith("⚠️ Detach the Concord community PosterChan from this bridge"), target
    # A room ID without a server part (room version 12), behind a remote alias.
    v12 = "!bXZiBiwK41CO-5jBWCnazhG2uTQywYXrC81Q48tiDb8"
    run(client, client.app.state.repository.set_state, concord._ROOM.format(v12), community.id)
    homeserver.aliases["#chat:remote.example"] = v12
    send(client, message("[concord detach #chat:remote.example", sender=ADMIN, room=dm))
    ask, ask_id = _asked(homeserver, dm)
    assert ask["body"].startswith("⚠️ Detach the Concord community PosterChan from this bridge")
    send(client, message("confirm", sender=ADMIN, room=dm, reply_to=ask_id))
    assert run(client, concord.load, client.app, community.id).removed
