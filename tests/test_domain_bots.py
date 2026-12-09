"""An additional domain's own bot (bridge.domain_bots): its registration's
token, standing in for the bot in its rooms, both registrations' hs_tokens,
one handling per event, invites, and its users' notifications rooms."""

from __future__ import annotations

import asyncio
import itertools

import httpx
import pytest

from bridge.appservice import build_registration
from bridge.config import parse_config
from bridge.homeserver_client import HomeserverClient
from bridge.notifications import ensure_notifications_room
from bridge.users import is_bridge_user
from tests.conftest import HS_TOKEN, make_client, raw_config, settle
from tests.test_federation import run

BOT = "@nostrbot:example.org"
COM_BOT = "@nostrbot:example.com"
ALICE_COM = "@alice:example.com"
COM_HS_TOKEN = "hs_com_token"
EXTRA = [{"domain": "example.com", "public_base_url": "https://nostr.example.com",
          "as_token": "as_com_token", "hs_token": COM_HS_TOKEN}]
_txn = itertools.count(1)


@pytest.fixture
def config():
    return parse_config(raw_config(bridge={"additional_domains": EXTRA}))


@pytest.fixture
def client(config, repository, homeserver, relay_pool):
    homeserver.profiles[ALICE_COM] = {"displayname": "Alice Com"}
    with make_client(config, repository, homeserver, relay_pool) as test_client:
        yield test_client


def _put(client, token, *events):
    return client.put(f"/_matrix/app/v1/transactions/d{next(_txn)}", json={"events": list(events)},
                      headers={"Authorization": f"Bearer {token}"})


def _transact(client, *events, token=HS_TOKEN):
    assert _put(client, token, *events).status_code == 200
    settle(client)


def _invite(room, inviter, invited=COM_BOT, *, direct=True):
    return {"type": "m.room.member", "event_id": f"$i{next(_txn)}", "room_id": room, "sender": inviter,
            "state_key": invited, "content": {"membership": "invite", "is_direct": direct}}


def _message(room, sender, body):
    return {"type": "m.room.message", "event_id": f"$m{next(_txn)}", "room_id": room, "sender": sender,
            "content": {"msgtype": "m.text", "body": body}}


def _by(homeserver, room):
    return [sender for r, _, sender in homeserver.sent if r == room]


# The homeserver client.


def _recording_client(rooms: dict[str, str]):
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("authorization", ""), request.url.params.get("user_id")))
        if request.url.path.endswith("/createRoom"):
            return httpx.Response(200, json={"room_id": "!new:example.com"})
        if request.url.path.endswith("/register"):
            return httpx.Response(200, json={"user_id": COM_BOT})
        if request.url.path.endswith("/upload"):
            return httpx.Response(200, json={"content_uri": "mxc://example.org/x"})
        return httpx.Response(200, json={"event_id": "$e"})

    client = HomeserverClient("http://homeserver.invalid", as_token="as_main")
    client._client = httpx.AsyncClient(base_url="http://homeserver.invalid", transport=httpx.MockTransport(handler))

    async def room_bot(room_id):
        return rooms.get(room_id)

    client.use_domain_bots(BOT, {COM_BOT: "as_com"}, room_bot)
    return client, seen


def test_token_follows_the_acting_user():
    async def go():
        client, seen = _recording_client({})
        await client.send_message_event("!a:example.org", {"body": "hi"}, as_user_id=COM_BOT)
        await client.send_message_event("!a:example.org", {"body": "hi"}, as_user_id=BOT)
        await client.send_message_event("!a:example.org", {"body": "hi"}, as_user_id="@nostr_abc:example.org")
        await client.create_room(as_user_id=COM_BOT, invite=[ALICE_COM])
        await client.register_appservice_user("nostrbot", registration_of=COM_BOT)
        await client.upload_media(b"x", "image/png", "x.png", as_user_id=COM_BOT)
        await client.aclose()
        return seen

    seen = asyncio.run(go())
    assert [(auth, user) for _, auth, user in seen] == [
        ("Bearer as_com", COM_BOT),
        ("Bearer as_main", BOT),
        ("Bearer as_main", "@nostr_abc:example.org"),
        ("Bearer as_com", COM_BOT),
        ("Bearer as_com", None),
        ("Bearer as_com", COM_BOT),
    ]


def test_the_bot_is_swapped_for_the_domain_bot_in_its_rooms():
    async def go():
        client, seen = _recording_client({"!dm:example.com": COM_BOT})
        await client.send_message_event("!dm:example.com", {"body": "hi"}, as_user_id=BOT)
        await client.send_state_event("!dm:example.com", "m.room.topic", {"topic": "t"}, as_user_id=BOT)
        await client.get_room_state("!dm:example.com", "m.room.name", as_user_id=BOT)
        await client.invite_user("!dm:example.com", "@x:example.com", as_user_id=BOT)
        await client.redact_event("!dm:example.com", "$e", as_user_id=BOT)
        await client.send_message_event("!other:example.org", {"body": "hi"}, as_user_id=BOT)
        await client.send_message_event("!dm:example.com", {"body": "hi"}, as_user_id="@nostr_abc:example.org")
        await client.aclose()
        return seen

    seen = asyncio.run(go())
    assert [(auth, user) for _, auth, user in seen] == [
        ("Bearer as_com", COM_BOT)] * 5 + [
        ("Bearer as_main", BOT),
        ("Bearer as_main", "@nostr_abc:example.org"),
    ]


# The appservice endpoints.


def test_both_registrations_hs_tokens_are_accepted(client):
    assert _put(client, HS_TOKEN).status_code == 200
    assert _put(client, COM_HS_TOKEN).status_code == 200
    assert _put(client, "nope").status_code == 403
    for token in (HS_TOKEN, COM_HS_TOKEN):
        headers = {"Authorization": f"Bearer {token}"}
        assert client.post("/_matrix/app/v1/ping", json={}, headers=headers).status_code == 200
        assert client.get(f"/_matrix/app/v1/users/{COM_BOT}", headers=headers).status_code == 404
    assert client.post("/_matrix/app/v1/ping", json={}, headers={"Authorization": "Bearer nope"}).status_code == 403


def test_only_primary_token_without_a_domain_bot(repository, homeserver, relay_pool):
    plain = [{k: v for k, v in EXTRA[0].items() if "token" not in k}]
    with make_client(parse_config(raw_config(bridge={"additional_domains": plain})), repository, homeserver,
                     relay_pool) as test_client:
        assert _put(test_client, HS_TOKEN).status_code == 200
        assert _put(test_client, COM_HS_TOKEN).status_code == 403


def test_one_event_from_both_registrations_is_handled_once(client, homeserver):
    run(client, client.app.state.room_bots.record, "!shared:example.com", COM_BOT)
    event = _message("!shared:example.com", ALICE_COM, "[help")
    _transact(client, event)
    _transact(client, event, token=COM_HS_TOKEN)
    assert len(_by(homeserver, "!shared:example.com")) == 1

    # Delivered by both at the same time.
    event = _message("!shared:example.com", ALICE_COM, "[help")

    async def both():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as http:
            return await asyncio.gather(*(
                http.put(f"/_matrix/app/v1/transactions/c{n}", json={"events": [event]},
                         headers={"Authorization": f"Bearer {token}"})
                for n, token in enumerate((HS_TOKEN, COM_HS_TOKEN))
            ))

    responses = client.portal.call(both)
    assert [r.status_code for r in responses] == [200, 200]
    settle(client)
    assert len(_by(homeserver, "!shared:example.com")) == 2


# Recognising the domain bot.


def test_domain_bot_is_ours(config):
    assert is_bridge_user(config, COM_BOT)
    assert not is_bridge_user(config, ALICE_COM)
    regexes = [entry["regex"] for entry in build_registration(config)["namespaces"]["users"]]
    assert regexes == [r"@nostr_.*:example\.org", r"@nostrbot:example\.org"]


def test_commands_addressing_the_domain_bot_and_its_own_messages(client, homeserver):
    room = "!dm:example.com"
    run(client, client.app.state.room_bots.record, room, COM_BOT)
    _transact(client, {**_message(room, ALICE_COM, f"{COM_BOT} help"),
                       "content": {"msgtype": "m.text", "body": f"{COM_BOT} help",
                                   "m.mentions": {"user_ids": [COM_BOT]}}})
    assert _by(homeserver, room) == [COM_BOT]
    # Its own message, even one that looks like a command, is never acted on.
    _transact(client, _message(room, COM_BOT, "[help"))
    assert _by(homeserver, room) == [COM_BOT]


# Invites.


def test_invited_by_a_user_of_its_domain(client, homeserver):
    room = "!dm:example.com"
    _transact(client, _invite(room, ALICE_COM), token=COM_HS_TOKEN)
    assert (room, COM_BOT) in homeserver.joined
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    assert _by(homeserver, room) == [COM_BOT]
    assert "create profile" in homeserver.sent_to(room)[0]["body"]
    # Recorded in the bridge's state, so it survives a restart.
    assert run(client, client.app.state.repository.get_state, f"domain_bot_room:{room}") == COM_BOT
    # Its replies come from it too.
    _transact(client, _message(room, ALICE_COM, "[help"), token=COM_HS_TOKEN)
    assert set(_by(homeserver, room)) == {COM_BOT}


def test_invited_by_anyone_else(client, homeserver):
    room = "!other:example.org"
    _transact(client, _invite(room, "@q:example.org"), token=COM_HS_TOKEN)
    assert (room, COM_BOT) in homeserver.joined
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    assert _by(homeserver, room) == []


def test_invited_where_the_bot_already_is(client, homeserver):
    room = "!both:example.org"
    homeserver._room(room)["members"].update({BOT, ALICE_COM})
    _transact(client, _invite(room, ALICE_COM), token=COM_HS_TOKEN)
    assert (room, COM_BOT) in homeserver.joined
    assert run(client, client.app.state.room_bots.get, room) is None
    assert _by(homeserver, room) == []


def test_bot_invited_into_a_domain_bot_room_takes_it_over(client, homeserver):
    room = "!dm:example.com"
    _transact(client, _invite(room, ALICE_COM), token=COM_HS_TOKEN)
    _transact(client, _invite(room, ALICE_COM, BOT))
    assert (room, BOT) in homeserver.joined
    assert run(client, client.app.state.room_bots.get, room) is None


def test_domain_bot_leaving_forgets_the_room(client, homeserver):
    room = "!dm:example.com"
    _transact(client, _invite(room, ALICE_COM), token=COM_HS_TOKEN)
    _transact(client, {"type": "m.room.member", "event_id": "$left", "room_id": room, "sender": ALICE_COM,
                       "state_key": COM_BOT, "content": {"membership": "leave"}}, token=COM_HS_TOKEN)
    assert run(client, client.app.state.room_bots.get, room) is None
    assert run(client, client.app.state.repository.get_state, f"domain_bot_room:{room}") is None


def test_domain_bot_joining_is_not_a_user_joining(client, homeserver):
    room = run(client, ensure_notifications_room, client.app, "@q:example.org")
    before = list(homeserver.sent)
    _transact(client, {"type": "m.room.member", "event_id": "$j", "room_id": room, "sender": COM_BOT,
                       "state_key": COM_BOT, "content": {"membership": "join"}})
    assert homeserver.sent == before


# The notifications room.


def test_notifications_room_of_a_domain_user_is_made_by_its_bot(client, homeserver):
    room = run(client, ensure_notifications_room, client.app, ALICE_COM)
    assert homeserver.state_of(room, "m.room.create") is not None
    assert homeserver._room(room)["state"][("m.room.create", "")]["sender"] == COM_BOT
    assert (room, ALICE_COM) in homeserver.invites
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    assert set(_by(homeserver, room)) == {COM_BOT}
    # Everything done in it as the bot afterwards, too (the space link).
    assert homeserver._room(room)["state"][("m.space.parent", next(
        key for t, key in homeserver._room(room)["state"] if t == "m.space.parent"))]["sender"] == COM_BOT


def test_notifications_room_of_anyone_else_is_the_bots(client, homeserver):
    room = run(client, ensure_notifications_room, client.app, "@q:example.org")
    assert homeserver._room(room)["state"][("m.room.create", "")]["sender"] == BOT
    assert run(client, client.app.state.room_bots.get, room) is None
    assert set(_by(homeserver, room)) == {BOT}


# Users of other homeservers granted access on the domain.

OUTSIDER = "@alice:other.org"


def _grant(client, mxid, tier="full", domain="example.com"):
    from bridge.shadow_ids import load_grant_domains

    run(client, client.app.state.repository.add_third_party_allow, "mxid", mxid, tier,
        granted_by="@admin:example.org", now="2026-01-01T00:00:00Z", domain=domain)
    run(client, load_grant_domains, client.app)


def _greeted(homeserver, room):
    return any("create profile" in c.get("body", "") for c in homeserver.sent_to(room))


def test_a_full_grantee_on_the_domain_is_its_bots_user(client, homeserver):
    from bridge import domain_bots

    _grant(client, OUTSIDER)
    assert run(client, domain_bots.bot_for_granted_user, client.app, OUTSIDER) == COM_BOT
    room = "!out:other.org"
    _transact(client, _invite(room, OUTSIDER), token=COM_HS_TOKEN)
    assert (room, COM_BOT) in homeserver.joined
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    assert _greeted(homeserver, room) and set(_by(homeserver, room)) == {COM_BOT}
    # Its commands are answered there, by the domain's bot.
    before = len(_by(homeserver, room))
    _transact(client, _message(room, OUTSIDER, "[status"), token=COM_HS_TOKEN)
    assert len(_by(homeserver, room)) > before and set(_by(homeserver, room)) == {COM_BOT}
    assert "only available" not in homeserver.sent_to(room)[-1]["body"]


def test_the_bot_greets_a_full_grantee_too(client, homeserver):
    _grant(client, OUTSIDER)
    room = "!out-main:other.org"
    _transact(client, _invite(room, OUTSIDER, BOT))
    assert _greeted(homeserver, room) and set(_by(homeserver, room)) == {BOT}


def test_a_shadow_grantee_is_not_greeted(client, homeserver):
    _grant(client, OUTSIDER, tier="shadow")
    for room, bot, token in (("!s1:other.org", COM_BOT, COM_HS_TOKEN), ("!s2:other.org", BOT, HS_TOKEN)):
        _transact(client, _invite(room, OUTSIDER, bot), token=token)
        assert (room, bot) in homeserver.joined
        assert not _greeted(homeserver, room)


def test_ungranted_and_banned_outsiders_are_not_greeted(client, homeserver):
    _grant(client, "@carol:other.org", tier="banned")
    for n, who in enumerate((OUTSIDER, "@carol:other.org")):
        for bot, token in ((COM_BOT, COM_HS_TOKEN), (BOT, HS_TOKEN)):
            room = f"!u{n}{bot[1:4]}:other.org"
            _transact(client, _invite(room, who, bot), token=token)
            assert (room, bot) in homeserver.joined  # joined, as before
            assert _by(homeserver, room) == []


def test_a_grantee_on_the_primary_domain_is_not_the_domain_bots(client, homeserver):
    from bridge import domain_bots

    _grant(client, OUTSIDER, domain=None)
    assert run(client, domain_bots.bot_for_granted_user, client.app, OUTSIDER) is None
    room = "!p:other.org"
    _transact(client, _invite(room, OUTSIDER), token=COM_HS_TOKEN)
    assert (room, COM_BOT) in homeserver.joined
    assert not _greeted(homeserver, room)
    room = run(client, ensure_notifications_room, client.app, OUTSIDER)
    assert homeserver._room(room)["state"][("m.room.create", "")]["sender"] == BOT


def test_notifications_room_of_a_grantee_on_the_domain_is_its_bots(client, homeserver):
    from bridge.notifications import replace_notifications_room

    for tier in ("full", "shadow"):
        who = f"@{tier}:other.org"
        _grant(client, who, tier=tier)
        room = run(client, ensure_notifications_room, client.app, who)
        assert homeserver._room(room)["state"][("m.room.create", "")]["sender"] == COM_BOT
        assert (room, who) in homeserver.invites
        assert run(client, client.app.state.room_bots.get, room) == COM_BOT
        assert set(_by(homeserver, room)) == {COM_BOT}
    # A replacement too.
    new = run(client, replace_notifications_room, client.app, "@full:other.org")
    assert homeserver._room(new)["state"][("m.room.create", "")]["sender"] == COM_BOT
    assert run(client, client.app.state.room_bots.get, new) == COM_BOT


def test_notifications_room_of_an_ungranted_outsider_is_the_bots(client, homeserver):
    _grant(client, "@carol:other.org", tier="banned")
    for who in (OUTSIDER, "@carol:other.org"):
        room = run(client, ensure_notifications_room, client.app, who)
        assert homeserver._room(room)["state"][("m.room.create", "")]["sender"] == BOT
        assert run(client, client.app.state.room_bots.get, room) is None


def test_profile_rooms_and_spaces_of_a_grantee_stay_the_bots(client, homeserver):
    _grant(client, OUTSIDER)
    _transact(client, _message("!dm:example.org", OUTSIDER, "[create profile"))
    [alice] = run(client, client.app.state.repository.list_ids_for_user, OUTSIDER)
    assert alice.name == "alice_other.org@example.com"
    assert homeserver._room(alice.profile_room_id)["state"][("m.room.create", "")]["sender"] == BOT
    rooms = run(client, client.app.state.repository.get_user_rooms, OUTSIDER)
    assert homeserver._room(rooms.space_room_id)["state"][("m.room.create", "")]["sender"] == BOT
    assert homeserver._room(rooms.notifications_room_id)["state"][("m.room.create", "")]["sender"] == COM_BOT


# A grantee's names on the domain.


def test_a_grantee_never_gets_a_domain_users_name(client, homeserver):
    from bridge import ids
    from bridge.create_profile import Refused, _name_for

    homeserver.profiles["@bob:example.com"] = {"displayname": "Bob"}
    homeserver.profiles["@alice:example.com"] = {"displayname": "Alice"}
    _grant(client, OUTSIDER)
    # Same localpart, another homeserver: no exemption.
    for name in ("alice@example.com", "bob@example.com"):
        problem = run(client, ids.check_new_name, client.app, name, OUTSIDER)
        assert problem is not None and problem.kind == ids.RejectionKind.TAKEN
    # The widget's create.
    with pytest.raises(Refused, match="reserved for @bob:example.com"):
        run(client, _name_for, client.app, OUTSIDER, "bob")
    # A rename.
    _transact(client, _message("!dm:example.org", OUTSIDER, "[create profile"))
    _transact(client, _message("!dm:example.org", OUTSIDER, "[rename alice_other.org bob"))
    assert homeserver.sent_to("!dm:example.org")[-1]["body"].endswith("bob@example.com is reserved for @bob:example.com.")
    assert [i.name for i in run(client, client.app.state.repository.list_ids_for_user, OUTSIDER)] == [
        "alice_other.org@example.com"]
    # A name nobody holds is still theirs to take.
    assert run(client, ids.check_new_name, client.app, "nobody@example.com", OUTSIDER) is None
    # The domain's own user keeps theirs.
    assert run(client, ids.check_new_name, client.app, "alice@example.com", ALICE_COM) is None
