"""The posted-elsewhere marker (bridge.posted_elsewhere): posts made in the
owner's other Nostr apps carry it, and a sibling bridge's bot showing a post
its owner made in another network's app gets it published here as theirs.
Nobody but a listed sibling bot can use it."""

from __future__ import annotations

import time

import pytest

from bridge.config import parse_config
from bridge.inbound import ingest
from bridge.nostr import event as nostr_event
from bridge.posted_elsewhere import FIELD, posted_elsewhere_by
from tests.conftest import make_client, raw_config
from tests.test_federation import _followed_post, run
from tests.test_ids import ids_of, message, send

OWNER = "@q:example.org"
FEDI_BOT = "@fediverse:example.org"
FEDI_GHOST = "@fedi_alice_example.com:example.org"
OWN_BOT = "@nostrbot:example.org"
PROFILE = "com.beeper.per_message_profile"


def _config(**bridge):
    return parse_config(raw_config(
        appservice={"other_command_prefixes": [";"], "other_bot_users": [FEDI_BOT],
                    "other_bridge_users": [r"@fedi_.*:example\.org"]},
        bridge=bridge,
    ))


@pytest.fixture
def shared(repository, homeserver, relay_pool):
    with make_client(_config(), repository, homeserver, relay_pool) as client:
        yield client


def marked(body="posted from my fediverse app", owner=OWNER, *, mark=None, profile=None, **extra):
    content = {"msgtype": "m.text", "body": body,
               FIELD: {"user_id": owner, "network": "fediverse"} if mark is None else mark,
               PROFILE: {"id": owner, "displayname": "Q"} if profile is None else profile}
    content.update(extra)
    return content


def notes_by(relay_pool, pubkey):
    return [e for e in relay_pool.of_kind(1) if e.pubkey == pubkey]


def _owner(client):
    send(client, message("[create profile"))
    [q] = ids_of(client)
    return q


# The helper on its own


def _event(sender=FEDI_BOT, content=None, **extra):
    return {"type": "m.room.message", "sender": sender, "room_id": "!p:example.org",
            "content": marked() if content is None else content, **extra}


def test_helper_accepts_only_a_listed_bot_naming_the_owner() -> None:
    config = _config()
    assert posted_elsewhere_by(config, _event(), OWNER)
    assert not posted_elsewhere_by(_config(posts_from_other_apps=False), _event(), OWNER)
    assert not posted_elsewhere_by(config, _event(), None)
    assert not posted_elsewhere_by(config, _event(), "")
    for sender in (OWNER, "@mallory:example.org", "@eve:evil.example", FEDI_GHOST, OWN_BOT,
                   "@fediverse:example.org.evil", "@fediversex:example.org", "fediverse:example.org"):
        assert not posted_elsewhere_by(config, _event(sender=sender), OWNER), sender
    for content in (
        marked(owner="@other:example.org"),
        marked(mark={"user_id": "@other:example.org"}),
        marked(profile={"id": "@other:example.org"}),
        {"msgtype": "m.text", "body": "x", FIELD: {"user_id": OWNER}},
        {"msgtype": "m.text", "body": "x", PROFILE: {"id": OWNER}},
        marked(mark=OWNER),
        marked(mark={"user_id": [OWNER]}),
        marked(mark={"user_id": None}),
        marked(profile=OWNER),
        marked(**{"m.new_content": {"msgtype": "m.text", "body": "edited"}}),
        marked(**{"m.relates_to": {"rel_type": "m.replace", "event_id": "$x"}}),
    ):
        assert not posted_elsewhere_by(config, _event(content=content), OWNER), content
    assert not posted_elsewhere_by(config, _event(state_key=""), OWNER)
    assert not posted_elsewhere_by(config, _event(type="m.room.redaction"), OWNER)
    # Not with the list empty, nor ever this bridge's own bot, even if listed.
    assert not posted_elsewhere_by(parse_config(raw_config()), _event(), OWNER)
    listed_self = parse_config(raw_config(appservice={"other_bot_users": [OWN_BOT]}))
    assert not posted_elsewhere_by(listed_self, _event(sender=OWN_BOT), OWNER)


def test_own_bot_is_not_a_sibling(config) -> None:
    from bridge.users import bot_mxid

    assert bot_mxid(config) not in config.appservice.other_bot_users


# Accepted


def test_marked_post_from_a_sibling_bot_is_published_as_the_owner(shared, homeserver, relay_pool) -> None:
    q = _owner(shared)
    event = homeserver._store(q.profile_room_id, "m.room.message", marked(), FEDI_BOT)
    send(shared, event)
    [note] = notes_by(relay_pool, q.pubkey)
    assert note.content == "posted from my fediverse app"
    row = run(shared, shared.app.state.repository.get_event, note.id)
    assert row.matrix_event_id == event["event_id"] and row.room_id == q.profile_room_id
    # The same event again (a retried transaction): not published twice.
    send(shared, event)
    assert len(notes_by(relay_pool, q.pubkey)) == 1


def test_marked_reply_from_a_sibling_bot_is_the_owners_reply(shared, homeserver, relay_pool) -> None:
    q, _alice, raw, _remote, mirrored = _followed_post(shared, homeserver, relay_pool)
    content = marked("replying from my other app",
                     **{"m.relates_to": {"rel_type": "m.thread", "event_id": mirrored["event_id"],
                                         "is_falling_back": True,
                                         "m.in_reply_to": {"event_id": mirrored["event_id"]}}})
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", content, FEDI_BOT))
    [reply] = notes_by(relay_pool, q.pubkey)
    assert reply.content == "replying from my other app"
    assert any(t[0] == "e" and t[1] == raw["id"] for t in reply.tags)


# Abuse cases: none of these publish anything


@pytest.mark.parametrize("sender", ["@mallory:example.org", "@eve:evil.example", FEDI_GHOST,
                                    "@fediverse_bot:example.org", "@fediverse:example.org.evil"])
def test_marker_from_anyone_but_a_listed_bot_does_nothing(shared, homeserver, relay_pool, sender) -> None:
    q = _owner(shared)
    homeserver._room(q.profile_room_id)["members"].add(sender)
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", marked(), sender))
    assert notes_by(relay_pool, q.pubkey) == []
    assert relay_pool.of_kind(1) == []


@pytest.mark.parametrize("content", [
    marked(owner="@other:example.org"),
    marked(mark={"user_id": "@other:example.org", "network": "fediverse"}),
    marked(profile={"id": "@other:example.org"}),
    {"msgtype": "m.text", "body": "no profile", FIELD: {"user_id": OWNER, "network": "fediverse"}},
    marked(mark=OWNER),
    marked(mark={"user_id": 5, "network": "fediverse"}),
])
def test_bad_markers_from_the_sibling_bot_do_nothing(shared, homeserver, relay_pool, content) -> None:
    q = _owner(shared)
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", content, FEDI_BOT))
    assert relay_pool.of_kind(1) == []


def test_marker_outside_the_owners_profile_room_does_nothing(shared, homeserver, relay_pool) -> None:
    _q, _alice, _raw, remote, _mirrored = _followed_post(shared, homeserver, relay_pool)
    send(shared, message("[create profile", sender="@bob:example.org"))
    [bob] = ids_of(shared, "@bob:example.org")
    before = len(relay_pool.of_kind(1))
    # Another user's Profile Room, a Remote User Room, and any other room.
    for room in (bob.profile_room_id, remote.room_id, "!somewhere:example.org"):
        send(shared, homeserver._store(room, "m.room.message", marked(), FEDI_BOT))
    assert len(relay_pool.of_kind(1)) == before


def test_marker_with_the_setting_off_does_nothing(repository, homeserver, relay_pool) -> None:
    with make_client(_config(posts_from_other_apps=False), repository, homeserver, relay_pool) as client:
        q = _owner(client)
        send(client, homeserver._store(q.profile_room_id, "m.room.message", marked(), FEDI_BOT))
        assert relay_pool.of_kind(1) == []


def test_marked_edit_is_not_republished(shared, homeserver, relay_pool) -> None:
    q = _owner(shared)
    original = homeserver._store(q.profile_room_id, "m.room.message", marked(), FEDI_BOT)
    send(shared, original)
    [note] = notes_by(relay_pool, q.pubkey)
    edit = marked("* changed", **{"m.new_content": marked("changed"),
                                  "m.relates_to": {"rel_type": "m.replace", "event_id": original["event_id"]}})
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", edit, FEDI_BOT))
    assert notes_by(relay_pool, q.pubkey) == [note]
    assert relay_pool.of_kind(5) == []


@pytest.mark.parametrize("body", ["[create profile second", "[ just an aside", ";follow someone",
                                  f"{OWN_BOT} create profile second"])
def test_marked_command_never_runs_as_the_owner(shared, homeserver, relay_pool, body) -> None:
    q = _owner(shared)
    answered = len(homeserver.sent_to(q.profile_room_id))
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", marked(body), FEDI_BOT))
    assert [i.id for i in ids_of(shared)] == [q.id]
    assert relay_pool.of_kind(1) == []
    assert len(homeserver.sent_to(q.profile_room_id)) == answered  # no answer either


def test_own_bots_marked_message_is_not_republished(shared, homeserver, relay_pool) -> None:
    q = _owner(shared)
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", marked(), OWN_BOT))
    assert relay_pool.of_kind(1) == []


def test_unmarked_sibling_message_with_only_a_profile_is_ignored(shared, homeserver, relay_pool) -> None:
    q = _owner(shared)
    content = {"msgtype": "m.text", "body": "just shown as q", PROFILE: {"id": OWNER, "displayname": "Q"}}
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", content, FEDI_BOT))
    assert relay_pool.of_kind(1) == []


def test_owner_putting_the_marker_on_their_own_post_changes_nothing(shared, homeserver, relay_pool) -> None:
    q = _owner(shared)
    send(shared, homeserver._store(q.profile_room_id, "m.room.message", marked("mine"), OWNER))
    [note] = notes_by(relay_pool, q.pubkey)  # their own post, as without the marker
    assert note.content == "mine"


# Emitting: posts and replies from the owner's other Nostr apps carry it


def _signed(client, q, kind, content, tags=()):
    secret = run(client, client.app.state.signer.secret_key, q.pubkey)
    return nostr_event.build(secret, kind=kind, content=content, tags=list(tags), created_at=int(time.time())).to_dict()


def test_posts_from_another_nostr_app_carry_the_marker(client, homeserver, relay_pool) -> None:
    q, alice, raw, remote, _mirrored = _followed_post(client, homeserver, relay_pool)
    post = _signed(client, q, 1, "from my phone")
    assert run(client, ingest, client.app, post, origin="client").stored
    shown = homeserver.messages(q.profile_room_id)[-1]
    assert shown["sender"] == OWN_BOT
    assert shown["content"][FIELD] == {"user_id": OWNER, "network": "nostr"}
    assert shown["content"][PROFILE]["id"] == OWNER

    reply = _signed(client, q, 1, "a reply from my phone", [["e", raw["id"], "", "root"], ["p", alice.pubkey]])
    assert run(client, ingest, client.app, reply, origin="client").stored
    shown_reply = homeserver.messages(remote.room_id)[-1]
    assert shown_reply["content"]["body"].endswith("a reply from my phone")
    assert shown_reply["content"][FIELD] == {"user_id": OWNER, "network": "nostr"}

    # Reactions and reposts made there don't.
    assert run(client, ingest, client.app, _signed(client, q, 7, "+", [["e", raw["id"]], ["p", alice.pubkey]]),
               origin="client").stored
    assert run(client, ingest, client.app,
               _signed(client, q, 6, "", [["e", raw["id"], "wss://nostr.example.org"], ["p", alice.pubkey]]),
               origin="client").stored
    reactions = homeserver.messages(remote.room_id, "m.reaction")
    assert reactions and all(FIELD not in r["content"] for r in reactions)
    for room in (q.profile_room_id, remote.room_id):
        cards = [m for m in homeserver.messages(room) if "org.matrix.msc4501.social.relates_to" in m["content"]
                 and m["content"]["org.matrix.msc4501.social.relates_to"].get("rel_type", "").endswith("repost")]
        assert all(FIELD not in c["content"] for c in cards)
