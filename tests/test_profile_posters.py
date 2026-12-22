"""Allowed posters ([posters): other Matrix users posting as a Profile
Room's ID from that room."""

from __future__ import annotations

from tests.test_federation import _followed_post, command, create_id, post, run, transact

ADMIN = "@admin:example.org"
BOB = "@bob:example.org"
CAROL = "@carol:example.org"
ALICE = "@alice:other.org"


def _bodies(homeserver, room):
    return [c.get("body", "") for c in homeserver.sent_to(room)]


def _posters(client, nostr_id):
    from bridge.profile_posters import list_posters

    return run(client, list_posters, client.app, nostr_id)


def _edit(client, homeserver, room, target, text, sender):
    return post(client, homeserver, room, {
        "msgtype": "m.text", "body": f"* {text}",
        "m.new_content": {"msgtype": "m.text", "body": text},
        "m.relates_to": {"rel_type": "m.replace", "event_id": target}}, sender=sender)


def _redact(client, homeserver, room, target, sender):
    transact(client, {"type": "m.room.redaction", "event_id": f"$red{target['event_id'][1:]}", "room_id": room,
                      "sender": sender, "redacts": target["event_id"], "content": {}})


def test_managing_posters(client, homeserver) -> None:
    q = create_id(client)
    room = q.profile_room_id
    command(client, "[posters", room=room, sender=BOB)
    assert _bodies(homeserver, room)[-1] == "Only its owner posts as q@example.org from this room."

    # Only the owner (or an admin) changes the list.
    command(client, f"[posters add {CAROL}", room=room, sender=BOB)
    assert "Only the owner of q@example.org or a bridge admin" in _bodies(homeserver, room)[-1]
    assert _posters(client, q) == []

    command(client, "[posters add not-an-mxid", room=room)
    assert "doesn't look like a valid MXID" in _bodies(homeserver, room)[-1]
    command(client, "[posters add @q:example.org", room=room)
    assert "already post as it" in _bodies(homeserver, room)[-1]
    command(client, "[posters add @nostrbot:example.org", room=room)
    assert "the bridge's own bot or ghost" in _bodies(homeserver, room)[-1]
    command(client, "[posters add @nostr_abc:example.org", room=room)
    assert "the bridge's own bot or ghost" in _bodies(homeserver, room)[-1]
    assert _posters(client, q) == []

    command(client, f"[posters add {BOB}", room=room)
    assert f"{BOB} can now post as q@example.org" in _bodies(homeserver, room)[-1]
    assert (room, BOB) in homeserver.invites
    command(client, f"[posters add {ALICE}", room=room, sender=ADMIN)
    assert _posters(client, q) == [BOB, ALICE]
    command(client, f"[posters add {BOB}", room=room)
    assert "already posts as" in _bodies(homeserver, room)[-1]

    # Anyone in the room can see the list.
    command(client, "[posters", room=room, sender=CAROL)
    assert _bodies(homeserver, room)[-1].splitlines()[1:] == [f"- {BOB}", f"- {ALICE}"]

    command(client, f"[posters remove {ALICE}", room=room, sender=BOB)
    assert "Only the owner" in _bodies(homeserver, room)[-1]
    command(client, f"[posters remove {ALICE}", room=room)
    assert _posters(client, q) == [BOB]
    command(client, f"[posters remove {CAROL}", room=room)
    assert "isn't allowed to post as" in _bodies(homeserver, room)[-1]

    # Outside a Profile Room it says where to run it.
    command(client, "[posters")
    assert "in a Profile Room" in _bodies(homeserver, "!dm:example.org")[-1]


def test_a_posters_messages_go_out_as_the_room_id(client, homeserver, relay_pool) -> None:
    q = create_id(client)
    room = q.profile_room_id
    homeserver.profiles[BOB] = {"displayname": "Bob"}
    post(client, homeserver, room, {"msgtype": "m.text", "body": "before"}, sender=BOB)
    assert relay_pool.of_kind(1) == []  # not allowed yet: conversation

    command(client, f"[posters add {BOB}", room=room)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "from bob"}, sender=BOB)
    [note] = relay_pool.of_kind(1)
    assert note.content == "from bob" and note.pubkey == q.pubkey
    assert run(client, client.app.state.repository.list_ids_for_user, BOB) == []  # no ID of his own made

    # Someone else in the room still only talks.
    post(client, homeserver, room, {"msgtype": "m.text", "body": "from carol"}, sender=CAROL)
    assert len(relay_pool.of_kind(1)) == 1

    # Polls and reactions too.
    transact(client, homeserver._store(room, "org.matrix.msc3381.poll.start", {"org.matrix.msc3381.poll.start": {
        "question": {"org.matrix.msc1767.text": "Tea?"}, "kind": "org.matrix.msc3381.poll.disclosed",
        "max_selections": 1,
        "answers": [{"id": "a", "org.matrix.msc1767.text": "Yes"}, {"id": "b", "org.matrix.msc1767.text": "No"}],
    }}, BOB))
    [poll] = relay_pool.of_kind(1068)
    assert poll.pubkey == q.pubkey

    # Removing him stops it at once; what went out stays.
    command(client, f"[posters remove {BOB}", room=room)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "after"}, sender=BOB)
    assert [e.content for e in relay_pool.of_kind(1)] == ["from bob"]
    assert run(client, client.app.state.repository.get_event, note.id) is not None


def test_a_posters_reaction_is_their_own(client, homeserver, relay_pool) -> None:
    # Only their posts and replies are the room's: a like is the poster's
    # own, never signed as the room's ID.
    q, _alice, _raw, _remote, _mirrored = _followed_post(client, homeserver, relay_pool)
    room = q.profile_room_id
    command(client, f"[posters add {BOB}", room=room)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "mine"}, sender=BOB)
    shown = homeserver.messages(room)[-1]
    transact(client, homeserver._store(room, "m.reaction", {"m.relates_to": {
        "rel_type": "m.annotation", "event_id": shown["event_id"], "key": "👍"}}, BOB))
    assert all(reaction.pubkey != q.pubkey for reaction in relay_pool.of_kind(7))


def test_posters_edit_and_delete_only_their_own(client, homeserver, relay_pool) -> None:
    q = create_id(client)
    room = q.profile_room_id
    command(client, f"[posters add {BOB}", room=room)
    owners = post(client, homeserver, room, {"msgtype": "m.text", "body": "by q"})
    bobs = post(client, homeserver, room, {"msgtype": "m.text", "body": "by bob"}, sender=BOB)
    repo = client.app.state.repository
    owners_note = run(client, repo.get_event_by_matrix_event, owners["event_id"])
    bobs_note = run(client, repo.get_event_by_matrix_event, bobs["event_id"])

    # Bob edits his own post, not the owner's; the owner can't edit Bob's.
    _edit(client, homeserver, room, owners["event_id"], "hijacked", BOB)
    _edit(client, homeserver, room, bobs["event_id"], "hijacked", "@q:example.org")
    assert relay_pool.of_kind(5) == []
    _edit(client, homeserver, room, bobs["event_id"], "by bob, edited", BOB)
    [deletion] = relay_pool.of_kind(5)
    assert ("e", bobs_note.id) in deletion.tags and deletion.pubkey == q.pubkey
    assert relay_pool.of_kind(1)[-1].content == "by bob, edited" and relay_pool.of_kind(1)[-1].pubkey == q.pubkey
    bobs_note = run(client, repo.get_event_by_matrix_event, bobs["event_id"])

    # Bob's redaction of the owner's post leaves it on Nostr; of his own, deletes it.
    _redact(client, homeserver, room, owners, BOB)
    assert len(relay_pool.of_kind(5)) == 1 and run(client, repo.get_event, owners_note.id) is not None
    _redact(client, homeserver, room, bobs, BOB)
    assert ("e", bobs_note.id) in relay_pool.of_kind(5)[-1].tags
    assert run(client, repo.get_event, bobs_note.id) is None

    # The owner may delete any post here.
    again = post(client, homeserver, room, {"msgtype": "m.text", "body": "bob again"}, sender=BOB)
    row = run(client, repo.get_event_by_matrix_event, again["event_id"])
    _redact(client, homeserver, room, again, "@q:example.org")
    assert ("e", row.id) in relay_pool.of_kind(5)[-1].tags and relay_pool.of_kind(5)[-1].pubkey == q.pubkey

    # A removed poster's edits stay in Matrix.
    last = post(client, homeserver, room, {"msgtype": "m.text", "body": "last"}, sender=BOB)
    command(client, f"[posters remove {BOB}", room=room)
    before = len(relay_pool.of_kind(1))
    _edit(client, homeserver, room, last["event_id"], "last, edited", BOB)
    assert len(relay_pool.of_kind(1)) == before


def test_parked_owner_parks_posters_and_deleting_drops_list(client, homeserver, relay_pool) -> None:
    command(client, f"[allow mxid {ALICE} full", sender=ADMIN)
    command(client, "[create profile", sender=ALICE)
    [alice] = run(client, client.app.state.repository.list_ids_for_user, ALICE)
    room = alice.profile_room_id
    command(client, f"[posters add {BOB}", room=room, sender=ALICE)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "one"}, sender=BOB)
    assert [e.pubkey for e in relay_pool.of_kind(1)] == [alice.pubkey]
    command(client, f"[allow mxid {ALICE} shadow", sender=ADMIN)
    post(client, homeserver, room, {"msgtype": "m.text", "body": "two"}, sender=BOB)
    assert len(relay_pool.of_kind(1)) == 1

    # Deleting the ID drops its list.
    command(client, f"[allow mxid {ALICE} full", sender=ADMIN)
    command(client, "[delete profile", sender=ALICE)
    ask = [e for e in homeserver.rooms["!dm:example.org"]["events"].values() if e["sender"] != ALICE][-1]
    transact(client, {"type": "m.room.message", "event_id": "$confirm", "room_id": "!dm:example.org", "sender": ALICE,
                      "content": {"msgtype": "m.text", "body": "confirm",
                                  "m.relates_to": {"m.in_reply_to": {"event_id": ask["event_id"]}}}})
    assert run(client, client.app.state.repository.list_ids_for_user, ALICE) == []
    assert run(client, client.app.state.repository.get_state, f"profile_posters:{alice.id}") is None


def test_an_admin_ban_beats_the_owners_permission(config) -> None:
    import asyncio
    import json as _json
    from types import SimpleNamespace

    from bridge.profile_posters import is_poster

    poster = "@poster:example.org"

    class Repo:
        def __init__(self, banned):
            self.banned = banned

        async def get_state(self, key):
            return _json.dumps([poster])

        async def list_third_party_allows(self):
            return [SimpleNamespace(rule_type="mxid", value=poster, tier="banned")] if self.banned else []

    nostr_id = SimpleNamespace(id=1, matrix_user_id="@owner:example.org")
    app = lambda banned: SimpleNamespace(state=SimpleNamespace(repository=Repo(banned), config=config))  # noqa: E731
    assert asyncio.run(is_poster(app(False), nostr_id, poster))
    assert not asyncio.run(is_poster(app(True), nostr_id, poster))
