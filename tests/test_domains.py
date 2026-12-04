"""IDs on an additional domain (bridge.additional_domains): names separate
per domain, handles, NIP-05 by Host, and the relay and media addresses
an ID's events name."""

from __future__ import annotations

import json

import pytest

from bridge import domains
from bridge.config import parse_config
from bridge.relay_server import relay_info
from tests.conftest import make_client, raw_config, settle
from tests.test_federation import command, run

ADMIN = "@admin:example.org"
ALICE_COM = "@alice:example.com"
EXTRA = [{"domain": "example.com", "public_base_url": "https://nostr.example.com"}]


@pytest.fixture
def config():
    return parse_config(raw_config(bridge={"additional_domains": EXTRA}))


@pytest.fixture
def client(config, repository, homeserver, relay_pool):
    homeserver.profiles[ALICE_COM] = {"displayname": "Alice Com"}
    homeserver.profiles["@alice:example.org"] = {"displayname": "Alice Org"}
    with make_client(config, repository, homeserver, relay_pool) as test_client:
        yield test_client


def _ids(client, user):
    return run(client, client.app.state.repository.list_ids_for_user, user)


def _bodies(homeserver, room="!dm:example.org"):
    return [c.get("body", "") for c in homeserver.sent_to(room)]


def _published(relay_pool, pubkey, kind):
    return [e for e, _ in relay_pool.published if e.kind == kind and e.pubkey == pubkey][-1]


def test_names_and_handles(config):
    assert domains.user_domain(config, "@q:example.org") == "example.org"
    assert domains.user_domain(config, ALICE_COM) == "example.com"
    assert domains.user_domain(config, "@x:matrix.org") == "example.org"
    assert domains.stored(config, "alice", "example.com") == "alice@example.com"
    assert domains.stored(config, "alice", "example.org") == "alice"
    assert domains.handle(config, "alice") == "alice@example.org"
    assert domains.handle(config, "alice@example.com") == "alice@example.com"
    assert domains.requested(config, ALICE_COM, "Alice") == "alice@example.com"
    assert domains.requested(config, ALICE_COM, "alice@example.com") == "alice@example.com"
    assert domains.requested(config, ALICE_COM, "alice@example.org") is None
    assert domains.requested(config, "@q:example.org", "q@example.com") is None
    assert domains.relay_url(config, "alice@example.com") == "wss://nostr.example.com"
    assert domains.relay_url(config, "alice") == "wss://nostr.example.org"
    assert domains.http_base(config, "alice@example.com") == "https://nostr.example.com"
    assert domains.for_host(config, "example.com") == "example.com"
    assert domains.for_host(config, "nostr.example.com") is None
    assert domains.for_host(config, "example.org") == "example.org"


def test_an_id_on_an_additional_domain(client, homeserver, relay_pool):
    command(client, f"[allow mxid {ALICE_COM} full", sender=ADMIN)
    command(client, "[create profile", sender=ALICE_COM)
    [alice] = _ids(client, ALICE_COM)
    assert alice.name == "alice@example.com" and alice.profile_room_id
    settle(client)
    profile = json.loads(_published(relay_pool, alice.pubkey, 0).content)
    assert profile["nip05"] == "alice@example.com"
    assert [list(t) for t in _published(relay_pool, alice.pubkey, 10002).tags][0] == ["r", "wss://nostr.example.com"]
    assert [list(t) for t in _published(relay_pool, alice.pubkey, 10050).tags] == [["relay", "wss://nostr.example.com"]]
    assert [list(t) for t in _published(relay_pool, alice.pubkey, 10063).tags] == [["server", "https://nostr.example.com"]]
    # The widget added to the Profile Room loads from that domain's address.
    widgets = [e["content"]["url"] for (t, _k), e in homeserver.rooms[alice.profile_room_id]["state"].items()
               if t in ("im.vector.modular.widgets", "m.widget")]
    assert widgets and all(url.startswith("https://nostr.example.com/widget?") for url in widgets)
    assert any("alice@example.com" in b for b in _bodies(homeserver))

    # NIP-05: under its own domain only, with its own relay.
    def nip05(host, name="alice"):
        return client.get("/.well-known/nostr.json", params={"name": name}, headers={"host": host}).json()

    assert nip05("example.com") == {"names": {"alice": alice.pubkey}, "relays": {alice.pubkey: ["wss://nostr.example.com"]}}
    assert nip05("example.org")["names"] == {} and nip05("nostr.example.com")["names"] == {}
    assert nip05("example.com", "_")["names"] == {}  # the bot is the primary domain's
    assert nip05("example.org", "_")["names"] != {}


def test_names_are_separate_per_domain(client, homeserver):
    command(client, f"[allow mxid {ALICE_COM} full", sender=ADMIN)
    command(client, "[create profile", sender="@alice:example.org")
    command(client, "[create profile", sender=ALICE_COM)
    [org] = _ids(client, "@alice:example.org")
    [com] = _ids(client, ALICE_COM)
    assert (org.name, com.name) == ("alice", "alice@example.com") and org.pubkey != com.pubkey
    # Nobody takes a name on a domain that isn't theirs.
    command(client, "[create profile bob@example.com", sender="@q:example.org")
    assert "always @example.org" in _bodies(homeserver)[-1]
    command(client, "[create profile alice2@example.org", sender=ALICE_COM)
    assert "always @example.com" in _bodies(homeserver)[-1]
    # A rename stays on the ID's domain.
    command(client, "[rename 1 alicia", sender=ALICE_COM)
    assert "alicia@example.com" in _bodies(homeserver)[-1]


def test_the_relay_names_its_domain(client):
    assert relay_info(client.app, "nostr.example.com")["name"] == "example.com relay"
    assert relay_info(client.app, "nostr.example.org")["name"] == "example.org relay"
    # The relay is served at the additional address too.
    info = client.get("/", headers={"host": "nostr.example.com", "accept": "application/nostr+json"})
    assert info.status_code == 200 and info.json()["name"] == "example.com relay"
