"""Concord communities (CORD-01/02/03/05), phase 1."""

from __future__ import annotations

import base64
import json
import secrets
import time

from bridge import concord
from bridge.nostr import event as nostr_event
from bridge.nostr import nip19, nip44, secp256k1
from tests.test_federation import Stranger, run, transact
from tests.test_ids import ids_of, message, send

RELAY = "wss://relay.ditto.pub"


class FakeCommunity:
    """A community as Armada makes one: an invite on a relay, a legacy
    (pre-split) Control Plane, and a #general channel."""

    def __init__(self, relay_pool, name="PosterChan"):
        self.owner = Stranger()
        self.salt = secrets.token_hex(32)
        self.id = concord.community_id(self.owner.pubkey, self.salt)
        self.root = secrets.token_hex(32)
        self.general = secrets.token_hex(32)
        self.epoch = 0
        self.pool = relay_pool
        self.link_secret = secp256k1.generate_secret_key()
        self.token = secrets.token_bytes(16)
        self.bundle = bundle = {"community_id": self.id, "owner": self.owner.pubkey, "owner_salt": self.salt,
                  "community_root": self.root, "root_epoch": 0, "channels": [], "relays": [RELAY], "name": name}
        content = nip44.encrypt(json.dumps(bundle), concord.hkdf(self.token, "concord/invite-key"))
        invite = nostr_event.build(self.link_secret, kind=concord.INVITE_KIND, content=content, created_at=int(time.time()),
                                   tags=[["d", ""], ["vsk", "6"]])
        relay_pool.network.append(invite.to_dict())
        self.edition("0", self.id, {"name": name, "description": "A test", "relays": [RELAY]})
        self.edition("2", self.general, {"name": "general", "private": False})

    def link(self) -> str:
        naddr = nip19.naddr_encode(nip19.Address("", secp256k1.public_key(self.link_secret).hex(), concord.INVITE_KIND))
        fragment = base64.urlsafe_b64encode(bytes([4, 0, 1, 3]) + self.token).decode().rstrip("=")
        return f"https://armada.buzz/invite/{naddr}#{fragment}"

    def control(self) -> concord.GroupKey:
        return concord.group_key("concord/control", bytes.fromhex(self.root), bytes.fromhex(self.id), self.epoch)

    def edition(self, vsk, eid, content, version=1, actor=None):
        actor = actor or self.owner
        rumor = {"kind": concord.EDITION_KIND, "pubkey": actor.pubkey, "created_at": int(time.time()),
                 "content": json.dumps(content), "tags": [["vsk", vsk], ["eid", eid], ["ev", str(version)]]}
        seal = nostr_event.build(actor.secret, kind=concord.SEAL_PLAINTEXT, content=json.dumps(rumor), created_at=rumor["created_at"])
        key = self.control()
        wrap = nostr_event.build(key.sk, kind=concord.WRAP_KIND, created_at=rumor["created_at"],
                                 content=nip44.encrypt(json.dumps(seal.to_dict()), key.conv), tags=[["p", Stranger().pubkey]])
        self.pool.network.append(wrap.to_dict())
        return wrap.to_dict()

    def channel(self, channel_id=None) -> concord.GroupKey:
        return concord.group_key("concord/channel", bytes.fromhex(self.root), bytes.fromhex(channel_id or self.general), self.epoch)

    def say(self, who, kind, text, extra_tags=(), channel_id=None):
        wrap, rumor_id = concord.make_wrap(self.channel(channel_id), who.secret, kind, text,
                                           [["channel", channel_id or self.general], ["epoch", str(self.epoch)], *extra_tags])
        return wrap.to_dict(), rumor_id

    def guestbook(self) -> concord.GroupKey:
        return concord.group_key("concord/guestbook", bytes.fromhex(self.root), bytes.fromhex(self.id), self.epoch)

    def sign_in(self, who, kind=concord.JOIN_KIND, text="join", tags=()):
        wrap, _ = concord.make_wrap(self.guestbook(), who.secret, kind, text, list(tags))
        return wrap.to_dict()

    def refound(self, recipients, rotator=None, chunks=1):
        """A base rotation (CORD-06) to a new root, keyed to ``recipients``;
        returns the rekey wraps (one per chunk) and moves this fake along."""
        rotator = rotator or self.owner
        new_root = secrets.token_hex(32)
        cid = bytes.fromhex(self.id)
        address = concord.group_key("concord/base-rekey-pseudonym", bytes.fromhex(self.root), cid, self.epoch + 1)
        new_control = concord.group_key("concord/control", bytes.fromhex(new_root), cid, self.epoch + 1)
        scope = bytes(32)
        plain = scope + (self.epoch + 1).to_bytes(8, "big") + bytes.fromhex(new_root) + bytes.fromhex(new_control.pk)
        blobs = []
        for pubkey in recipients:
            locator = concord.hkdf(bytes.fromhex(rotator.pubkey) + bytes.fromhex(pubkey), "concord/recipient-pseudonym",
                                   scope, self.epoch + 1).hex()
            blobs.append({"locator": locator,
                          "wrapped": nip44.encrypt(plain, nip44.get_conversation_key(rotator.secret, pubkey))})
        commit = concord._commitment(self.epoch, bytes.fromhex(self.root))
        wraps = []
        for i in range(chunks):
            tags = [["scope", scope.hex()], ["newepoch", str(self.epoch + 1)], ["prevepoch", str(self.epoch)],
                    ["prevcommit", commit], ["chunk", str(i), str(chunks)]]
            wrap, _ = concord.make_wrap(address, rotator.secret, concord.REKEY_KIND, json.dumps(blobs if i == 0 else []), tags)
            wraps.append(wrap.to_dict())
        self.root, self.epoch = new_root, self.epoch + 1
        return wraps


def joined(client, homeserver, relay_pool):
    send(client, message("[create profile"))
    [q] = ids_of(client)
    community = FakeCommunity(relay_pool)
    alice = Stranger()
    earlier, earlier_id = community.say(alice, 9, "hello from Armada")
    relay_pool.network.append(earlier)
    send(client, message(f"[join {community.link()}"))
    state = run(client, concord.load, client.app, community.id)
    room = state.channels[community.general]["room"]
    return q, community, alice, state, room, earlier_id


def test_a_direct_invite_accepted_in_another_app_is_joined_here(client, homeserver, relay_pool) -> None:
    """Accepted in poster.place (signed in as the same ID), which posts the
    Join to the guestbook: the bridge joins too, making the Space and rooms
    and inviting the ID's owner (it can't join them to a Matrix room)."""
    from types import SimpleNamespace

    from bridge.nostr import nip59
    from tests.test_federation import relay_send

    send(client, message("[create profile"))
    [q] = ids_of(client)
    community = FakeCommunity(relay_pool, name="Testing")
    relay_pool.network.append(community.say(Stranger(), 9, "hello from Armada")[0])
    inviter = Stranger()
    rumor = nip59.make_rumor(inviter.pubkey, 3313, json.dumps(community.bundle), [], int(time.time()))
    assert relay_send(client, nip59.wrap_message(rumor, inviter.secret, q.pubkey).to_dict())[2] is True
    assert run(client, concord.check_direct_invites, client.app) == 0  # not accepted yet
    assert run(client, concord.load, client.app, community.id) is None
    secret = run(client, client.app.state.signer.secret_key, q.pubkey)
    relay_pool.network.append(community.sign_in(SimpleNamespace(secret=secret)))
    published = len(relay_pool.published)
    assert run(client, concord.check_direct_invites, client.app) == 1
    state = run(client, concord.load, client.app, community.id)
    assert state.members == [q.id] and state.channels[community.general]["room"]
    assert run(client, client.app.state.repository.list_state, "concord:direct:") == []
    # Invited to the Space, not joined; and no second Join from the bridge.
    assert (state.space, "@q:example.org") in homeserver.invites
    guestbook_pk = community.guestbook().pk
    assert not [e for e, _ in relay_pool.published[published:] if e.kind == 1059 and e.pubkey == guestbook_pk]
    assert run(client, concord.check_direct_invites, client.app) == 0


def test_a_direct_invite_in_the_community_list_is_joined_here(client, homeserver, relay_pool) -> None:
    """poster.place writes the Community List before the guestbook Join;
    either one is the invite accepted."""
    from bridge import concord_owner
    from bridge.nostr import nip59
    from tests.test_federation import relay_send

    send(client, message("[create profile"))
    [q] = ids_of(client)
    community = FakeCommunity(relay_pool, name="Testing")
    relay_pool.network.append(community.say(Stranger(), 9, "hello from Armada")[0])
    inviter = Stranger()
    rumor = nip59.make_rumor(inviter.pubkey, 3313, json.dumps(community.bundle), [], int(time.time()))
    assert relay_send(client, nip59.wrap_message(rumor, inviter.secret, q.pubkey).to_dict())[2] is True
    secret = run(client, client.app.state.signer.secret_key, q.pubkey)
    entry = {"community_id": concord_owner._b64u(community.id), "current": {"name": "Testing"}, "added_at": 1}
    listed = concord_owner._self_encrypted(secret, 33302, {"frags": 1, "entries": [entry], "tombstones": []},
                                           int(time.time()), [["d", "0"]])
    relay_pool.network.append(listed.to_dict())
    assert run(client, concord.check_direct_invites, client.app) == 1
    state = run(client, concord.load, client.app, community.id)
    assert state.members == [q.id] and (state.space, "@q:example.org") in homeserver.invites


def test_a_direct_invite_is_offered_and_joined_by_name(client, homeserver, relay_pool) -> None:
    """CORD-05 §6: the invite bundle gift-wrapped straight to an npub, as a
    kind 3313 rumor. It's kept and its owner told, never joined by itself."""
    from bridge.nostr import nip59
    from tests.test_federation import notifications, relay_send

    send(client, message("[create profile"))
    [q] = ids_of(client)
    community = FakeCommunity(relay_pool, name="Testing")
    relay_pool.network.append(community.say(Stranger(), 9, "hello from Armada")[0])
    inviter = Stranger()
    rumor = nip59.make_rumor(inviter.pubkey, 3313, json.dumps(community.bundle), [], int(time.time()))
    wrap = nip59.wrap_message(rumor, inviter.secret, q.pubkey).to_dict()
    assert relay_send(client, wrap)[2] is True  # taken, so the sender's app says delivered
    # q's own Concord apps find it on the relay, and only q may read it.
    from tests.test_federation import relay_req

    secret = run(client, client.app.state.signer.secret_key, q.pubkey)
    assert [e["id"] for e in relay_req(client, {"kinds": [1059], "#p": [q.pubkey]}, auth_secret=secret)[0]] == [wrap["id"]]
    # Unsigned in, the relay says to sign in (NIP-42) instead of answering
    # with nothing: poster.place only signs in when asked.
    events, end = relay_req(client, {"kinds": [1059], "#p": [q.pubkey], "#k": ["3313"]})
    assert events == [] and end[0] == "CLOSED" and end[2].startswith("auth-required:")
    assert run(client, concord.load, client.app, community.id) is None  # not joined by itself
    [told] = [b for b in notifications(client, homeserver) if "invited you" in b]
    assert "the Concord community Testing" in told and '"[join Testing"' in told
    send(client, message("[join nothing-like-it"))
    assert 'No direct invite to "nothing-like-it"' in homeserver.sent_to("!dm:example.org")[-1]["body"]
    send(client, message("[join testing"))
    state = run(client, concord.load, client.app, community.id)
    assert state.members == [q.id] and state.channels[community.general]["room"]
    assert run(client, client.app.state.repository.list_state, "concord:direct:") == []
    # It's in q's Community List, so q's Concord apps show it.
    [listed] = [e for e, _ in relay_pool.published if e.kind == 33302 and e.pubkey == q.pubkey]
    plain = json.loads(nip44.decrypt(listed.content, nip44.get_conversation_key(secret, q.pubkey)))
    assert [e["current"]["name"] for e in plain["entries"]] == ["Testing"]


def test_a_channel_moves_to_another_room(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from tests.test_federation import post

    new = "!wt:elsewhere.example"
    homeserver._room(new)["members"].update({"@q:example.org", "@nostrbot:example.org"})
    # Only a moderator of the new room may.
    send(client, message("[concord move #general in PosterChan", room=new))
    assert "Only a moderator" in homeserver.sent_to(new)[-1]["body"]
    client.app.state.config.bridge.admins.append("@q:example.org")  # a bridge admin may anyway
    send(client, message("[concord move #general in posterchan", room=new))
    assert "is now #general of PosterChan" in homeserver.sent_to(new)[-1]["body"]
    assert "moved to another room" in homeserver.sent_to(room)[-1]["body"]
    state = run(client, concord.load, client.app, community.id)
    info = state.channels[community.general]
    assert info["room"] == new and info["attached"]
    assert homeserver._room(state.space)["state"][("m.space.child", new)]["content"]["via"]
    assert homeserver._room(state.space)["state"][("m.space.child", room)]["content"] == {}
    # The channel's messages show in the new room, and what's said there goes out.
    hello, _ = community.say(alice, 9, "over here now")
    run(client, concord.receive, client.app, hello)
    assert homeserver.messages(new)[-1]["content"]["body"] == "over here now"
    published = len(relay_pool.published)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "old room"})
    assert len(relay_pool.published) == published  # the old room is no channel any more
    post(client, homeserver, new, {"msgtype": "m.text", "body": "new room"})
    rumor = concord.open_wrap([e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1].to_dict(),
                              community.channel())
    assert rumor["content"] == "new room"


def test_join_makes_a_space_with_a_room_per_channel(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    bodies = [c["body"] for c in homeserver.sent_to("!dm:example.org")]
    assert any("stored readable on this homeserver" in b for b in bodies)  # warned, not asked
    assert any(b.startswith("Joined PosterChan as q@example.org: #general") for b in bodies)
    assert state.members == [q.id] and state.name == "PosterChan" and state.description == "A test"
    space = next(r for r in homeserver.created if r["room_id"] == state.space)
    assert space["room_type"] == "m.space" and (state.space, "@q:example.org") in homeserver.invites
    assert homeserver.state_of(room, "m.room.name") == {"name": "#general"}
    assert (room, "@q:example.org") not in homeserver.invites  # joined from the Space, if wanted
    assert homeserver.state_of(room, "m.room.join_rules")["join_rule"] == "restricted"
    # Joinable by the Space's members, so it stays listed there if declined.
    assert homeserver.state_of(room, "m.room.join_rules") == {
        "join_rule": "restricted", "allow": [{"type": "m.room_membership", "room_id": state.space}]}
    # The recent messages came in, from the author's ghost.
    shown = homeserver.messages(room)[-1]
    assert shown["content"]["body"] == "hello from Armada" and shown["sender"].startswith("@nostr_")
    # The Join was announced on the Guestbook, as q.
    guestbook = concord.group_key("concord/guestbook", bytes.fromhex(community.root), bytes.fromhex(community.id), 0)
    [join] = [e for e, _ in relay_pool.published if e.pubkey == guestbook.pk]
    rumor = concord.open_wrap(join.to_dict(), guestbook)
    assert rumor["kind"] == concord.JOIN_KIND and rumor["content"] == "join" and rumor["pubkey"] == q.pubkey


def test_messages_go_out_sealed_and_come_back_once(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from tests.test_federation import post

    sent = post(client, homeserver, room, {"msgtype": "m.text", "body": "hi from Matrix"})
    [wrap] = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk]
    rumor = concord.open_wrap(wrap.to_dict(), community.channel())
    assert rumor["kind"] == 9 and rumor["content"] == "hi from Matrix" and rumor["pubkey"] == q.pubkey
    assert ["channel", community.general] in rumor["tags"] and ["epoch", "0"] in rumor["tags"]
    # Its echo from the relays isn't shown twice.
    count = len(homeserver.messages(room))
    run(client, concord.receive, client.app, wrap.to_dict())
    assert len(homeserver.messages(room)) == count
    # A Matrix reply becomes an inline quote (a kind 9 with a q tag)...
    shown = homeserver.messages(room)[0]

    def last_rumor():
        return concord.open_wrap([e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1].to_dict(),
                                 community.channel())

    post(client, homeserver, room, {"msgtype": "m.text", "body": "> quote\n\nreplying",
                                    "m.relates_to": {"m.in_reply_to": {"event_id": shown["event_id"]}}})
    reply = last_rumor()
    assert reply["kind"] == 9 and ["q", earlier_id, "", alice.pubkey] in reply["tags"]
    assert not [t for t in reply["tags"] if t[0] in ("E", "e")]
    # ...and a message in a Matrix thread a threaded reply (kind 1111).
    post(client, homeserver, room, {"msgtype": "m.text", "body": "in the thread", "m.relates_to": {
        "rel_type": "m.thread", "event_id": shown["event_id"], "is_falling_back": True,
        "m.in_reply_to": {"event_id": shown["event_id"]}}})
    threaded = last_rumor()
    assert threaded["kind"] == 1111 and ["E", earlier_id, "", alice.pubkey] in threaded["tags"]
    assert sent


def test_live_reaction_reply_and_delete(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    original = homeserver.messages(room)[-1]
    reaction, _ = community.say(alice, 7, "🔥", [["e", earlier_id], ["p", alice.pubkey], ["k", "9"]])
    run(client, concord.receive, client.app, reaction)
    [shown] = homeserver.messages(room, "m.reaction")
    assert shown["content"]["m.relates_to"] == {"rel_type": "m.annotation", "event_id": original["event_id"], "key": "🔥"}
    bob = Stranger()
    reply, _ = community.say(bob, 1111, "in a thread", [["K", "9"], ["E", earlier_id, "", alice.pubkey], ["P", alice.pubkey],
                                                       ["k", "9"], ["e", earlier_id, "", alice.pubkey], ["p", alice.pubkey]])
    run(client, concord.receive, client.app, reply)
    threaded = homeserver.messages(room)[-1]
    assert threaded["content"]["m.relates_to"]["rel_type"] == "m.thread"
    assert threaded["content"]["m.relates_to"]["event_id"] == original["event_id"]
    # Markdown typed in Concord shows formatted in Matrix; the plain body keeps it as typed.
    formatted, _ = community.say(bob, 9, "**Nostr** is *neat*\n### Why\n- relays")
    run(client, concord.receive, client.app, formatted)
    shown = homeserver.messages(room)[-1]["content"]
    assert shown["formatted_body"] == "<strong>Nostr</strong> is <em>neat</em><h3>Why</h3><ul><li>relays</li></ul>"
    assert shown["body"] == "**Nostr** is *neat*\n### Why\n- relays"
    # An inline quote is a Matrix reply.
    quote, _ = community.say(bob, 9, "do you know what that means?", [["q", earlier_id, "", alice.pubkey]])
    run(client, concord.receive, client.app, quote)
    quoting = homeserver.messages(room)[-1]["content"]
    assert quoting["m.relates_to"] == {"m.in_reply_to": {"event_id": original["event_id"]}}
    assert quoting["body"] == "do you know what that means?"
    # Bob can't delete Alice's message; Alice can.
    forged, _ = community.say(bob, 5, "", [["e", earlier_id], ["k", "9"]])
    run(client, concord.receive, client.app, forged)
    assert original["event_id"] not in {e for _, e, _ in homeserver.redactions}
    delete, _ = community.say(alice, 5, "", [["e", earlier_id], ["k", "9"]])
    run(client, concord.receive, client.app, delete)
    assert original["event_id"] in {e for _, e, _ in homeserver.redactions}


def test_rejected_and_untrusted(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    send(client, message("[join https://example.org/not-an-invite"))
    assert "doesn't look like a community invite" in homeserver.sent_to("!dm:example.org")[-1]["body"]
    community = FakeCommunity(relay_pool)
    tampered = community.link()[:-2] + ("AA" if not community.link().endswith("AA") else "BB")
    send(client, message(f"[join {tampered}"))
    assert "couldn't open that invite" in homeserver.sent_to("!dm:example.org")[-1]["body"]
    # A wrap for another channel's address, or with a wrong channel tag, isn't shown.
    send(client, message(f"[join {community.link()}"))
    state = run(client, concord.load, client.app, community.id)
    room = state.channels[community.general]["room"]
    wrong, _ = concord.make_wrap(community.channel(), Stranger().secret, 9, "misfiled", [["channel", "ab" * 32], ["epoch", "0"]])
    run(client, concord.receive, client.app, wrong.to_dict())
    assert all(m["content"].get("body") != "misfiled" for m in homeserver.messages(room))


def test_control_changes_add_channels_and_ignore_strangers(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    git = secrets.token_hex(32)
    wrap = community.edition("2", git, {"name": "Git", "private": False})
    # A member without a grant can't rename the community, even in a legacy community where they can write.
    community.edition("0", community.id, {"name": "Hijacked"}, version=50, actor=alice)
    run(client, concord.receive, client.app, wrap)
    state = run(client, concord.load, client.app, community.id)
    assert state.name == "PosterChan"
    assert homeserver.state_of(state.channels[git]["room"], "m.room.name") == {"name": "#Git"}


def test_bunker_identities_are_refused(client, homeserver, relay_pool) -> None:
    send(client, message("[create profile"))
    [q] = ids_of(client)
    run(client, client.app.state.repository.replace_key, q.id, pubkey=q.pubkey, secret_key=None, key_origin="bunker",
        bunker_uri="bunker://x", client_key=None)
    send(client, message(f"[join {FakeCommunity(relay_pool).link()}"))
    assert "remote signer" in homeserver.sent_to("!dm:example.org")[-1]["body"]


def test_feeds_subscribe_to_the_communitys_streams(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    desired = run(client, client.app.state.feeds._desired)
    filters = [f for (relay, name), fs in desired.items() if name.startswith("concord:") for f in fs]
    root, cid = bytes.fromhex(community.root), bytes.fromhex(community.id)
    assert filters and set(filters[0]["authors"]) == {
        community.control().pk, community.channel().pk,
        concord.group_key("concord/guestbook", root, cid, 0).pk,
        concord.group_key("concord/base-rekey-pseudonym", root, cid, 1).pk,
        concord.group_key("concord/rekey-pseudonym", root, bytes.fromhex(community.general), 1).pk}


def test_attachments_are_encrypted_both_ways(client, homeserver, relay_pool) -> None:
    import io

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from PIL import Image

    from bridge.safe_fetch import Fetched
    from tests.test_federation import post

    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (9, 9, 9)).save(buffer, format="PNG")
    key, nonce = secrets.token_bytes(32), secrets.token_bytes(16)
    sealed = AESGCM(key).encrypt(nonce, buffer.getvalue(), None)

    class Fetcher:
        async def get(self, url, **kwargs):
            return Fetched(url, 200, sealed, "application/octet-stream")

        async def aclose(self):
            pass

    client.app.state.fetcher = Fetcher()
    picture, _ = community.say(alice, 9, "", [["imeta", "url https://media.example/blob", "m image/png",
                                                "encryption-algorithm aes-gcm", f"decryption-key {key.hex()}",
                                                f"decryption-nonce {nonce.hex()}"]])
    run(client, concord.receive, client.app, picture)
    shown = homeserver.messages(room)[-1]["content"]
    assert shown["msgtype"] == "m.image" and homeserver.media[shown["url"]][0] == buffer.getvalue()
    # And what's sent from Matrix is encrypted for the community, never a plain link.
    homeserver.media["mxc://example.org/mine"] = (buffer.getvalue(), "image/png")
    post(client, homeserver, room, {"msgtype": "m.image", "body": "pic.png", "filename": "pic.png", "url": "mxc://example.org/mine",
                                    "info": {"mimetype": "image/png"}})
    wrap = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1]
    rumor = concord.open_wrap(wrap.to_dict(), community.channel())
    imeta = concord._imeta(next(t for t in rumor["tags"] if t[0] == "imeta"))
    blob = homeserver.media[run(client, client.app.state.repository.get_blob, imeta["x"]).mxc][0]
    assert AESGCM(bytes.fromhex(imeta["decryption-key"])).decrypt(bytes.fromhex(imeta["decryption-nonce"]), blob, None) == buffer.getvalue()
    assert imeta["m"] == "image/png" and rumor["content"] == ""
    # A sticker goes the same way: the image, its description not a caption.
    sticker = homeserver._store(room, "m.sticker", {"body": "made-it-political", "url": "mxc://example.org/mine",
                                                    "info": {"mimetype": "image/png", "w": 8, "h": 8}}, "@q:example.org")
    transact(client, sticker)
    wrap = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1]
    rumor = concord.open_wrap(wrap.to_dict(), community.channel())
    assert rumor["content"] == "" and any(t[0] == "imeta" for t in rumor["tags"])


def test_an_echo_arriving_while_publishing_isnt_shown(client, homeserver, relay_pool) -> None:
    """The relays echo a sent message back before the publish returns."""
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from tests.test_federation import post

    echoed = []

    def echo(event, relays):
        if event.pubkey == community.channel().pk:
            client.app.state.seen = type(client.app.state.seen)()  # as if from another relay connection
            echoed.append(event)

    relay_pool.publish_hooks.append(echo)
    original_publish = relay_pool.publish

    async def publish_then_echo(event, relays, timeout=None):
        result = await original_publish(event, relays, timeout)
        if event.pubkey == community.channel().pk:
            await concord.receive(client.app, event.to_dict())
        return result

    relay_pool.publish = publish_then_echo
    before = len(homeserver.messages(room))
    post(client, homeserver, room, {"msgtype": "m.text", "body": "from Matrix"})
    assert echoed and len(homeserver.messages(room)) == before + 1  # only the user's own message


def test_custom_emoji_reactions_both_ways(client, homeserver, relay_pool) -> None:
    """NIP-30 emoji in a community: an MSC4027 image reaction in Matrix,
    and a Matrix image reaction goes out as ":name:" with its emoji tag."""
    import io

    from PIL import Image

    from bridge.safe_fetch import Fetched
    object.__setattr__(client.app.state.config.bridge, "msc4027_custom_reactions", True)
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (250, 200, 0)).save(buffer, format="PNG")

    class Fetcher:
        async def get(self, url, **kwargs):
            return Fetched(url, 200, buffer.getvalue(), "image/png")

        async def aclose(self):
            pass

    client.app.state.fetcher = Fetcher()
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    original = homeserver.messages(room)[-1]
    reaction, _ = community.say(alice, 7, ":frierenspin:", [["e", earlier_id], ["p", alice.pubkey], ["k", "9"],
                                                            ["emoji", "frierenspin", "https://img.example/spin.png"]])
    run(client, concord.receive, client.app, reaction)
    [shown] = homeserver.messages(room, "m.reaction")
    relates = shown["content"]["m.relates_to"]
    assert relates["key"].startswith("mxc://") and relates["event_id"] == original["event_id"]
    assert shown["content"]["shortcode"] == ":frierenspin:"
    homeserver.media["mxc://example.org/blob"] = (buffer.getvalue(), "image/png")
    transact(client, homeserver._store(room, "m.reaction", {"m.relates_to": {
        "rel_type": "m.annotation", "event_id": original["event_id"], "key": "mxc://example.org/blob"},
        "shortcode": ":blobcat:"}, "@q:example.org"))
    wrap = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1]
    rumor = concord.open_wrap(wrap.to_dict(), community.channel())
    assert rumor["kind"] == 7 and rumor["content"] == ":blobcat:"
    [emoji] = [t for t in rumor["tags"] if t[0] == "emoji"]
    assert emoji[1] == "blobcat" and emoji[2].startswith("http")


def test_custom_emoji_in_messages_both_ways(client, homeserver, relay_pool) -> None:
    import io

    from PIL import Image

    from bridge.safe_fetch import Fetched
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (250, 200, 0)).save(buffer, format="PNG")

    class Fetcher:
        async def get(self, url, **kwargs):
            return Fetched(url, 200, buffer.getvalue(), "image/png")

        async def aclose(self):
            pass

    client.app.state.fetcher = Fetcher()
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    # Nostr to Matrix: the emoji is copied in, since clients show only mxc images.
    message, _ = community.say(alice, 9, ":frierenspin:", [["emoji", "frierenspin", "https://img.example/spin.png"]])
    run(client, concord.receive, client.app, message)
    shown = homeserver.messages(room)[-1]["content"]
    assert shown["body"] == ":frierenspin:"
    assert 'data-mx-emoticon' in shown["formatted_body"] and 'src="mxc://' in shown["formatted_body"]
    # Matrix to Nostr: ":name:" with an emoji tag.
    from tests.test_federation import post

    homeserver.media["mxc://example.org/jer"] = (buffer.getvalue(), "image/png")
    post(client, homeserver, room, {
        "msgtype": "m.text", "body": "look :look-at-jer-go:", "format": "org.matrix.custom.html",
        "formatted_body": 'look <img data-mx-emoticon height="32" src="mxc://example.org/jer" alt=":look-at-jer-go:">'})
    wrap = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1]
    rumor = concord.open_wrap(wrap.to_dict(), community.channel())
    assert rumor["content"] == "look :look-at-jer-go:"
    [emoji] = [t for t in rumor["tags"] if t[0] == "emoji"]
    assert emoji[1] == "look-at-jer-go" and emoji[2].startswith("http")


def test_the_guestbook_tracks_members_and_honours_only_staff_kicks(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    bob = Stranger()
    run(client, concord.receive, client.app, community.sign_in(bob))
    state = run(client, concord.load, client.app, community.id)
    assert bob.pubkey in state.present
    # Joining the community doesn't put Bob's ghost in its rooms: his first message there does.
    assert not [m for m in homeserver._room(room)["members"] if bob.pubkey in m]
    message, _ = community.say(bob, 9, "hi all")
    run(client, concord.receive, client.app, message)
    ghost = next(m for m in homeserver._room(room)["members"] if m.endswith(bob.pubkey + ":example.org"))
    # Alice isn't staff: her kick of Bob is ignored. The owner's isn't.
    run(client, concord.receive, client.app, community.sign_in(alice, concord.KICK_KIND, "", [["p", bob.pubkey]]))
    assert ghost in homeserver._room(room)["members"]
    run(client, concord.receive, client.app, community.sign_in(community.owner, concord.KICK_KIND, "", [["p", bob.pubkey]]))
    assert ghost not in homeserver._room(room)["members"]
    # A live kick of q takes q out of the community's rooms.
    run(client, concord.receive, client.app, community.sign_in(community.owner, concord.KICK_KIND, "", [["p", q.pubkey]]))
    state = run(client, concord.load, client.app, community.id)
    assert state.removed and (room, "@q:example.org") in homeserver.kicked


def test_a_refounding_moves_to_the_new_root_or_removes_us(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    [rekey] = community.refound([alice.pubkey, q.pubkey])
    # The new epoch's Control Plane, rewrapped as a refounding does.
    community.edition("0", community.id, {"name": "PosterChan", "description": "A test", "relays": [RELAY]})
    community.edition("2", community.general, {"name": "general", "private": False})
    run(client, concord.receive, client.app, rekey)
    state = run(client, concord.load, client.app, community.id)
    assert state.epoch == 1 and state.root == community.root and not state.removed
    new_message, _ = community.say(alice, 9, "after the refounding")
    run(client, concord.receive, client.app, new_message)
    assert homeserver.messages(room)[-1]["content"]["body"] == "after the refounding"
    # A rotation by someone without BAN is ignored; one that leaves q out, in two chunks, removes q once both are in.
    forged = community.refound([q.pubkey], rotator=alice)
    community.root, community.epoch = state.root, 1
    run(client, concord.receive, client.app, forged[0])
    assert run(client, concord.load, client.app, community.id).epoch == 1
    first, second = community.refound([alice.pubkey], chunks=2)
    run(client, concord.receive, client.app, first)
    assert not run(client, concord.load, client.app, community.id).removed  # a missing chunk is never a removal
    run(client, concord.receive, client.app, second)
    state = run(client, concord.load, client.app, community.id)
    assert state.removed and (room, "@q:example.org") in homeserver.kicked


def test_roles_become_power_levels_and_bans_silence(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    mod = secrets.token_hex(32)
    community.edition("1", mod, {"name": "Mods", "position": 5, "permissions": concord.KICK | concord.MANAGE_MESSAGES})
    community.edition("3", secrets.token_hex(32), {"member": alice.pubkey, "role_ids": [mod]})
    bob = Stranger()
    community.edition("4", concord.hkdf(bytes.fromhex(community.id), "concord/banlist").hex(), [bob.pubkey])
    run(client, concord.receive, client.app, community.edition("0", community.id, {"name": "PosterChan", "relays": [RELAY]}, version=2))
    users = homeserver.state_of(room, "m.room.power_levels")["users"]
    from bridge.remote import ghost_user_id

    assert users[ghost_user_id(client.app, community.owner.pubkey)] == 90
    assert users[ghost_user_id(client.app, alice.pubkey)] == 50
    said, _ = community.say(bob, 9, "spam")
    count = len(homeserver.messages(room))
    run(client, concord.receive, client.app, said)
    assert len(homeserver.messages(room)) == count


def test_disappearing_messages_and_timer_notices(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    gone, _ = community.say(alice, 9, "already gone", [["expiration", str(int(time.time()) - 5)]])
    count = len(homeserver.messages(room))
    run(client, concord.receive, client.app, gone)
    assert len(homeserver.messages(room)) == count
    soon, _ = community.say(alice, 9, "soon gone", [["expiration", str(int(time.time()) + 2)]])
    run(client, concord.receive, client.app, soon)
    shown = homeserver.messages(room)[-1]
    assert shown["content"]["body"] == "soon gone"
    assert run(client, concord.expire_due, client.app) == 0
    time.sleep(2.1)
    assert run(client, concord.expire_due, client.app) == 1
    assert shown["event_id"] in {e for _, e, _ in homeserver.redactions}
    # Only staff are believed about the timer.
    forged, _ = community.say(alice, concord.TIMER_KIND, "", [["timer", "86400"]])
    run(client, concord.receive, client.app, forged)
    assert "disappearing" not in homeserver.messages(room)[-1]["content"].get("body", "")
    real, _ = community.say(community.owner, concord.TIMER_KIND, "", [["timer", "2592000"]])
    run(client, concord.receive, client.app, real)
    assert homeserver.messages(room)[-1]["content"]["body"].endswith("set disappearing messages to 30 days.")


def test_only_the_space_is_invited_to(client, homeserver, relay_pool) -> None:
    """Members are invited to the Space once, never to channel rooms (they
    join the ones they want from it), not even ones made later; "[join"
    again invites them back to the Space."""
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)

    def invites(target):
        return homeserver.invites.count((target, "@q:example.org"))

    assert invites(state.space) == 1 and invites(room) == 0
    git = secrets.token_hex(32)
    run(client, concord.receive, client.app, community.edition("2", git, {"name": "Git", "private": False}))
    state = run(client, concord.load, client.app, community.id)
    assert invites(state.channels[git]["room"]) == 0  # listed in the Space, no invite
    assert homeserver._room(state.space)["state"][("m.space.child", state.channels[git]["room"])]["content"]["via"]
    run(client, concord.receive, client.app, community.edition("0", community.id, {"name": "PosterChan 2"}, version=2))
    assert invites(state.space) == 1  # not again on a change
    send(client, message(f"[join {community.link()}"))
    assert invites(state.space) == 2 and invites(room) == 0


def test_the_icon_and_banner_go_on_the_space(client, homeserver, relay_pool) -> None:
    import hashlib
    import io

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from PIL import Image

    from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE
    from bridge.safe_fetch import Fetched

    def png(colour):
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), colour).save(buffer, format="PNG")
        return buffer.getvalue()

    files, fetched = {}, []

    def sealed(url, image):
        key, nonce = secrets.token_bytes(32), secrets.token_bytes(16)
        files[url] = AESGCM(key).encrypt(nonce, image, None)
        return {"url": url, "key": key.hex(), "nonce": nonce.hex(), "hash": hashlib.sha256(image).hexdigest(), "ext": "png"}

    class Fetcher:
        async def get(self, url, **kwargs):
            fetched.append(url)
            return Fetched(url, 200, files[url], "application/octet-stream")

        async def aclose(self):
            pass

    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    client.app.state.fetcher = Fetcher()
    icon, banner = png((1, 2, 3)), png((4, 5, 6))
    meta = {"name": "PosterChan", "relays": [RELAY], "icon": sealed("https://media.example/i1", icon),
            "banner": sealed("https://media.example/b1", banner)}
    run(client, concord.receive, client.app, community.edition("0", community.id, meta, version=2))
    state = run(client, concord.load, client.app, community.id)
    avatar = homeserver.state_of(state.space, "m.room.avatar")
    assert homeserver.media[avatar["url"]] == (icon, "image/png")
    assert homeserver.state_of(room, "m.room.avatar") == avatar  # the channels too
    assert homeserver.media[homeserver.state_of(state.space, PROFILE_BANNER_STATE_TYPE)["url"]][0] == banner
    # Nothing's fetched again until they change; then the new icon replaces it.
    run(client, concord.receive, client.app, community.edition("0", community.id, dict(meta, name="PosterChan 2"), version=3))
    assert fetched == ["https://media.example/i1", "https://media.example/b1"]
    files["https://media.example/plain.png"] = icon2 = png((7, 8, 9))
    meta = {"name": "PosterChan", "relays": [RELAY], "picture": "https://media.example/plain.png"}
    run(client, concord.receive, client.app, community.edition("0", community.id, meta, version=4))
    assert homeserver.media[homeserver.state_of(state.space, "m.room.avatar")["url"]] == (icon2, "image/png")
    assert homeserver.state_of(state.space, PROFILE_BANNER_STATE_TYPE) == {}  # the banner was taken away
    # A sealed file that doesn't match its hash isn't shown.
    bad = sealed("https://media.example/i2", png((0, 0, 0)))
    bad["hash"] = "00" * 32
    run(client, concord.receive, client.app, community.edition("0", community.id, dict(meta, icon=bad), version=5))
    assert homeserver.media[homeserver.state_of(state.space, "m.room.avatar")["url"]] == (icon2, "image/png")
    # A new channel's room is made with the icon, so the invite shows it.
    git = secrets.token_hex(32)
    run(client, concord.receive, client.app, community.edition("2", git, {"name": "Git", "private": False}))
    made = run(client, concord.load, client.app, community.id).channels[git]["room"]
    created = next(r for r in homeserver.created if r["room_id"] == made)
    assert created["avatar_mxc"] == homeserver.state_of(state.space, "m.room.avatar")["url"]
    assert len(homeserver.messages(made, "m.room.avatar")) <= 1  # not set again after


def test_a_renamed_channel_gets_a_new_topic(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    run(client, concord.receive, client.app, community.edition("2", community.general, {"name": "lobby", "private": False},
                                                                version=2))
    assert homeserver.state_of(room, "m.room.name") == {"name": "#lobby"}
    assert homeserver.state_of(room, "m.room.topic")["topic"].startswith("#lobby in PosterChan.")


def test_a_room_grant_joins_a_guest_quietly(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from tests.test_federation import command, post

    bronze = "@bronze:kitsunemimi.example"
    # No grant: nothing goes out, and nobody is told to run a command they can't.
    before = len(homeserver.sent_to(room))
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hi?"}, sender=bronze)
    assert len(homeserver.sent_to(room)) == before
    assert run(client, client.app.state.repository.list_ids_for_user, bronze) == []
    command(client, "[allow room", sender="@admin:example.org", room=room)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hello all"}, sender=bronze)
    [shadow] = run(client, client.app.state.repository.list_ids_for_user, bronze)
    assert shadow.name == "bronze_kitsunemimi.example" and shadow.profile_room_id is None
    state = run(client, concord.load, client.app, community.id)
    assert shadow.id in state.members
    wraps = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk]
    rumor = concord.open_wrap(wraps[-1].to_dict(), community.channel())
    assert rumor["content"] == "hello all" and rumor["pubkey"] == shadow.pubkey
    # The join was announced in the guestbook, as the shadow ID.
    guestbook = concord.group_key("concord/guestbook", bytes.fromhex(community.root), bytes.fromhex(community.id), 0)
    joins = [concord.open_wrap(e.to_dict(), guestbook) for e, _ in relay_pool.published if e.pubkey == guestbook.pk]
    assert any(j["pubkey"] == shadow.pubkey for j in joins)
    bodies = [c.get("body", "") for c in homeserver.sent_to(room)]
    assert not any("Join the community first" in b for b in bodies)
    [told] = [b for b in bodies if "the Nostr identity" in b]
    assert "create profile" not in told  # a room grant doesn't let him make one
    assert told.startswith(f"{bronze}: I've created the Nostr identity bronze_kitsunemimi.example@")
    [content] = [c for c in homeserver.sent_to(room) if c.get("body") == told]
    assert content["m.mentions"] == {"user_ids": [bronze]} and f"matrix.to/#/{bronze}" in content["formatted_body"]
    # A refresh (as at startup) invites him to nothing: not the community's
    # Space, and no bridge Space of his own.
    run(client, concord.refresh_all, client.app)
    assert not [r for r, u in homeserver.invites if u == bronze]
    assert run(client, client.app.state.repository.get_user_rooms, bronze).space_room_id is None


def test_a_slow_relay_doesnt_hold_up_the_homeservers_events(client, homeserver, relay_pool) -> None:
    import asyncio

    from tests.conftest import HS_TOKEN, settle

    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    real = relay_pool.publish

    async def slow(event, relays, timeout=None):
        await asyncio.sleep(3)
        return await real(event, relays, timeout)

    relay_pool.publish = slow
    event = homeserver._store(room, "m.room.message", {"msgtype": "m.text", "body": "quick"}, "@q:example.org")
    started = time.monotonic()
    response = client.put("/_matrix/app/v1/transactions/slow-1", json={"events": [event]},
                          headers={"Authorization": f"Bearer {HS_TOKEN}"})
    assert response.status_code == 200 and time.monotonic() - started < 1.5
    settle(client)
    wrap = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1]
    assert concord.open_wrap(wrap.to_dict(), community.channel())["content"] == "quick"


def test_rooms_from_before_are_opened_to_the_space(client, homeserver, relay_pool) -> None:
    """Invite-only rooms made by older versions: a declined one vanished
    from the Space. Space members may join them now."""
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    homeserver._store(room, "m.room.join_rules", {"join_rule": "invite"}, "@nostrbot:example.org", "")
    del state.channels[community.general]["open"]
    run(client, concord.save, client.app, state)
    run(client, concord.refresh_all, client.app)
    assert homeserver.state_of(room, "m.room.join_rules")["join_rule"] == "restricted"
    assert run(client, concord.load, client.app, community.id).channels[community.general]["open"] is True


def test_mentions_go_out_as_npubs(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from bridge.remote import ghost_user_id
    from tests.test_federation import post

    ghost = ghost_user_id(client.app, alice.pubkey)
    npub = "nostr:" + nip19.npub_encode(alice.pubkey)

    def last():
        wraps = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk]
        return concord.open_wrap(wraps[-1].to_dict(), community.channel())

    # The body as some clients send it: a Markdown link to matrix.to.
    post(client, homeserver, room, {
        "msgtype": "m.text", "body": f"[{ghost}](https://matrix.to/#/{ghost}) and [@sylven:elsewhere.org](https://matrix.to/#/@sylven:elsewhere.org)",
        "format": "org.matrix.custom.html",
        "formatted_body": f'<a href="https://matrix.to/#/{ghost}">{ghost}</a> and '
                          '<a href="https://matrix.to/#/@sylven:elsewhere.org">@sylven:elsewhere.org</a>'})
    rumor = last()
    # A Nostr account is tagged; a Matrix user with no Nostr ID is just named.
    assert rumor["content"] == f"{npub} and @sylven:elsewhere.org"
    assert ["p", alice.pubkey] in rumor["tags"]
    # As Element sends it: the pill's text in the body.
    post(client, homeserver, room, {
        "msgtype": "m.text", "body": "Alice: hi", "format": "org.matrix.custom.html",
        "formatted_body": f'<a href="https://matrix.to/#/{ghost}">Alice</a>: hi'})
    rumor = last()
    assert rumor["content"] == f"{npub}: hi" and ["p", alice.pubkey] in rumor["tags"]


def test_git_repositories_get_rooms_in_a_git_space(client, homeserver, relay_pool) -> None:
    from bridge.inbound import ingest
    from tests.conftest import settle
    from tests.test_federation import transact

    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    owner, maintainer, stranger = community.owner, Stranger(), Stranger()
    address = f"30617:{owner.pubkey}:posterchanai"
    relay_pool.network.append(owner.event(30617, "", [["d", "posterchanai"], ["name", "PosterChanAI"],
                                                       ["description", "The AI"], ["maintainers", maintainer.pubkey]]))
    long_ago = int(time.time()) - 60 * 86400
    open_issue = alice.event(1621, "It refreshes and stays logged in.", [
        ["a", address, RELAY], ["p", owner.pubkey], ["subject", "Logout doesn't stick"], ["t", "bug"]], created_at=long_ago)
    closed_issue = alice.event(1621, "old", [["a", address], ["subject", "Old and closed"]], created_at=long_ago)
    closed = maintainer.event(1632, "", [["e", closed_issue["id"], "", "root"], ["a", address]], created_at=long_ago + 5)
    comment = stranger.event(1111, "same here", [["E", open_issue["id"], "", alice.pubkey], ["K", "1621"], ["P", alice.pubkey],
                                                 ["e", open_issue["id"], "", alice.pubkey], ["k", "1621"], ["p", alice.pubkey]],
                             created_at=long_ago + 10)
    relay_pool.network += [open_issue, closed_issue, closed, comment]
    git_channel = secrets.token_hex(32)
    wrap = community.edition("2", git_channel, {"name": "Git", "private": False, "custom": {"armada.git": {"repositories": [
        {"address": address, "relayHints": [RELAY], "attachedAt": 1}]}}})
    run(client, concord.receive, client.app, wrap)
    settle(client)
    state = run(client, concord.load, client.app, community.id)
    # A Git Space in the community's Space, with a room for the repository.
    made = {r["room_id"]: r for r in homeserver.created}
    assert made[state.git_space]["room_type"] == "m.space" and made[state.git_space]["name"] == "Git"
    assert [s["state_key"] for s in made[state.git_space]["initial_state"] if s["type"] == "m.space.parent"] == [state.space]
    repo_room = state.git[address]["room"]
    assert made[repo_room]["name"] == "PosterChanAI"
    assert [s["state_key"] for s in made[repo_room]["initial_state"] if s["type"] == "m.space.parent"] == [state.git_space]
    assert state.git[address]["maintainers"] == [maintainer.pubkey]
    # The open issue came in (not the closed old one), with its comment in its thread.
    shown = homeserver.messages(repo_room)
    [root] = [e for e in shown if "Logout doesn't stick" in e["content"]["body"]]
    assert root["content"]["body"].startswith("🐛 Logout doesn't stick [bug]") and root["sender"].startswith("@nostr_")
    assert not [e for e in shown if "Old and closed" in e["content"]["body"]]
    [reply] = [e for e in shown if e["content"]["body"] == "same here"]
    assert reply["content"]["m.relates_to"]["event_id"] == root["event_id"]
    # A maintainer resolves it: a line in the thread and the marker; a stranger can't.
    run(client, ingest, client.app, stranger.event(1632, "", [["e", open_issue["id"], "", "root"]]), origin="subscription")
    resolved = maintainer.event(1631, "", [["e", open_issue["id"], "", "root"], ["a", address]])
    run(client, ingest, client.app, resolved, origin="subscription")
    notices = [e for e in homeserver.messages(repo_room) if e["content"].get("msgtype") == "m.notice"]
    assert [n["content"]["body"] for n in notices] == ["✅ marked this resolved"]
    [marker] = homeserver.messages(repo_room, "m.reaction")
    assert marker["content"]["m.relates_to"]["key"] == "✅ resolved"
    # q comments from another app (the key's own): in the thread, as q.
    secret = run(client, client.app.state.signer.secret_key, q.pubkey)
    mine = nostr_event.build(secret, kind=1111, content="here's a screenshot", created_at=int(time.time()), tags=[
        ["E", open_issue["id"], "", alice.pubkey], ["K", "1621"], ["P", alice.pubkey],
        ["e", open_issue["id"], "", alice.pubkey], ["k", "1621"], ["p", alice.pubkey]]).to_dict()
    run(client, ingest, client.app, mine, origin="subscription")
    shown_mine = homeserver.messages(repo_room)[-1]
    assert shown_mine["content"]["body"] == "here's a screenshot"
    assert shown_mine["content"]["m.relates_to"]["event_id"] == root["event_id"]
    assert shown_mine["content"]["com.beeper.per_message_profile"]["id"] == "@q:example.org"
    assert not [e for e in homeserver.messages(q.profile_room_id) if "screenshot" in e["content"].get("body", "")]
    # From Matrix: a new message opens an issue; a thread reply comments.
    transact(client, homeserver._store(repo_room, "m.room.message", {"msgtype": "m.text", "body": "Copy link\nOn profiles, please."},
                                       "@q:example.org"))
    [issue] = [e for e, _ in relay_pool.published if e.kind == 1621]
    tags = [list(t) for t in issue.tags]
    assert issue.pubkey == q.pubkey and issue.content == "On profiles, please." and ["subject", "Copy link"] in tags
    assert ["a", address, RELAY] in tags and ["p", owner.pubkey] in tags and ["p", maintainer.pubkey] in tags
    transact(client, homeserver._store(repo_room, "m.room.message", {"msgtype": "m.text", "body": "me too", "m.relates_to": {
        "rel_type": "m.thread", "event_id": root["event_id"], "is_falling_back": True,
        "m.in_reply_to": {"event_id": root["event_id"]}}}, "@q:example.org"))
    [answer] = [e for e, _ in relay_pool.published if e.kind == 1111]
    answer_tags = [list(t) for t in answer.tags]
    assert ["K", "1621"] in answer_tags and any(t[:2] == ["E", open_issue["id"]] for t in answer_tags)
    # Subscribed: the repository's events, and comments on what's shown.
    desired = run(client, client.app.state.feeds._desired)
    git_filters = [f for (relay, name), fs in desired.items() if name.startswith("git:") for f in fs]
    assert any(f.get("#a") == [address] for f in git_filters)
    assert any(open_issue["id"] in f.get("#E", []) for f in git_filters)


def test_a_banned_member_stays_in_matrix(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from tests.test_federation import post

    community.edition("4", concord.hkdf(bytes.fromhex(community.id), "concord/banlist").hex(), [q.pubkey])
    run(client, concord.receive, client.app, community.edition("0", community.id, {"name": "PosterChan", "relays": [RELAY]}, version=2))
    state = run(client, concord.load, client.app, community.id)
    assert q.pubkey in state.banned and q.id not in state.members
    before = len(relay_pool.published)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "still here?"})
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hello?"})
    # Nothing went out (no message, no guestbook join), and they were told once.
    assert len(relay_pool.published) == before
    assert q.id not in run(client, concord.load, client.app, community.id).members
    told = [c["body"] for c in homeserver.sent_to(room) if c.get("body", "").startswith("You're banned")]
    assert told == ["You're banned from PosterChan, so what you send here stays in Matrix."]
    # Not again after a restart (it's kept in the database), only a month on.
    client.app.state.__dict__.pop("concord_ban_told", None)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "anyone?"})
    key = concord._SHUT_OUT_TOLD.format(community.id, "@q:example.org")
    assert len([c for c in homeserver.sent_to(room) if c.get("body", "").startswith("You're banned")]) == 1
    run(client, client.app.state.repository.set_state, key, str(int(time.time()) - 31 * 86400))
    post(client, homeserver, room, {"msgtype": "m.text", "body": "a month later"})
    assert len([c for c in homeserver.sent_to(room) if c.get("body", "").startswith("You're banned")]) == 2


def test_a_rotation_that_leaves_a_member_out_takes_them_out(client, homeserver, relay_pool) -> None:
    from types import SimpleNamespace

    from tests.test_federation import post

    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    # A second user here, in the community by talking in its room.
    send(client, message("[create profile", sender="@ann:example.org", room="!anndm:example.org"))
    [ann] = ids_of(client, "@ann:example.org")
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hi"}, sender="@ann:example.org")
    assert ann.id in run(client, concord.load, client.app, community.id).members
    # The owner rotates the keys for alice and ann only.
    wraps = community.refound([alice.pubkey, ann.pubkey], chunks=2)
    relay_pool.network.extend(wraps)
    community.edition("0", community.id, {"name": "PosterChan", "description": "A test", "relays": [RELAY]})
    community.edition("2", community.general, {"name": "general", "private": False})
    run(client, concord.receive, client.app, wraps[0])
    state = run(client, concord.load, client.app, community.id)
    # The new key is used, through ann; q is out, and told so in the room.
    assert state.epoch == 1 and not state.removed and ann.id in state.members
    assert q.id not in state.members and q.pubkey in state.shut_out
    assert any("was left out when the community's keys were changed" in c.get("body", "") for c in homeserver.sent_to(room))
    # What q says stays in Matrix (no quiet rejoin); ann's still goes out.
    before = len(relay_pool.published)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "still here?"})
    assert len(relay_pool.published) == before
    assert q.id not in run(client, concord.load, client.app, community.id).members
    assert [c["body"] for c in homeserver.sent_to(room) if c.get("body", "").startswith("You're no longer in")] == [
        "You're no longer in PosterChan (a new invite brings you back), so what you send here stays in Matrix."]
    post(client, homeserver, room, {"msgtype": "m.text", "body": "from ann"}, sender="@ann:example.org")
    [wrap] = [e for e, _ in relay_pool.published[before:] if e.pubkey == community.channel().pk]
    assert concord.open_wrap(wrap.to_dict(), community.channel())["content"] == "from ann"
    # Invited again and joined in another app: back in.
    secret = run(client, client.app.state.signer.secret_key, q.pubkey)
    run(client, concord.receive, client.app, community.sign_in(SimpleNamespace(secret=secret)))
    assert q.pubkey not in run(client, concord.load, client.app, community.id).shut_out


def test_a_rotation_with_a_chunk_missing_takes_nobody_out(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from tests.test_federation import post

    send(client, message("[create profile", sender="@ann:example.org", room="!anndm:example.org"))
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hi"}, sender="@ann:example.org")
    [ann] = ids_of(client, "@ann:example.org")
    wraps = community.refound([alice.pubkey, ann.pubkey], chunks=2)
    relay_pool.network.append(wraps[0])  # the second chunk never arrives
    run(client, concord.receive, client.app, wraps[0])
    state = run(client, concord.load, client.app, community.id)
    assert state.epoch == 1 and q.id in state.members and not state.shut_out


def test_a_kicked_member_doesnt_rejoin_by_talking(client, homeserver, relay_pool) -> None:
    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    from tests.test_federation import post

    kick, _ = concord.make_wrap(community.guestbook(), community.owner.secret, concord.KICK_KIND, "", [["p", q.pubkey]])
    run(client, concord.receive, client.app, kick.to_dict())
    state = run(client, concord.load, client.app, community.id)
    assert q.id not in state.members and q.pubkey in state.shut_out
    before = len(relay_pool.published)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "hello?"})
    assert len(relay_pool.published) == before


def test_a_membership_another_app_unlisted_is_listed_again(client, homeserver, relay_pool) -> None:
    from bridge import concord_owner

    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    member = run(client, client.app.state.repository.get_id, q.id)

    def to_the_relays():  # the fake relays keep only what's put on them
        relay_pool.network[:] = [e for e in relay_pool.network if e.get("kind") != concord_owner.COMMUNITY_LIST_KIND]
        relay_pool.network.extend(e.to_dict() for e, _ in relay_pool.published if e.kind == concord_owner.COMMUNITY_LIST_KIND)

    to_the_relays()
    assert run(client, concord_owner.in_community_list, client.app, member, community.id)
    # Another app (left there, then rejoined with an invite) leaves a tombstone.
    run(client, concord_owner.unlist_membership, client.app, state, member)
    run(client, client.app.state.repository.set_state, concord_owner._LISTED.format(q.id, community.id), "1")
    to_the_relays()
    assert not run(client, concord_owner.in_community_list, client.app, member, community.id)
    state = run(client, concord.load, client.app, community.id)
    state.present = sorted({*state.present, q.pubkey})
    run(client, concord.save, client.app, state)
    assert run(client, concord_owner.relist_memberships, client.app) == 1
    to_the_relays()
    assert run(client, concord_owner.in_community_list, client.app, member, community.id)
    assert run(client, concord_owner.relist_memberships, client.app) == 0


def test_an_encrypted_file_goes_out_without_asking(client, homeserver, relay_pool) -> None:
    """A file forwarded from an end-to-end encrypted room: in a room bridged
    as a whole nobody is asked, the copy is made and it goes out."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from tests.test_encrypted_media import _encrypted, _png, _prompts
    from tests.test_federation import post

    q, community, alice, state, room, earlier_id = joined(client, homeserver, relay_pool)
    picture = _png()
    post(client, homeserver, room, _encrypted(homeserver, picture))
    assert _prompts(homeserver, room) == []
    wrap = [e for e, _ in relay_pool.published if e.pubkey == community.channel().pk][-1]
    rumor = concord.open_wrap(wrap.to_dict(), community.channel())
    imeta = concord._imeta(next(t for t in rumor["tags"] if t[0] == "imeta"))
    blob = homeserver.media[run(client, client.app.state.repository.get_blob, imeta["x"]).mxc][0]
    assert AESGCM(bytes.fromhex(imeta["decryption-key"])).decrypt(bytes.fromhex(imeta["decryption-nonce"]), blob, None) == picture
    assert not [m for m in homeserver.messages(room) if m["sender"] == "@nostrbot:example.org"]
