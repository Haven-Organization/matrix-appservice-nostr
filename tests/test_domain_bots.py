"""An additional domain's own bot (bridge.domain_bots): its registration's
token, standing in for the bot in its rooms, both registrations' hs_tokens,
one handling per event, invites, and the rooms of its users: notifications
room, Profile Rooms (made or adopted), space, DM rooms, Games room and the
Concord communities they make."""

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


def test_profile_rooms_and_spaces_of_a_grantee_on_the_domain_are_its_bots(client, homeserver):
    _grant(client, OUTSIDER)
    _transact(client, _message("!dm:example.org", OUTSIDER, "[create profile"))
    [alice] = run(client, client.app.state.repository.list_ids_for_user, OUTSIDER)
    assert alice.name == "alice_other.org@example.com"
    rooms = run(client, client.app.state.repository.get_user_rooms, OUTSIDER)
    for room in (alice.profile_room_id, rooms.space_room_id, rooms.notifications_room_id):
        assert _creator(homeserver, room) == COM_BOT
        assert run(client, client.app.state.room_bots.get, room) == COM_BOT


def test_profile_rooms_and_spaces_of_a_grantee_on_the_primary_domain_stay_the_bots(client, homeserver):
    _grant(client, OUTSIDER, domain=None)
    _transact(client, _message("!dm:example.org", OUTSIDER, "[create profile"))
    [alice] = run(client, client.app.state.repository.list_ids_for_user, OUTSIDER)
    rooms = run(client, client.app.state.repository.get_user_rooms, OUTSIDER)
    for room in (alice.profile_room_id, rooms.space_room_id, rooms.notifications_room_id):
        assert _creator(homeserver, room) == BOT
        assert run(client, client.app.state.room_bots.get, room) is None


def _creator(homeserver, room):
    return homeserver._room(room)["state"][("m.room.create", "")]["sender"]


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


# Inviting: a domain bot invites its own users into bridge rooms
# (bridge.inviting), and the invite level settings.

GHOST = "@nostr_abc:example.org"


def _inviter(client, default, invitee):
    from bridge.inviting import inviter_for

    return run(client, inviter_for, client.app, default, invitee)


def test_who_invites_whom(client):
    # A user of the domain's server name: its bot, whoever would invite.
    assert _inviter(client, BOT, ALICE_COM) == COM_BOT
    assert _inviter(client, GHOST, ALICE_COM) == COM_BOT
    assert _inviter(client, COM_BOT, ALICE_COM) == COM_BOT
    # A user of the primary server name: as before.
    assert _inviter(client, BOT, "@q:example.org") == BOT
    assert _inviter(client, GHOST, "@q:example.org") == GHOST
    # Another homeserver's user: only a grantee whose IDs go on the domain.
    assert _inviter(client, BOT, OUTSIDER) == BOT
    _grant(client, OUTSIDER)
    assert _inviter(client, BOT, OUTSIDER) == COM_BOT
    _grant(client, "@carol:other.org", tier="banned")
    assert _inviter(client, BOT, "@carol:other.org") == BOT
    _grant(client, "@dave:other.org", domain=None)
    assert _inviter(client, BOT, "@dave:other.org") == BOT


def _room_by_bot(homeserver, *, invite_level=50, version=None):
    room = f"!r{next(_txn)}:example.org"
    homeserver._room(room)["members"].add(BOT)
    homeserver._store(room, "m.room.create", {"room_version": version} if version else {}, BOT, "")
    users = {} if version == "12" else {BOT: 100}
    homeserver._store(room, "m.room.power_levels", {"users": users, "invite": invite_level}, BOT, "")
    return room


def _ready(client, room, helper=BOT):
    from bridge.inviting import ensure_bot_can_invite

    return run(client, ensure_bot_can_invite, client.app, room, COM_BOT, helper)


def test_the_domain_bot_joins_and_is_raised_to_the_invite_level(client, homeserver):
    room = _room_by_bot(homeserver)
    assert _ready(client, room)
    assert (room, COM_BOT) in homeserver.joined
    assert not [i for i in homeserver.invited_by if i[1] == COM_BOT]  # joined on its own
    levels = homeserver.state_of(room, "m.room.power_levels")
    assert levels["users"][COM_BOT] == 50 and levels["users"][BOT] == 100 and levels["invite"] == 50
    assert homeserver._room(room)["state"][("m.room.power_levels", "")]["sender"] == BOT
    # Never recorded as its room: the bot still acts as itself there.
    assert run(client, client.app.state.room_bots.get, room) is None
    # Already able: nothing more.
    before = homeserver._room(room)["state"][("m.room.power_levels", "")]["event_id"]
    assert _ready(client, room)
    assert homeserver._room(room)["state"][("m.room.power_levels", "")]["event_id"] == before


def test_a_domain_bot_that_cannot_join_is_invited(client, homeserver, monkeypatch):
    from bridge.homeserver_client import HomeserverError

    room = _room_by_bot(homeserver, invite_level=0)
    real_join = homeserver.join_room
    refused = []

    async def join_room(room_id, *, as_user_id):
        if as_user_id == COM_BOT and not refused:
            refused.append(room_id)
            raise HomeserverError(403, "M_FORBIDDEN", "You are not invited to this room.")
        await real_join(room_id, as_user_id=as_user_id)

    monkeypatch.setattr(homeserver, "join_room", join_room)
    assert _ready(client, room)
    assert (room, COM_BOT, BOT) in homeserver.invited_by and (room, COM_BOT) in homeserver.joined
    # Invite level 0: no power needed.
    assert COM_BOT not in homeserver.state_of(room, "m.room.power_levels")["users"]


def test_room_v12_creators_raise_the_domain_bot(client, homeserver):
    room = _room_by_bot(homeserver, version="12")
    assert _ready(client, room)
    levels = homeserver.state_of(room, "m.room.power_levels")
    assert levels["users"] == {COM_BOT: 50}


def test_without_power_the_usual_inviter_invites(client, homeserver):
    from bridge.inviting import invite_into_bridge_room

    room = _room_by_bot(homeserver)
    homeserver._room(room)["members"].add(GHOST)
    homeserver._room(room)["members"].discard(BOT)  # nobody with power but the ghost, at 0
    assert not _ready(client, room, helper=GHOST)
    assert run(client, invite_into_bridge_room, client.app, room, ALICE_COM, GHOST) == GHOST
    assert homeserver.invited_by[-1] == (room, ALICE_COM, GHOST)
    # A room made on another homeserver: as before, without joining it.
    elsewhere = f"!far{next(_txn)}:other.org"
    homeserver._room(elsewhere)["members"].add(BOT)
    homeserver._store(elsewhere, "m.room.create", {}, "@someone:other.org", "")
    assert run(client, invite_into_bridge_room, client.app, elsewhere, ALICE_COM, BOT) == BOT
    assert (elsewhere, COM_BOT) not in homeserver.joined


def test_a_domain_users_own_rooms_are_its_bots(client, homeserver, relay_pool):
    from bridge.nostr import nip19
    from tests.test_federation import Stranger, command

    alice = create_id_for(client, ALICE_COM)
    profile_room = alice.profile_room_id
    rooms = run(client, client.app.state.repository.get_user_rooms, ALICE_COM)
    created = {c["room_id"]: c for c in homeserver.created}
    # Made by its bot, which invites her as it makes them, and recorded as
    # its rooms: everything done there as the bot is done by it.
    for room in (profile_room, rooms.space_room_id, rooms.notifications_room_id):
        assert _creator(homeserver, room) == COM_BOT
        assert run(client, client.app.state.room_bots.get, room) == COM_BOT
        assert created[room]["invite"] == [ALICE_COM]
        assert BOT not in homeserver._room(room)["members"]
    _transact(client, _member(profile_room, ALICE_COM, "join"), token=COM_HS_TOKEN)
    assert _by(homeserver, profile_room) and set(_by(homeserver, profile_room)) == {COM_BOT}  # the welcome
    space_state = homeserver._room(rooms.space_room_id)["state"]
    assert space_state[("m.space.child", profile_room)]["sender"] == COM_BOT
    assert space_state[("m.space.child", profile_room)]["content"]["via"] == ["example.com", "example.org"]
    # Its bridge info names the bot that is there.
    info = homeserver.state_of(profile_room, "m.bridge")
    assert info is None or info["bridgebot"] == COM_BOT
    # Following: a Remote User Room is everyone's, so the bot's; she is
    # invited into it by her bot.
    stranger = Stranger()
    command(client, f"[follow {nip19.npub_encode(stranger.pubkey)}", sender=ALICE_COM)
    remote = run(client, client.app.state.repository.get_remote_account, stranger.pubkey)
    assert _creator(homeserver, remote.room_id) != COM_BOT
    assert (remote.room_id, ALICE_COM, COM_BOT) in homeserver.invited_by
    assert run(client, client.app.state.room_bots.get, remote.room_id) is None
    # A DM room: her bot's, with the account's ghost (the primary server's).
    command(client, f"[dm {nip19.npub_encode(stranger.pubkey)}", sender=ALICE_COM)
    dm_room = run(client, client.app.state.repository.get_dm_room, alice.id, stranger.pubkey)
    assert dm_room and _creator(homeserver, dm_room) == COM_BOT
    assert run(client, client.app.state.room_bots.get, dm_room) == COM_BOT
    assert (dm_room, stranger_ghost(client, stranger)) in homeserver.joined
    # A user of the primary server name: the bot, as before.
    q = create_id_for(client, "@q:example.org")
    q_rooms = run(client, client.app.state.repository.get_user_rooms, "@q:example.org")
    for room in (q.profile_room_id, q_rooms.space_room_id):
        assert _creator(homeserver, room) == BOT
        assert run(client, client.app.state.room_bots.get, room) is None
    assert not [i for i in homeserver.invited_by if i[0] == q.profile_room_id and i[2] == COM_BOT]


def stranger_ghost(client, stranger):
    from bridge.remote import ghost_user_id

    return ghost_user_id(client.app, stranger.pubkey)


def test_a_domain_users_games_room_is_its_bots(client, homeserver):
    from bridge.games_room import ensure_games_room

    room, made = run(client, ensure_games_room, client.app, ALICE_COM)
    assert made and _creator(homeserver, room) == COM_BOT
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    room, made = run(client, ensure_games_room, client.app, "@q:example.org")
    assert made and _creator(homeserver, room) == BOT
    assert run(client, client.app.state.room_bots.get, room) is None


def test_a_domain_users_replaced_space_is_its_bots(client, homeserver):
    from bridge.spaces import ensure_user_space, replace_user_space

    old = run(client, ensure_user_space, client.app, ALICE_COM)
    new = run(client, replace_user_space, client.app, ALICE_COM)
    assert new != old and _creator(homeserver, new) == COM_BOT
    assert run(client, client.app.state.room_bots.get, new) == COM_BOT
    assert homeserver.state_of(old, "m.room.tombstone")["replacement_room"] == new


def test_a_domain_users_concord_community_is_its_bots(client, homeserver):
    from bridge import concord

    create_id_for(client, ALICE_COM)
    _transact(client, _message("!dm:example.com", ALICE_COM, "[concord create Bunker"))
    [community] = run(client, concord.all_communities, client.app)
    rooms = [community.space, *(community.channels[c]["room"] for c in community.readable())]
    assert len(rooms) == 2
    for room in rooms:
        assert _creator(homeserver, room) == COM_BOT
        assert run(client, client.app.state.room_bots.get, room) == COM_BOT


def test_a_room_that_comes_out_encrypted_is_made_by_the_bot_instead(client, homeserver, monkeypatch):
    from bridge import domain_bots, notifications

    monkeypatch.setattr(notifications, "can_encrypt", lambda config: True)
    homeserver.encrypt_direct_rooms = True
    room = run(client, domain_bots.create_room_as, client.app, COM_BOT, name="DM", invite=[ALICE_COM], is_direct=True)
    assert _creator(homeserver, room) == BOT
    assert run(client, client.app.state.room_bots.get, room) is None
    dropped = homeserver.created[-2]["room_id"]
    assert (dropped, COM_BOT) in homeserver.left and (dropped, ALICE_COM) in homeserver.kicked
    assert run(client, client.app.state.room_bots.get, dropped) is None
    # Without the bot's encryption, or unencrypted, the domain bot's room stays.
    homeserver.encrypt_direct_rooms = False
    room = run(client, domain_bots.create_room_as, client.app, COM_BOT, name="DM", invite=[ALICE_COM], is_direct=True)
    assert _creator(homeserver, room) == COM_BOT and run(client, client.app.state.room_bots.get, room) == COM_BOT


def test_the_bot_invited_into_a_domain_bots_profile_room_does_not_take_it_over(client, homeserver):
    alice = create_id_for(client, ALICE_COM)
    room = alice.profile_room_id
    _transact(client, _invite(room, ALICE_COM, BOT, direct=False))
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    assert set(_by(homeserver, room)) <= {COM_BOT}
    # The bot really joins, as itself, so its invite isn't left pending.
    assert (room, BOT) in homeserver.joined


# Adopting a room from the widget's Create Profile, and [link.


def _widget(client, homeserver, user=ALICE_COM):
    token = f"tok{next(_txn)}"
    homeserver.openid_tokens[token] = user
    server = user.partition(":")[2]
    session = client.post("/widget/api/session", json={"access_token": token, "matrix_server_name": server}).json()
    return {"Authorization": f"Bearer {session['session_id']}"}


def _own_room(homeserver, owner=ALICE_COM, levels=None):
    import asyncio

    from bridge.msc4501 import SOCIAL_PROFILE_USER_ID_STATE_TYPE

    room = asyncio.run(homeserver.create_room(
        as_user_id=owner, power_level_users={owner: 100, **(levels or {})},
        initial_state=[{"type": SOCIAL_PROFILE_USER_ID_STATE_TYPE, "content": {"user_id": owner}}]))
    homeserver.created.pop()
    homeserver._store(room, "m.room.member", {"membership": "join"}, owner, owner)
    return room


def _new_profile(client, headers, room, display_name=None):
    response = client.post("/widget/api/new_profile", headers=headers, json={
        "custom_id": "", "room_id": room, "sync": False, "display_name": display_name, "bio": None,
        "avatar_mxc": None, "banner_mxc": None})
    settle(client)
    return response.json()


def test_the_widget_has_a_domain_user_invite_its_bot(client, homeserver):
    profile = client.get("/widget/api/context", headers=_widget(client, homeserver)).json()["profile"]
    assert profile["link_bot"] == COM_BOT
    profile = client.get("/widget/api/context", headers=_widget(client, homeserver, "@q:example.org")).json()["profile"]
    assert profile["link_bot"] == BOT


def test_a_domain_user_adopts_a_room_with_its_bot(client, homeserver):
    headers = _widget(client, homeserver)
    room = _own_room(homeserver, levels={COM_BOT: 100})
    # The widget invites the domain bot; the invite may come in either side of the request.
    _transact(client, _invite(room, ALICE_COM, direct=False), token=COM_HS_TOKEN)
    answer = _new_profile(client, headers, room)
    assert answer["ok"] is True and "needs_power" not in answer, answer
    [alice] = run(client, client.app.state.repository.list_ids_for_user, ALICE_COM)
    assert alice.profile_room_id == room
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    assert BOT not in homeserver._room(room)["members"] and (room, BOT) not in homeserver.joined
    assert set(_by(homeserver, room)) == {COM_BOT}
    assert any("is now the Profile Room" in c.get("body", "") for c in homeserver.sent_to(room))


def test_a_domain_user_adopting_without_power_names_its_bot(client, homeserver):
    # No invite seen yet either: the room is its bot's from the start.
    headers = _widget(client, homeserver)
    room = _own_room(homeserver)
    answer = _new_profile(client, headers, room, display_name="Alice")
    assert answer["ok"] is True and answer["needs_power"], answer
    assert f"give {COM_BOT} a higher power level" in answer["message"]
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT


def test_a_failed_adoption_forgets_the_room(client, homeserver):
    headers = _widget(client, homeserver)
    room = _own_room(homeserver, owner="@someone:example.com", levels={COM_BOT: 100})
    homeserver._store(room, "m.room.member", {"membership": "join"}, ALICE_COM, ALICE_COM)
    answer = _new_profile(client, headers, room)
    assert answer["ok"] is False and "isn't marked as your profile room" in answer["message"]
    assert (room, COM_BOT) in homeserver.left and COM_BOT not in homeserver._room(room)["members"]
    assert run(client, client.app.state.room_bots.get, room) is None
    assert run(client, client.app.state.repository.get_state, f"domain_bot_room:{room}") is None


def test_link_in_a_domain_bots_room_checks_its_power(client, homeserver):
    alice = create_id_for(client, ALICE_COM)
    room = _own_room(homeserver)
    _transact(client, _invite(room, ALICE_COM, direct=False), token=COM_HS_TOKEN)
    assert run(client, client.app.state.room_bots.get, room) == COM_BOT
    _transact(client, _message(room, ALICE_COM, f"[link {alice.name}"), token=COM_HS_TOKEN)
    assert f"Give {COM_BOT} power level" in homeserver.sent_to(room)[-1]["body"]
    levels = dict(homeserver.state_of(room, "m.room.power_levels"))
    homeserver._store(room, "m.room.power_levels", {**levels, "users": {**levels["users"], COM_BOT: 100}}, ALICE_COM, "")
    _transact(client, _message(room, ALICE_COM, f"[link {alice.name}"), token=COM_HS_TOKEN)
    assert "Make this room the Profile Room" in homeserver.sent_to(room)[-1]["body"]
    assert set(_by(homeserver, room)) == {COM_BOT}


def create_id_for(client, user, name=None):
    from tests.test_federation import create_id

    return create_id(client, user=user, name=name)


def _member(room, user, membership, sender=None):
    return {"type": "m.room.member", "event_id": f"$mem{next(_txn)}", "room_id": room, "sender": sender or user,
            "state_key": user, "content": {"membership": membership}}


def test_a_knock_is_let_in_by_the_knockers_bot(client, homeserver, relay_pool):
    _q, _alice, _raw, remote, _mirrored = _followed_post_for(client, homeserver, relay_pool)
    _transact(client, _member(remote.room_id, ALICE_COM, "knock"))
    assert (remote.room_id, ALICE_COM, COM_BOT) in homeserver.invited_by
    assert run(client, client.app.state.room_bots.get, remote.room_id) is None
    # A Profile Room owner's own knock, too.
    alice = create_id_for(client, ALICE_COM)
    homeserver.invited_by.clear()
    _transact(client, _member(alice.profile_room_id, ALICE_COM, "knock"))
    assert homeserver.invited_by == [(alice.profile_room_id, ALICE_COM, COM_BOT)]


def _followed_post_for(client, homeserver, relay_pool):
    from tests.test_federation import _followed_post

    return _followed_post(client, homeserver, relay_pool)


def test_invites_from_the_bridge_are_accepted_quietly(client, homeserver):
    room = f"!quiet{next(_txn)}:example.org"
    homeserver.room_state[(room, "m.room.encryption")] = {"algorithm": "m.megolm.v1.aes-sha2"}
    for inviter in (BOT, GHOST):
        _transact(client, _invite(room, inviter), token=COM_HS_TOKEN)
    assert homeserver.joined.count((room, COM_BOT)) == 2
    assert run(client, client.app.state.room_bots.get, room) is None
    assert _by(homeserver, room) == [] and homeserver.left == []
    # Its leaving changes nothing either.
    _transact(client, _member(room, COM_BOT, "leave", sender=BOT), token=COM_HS_TOKEN)
    assert run(client, client.app.state.room_bots.get, room) is None and _by(homeserver, room) == []


def test_domain_bots_join_the_backstage_space(repository, homeserver, relay_pool):
    from bridge.backstage_space import (
        ensure_backstage_space,
        join_domain_bots_to_backstage_space,
    )

    config = parse_config(raw_config(bridge={"additional_domains": EXTRA, "backstage_space_enabled": True}))
    with make_client(config, repository, homeserver, relay_pool) as client:
        assert run(client, join_domain_bots_to_backstage_space, client.app) == 1
        space = run(client, ensure_backstage_space, client.app)
        assert (space, COM_BOT, BOT) in homeserver.invited_by and COM_BOT in homeserver._room(space)["members"]
        assert run(client, client.app.state.room_bots.get, space) is None
        # Safe to repeat (the fake keeps no member state: invited again, joined again).
        assert run(client, join_domain_bots_to_backstage_space, client.app) == 1


def test_switching_the_backstage_space_on_joins_the_domain_bots(client, homeserver):
    from dataclasses import replace

    from bridge.backstage_space import ensure_backstage_space
    from bridge.bridge_settings import reapply

    old = client.app.state.config
    new = replace(old, bridge=replace(old.bridge, backstage_space_enabled=True))
    client.app.state.config = new
    run(client, reapply, client.app, old, new)
    settle(client)
    space = run(client, ensure_backstage_space, client.app)
    assert COM_BOT in homeserver._room(space)["members"]


def test_new_rooms_get_the_invite_levels(client, homeserver, relay_pool):
    from dataclasses import replace

    q, _alice, _raw, remote, _mirrored = _followed_post_for(client, homeserver, relay_pool)
    assert homeserver.state_of(q.profile_room_id, "m.room.power_levels")["invite"] == 10
    assert homeserver.state_of(remote.room_id, "m.room.power_levels")["invite"] == 10
    config = client.app.state.config
    client.app.state.config = replace(config, bridge=replace(config.bridge, profile_room_invite_level=25,
                                                             ghost_room_invite_level=40))
    second = create_id_for(client, "@q:example.org", name="qtwo")
    assert second.id != q.id
    created = {c["room_id"]: c for c in homeserver.created}
    assert created[second.profile_room_id]["power_level_invite"] == 25
    from bridge.nostr import nip19
    from tests.test_federation import Stranger, command

    stranger = Stranger()
    command(client, f"[follow {nip19.npub_encode(stranger.pubkey)}")
    other = run(client, client.app.state.repository.get_remote_account, stranger.pubkey)
    assert homeserver.state_of(other.room_id, "m.room.power_levels")["invite"] == 40


def test_invite_level_settings_parse_and_are_live():
    from bridge.bridge_settings import _REGISTRY
    from bridge.config import ConfigError

    parsed = parse_config(raw_config())
    assert parsed.bridge.profile_room_invite_level == 10 and parsed.bridge.ghost_room_invite_level == 10
    for key in ("profile_room_invite_level", "ghost_room_invite_level"):
        assert getattr(parse_config(raw_config(bridge={key: 0})).bridge, key) == 0
        with pytest.raises(ConfigError):
            parse_config(raw_config(bridge={key: 101}))
        setting = _REGISTRY[f"bridge.{key}"]
        assert setting.editable and setting.value_type == "int"


def _set_invite(homeserver, room, level, users=None):
    levels = dict(homeserver.state_of(room, "m.room.power_levels"))
    levels["invite"] = level
    if users:
        levels["users"] = {**levels["users"], **users}
    homeserver._store(room, "m.room.power_levels", levels, BOT, "")


def test_an_existing_rooms_invite_level_is_brought_in_line(client, homeserver, relay_pool):
    from bridge import inviting

    q, _alice, _raw, remote, _mirrored = _followed_post_for(client, homeserver, relay_pool)
    room = q.profile_room_id
    homeserver._room(room)["members"].add(COM_BOT)
    _set_invite(homeserver, room, 0, {COM_BOT: 0})
    # The bridge's own users' member events don't count.
    for who in (BOT, COM_BOT, remote.ghost_user_id):
        _transact(client, _member(room, who, "join"))
    assert homeserver.state_of(room, "m.room.power_levels")["invite"] == 0
    _transact(client, _member(room, "@friend:example.org", "join"))
    levels = homeserver.state_of(room, "m.room.power_levels")
    assert levels["invite"] == 10 and levels["users"][COM_BOT] == 10
    assert levels["users"]["@q:example.org"] == 99 and levels["users"][BOT] == 100
    # Once per room per cooldown.
    _set_invite(homeserver, room, 50)
    _transact(client, _member(room, "@friend:example.org", "leave"))
    assert homeserver.state_of(room, "m.room.power_levels")["invite"] == 50
    client.app.state.invite_level_checked[room] -= inviting.RESYNC_COOLDOWN_SECONDS
    _transact(client, _member(room, "@friend:example.org", "join"))
    assert homeserver.state_of(room, "m.room.power_levels")["invite"] == 10
    # A Remote User Room, with its own setting.
    _set_invite(homeserver, remote.room_id, 0)
    _transact(client, _member(remote.room_id, "@friend:example.org", "join"))
    assert homeserver.state_of(remote.room_id, "m.room.power_levels")["invite"] == 10
    # Any other room is left alone.
    other = _room_by_bot(homeserver, invite_level=0)
    _transact(client, _member(other, "@friend:example.org", "join"))
    assert homeserver.state_of(other, "m.room.power_levels")["invite"] == 0


def test_group_power_levels_keep_a_domain_bots_level(client, homeserver):
    from bridge.groups import Group, _power_levels

    room = _room_by_bot(homeserver)
    _set_invite(homeserver, room, 50, {COM_BOT: 50, "@old:example.org": 50})
    run(client, _power_levels, client.app, Group(relay="wss://groups.example", id="g", room=room))
    users = homeserver.state_of(room, "m.room.power_levels")["users"]
    assert users == {BOT: 100, COM_BOT: 50}


def test_a_linked_profile_rooms_invite_level_is_left_alone(client, homeserver):
    from bridge.inviting import resync_invite_level

    q = create_id_for(client, "@q:example.org")
    room = q.profile_room_id
    _set_invite(homeserver, room, 0)
    # As if the owner had made the room and linked it.
    homeserver._store(room, "m.room.create", {}, "@q:example.org", "")
    assert not run(client, resync_invite_level, client.app, room)
    assert homeserver.state_of(room, "m.room.power_levels")["invite"] == 0


def test_a_shared_notifications_room_is_listed_and_never_replaced() -> None:
    from types import SimpleNamespace

    from bridge.notifications import SharedRoomError, replace_notifications_room
    from bridge.sqlite_repository import SqliteBridgeRepository

    async def run() -> None:
        repository = SqliteBridgeRepository(":memory:")
        await repository.set_user_notifications_room("@a:example.org", "!shared:example.org")
        await repository.set_user_notifications_room("@b:example.com", "!shared:example.org")
        assert await repository.get_notifications_room_owners("!shared:example.org") == [
            "@a:example.org",
            "@b:example.com",
        ]
        app = SimpleNamespace(state=SimpleNamespace(repository=repository, homeserver=None, config=parse_config(raw_config())))
        try:
            await replace_notifications_room(app, "@a:example.org")
        except SharedRoomError:
            pass
        else:
            raise AssertionError("a shared room was replaced")

    asyncio.run(run())


def test_an_old_database_lets_notifications_rooms_be_shared(tmp_path) -> None:
    import sqlite3

    from bridge.sqlite_repository import SqliteBridgeRepository

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE user_rooms (matrix_user_id TEXT PRIMARY KEY, space_room_id TEXT UNIQUE, "
        "notifications_room_id TEXT UNIQUE)"
    )
    conn.execute("INSERT INTO user_rooms VALUES ('@a:example.org', '!space:example.org', '!shared:example.org')")
    conn.commit()
    conn.close()

    async def run() -> None:
        repository = SqliteBridgeRepository(path)
        await repository.set_user_notifications_room("@b:example.com", "!shared:example.org")
        assert await repository.get_notifications_room_owners("!shared:example.org") == [
            "@a:example.org",
            "@b:example.com",
        ]
        rooms = await repository.get_user_rooms("@a:example.org")
        assert rooms.space_room_id == "!space:example.org"

    asyncio.run(run())
