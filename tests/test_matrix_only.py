"""The matrix-only grant tier: into the bridge's rooms like anyone
granted, but no Nostr identity, nothing bridged, no commands but [help."""

from __future__ import annotations

import dataclasses
import itertools

import pytest

from bridge import domain_bots, shadow_ids
from bridge.config import parse_config
from bridge.notifications import ensure_notifications_room
from bridge.shadow_ids import MATRIX_ONLY_REFUSAL, sync_shadow_profiles
from tests.conftest import HS_TOKEN, make_client, raw_config, settle
from tests.test_federation import _followed_post, command, post, run, transact

ADMIN = "@admin:example.org"
ALICE = "@alice:other.org"
BOT = "@nostrbot:example.org"
COM_BOT = "@nostrbot:example.com"
COM_HS_TOKEN = "hs_com_token"
EXTRA = [{"domain": "example.com", "public_base_url": "https://nostr.example.com",
          "as_token": "as_com_token", "hs_token": COM_HS_TOKEN}]
_txn = itertools.count(1)


@pytest.fixture
def config():
    return parse_config(raw_config(bridge={"additional_domains": EXTRA}))


@pytest.fixture
def client(config, repository, homeserver, relay_pool):
    homeserver.profiles[ALICE] = {"displayname": "Alice Elsewhere"}
    with make_client(config, repository, homeserver, relay_pool) as test_client:
        yield test_client


def _bodies(homeserver, room="!dm:example.org"):
    return [c.get("body", "") for c in homeserver.sent_to(room)]


def _ids(client, user=ALICE):
    return run(client, client.app.state.repository.list_ids_for_user, user)


def _grants(client):
    return {(g.rule_type, g.value): (g.tier, g.domain)
            for g in run(client, client.app.state.repository.list_third_party_allows)}


def _grant(client, rule_type, value, tier, domain=None):
    run(client, client.app.state.repository.add_third_party_allow, rule_type, value, tier,
        granted_by=ADMIN, now="2026-01-01T00:00:00Z", domain=domain)
    run(client, shadow_ids.load_grant_domains, client.app)


def _tier(client, user=ALICE, room_id=""):
    return run(client, shadow_ids.resolve_third_party_tier, client.app, user, room_id)


def _react(client, homeserver, room, target, sender=ALICE, key="👍"):
    transact(client, homeserver._store(room, "m.reaction", {"m.relates_to": {
        "rel_type": "m.annotation", "event_id": target, "key": key}}, sender))


def _put(client, token, *events):
    response = client.put(f"/_matrix/app/v1/transactions/mo{next(_txn)}", json={"events": list(events)},
                          headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    settle(client)


def _member(room, user, membership):
    return {"type": "m.room.member", "event_id": f"$mo{next(_txn)}", "room_id": room, "sender": user,
            "state_key": user, "content": {"membership": membership}}


def _confirm(client, homeserver):
    warning = homeserver.messages("!dm:example.org")[-1]
    transact(client, homeserver._store("!dm:example.org", "m.room.message", {
        "msgtype": "m.text", "body": "confirm", "m.relates_to": {"m.in_reply_to": {"event_id": warning["event_id"]}}}, ADMIN))


# Granting it.


def test_command_grants(client, homeserver) -> None:
    command(client, f"[allow mxid {ALICE} matrix-only", sender=ADMIN)
    assert _bodies(homeserver)[-1] == f"Allowed {ALICE} to use this bridge at matrix-only tier."
    command(client, "[allow mxid @bob:other.org matrix-only domain example.com", sender=ADMIN)
    command(client, "[allow homeserver third.org matrix-only", sender=ADMIN)
    assert "EVERY user on third.org use this bridge at matrix-only tier" in _bodies(homeserver)[-1]
    _confirm(client, homeserver)
    assert "Allowed every user on third.org to use this bridge at matrix-only tier." in _bodies(homeserver)[-1]
    command(client, "[allow homeserver fourth.org matrix-only domain example.com", sender=ADMIN)
    _confirm(client, homeserver)
    assert _grants(client) == {
        ("mxid", ALICE): ("matrix-only", None), ("mxid", "@bob:other.org"): ("matrix-only", "example.com"),
        ("homeserver", "third.org"): ("matrix-only", None), ("homeserver", "fourth.org"): ("matrix-only", "example.com"),
    }
    command(client, "[allowed", sender=ADMIN)
    assert f"- {ALICE}: matrix-only" in _bodies(homeserver)[-1]
    command(client, f"[allow mxid {ALICE} nonsense", sender=ADMIN)
    assert _bodies(homeserver)[-1] == '"nonsense" must be "full", "shadow" or "matrix-only".'
    command(client, "[help admin", sender=ADMIN)
    assert "[full|shadow|matrix-only]" in _bodies(homeserver)[-1]


def test_widget_grants(client, homeserver) -> None:
    from tests.test_keys import widget

    call = widget(client, homeserver, user=ADMIN)
    assert call("/widget/api/admin/allow", {"rule_type": "mxid", "value": ALICE, "tier": "matrix-only"}).status_code == 200
    assert call("/widget/api/admin/allow", {"rule_type": "mxid", "value": "@bob:other.org", "tier": "matrix-only",
                                            "domain": "example.com"}).status_code == 200
    assert call("/widget/api/admin/allow", {"rule_type": "homeserver", "value": "third.org", "tier": "matrix-only",
                                            "domain": "example.com"}).status_code == 200
    # A homeserver is confirmed in a room; what the confirm runs takes the tier.
    from bridge.commands import _execute_allow_homeserver

    run(client, _execute_allow_homeserver, client.app, "!dm:example.org", ADMIN,
        {"homeserver": "third.org", "tier": "matrix-only", "domain": "example.com"})
    grants = {(g["rule_type"], g["value"]): (g["tier"], g["domain"]) for g in call("/widget/api/admin/grants").json()["grants"]}
    assert grants == {("mxid", ALICE): ("matrix-only", None), ("mxid", "@bob:other.org"): ("matrix-only", "example.com"),
                      ("homeserver", "third.org"): ("matrix-only", "example.com")}


def _page_source() -> str:
    from pathlib import Path

    from bridge import widget_page

    return Path(widget_page.__file__).read_text()


def test_the_widgets_tier_dropdown_offers_it() -> None:
    assert 'dropdown(["shadow", "full", "matrix-only"], "shadow", null, "Tier")' in _page_source()


# Precedence: the most specific grant wins, as for every tier.


def test_precedence(client, homeserver) -> None:
    room = "!granted:example.org"
    _grant(client, "homeserver", "other.org", "matrix-only")
    _grant(client, "room", room, "shadow")
    assert _tier(client) == "matrix-only" and _tier(client, room_id=room) == "matrix-only"  # homeserver over room
    _grant(client, "mxid", ALICE, "shadow")
    assert _tier(client, room_id=room) == "shadow"  # mxid over homeserver
    _grant(client, "mxid", ALICE, "banned")
    assert _tier(client, room_id=room) is None  # a ban over everything
    _grant(client, "homeserver", "other.org", "full")
    _grant(client, "mxid", ALICE, "matrix-only")
    assert _tier(client, room_id=room) == "matrix-only"  # mxid over a fuller homeserver grant
    # Only a room grant: shadow there.
    assert _tier(client, "@carol:elsewhere.org", room) == "shadow"
    # Matrix-only lets them in, but gives no identity.
    app = client.app
    assert run(client, shadow_ids.may_use_bridge, app, ALICE)
    assert not run(client, shadow_ids.may_use_identity, app, ALICE)
    assert not run(client, shadow_ids.may_have_shadow, app, ALICE, room)
    assert run(client, shadow_ids.may_have_shadow, app, "@carol:elsewhere.org", room)


def test_a_matrix_only_grant_outranks_a_room_grant(client, homeserver, relay_pool) -> None:
    _q, _alice, _raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    command(client, "[allow room", sender=ADMIN, room=remote.room_id)
    command(client, f"[allow mxid {ALICE} matrix-only", sender=ADMIN)
    before = len(relay_pool.published)
    _react(client, homeserver, remote.room_id, mirrored["event_id"])
    assert len(relay_pool.published) == before and _ids(client) == []


# Getting into rooms.


def test_knocks_are_accepted(client, homeserver, relay_pool) -> None:
    _q, _alice, _raw, remote, _mirrored = _followed_post(client, homeserver, relay_pool)
    _put(client, HS_TOKEN, _member(remote.room_id, ALICE, "knock"))
    assert not [i for i in homeserver.invited_by if i[1] == ALICE]  # no grant: not let in
    _grant(client, "mxid", ALICE, "matrix-only")
    _put(client, HS_TOKEN, _member(remote.room_id, ALICE, "knock"))
    assert (remote.room_id, ALICE, remote.ghost_user_id) in homeserver.invited_by
    # With a grant on the additional domain, its bot invites them.
    _grant(client, "mxid", "@bob:other.org", "matrix-only", domain="example.com")
    _put(client, HS_TOKEN, _member(remote.room_id, "@bob:other.org", "knock"))
    assert (remote.room_id, "@bob:other.org", COM_BOT) in homeserver.invited_by
    assert _ids(client) == [] and _ids(client, "@bob:other.org") == []


def test_the_domain_bot_invites_but_does_not_greet_or_make_notifications_rooms(client, homeserver) -> None:
    _grant(client, "mxid", ALICE, "matrix-only", domain="example.com")
    assert run(client, domain_bots.bot_for_granted_user, client.app, ALICE) == COM_BOT
    from bridge.inviting import inviter_for

    assert run(client, inviter_for, client.app, BOT, ALICE) == COM_BOT
    for room, bot, token in (("!m1:other.org", COM_BOT, COM_HS_TOKEN), ("!m2:other.org", BOT, HS_TOKEN)):
        _put(client, token, {"type": "m.room.member", "event_id": f"$i{next(_txn)}", "room_id": room, "sender": ALICE,
                             "state_key": bot, "content": {"membership": "invite", "is_direct": True}})
        assert (room, bot) in homeserver.joined
        assert not any("create profile" in b for b in _bodies(homeserver, room))
    assert run(client, ensure_notifications_room, client.app, ALICE) is None
    assert run(client, client.app.state.repository.get_user_rooms, ALICE).notifications_room_id is None


# Nothing bridged.


def test_no_shadow_id_and_nothing_bridged(client, homeserver, relay_pool) -> None:
    _q, alice_npub, _raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    command(client, f"[allow mxid {ALICE} matrix-only", sender=ADMIN)
    before = len(relay_pool.published)
    command(client, f"[follow {alice_npub.pubkey}", sender=ALICE)
    assert _bodies(homeserver)[-1] == MATRIX_ONLY_REFUSAL
    _react(client, homeserver, remote.room_id, mirrored["event_id"])
    post(client, homeserver, remote.room_id, {"msgtype": "m.text", "body": "hi alice",
                                              "m.relates_to": {"m.in_reply_to": {"event_id": mirrored["event_id"]}}},
         sender=ALICE)
    assert len(relay_pool.published) == before and _ids(client) == []
    assert not any("I've created the Nostr identity" in b for b in _bodies(homeserver, remote.room_id))


def test_an_id_from_an_earlier_tier_is_kept_unused(client, homeserver, relay_pool) -> None:
    _q, alice_npub, _raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    command(client, f"[allow mxid {ALICE} shadow", sender=ADMIN)
    command(client, f"[follow {alice_npub.pubkey}", sender=ALICE)
    [shadow] = _ids(client)
    settle(client)
    command(client, f"[allow mxid {ALICE} matrix-only", sender=ADMIN)
    before = len(relay_pool.published)
    _react(client, homeserver, remote.room_id, mirrored["event_id"], key="🔥")
    post(client, homeserver, remote.room_id, {"msgtype": "m.text", "body": "hi alice",
                                              "m.relates_to": {"m.in_reply_to": {"event_id": mirrored["event_id"]}}},
         sender=ALICE)
    homeserver.profiles[ALICE] = {"displayname": "Renamed"}
    run(client, sync_shadow_profiles, client.app)
    # Leaving the account's room doesn't unfollow either.
    _put(client, HS_TOKEN, _member(remote.room_id, ALICE, "leave"))
    settle(client)
    assert [e for e, _ in relay_pool.published[before:] if e.pubkey == shadow.pubkey] == []
    assert _ids(client) == [shadow]  # nothing deleted
    # [delete profile stays theirs to run, and [help lists it.
    command(client, "[help all", sender=ALICE)
    assert "[delete profile" in _bodies(homeserver)[-1]
    command(client, "[delete profile", sender=ALICE)
    assert _bodies(homeserver)[-1] != MATRIX_ONLY_REFUSAL


# Commands and help.


def test_commands_are_refused_but_help(client, homeserver) -> None:
    _grant(client, "homeserver", "other.org", "matrix-only")
    for text in ("[status", "[create profile", "[set", "[follow npub1xyz", "[allowed"):
        command(client, text, sender=ALICE)
        assert _bodies(homeserver)[-1] == MATRIX_ONLY_REFUSAL, text
    command(client, "[help all", sender=ALICE)
    listing = _bodies(homeserver)[-1]
    assert "[help" in listing
    for row in ("[follow", "[status", "[create profile", "[set", "[allow", "[delete profile"):
        assert row not in listing, row


# The widget.


def test_the_widget_is_read_only(client, homeserver, monkeypatch) -> None:
    from bridge.widget import _default_profile
    from tests.test_widget_outsiders import INFO, serve

    config = client.app.state.config
    monkeypatch.setattr(client.app.state, "config", dataclasses.replace(
        config, bridge=dataclasses.replace(config.bridge, widget_other_homeservers=True)))
    _grant(client, "mxid", "@u:them.example", "matrix-only")
    serve(monkeypatch, {("them.example", 8448, INFO): (200, "", {"sub": "@u:them.example"})})
    session = client.post("/widget/api/session", json={"access_token": "t", "matrix_server_name": "them.example"}).json()
    assert session["read_only"] is True and session["outsider"] is False
    headers = {"Authorization": f"Bearer {session['session_id']}"}
    assert client.get("/widget/api/context", params={"room_id": ""}, headers=headers).status_code == 200
    for path in ("follow", "unfollow", "create", "switch", "general_settings", "communities/join", "dm"):
        answer = client.post(f"/widget/api/{path}", json={"room_id": "!dm:example.org"}, headers=headers)
        assert answer.status_code == 403 and MATRIX_ONLY_REFUSAL in answer.text, path
    answer = client.post("/widget/api/delete_profile", json={"room_id": "!dm:example.org"}, headers=headers)
    assert MATRIX_ONLY_REFUSAL not in answer.text
    profile = run(client, _default_profile, client.app, "@u:them.example", [])
    assert profile["access"] == "matrix-only" and profile["problem"] == MATRIX_ONLY_REFUSAL
    assert profile["handle"] == "u@them.example"  # no Nostr identity to name
    # A shadow grant's session is not read-only.
    _grant(client, "mxid", "@u:them.example", "shadow")
    assert client.post("/widget/api/session", json={"access_token": "t", "matrix_server_name": "them.example"}).json()["read_only"] is False


def test_the_page_sends_no_actions_when_read_only() -> None:
    page = _page_source()
    assert "readOnly = !!session.read_only" in page
    assert "if (readOnly && opts.method && opts.method !== \"GET\" && !FOR_READ_ONLY.test(path)) throw new Error(READ_ONLY);" in page
    assert MATRIX_ONLY_REFUSAL in page


# A homeserver grant for the bridge's own homeserver means nothing.


def test_own_homeservers_cannot_be_granted(client, homeserver) -> None:
    from tests.test_keys import widget

    for name in ("example.org", "EXAMPLE.COM", "example.org."):
        command(client, f"[allow homeserver {name} matrix-only", sender=ADMIN)
        assert _bodies(homeserver)[-1] == (f"{name.lower()} is this bridge's own homeserver: its users are local "
                                           "and don't need a grant.")
    call = widget(client, homeserver, user=ADMIN)
    call("/widget/api/admin/allow", {"rule_type": "homeserver", "value": "Example.com", "tier": "full"})
    # Nor can a confirm asked for earlier slip one through.
    from bridge.commands import _execute_allow_homeserver

    run(client, _execute_allow_homeserver, client.app, "!dm:example.org", ADMIN, {"homeserver": "example.org", "tier": "full"})
    assert _grants(client) == {}
    command(client, "[allow homeserver other.org", sender=ADMIN)
    assert "EVERY user on other.org" in _bodies(homeserver)[-1]


def test_a_domain_on_another_homeserver_can_still_be_granted() -> None:
    from bridge.commands import _is_own_homeserver

    other = {"domain": "example.net", "public_base_url": "https://nostr.example.net", "same_homeserver": False}
    config = parse_config(raw_config(bridge={"additional_domains": [*EXTRA, other]}))
    assert _is_own_homeserver(config, "example.org") and _is_own_homeserver(config, "Example.Com")
    assert not _is_own_homeserver(config, "example.net")  # its users are third parties, who need grants
