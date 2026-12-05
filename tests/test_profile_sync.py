"""Profile sync (bridge.profile_sync): a Profile Room's name, avatar and
banner following the owner's global Matrix profile, without fighting a
sibling bridge sharing the room."""

from __future__ import annotations

import asyncio
import itertools

import pytest

from bridge import profile_sync
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE
from tests.conftest import HS_TOKEN, settle
from tests.test_create_profile_v2 import BOT, Q, body, global_profile, ids_of, run, widget

AUTH = {"Authorization": f"Bearer {HS_TOKEN}"}
_n = itertools.count(1)
PROFILE_TYPES = ("m.room.name", "m.room.avatar", PROFILE_BANNER_STATE_TYPE)


@pytest.fixture
def delays(monkeypatch):
    """Records the delays profile sync waits, without waiting. A callable
    put in ``during`` runs while it "waits" (a sibling bridge acting)."""
    real_sleep = asyncio.sleep
    seen: list[float] = []
    during: list = []

    async def sleep(seconds, *args, **kwargs):
        if seconds == profile_sync.SYNC_DELAY_SECONDS:
            seen.append(seconds)
            while during:
                during.pop(0)()
            return await real_sleep(0)
        return await real_sleep(seconds, *args, **kwargs)

    monkeypatch.setattr(profile_sync.asyncio, "sleep", sleep)
    return seen, during


def synced_room(client, homeserver):
    global_profile(homeserver)
    assert widget(client, homeserver).post("/widget/api/new_profile", body(sync=True)).json()["ok"] is True
    (nostr_id,) = ids_of(client)
    return nostr_id.profile_room_id


def sends(homeserver, room):
    return {t: len(homeserver.messages(room, t)) for t in PROFILE_TYPES}


def member_change(client, room, *, name="Q Global", avatar="mxc://example.org/gav", before=("Q Global", "mxc://example.org/gav"), user=Q):
    event = {
        "type": "m.room.member", "state_key": user, "sender": user, "room_id": room, "event_id": f"$m{next(_n)}",
        "content": {"membership": "join", "displayname": name, "avatar_url": avatar},
        "unsigned": {"prev_content": {"membership": "join", "displayname": before[0], "avatar_url": before[1]}},
    }
    assert client.put(f"/_matrix/app/v1/transactions/ps{next(_n)}", json={"events": [event]}, headers=AUTH).status_code == 200
    settle(client)


def test_nostr_waits_thirty_seconds() -> None:
    assert profile_sync.SYNC_DELAY_SECONDS == 30
    # The poll fires at that offset past each multiple of the interval.
    assert profile_sync.next_poll_delay(20, 1200 * 5 + 7) == 1200 - 7 + 30
    assert profile_sync.next_poll_delay(20, 1200 * 5) == 1200 + 30


def test_room_already_up_to_date_sends_nothing(client, homeserver) -> None:
    room = synced_room(client, homeserver)
    before = sends(homeserver, room)
    # Forced: every field compared, none differs.
    assert run(client, profile_sync.sync_room, client.app, room, force=True) == []
    # Forgotten last-applied values: still nothing to send.
    run(client, profile_sync.store, client.app, room, {"on": True})
    assert run(client, profile_sync.sync_room, client.app, room) == []
    assert sends(homeserver, room) == before
    assert run(client, profile_sync.load, client.app, room)["display_name"] == "Q Global"


def test_room_nickname_with_unchanged_global_profile_does_nothing(client, homeserver, delays) -> None:
    room = synced_room(client, homeserver)
    before = sends(homeserver, room)
    member_change(client, room, name="Room-only nickname")
    assert delays[0] == [30]  # it waited, then read the global profile
    assert sends(homeserver, room) == before


def test_global_change_is_applied_after_the_delay(client, homeserver, delays) -> None:
    room = synced_room(client, homeserver)
    global_profile(homeserver, name="Q Renamed", avatar=None)  # banner unchanged, avatar removed
    before = sends(homeserver, room)
    member_change(client, room, name="Q Renamed", avatar=None)
    assert delays[0] == [30]
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Renamed"}
    assert homeserver.state_of(room, "m.room.avatar") == {}
    after = sends(homeserver, room)
    assert after["m.room.name"] == before["m.room.name"] + 1
    assert after["m.room.avatar"] == before["m.room.avatar"] + 1
    assert after[PROFILE_BANNER_STATE_TYPE] == before[PROFILE_BANNER_STATE_TYPE]
    record = run(client, profile_sync.load, client.app, room)
    assert record["display_name"] == "Q Renamed" and record["avatar_mxc"] is None


def test_a_sibling_bridge_that_applied_first_wins(client, homeserver, delays) -> None:
    room = synced_room(client, homeserver)
    global_profile(homeserver, name="Q Sibling")
    _, during = delays
    # While this bridge waits its 30 s, a sibling bridge sets the new name.
    during.append(lambda: homeserver._store(room, "m.room.name", {"name": "Q Sibling"}, "@apbot:example.org", ""))
    member_change(client, room, name="Q Sibling")
    names = homeserver.messages(room, "m.room.name")
    assert names[-1]["sender"] == "@apbot:example.org"  # nothing sent after it
    # Recorded as applied all the same, so it isn't retried.
    assert run(client, profile_sync.load, client.app, room)["display_name"] == "Q Sibling"


def test_other_members_and_sync_off_are_ignored(client, homeserver, delays) -> None:
    room = synced_room(client, homeserver)
    global_profile(homeserver, name="Changed")
    member_change(client, room, name="Changed", user="@admin:example.org")
    assert delays[0] == []
    run(client, profile_sync.set_on, client.app, room, False)
    member_change(client, room, name="Changed")
    assert delays[0] == []
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Global"}


def test_poll_catches_a_banner_change(client, homeserver) -> None:
    room = synced_room(client, homeserver)
    other = synced_room_off(client, homeserver)
    global_profile(homeserver, banner="mxc://example.org/newbanner")
    before = sends(homeserver, room)
    run(client, profile_sync.sync_all, client.app)
    assert homeserver.state_of(room, PROFILE_BANNER_STATE_TYPE) == {"url": "mxc://example.org/newbanner"}
    after = sends(homeserver, room)
    assert after[PROFILE_BANNER_STATE_TYPE] == before[PROFILE_BANNER_STATE_TYPE] + 1
    assert after["m.room.name"] == before["m.room.name"] and after["m.room.avatar"] == before["m.room.avatar"]
    assert homeserver.state_of(other, PROFILE_BANNER_STATE_TYPE) != {"url": "mxc://example.org/newbanner"}


def synced_room_off(client, homeserver):
    answer = widget(client, homeserver).post("/widget/api/new_profile", body(custom_id="second")).json()
    assert answer["ok"] is True, answer
    return answer["room_id"]


def test_sync_skips_what_the_owner_may_no_longer_set(client, homeserver) -> None:
    room = synced_room(client, homeserver)
    levels = homeserver.state_of(room, "m.room.power_levels")
    levels["users"][Q] = 0
    levels.setdefault("events", {})["m.room.name"] = 50
    global_profile(homeserver, name="Escalated?")
    run(client, profile_sync.sync_room, client.app, room)
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Global"}


# The command


def command(client, text, room, sender=Q):
    event = {"type": "m.room.message", "event_id": f"$c{next(_n)}", "room_id": room, "sender": sender,
             "content": {"msgtype": "m.text", "body": text}}
    assert client.put(f"/_matrix/app/v1/transactions/pc{next(_n)}", json={"events": [event]}, headers=AUTH).status_code == 200
    settle(client)
    return homeserver_last(client, room)


def homeserver_last(client, room):
    return client.app.state.homeserver.sent_to(room)[-1]["body"]


def test_sync_profile_command(client, homeserver) -> None:
    room = synced_room_off(client, homeserver)
    homeserver._room(room)["members"].update({Q, "@someone:example.org"})
    assert "off" in command(client, "[sync profile", room)
    assert "owner or a bridge admin" in command(client, "[sync profile on", room, sender="@someone:example.org")
    global_profile(homeserver, name="Turned On")
    assert "is on" in command(client, "[sync profile on", room)
    assert homeserver.state_of(room, "m.room.name") == {"name": "Turned On"}
    assert "is on" in command(client, "[sync profile", room)
    assert "is off" in command(client, "[sync profile off", room)
    assert run(client, profile_sync.is_on, client.app, room) is False
    assert "Usage" in command(client, "[sync profile", "!notprofile:example.org")


def test_sync_interval_is_an_admin_setting(client) -> None:
    from bridge.bridge_settings import _REGISTRY

    definitions = _REGISTRY
    setting = definitions["bridge.profile_sync_interval_minutes"]
    assert setting.editable and setting.value_type == "int"
    assert client.app.state.config.bridge.profile_sync_interval_minutes == 20
    assert BOT  # the bot sets the room's state


# Sibling bridges granting each other power (appservice.other_bot_users)

SIBLING = "@apbot:example.org"
GHOST = "@ap_alice:example.org"


@pytest.fixture
def sibling_client(repository, homeserver, relay_pool):
    from bridge.config import parse_config
    from tests.conftest import make_client, raw_config

    config = parse_config(raw_config(appservice={"other_bot_users": [SIBLING],
                                                 "other_bridge_users": [r"@ap_.*:example\.org"]}))
    with make_client(config, repository, homeserver, relay_pool) as client:
        yield client


def sibling_joins(client, homeserver, room, who=SIBLING, *, inviter=Q):
    invite = homeserver._store(room, "m.room.member", {"membership": "invite"}, inviter, who)
    join = {"type": "m.room.member", "state_key": who, "sender": who, "room_id": room, "event_id": f"$j{next(_n)}",
            "content": {"membership": "join"},
            "unsigned": {"replaces_state": invite["event_id"], "prev_content": {"membership": "invite"}}}
    homeserver._store(room, "m.room.member", {"membership": "join"}, who, who)
    assert client.put(f"/_matrix/app/v1/transactions/sj{next(_n)}", json={"events": [join]}, headers=AUTH).status_code == 200
    settle(client)


def level_of(homeserver, room, who):
    return homeserver.state_of(room, "m.room.power_levels")["users"].get(who)


def test_context_lists_sibling_bots(sibling_client, homeserver) -> None:
    assert widget(sibling_client, homeserver).get("/widget/api/context").json()["profile"]["sibling_bots"] == [SIBLING]


def test_sibling_bot_invited_by_the_owner_is_granted_power(sibling_client, homeserver) -> None:
    room = synced_room(sibling_client, homeserver)
    sibling_joins(sibling_client, homeserver, room)
    assert level_of(homeserver, room, SIBLING) == 50  # what the profile's state needs here
    # Already enough: nothing sent again.
    count = len(homeserver.messages(room, "m.room.power_levels"))
    sibling_joins(sibling_client, homeserver, room)
    assert len(homeserver.messages(room, "m.room.power_levels")) == count


def test_no_grant_for_ghosts_other_inviters_or_other_rooms(sibling_client, homeserver) -> None:
    room = synced_room(sibling_client, homeserver)
    sibling_joins(sibling_client, homeserver, room, GHOST)  # matches other_bridge_users only
    assert level_of(homeserver, room, GHOST) is None
    sibling_joins(sibling_client, homeserver, room, inviter="@admin:example.org")  # not the owner
    assert level_of(homeserver, room, SIBLING) is None
    other = own_room_for_grant(homeserver)  # not a Profile Room of this bridge
    sibling_joins(sibling_client, homeserver, other)
    assert level_of(homeserver, other, SIBLING) is None


def own_room_for_grant(homeserver):
    from tests.test_create_profile_v2 import own_room

    return own_room(homeserver, bot_level=100)


def test_grant_is_capped_and_never_lowers(sibling_client, homeserver) -> None:
    room = synced_room(sibling_client, homeserver)
    levels = homeserver.state_of(room, "m.room.power_levels")
    levels.setdefault("events", {})["m.room.name"] = 100  # more than the owner (99) has
    sibling_joins(sibling_client, homeserver, room)
    assert level_of(homeserver, room, SIBLING) == 99
    homeserver.state_of(room, "m.room.power_levels")["events"]["m.room.name"] = 20
    homeserver.state_of(room, "m.room.power_levels")["users"][SIBLING] = 80
    sibling_joins(sibling_client, homeserver, room)
    assert level_of(homeserver, room, SIBLING) == 80  # higher already: left alone


def test_adopting_waits_for_a_sibling_grant(sibling_client, homeserver, monkeypatch) -> None:
    from tests.test_create_profile_v2 import own_room

    global_profile(homeserver)
    room = own_room(homeserver)  # this bot: no power
    homeserver.state_of(room, "m.room.power_levels")["users"][SIBLING] = 100
    homeserver._store(room, "m.room.member", {"membership": "join"}, SIBLING, SIBLING)
    real_sleep = asyncio.sleep
    waited = []

    async def sleep(seconds, *args, **kwargs):
        if seconds == profile_sync.SIBLING_GRANT_POLL_SECONDS:
            waited.append(seconds)
            if len(waited) == 2:  # the sibling bridge grants this bot power
                homeserver.state_of(room, "m.room.power_levels")["users"][BOT] = 50
            return await real_sleep(0)
        return await real_sleep(seconds, *args, **kwargs)

    monkeypatch.setattr(profile_sync.asyncio, "sleep", sleep)
    answer = widget(sibling_client, homeserver).post("/widget/api/new_profile", body(room_id=room, sync=True)).json()
    assert answer["ok"] is True and "needs_power" not in answer, answer
    assert len(waited) == 2
    assert homeserver.state_of(room, "m.room.name") == {"name": "Q Global"}


def test_adopting_without_a_grant_links_and_reports(sibling_client, homeserver, monkeypatch) -> None:
    from tests.test_create_profile_v2 import own_room

    global_profile(homeserver)
    room = own_room(homeserver)
    homeserver.state_of(room, "m.room.power_levels")["users"][SIBLING] = 100
    homeserver._store(room, "m.room.member", {"membership": "join"}, SIBLING, SIBLING)
    monkeypatch.setattr(profile_sync, "SIBLING_GRANT_WAIT_SECONDS", 0)
    answer = widget(sibling_client, homeserver).post("/widget/api/new_profile", body(room_id=room, sync=True)).json()
    assert answer["ok"] is True and set(answer["needs_power"]) == {"m.room.name", "m.room.avatar", PROFILE_BANNER_STATE_TYPE}
    (nostr_id,) = ids_of(sibling_client)
    assert nostr_id.profile_room_id == room


# One grant between sibling bridges sharing a Profile Room: the leader at
# once, any other only as a delayed fallback.

BOT2 = "@nostrbot2:example.org"
CREATOR = "@zbot:example.org"


def bridge_app(homeserver, bot_localpart, others):
    from types import SimpleNamespace

    from bridge.config import parse_config
    from tests.conftest import raw_config

    config = parse_config(raw_config(appservice={"bot_localpart": bot_localpart, "other_bot_users": others}))
    return SimpleNamespace(state=SimpleNamespace(config=config, homeserver=homeserver, background_tasks=set()))


@pytest.fixture
def two_bridges(homeserver, monkeypatch):
    """A Profile Room of Q's run by this bridge (BOT) and a second one
    (BOT2), both at 100, the sibling bot SIBLING just joined on Q's invite.
    The fallback's wait is held until ``settle`` so it can't race the
    leader; power levels sends are recorded with their sender."""
    from tests.test_create_profile_v2 import own_room

    room = own_room(homeserver, bot_level=100)
    homeserver.state_of(room, "m.room.power_levels")["users"][BOT2] = 100
    for who in (BOT, BOT2, SIBLING):
        homeserver._store(room, "m.room.member", {"membership": "join"}, who, who)

    async def owner_of(app, room_id):
        return Q if room_id == room else None

    monkeypatch.setattr(profile_sync, "_owner", owner_of)
    monkeypatch.setattr(profile_sync, "SIBLING_GRANT_FALLBACK_SECONDS", 0)
    real_sleep = asyncio.sleep
    env = type("Env", (), {})()
    env.room, env.sends, env.sleeps, env.released = room, [], [], False

    async def held(seconds, *args, **kwargs):
        if seconds == profile_sync.SIBLING_GRANT_FALLBACK_SECONDS:
            env.sleeps.append(seconds)
            while not env.released:
                await real_sleep(0)
            return None
        return await real_sleep(seconds, *args, **kwargs)

    monkeypatch.setattr(profile_sync.asyncio, "sleep", held)
    send = homeserver.send_state_event

    async def recorded(room_id, event_type, content, *, as_user_id, state_key=""):
        if event_type == "m.room.power_levels":
            env.sends.append(as_user_id)
        return await send(room_id, event_type, content, as_user_id=as_user_id, state_key=state_key)

    monkeypatch.setattr(homeserver, "send_state_event", recorded)
    others = [SIBLING, BOT2, CREATOR]
    env.app = bridge_app(homeserver, "nostrbot", others)
    env.app2 = bridge_app(homeserver, "nostrbot2", [SIBLING, BOT, CREATOR])

    async def settle_fallbacks():
        env.released = True
        while profile_sync._fallbacks:
            await asyncio.gather(*list(profile_sync._fallbacks.values()))
            await real_sleep(0)

    env.settle = settle_fallbacks
    return env


def sibling_join_event(room):
    return {"type": "m.room.member", "state_key": SIBLING, "sender": SIBLING, "room_id": room, "event_id": f"$j{next(_n)}",
            "content": {"membership": "join"},
            "unsigned": {"prev_content": {"membership": "invite"}, "prev_sender": Q}}


def both_see_the_join(env):
    async def go():
        event = sibling_join_event(env.room)
        await asyncio.gather(profile_sync.on_sibling_join(env.app, event), profile_sync.on_sibling_join(env.app2, event))
        immediate = list(env.sends)
        await env.settle()
        return immediate

    return asyncio.run(go())


def test_of_two_bridges_only_the_leader_grants(two_bridges, homeserver) -> None:
    # Same level: the lower MXID ("@nostrbot2" < "@nostrbot:") leads.
    assert both_see_the_join(two_bridges) == [BOT2]
    assert two_bridges.sends == [BOT2]  # the other's fallback found it done
    assert level_of(homeserver, two_bridges.room, SIBLING) == 50


def test_the_higher_level_leads(two_bridges, homeserver) -> None:
    homeserver.state_of(two_bridges.room, "m.room.power_levels")["users"][BOT2] = 90
    assert both_see_the_join(two_bridges) == [BOT]
    assert two_bridges.sends == [BOT]


def test_when_the_leader_does_nothing_the_fallback_grants(two_bridges, homeserver) -> None:
    async def go():
        event = sibling_join_event(two_bridges.room)
        await profile_sync.on_sibling_join(two_bridges.app, event)
        await profile_sync.on_sibling_join(two_bridges.app, event)  # deduplicated
        immediate, pending = list(two_bridges.sends), len(profile_sync._fallbacks)
        await two_bridges.settle()
        return immediate, pending

    assert asyncio.run(go()) == ([], 1)
    assert two_bridges.sleeps == [profile_sync.SIBLING_GRANT_FALLBACK_SECONDS]
    assert two_bridges.sends == [BOT] and level_of(homeserver, two_bridges.room, SIBLING) == 50


def test_a_sibling_bot_not_in_the_room_is_no_candidate(two_bridges, homeserver) -> None:
    homeserver._store(two_bridges.room, "m.room.member", {"membership": "leave"}, BOT2, BOT2)

    async def go():
        await profile_sync.on_sibling_join(two_bridges.app, sibling_join_event(two_bridges.room))
        return list(two_bridges.sends), len(profile_sync._fallbacks)

    assert asyncio.run(go()) == ([BOT], 0)


def test_a_room_v12_creator_leads_whatever_the_levels(two_bridges, homeserver) -> None:
    from bridge.room_links import _state

    room = two_bridges.room
    homeserver._store(room, "m.room.create", {"room_version": "12"}, CREATOR, "")
    homeserver._store(room, "m.room.member", {"membership": "join"}, CREATOR, CREATOR)

    async def go():
        state = await _state(two_bridges.app, room)
        assert profile_sync._grant_leader(state, [BOT, BOT2, CREATOR], SIBLING, Q) == CREATOR
        event = sibling_join_event(room)
        await asyncio.gather(profile_sync.on_sibling_join(two_bridges.app, event),
                             profile_sync.on_sibling_join(two_bridges.app2, event))
        assert two_bridges.sends == [] and len(profile_sync._fallbacks) == 1
        homeserver.state_of(room, "m.room.power_levels")["users"][SIBLING] = 50  # the creator's bridge grants
        await two_bridges.settle()

    asyncio.run(go())
    assert two_bridges.sends == []  # the fallback found it done


def test_a_joiner_with_enough_already_gets_nothing_from_anyone(two_bridges, homeserver) -> None:
    homeserver.state_of(two_bridges.room, "m.room.power_levels")["users"][SIBLING] = 50
    assert both_see_the_join(two_bridges) == []
    assert two_bridges.sends == [] and two_bridges.sleeps == []


def test_the_fallback_fits_in_the_joining_bridges_wait() -> None:
    assert (profile_sync.SIBLING_GRANT_FALLBACK_SECONDS + 2 * profile_sync.SIBLING_GRANT_POLL_SECONDS
            < profile_sync.SIBLING_GRANT_WAIT_SECONDS)
