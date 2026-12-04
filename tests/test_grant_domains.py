"""A grant choosing the domain its users' new IDs go on ([allow ... domain
<d>, bridge.domains.user_domain)."""

from __future__ import annotations

import sqlite3

import pytest

from bridge import domains
from bridge.config import parse_config
from bridge.repository import ThirdPartyAllow
from bridge.sqlite_repository import SqliteBridgeRepository
from tests.conftest import make_client, raw_config
from tests.test_federation import _followed_post, command, run, transact

ADMIN = "@admin:example.org"
ALICE = "@alice:other.org"
EXTRA = [{"domain": "example.com", "public_base_url": "https://nostr.example.com"}]


@pytest.fixture
def config():
    return parse_config(raw_config(bridge={"additional_domains": EXTRA}))


@pytest.fixture
def client(config, repository, homeserver, relay_pool):
    homeserver.profiles[ALICE] = {"displayname": "Alice Other"}
    with make_client(config, repository, homeserver, relay_pool) as test_client:
        yield test_client


def _bodies(homeserver, room="!dm:example.org"):
    return [c.get("body", "") for c in homeserver.sent_to(room)]


def _ids(client, user):
    return run(client, client.app.state.repository.list_ids_for_user, user)


def _grants(client):
    return {(g.rule_type, g.value): g for g in run(client, client.app.state.repository.list_third_party_allows)}


def _confirm(client, homeserver):
    warning = homeserver.messages("!dm:example.org")[-1]
    transact(client, homeserver._store("!dm:example.org", "m.room.message", {
        "msgtype": "m.text", "body": "confirm", "m.relates_to": {"m.in_reply_to": {"event_id": warning["event_id"]}}}, ADMIN))


def _allow(rule_type, value, domain=None, tier="full"):
    return ThirdPartyAllow(rule_type, value, tier, ADMIN, "2026-01-01T00:00:00Z", domain)


def test_precedence(config) -> None:
    domains.set_grant_domains(config, [
        _allow("mxid", ALICE, "example.com"),
        _allow("homeserver", "other.org", "example.org"),
        _allow("homeserver", "third.org", "example.com"),
        _allow("homeserver", "example.com", "example.org"),
        _allow("homeserver", "gone.org", "removed.example"),
        _allow("mxid", "@q:example.org", "example.com"),
        _allow("room", "!r:third.org", "example.com"),
    ])
    assert domains.user_domain(config, ALICE) == "example.com"  # own mxid grant
    assert domains.user_domain(config, "@bob:other.org") == "example.org"  # homeserver grant
    assert domains.user_domain(config, "@bob:third.org") == "example.com"
    assert domains.user_domain(config, "@x:example.com") == "example.com"  # own homeserver's domain wins
    assert domains.user_domain(config, "@bob:gone.org") == "example.org"  # a domain no longer ours
    assert domains.user_domain(config, "@q:example.org") == "example.org"  # local users ignore grants
    assert domains.user_domain(config, "@bob:nowhere.org") == "example.org"
    assert domains.requested(config, "@bob:third.org", "Bob") == "bob@example.com"
    assert domains.requested(config, "@bob:third.org", "bob@example.org") is None
    # An mxid grant naming no domain falls back to the homeserver grant's.
    domains.set_grant_domains(config, [_allow("mxid", "@bob:third.org"), _allow("homeserver", "third.org", "example.com")])
    assert domains.user_domain(config, "@bob:third.org") == "example.com"
    assert domains.user_domain(config, ALICE) == "example.org"  # the map was replaced, not added to
    domains.set_grant_domains(config, [])


def test_allow_with_a_domain(client, homeserver) -> None:
    command(client, f"[allow mxid {ALICE} full domain example.com", sender=ADMIN)
    assert _bodies(homeserver)[-1] == f"Allowed {ALICE} to use this bridge at full tier. Their new Nostr IDs go on example.com."
    assert _grants(client)[("mxid", ALICE)].domain == "example.com"
    assert domains.user_domain(client.app.state.config, ALICE) == "example.com"
    command(client, "[allowed", sender=ADMIN)
    assert f"- {ALICE}: full, new IDs on example.com (by {ADMIN})" in _bodies(homeserver)[-1]
    # Leaving the domain out keeps it; naming another changes it.
    command(client, f"[allow mxid {ALICE} shadow", sender=ADMIN)
    assert _grants(client)[("mxid", ALICE)].domain == "example.com"
    command(client, f"[allow mxid {ALICE} domain EXAMPLE.ORG.", sender=ADMIN)
    assert _grants(client)[("mxid", ALICE)].tier == "shadow" and _grants(client)[("mxid", ALICE)].domain == "example.org"
    assert domains.user_domain(client.app.state.config, ALICE) == "example.org"
    # A ban carries none.
    command(client, f"[allow mxid {ALICE} full domain example.com", sender=ADMIN)
    command(client, f"[disallow mxid {ALICE}", sender=ADMIN)
    assert _grants(client)[("mxid", ALICE)].domain is None
    assert domains.user_domain(client.app.state.config, ALICE) == "example.org"


def test_bad_domain_options_are_refused(client, homeserver) -> None:
    command(client, f"[allow mxid {ALICE} full domain evil.example", sender=ADMIN)
    assert _bodies(homeserver)[-1] == '"evil.example" isn\'t one of this bridge\'s domains (example.org, example.com).'
    command(client, f"[allow mxid {ALICE} domain", sender=ADMIN)
    assert _bodies(homeserver)[-1].startswith("Usage:")
    command(client, f"[allow mxid {ALICE} domain example.com full", sender=ADMIN)
    assert _bodies(homeserver)[-1].startswith("Usage:")
    command(client, "[allow room !r:example.org domain example.com", sender=ADMIN)
    assert _bodies(homeserver)[-1].startswith("A room grant can't choose a domain.")
    assert _grants(client) == {}


def test_a_homeserver_grant_confirm_carries_the_domain(client, homeserver) -> None:
    command(client, "[allow homeserver other.org domain example.com", sender=ADMIN)
    assert "Their new Nostr IDs go on example.com." in _bodies(homeserver)[-1]
    assert _grants(client) == {}
    _confirm(client, homeserver)
    assert _bodies(homeserver)[-1] == ("Allowed every user on other.org to use this bridge at shadow tier. "
                                       "Their new Nostr IDs go on example.com.")
    assert _grants(client)[("homeserver", "other.org")].domain == "example.com"
    config = client.app.state.config
    assert domains.user_domain(config, "@carol:other.org") == "example.com"
    # Their own mxid grant naming a domain beats it.
    command(client, f"[allow mxid {ALICE} full domain example.org", sender=ADMIN)
    assert domains.user_domain(config, ALICE) == "example.org"
    command(client, "[disallow homeserver other.org", sender=ADMIN)
    assert domains.user_domain(config, "@carol:other.org") == "example.org"


def test_a_granted_users_shadow_id_and_profile(client, homeserver, relay_pool) -> None:
    _q, stranger, _raw, _remote, _mirrored = _followed_post(client, homeserver, relay_pool)
    command(client, f"[allow mxid {ALICE} domain example.com", sender=ADMIN)
    command(client, f"[follow {stranger.pubkey}", sender=ALICE)
    [shadow] = _ids(client, ALICE)
    assert shadow.name == "alice_other.org@example.com" and shadow.profile_room_id is None
    # Full access: [create profile upgrades that same ID.
    command(client, f"[allow mxid {ALICE} full", sender=ADMIN)
    command(client, "[create profile", sender=ALICE)
    [full] = _ids(client, ALICE)
    assert full.id == shadow.id and full.name == "alice_other.org@example.com" and full.profile_room_id
    command(client, "[create profile alice2@example.org", sender=ALICE)
    assert _bodies(homeserver)[-1] == "Your Nostr IDs are always @example.com."


def test_a_bare_create_profile_on_the_granted_domain(client, homeserver) -> None:
    command(client, f"[allow mxid {ALICE} full domain example.com", sender=ADMIN)
    command(client, "[create profile", sender=ALICE)
    [alice] = _ids(client, ALICE)
    assert alice.name == "alice_other.org@example.com" and alice.profile_room_id


def test_the_domains_own_users_keep_their_names(client, homeserver) -> None:
    homeserver.profiles["@alice:example.com"] = {"displayname": "Alice Com"}
    command(client, f"[allow mxid {ALICE} full domain example.com", sender=ADMIN)
    # A grantee's default name there carries their homeserver, so it is never
    # the name of the domain's own users; asking for that name is refused.
    command(client, "[create profile alice", sender=ALICE)
    assert _bodies(homeserver)[-1].endswith("alice@example.com is reserved for @alice:example.com.")
    assert _ids(client, ALICE) == []
    command(client, "[create profile", sender=ALICE)
    assert [i.name for i in _ids(client, ALICE)] == ["alice_other.org@example.com"]


def test_existing_ids_stay_where_they_are(client, homeserver) -> None:
    command(client, f"[allow mxid {ALICE} full", sender=ADMIN)
    command(client, "[create profile", sender=ALICE)
    [before] = _ids(client, ALICE)
    assert before.name == "alice_other.org"
    command(client, f"[allow mxid {ALICE} full domain example.com", sender=ADMIN)
    [unchanged] = _ids(client, ALICE)
    assert unchanged == before
    # A new ID goes on the granted domain; the old one is still found by
    # its name and renamed where it is.
    command(client, "[create profile alicia", sender=ALICE)
    assert [i.name for i in _ids(client, ALICE)] == ["alice_other.org", "alicia@example.com"]
    command(client, "[rename alice_other.org alice-o", sender=ALICE)
    assert "alice-o@example.org" in _bodies(homeserver)[-1]
    command(client, "[rename alice_other.org nope@elsewhere.example", sender=ALICE)
    assert _bodies(homeserver)[-1] == "Your Nostr IDs are always @example.org or @example.com."


def test_grant_domains_load_at_startup(config, homeserver, relay_pool) -> None:
    repository = SqliteBridgeRepository(":memory:")
    domains.set_grant_domains(config, [])
    with make_client(config, repository, homeserver, relay_pool) as first:
        run(first, repository.add_third_party_allow, "homeserver", "other.org", "full", granted_by=ADMIN,
            now="2026-01-01T00:00:00Z", domain="example.com")
    domains.set_grant_domains(config, [])  # as a fresh process would start
    with make_client(config, repository, homeserver, relay_pool) as client:
        assert domains.user_domain(client.app.state.config, ALICE) == "example.com"
        # A settings change rebuilds the config; the map comes along.
        from bridge.bridge_settings import refresh

        run(client, refresh, client.app)
        assert domains.user_domain(client.app.state.config, ALICE) == "example.com"


def test_the_widgets_grants_carry_the_domain(client, homeserver) -> None:
    from tests.test_keys import widget

    call = widget(client, homeserver, user=ADMIN)
    assert call("/widget/api/admin/allow", {"rule_type": "mxid", "value": ALICE, "tier": "full",
                                            "domain": "example.com"}).status_code == 200
    grants = call("/widget/api/admin/grants").json()
    assert grants["domains"] == ["example.org", "example.com"]
    assert [(g["value"], g["domain"]) for g in grants["grants"]] == [(ALICE, "example.com")]
    assert domains.user_domain(client.app.state.config, ALICE) == "example.com"
    assert call("/widget/api/admin/allow", {"rule_type": "mxid", "value": ALICE, "domain": "evil.example"}).status_code == 400
    assert call("/widget/api/admin/allow", {"rule_type": "room", "value": "!r:example.org",
                                            "domain": "example.com"}).status_code == 400
    assert call("/widget/api/admin/disallow", {"rule_type": "mxid", "value": ALICE}).status_code == 200
    assert call("/widget/api/admin/grants").json()["grants"][0]["domain"] is None
    assert domains.user_domain(client.app.state.config, ALICE) == "example.org"


def test_sqlite_migration_adds_the_column(tmp_path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE third_party_allowlist (
            rule_type TEXT NOT NULL, value TEXT NOT NULL, tier TEXT NOT NULL,
            granted_by TEXT NOT NULL, granted_at TEXT NOT NULL, PRIMARY KEY (rule_type, value));
        INSERT INTO third_party_allowlist VALUES ('mxid', '@alice:other.org', 'full', '@admin:example.org', 'then');
    """)
    conn.commit()
    conn.close()
    import asyncio

    async def check() -> None:
        repository = SqliteBridgeRepository(path)
        [old] = await repository.list_third_party_allows()
        assert old.domain is None and old.tier == "full"
        await repository.add_third_party_allow("mxid", ALICE, "shadow", granted_by=ADMIN, now="now", domain="example.com")
        await repository.add_third_party_allow("mxid", ALICE, "full", granted_by=ADMIN, now="later")
        [kept] = await repository.list_third_party_allows()
        assert (kept.tier, kept.domain) == ("full", "example.com")
        await repository.set_third_party_ban(ALICE, granted_by=ADMIN, now="last")
        [banned] = await repository.list_third_party_allows()
        assert (banned.tier, banned.domain) == ("banned", None)

    asyncio.run(check())
    # Opening it again (every restart) is harmless.
    SqliteBridgeRepository(path)


def test_postgres_migration_adds_the_column(monkeypatch) -> None:
    from bridge import postgres_repository

    assert 'domain TEXT COLLATE "C",' in postgres_repository.postgres_schema()
    statements: list[str] = []

    class Cursor:
        def execute(self, sql, params=()):
            statements.append(sql)

    class Connection:
        closed = False

        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

    monkeypatch.setattr(postgres_repository.psycopg2, "connect", lambda dsn: Connection())
    postgres_repository.PostgresBridgeRepository("postgresql://example.org/test")
    assert 'ALTER TABLE third_party_allowlist ADD COLUMN IF NOT EXISTS domain TEXT COLLATE "C"' in statements
