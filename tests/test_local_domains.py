"""Another server name of the bridge's own homeserver
(``bridge.additional_domains`` with ``same_homeserver``): its users are
local users, exactly like the primary server name's."""

from __future__ import annotations

import pytest

from bridge import domains
from bridge.config import parse_config
from bridge.shadow_ids import default_id_name, is_third_party
from bridge.users import is_local_user, local_servers_text
from tests.conftest import make_client, raw_config
from tests.test_federation import command, run

Q_COM = "@q:example.com"
ALICE = "@alice:other.org"
SAME = [{"domain": "example.com", "public_base_url": "https://nostr.example.com", "same_homeserver": True}]
APART = [{"domain": "example.com", "public_base_url": "https://nostr.example.com"}]


def _config(entries):
    return parse_config(raw_config(bridge={"additional_domains": entries} if entries is not None else {}))


@pytest.fixture
def config():
    return _config(SAME)


@pytest.fixture
def client(config, repository, homeserver, relay_pool):
    homeserver.profiles[Q_COM] = {"displayname": "Q Com"}
    homeserver.profiles[ALICE] = {"displayname": "Alice Other"}
    with make_client(config, repository, homeserver, relay_pool) as test_client:
        yield test_client


def _bodies(homeserver, room="!dm:example.org"):
    return [c.get("body", "") for c in homeserver.sent_to(room)]


def _ids(client, user):
    return run(client, client.app.state.repository.list_ids_for_user, user)


def test_same_homeserver_users_are_local() -> None:
    config = _config(SAME)
    assert not is_third_party(config, Q_COM) and is_local_user(config, Q_COM)
    assert not is_third_party(config, "@q:EXAMPLE.com")
    assert is_third_party(config, ALICE) and not is_local_user(config, ALICE)
    assert default_id_name(config, Q_COM) == "q@example.com"
    assert default_id_name(config, "@q:example.org") == "q"
    assert default_id_name(config, ALICE) == "alice_other.org"
    assert domains.user_domain(config, Q_COM) == "example.com"
    assert local_servers_text(config) == "example.org or example.com"
    # A grant naming a domain never moves a local user's IDs.
    domains.set_grant_domains(config, [type("G", (), {"rule_type": "homeserver", "value": "example.com",
                                                      "domain": "example.org"})()])
    assert domains.granted_domain(config, Q_COM) is None and domains.user_domain(config, Q_COM) == "example.com"
    domains.set_grant_domains(config, [])


def test_without_same_homeserver_they_are_third_parties() -> None:
    config = _config(APART)
    assert is_third_party(config, Q_COM) and not is_local_user(config, Q_COM)
    # Their own domain still gives them their plain username there.
    assert default_id_name(config, Q_COM) == "q@example.com"
    assert local_servers_text(config) == "example.org"
    # With a bot's tokens, same_homeserver defaults to true.
    bot = [{**APART[0], "as_token": "a" * 20, "hs_token": "b" * 20}]
    assert not is_third_party(_config(bot), Q_COM)
    assert is_third_party(_config([{**bot[0], "same_homeserver": False}]), Q_COM)


def test_no_additional_domains_is_unchanged() -> None:
    config = _config(None)
    assert not is_third_party(config, "@q:example.org") and is_local_user(config, "@q:example.org")
    assert is_third_party(config, Q_COM) and is_third_party(config, "@q") and not is_local_user(config, Q_COM)
    assert default_id_name(config, "@q:example.org") == "q"
    assert default_id_name(config, Q_COM) == "q_example.com"
    assert local_servers_text(config) == "example.org"


def test_a_same_homeserver_user_makes_a_profile_without_a_grant(client, homeserver) -> None:
    command(client, "[create profile", sender=Q_COM)
    [nostr_id] = _ids(client, Q_COM)
    assert nostr_id.name == "q@example.com" and nostr_id.profile_room_id
    assert not any("only available to users" in b for b in _bodies(homeserver))
    nip05 = client.get("/.well-known/nostr.json", params={"name": "q"}, headers={"host": "example.com"}).json()
    assert nip05["names"] == {"q": nostr_id.pubkey}
    # Their username on that domain is theirs: nobody else gets it.
    command(client, "[create profile", sender="@x:example.org")
    command(client, "[create profile q@example.com", sender="@x:example.org")
    assert [i.name for i in _ids(client, "@x:example.org")] == ["x"]


def test_a_third_party_still_needs_a_grant(client, homeserver) -> None:
    command(client, "[create profile", sender=ALICE)
    assert _ids(client, ALICE) == []
    assert _bodies(homeserver)[-1] == "Commands are only available to users on example.org or example.com."


def test_widget_session_of_a_same_homeserver_user(client, homeserver) -> None:
    homeserver.openid_tokens["tok"] = Q_COM
    session = client.post("/widget/api/session", json={"access_token": "tok", "matrix_server_name": "example.com"})
    assert session.status_code == 200
    body = session.json()
    assert body["matrix_user_id"] == Q_COM and body["outsider"] is False
    # The homeserver is asked under the name the token was issued for.
    assert homeserver.openid_hosts == ["example.com"]
    headers = {"Authorization": f"Bearer {body['session_id']}"}
    context = client.get("/widget/api/context", headers=headers).json()
    assert context["domain"] == "example.com" and context["profile"]["access"] == "eligible"
    # A token for another server's user isn't accepted as a local one.
    homeserver.openid_tokens["tok2"] = ALICE
    assert client.post("/widget/api/session", json={"access_token": "tok2", "matrix_server_name": "example.com"}).status_code == 403
