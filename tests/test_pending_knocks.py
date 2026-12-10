"""Knocks from before a grant are let in once the grant is made."""

from __future__ import annotations

from tests.conftest import settle
from tests.test_federation import _followed_post, command
from tests.test_matrix_only import (  # noqa: F401 (fixtures)
    ADMIN, ALICE, _bodies, _confirm, client, config,
)


def _knock(homeserver, room, user):
    homeserver._store(room, "m.room.member", {"membership": "knock"}, user, user)


def test_an_mxid_grant_lets_in_their_earlier_knock(client, homeserver, relay_pool) -> None:
    _q, _alice, _raw, remote, _mirrored = _followed_post(client, homeserver, relay_pool)
    _knock(homeserver, remote.room_id, ALICE)
    _knock(homeserver, remote.room_id, "@bob:other.org")
    command(client, f"[allow mxid {ALICE} matrix-only", sender=ADMIN)
    settle(client)
    assert (remote.room_id, ALICE, remote.ghost_user_id) in homeserver.invited_by
    assert not [i for i in homeserver.invited_by if i[1] == "@bob:other.org"]
    bodies = _bodies(homeserver)
    assert bodies[-2] == f"Allowed {ALICE} to use this bridge at matrix-only tier."
    assert bodies[-1] == "Let in 1 knock(s) of theirs from before the grant."


def test_no_follow_up_without_a_waiting_knock(client, homeserver, relay_pool) -> None:
    _followed_post(client, homeserver, relay_pool)
    command(client, f"[allow mxid {ALICE} matrix-only", sender=ADMIN)
    settle(client)
    assert _bodies(homeserver)[-1] == f"Allowed {ALICE} to use this bridge at matrix-only tier."


def test_a_homeserver_grant_lets_in_its_users_earlier_knocks(client, homeserver, relay_pool) -> None:
    _q, _alice, _raw, remote, _mirrored = _followed_post(client, homeserver, relay_pool)
    _knock(homeserver, remote.room_id, "@carol:third.org")
    _knock(homeserver, remote.room_id, "@dave:elsewhere.org")
    command(client, "[allow homeserver third.org matrix-only", sender=ADMIN)
    settle(client)
    assert not [i for i in homeserver.invited_by if i[1] == "@carol:third.org"]  # not before the confirm
    _confirm(client, homeserver)
    settle(client)
    assert (remote.room_id, "@carol:third.org", remote.ghost_user_id) in homeserver.invited_by
    assert not [i for i in homeserver.invited_by if i[1] == "@dave:elsewhere.org"]
    assert _bodies(homeserver)[-1] == "Let in 1 knock(s) from that homeserver from before the grant."


def test_a_grant_from_no_room_still_lets_in_the_knock(client, homeserver, relay_pool) -> None:
    _q, _alice, _raw, remote, _mirrored = _followed_post(client, homeserver, relay_pool)
    _knock(homeserver, remote.room_id, ALICE)
    from bridge.commands import _handle_allow
    from tests.test_federation import run

    run(client, _handle_allow, client.app, "", ADMIN, f"mxid {ALICE} matrix-only")
    settle(client)
    assert (remote.room_id, ALICE, remote.ghost_user_id) in homeserver.invited_by
