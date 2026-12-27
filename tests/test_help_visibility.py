"""[help lists only what the asker can run: the Admin section for bridge
admins, and for a third party only what their grant lets through."""

from __future__ import annotations

from dataclasses import replace

from tests.test_federation import command

ADMIN = "@admin:example.org"
LOCAL = "@q:example.org"
FULL = "@full:other.org"
SHADOW = "@shadow:other.org"
STRANGER = "@stranger:other.org"

ADMIN_ROWS = ("[allow mxid", "[disallow mxid", "[allowed", "[ban <npub", "[unban", "[bans", "[refresh [npub")
SHADOW_BLOCKED = ("[create profile", "[create room", "[sync profile", "[dm [", "[backfill", "[link <",
                  "[unlink <", "[rename <")


def _help(client, homeserver, sender, argument=""):
    command(client, f"[help{' ' + argument if argument else ''}", sender=sender)
    return homeserver.sent_to("!dm:example.org")[-1]["body"]


def _grant(client):
    command(client, f"[allow mxid {FULL} full", sender=ADMIN)
    command(client, f"[allow mxid {SHADOW} shadow", sender=ADMIN)


def test_admin_sees_everything(client, homeserver) -> None:
    overview = _help(client, homeserver, ADMIN)
    assert "[help admin" in overview and "[help danger" in overview
    admin = _help(client, homeserver, ADMIN, "admin")
    assert all(row in admin for row in ADMIN_ROWS)
    everything = _help(client, homeserver, ADMIN, "all")
    assert all(row in everything for row in SHADOW_BLOCKED)
    assert not any(row in everything for row in ADMIN_ROWS)  # "all" still leaves Admin out


def test_local_user_sees_all_but_admin(client, homeserver) -> None:
    overview = _help(client, homeserver, LOCAL)
    assert "[help admin" not in overview and "bridge admins" not in overview
    for section in ("profile", "general", "advanced", "danger"):
        assert f"[help {section}" in overview
    everything = _help(client, homeserver, LOCAL, "all")
    assert all(row in everything for row in SHADOW_BLOCKED)
    assert not any(row in everything for row in ADMIN_ROWS)
    # Asking for Admin gets the overview, as an unknown section does.
    assert _help(client, homeserver, LOCAL, "admin") == overview == _help(client, homeserver, LOCAL, "nonsense")


def test_full_third_party_sees_what_a_local_user_does(client, homeserver) -> None:
    _grant(client)
    assert _help(client, homeserver, FULL, "all") == _help(client, homeserver, LOCAL, "all")
    assert _help(client, homeserver, FULL) == _help(client, homeserver, LOCAL)
    assert _help(client, homeserver, FULL, "admin") == _help(client, homeserver, FULL)


def test_shadow_third_party_misses_shadow_blocked_commands(client, homeserver) -> None:
    _grant(client)
    everything = _help(client, homeserver, SHADOW, "all")
    assert not any(row in everything for row in SHADOW_BLOCKED + ADMIN_ROWS)
    for row in ("[follow", "[id", "[posters", "[join", "[block", "[delete profile", "[status", "[set"):
        assert row in everything
    profile = _help(client, homeserver, SHADOW, "profile")
    assert "[id" in profile and "[create profile" not in profile
    # The gate agrees: what help hides is refused.
    command(client, "[dm npub1xyz", sender=SHADOW)
    assert "disabled for third-party accounts at shadow tier" in homeserver.sent_to("!dm:example.org")[-1]["body"]


def test_ungranted_third_party_sees_only_what_it_can_run(client, homeserver) -> None:
    overview = _help(client, homeserver, STRANGER)
    assert "[help general" in overview and "[help danger" in overview
    for section in ("profile", "advanced", "admin"):
        assert f"[help {section}" not in overview
    everything = _help(client, homeserver, STRANGER, "all")
    assert "[help" in everything and "[delete profile" in everything
    for row in ("[follow", "[id", "[status", "[link <", "[rename <") + ADMIN_ROWS:
        assert row not in everything
    assert _help(client, homeserver, STRANGER, "advanced") == overview
    # Banned: the same.
    command(client, f"[disallow mxid {FULL}", sender=ADMIN)
    assert _help(client, homeserver, FULL, "all") == everything


def test_third_party_access_off_hides_commands(client, homeserver) -> None:
    _grant(client)
    config = client.app.state.config
    client.app.state.config = replace(config, bridge=replace(config.bridge, third_party_access=False))
    try:
        everything = _help(client, homeserver, FULL, "all")
    finally:
        client.app.state.config = config
    assert "[delete profile" in everything and "[follow" not in everything
