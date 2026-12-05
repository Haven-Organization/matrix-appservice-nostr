"""The bot's encryption (bridge.e2ee, bridge.encryption): the glue with
fakes (transactions, sending, confirm lookups, invites, config,
registration, settings), and a real olm round trip between two
``E2EE`` instances against an in-process stand-in homeserver."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from bridge import appservice_routes, notifications
from bridge.appservice import build_registration
from bridge.bridge_settings import known_settings
from bridge.config import ConfigError, PostgresSection, parse_config
from bridge.homeserver_client import HomeserverClient
from bridge.server import start_e2ee
from tests.conftest import HS_TOKEN, FakeHomeserver, make_client, raw_config, settle

AUTH = {"Authorization": f"Bearer {HS_TOKEN}"}
BOT = "@nostrbot:example.org"
ALICE = "@q:example.org"
GHOST = "@nostr_aa:example.org"
ENC = "!enc:example.org"
PLAIN = "!plain:example.org"
PG = {"backend": "postgresql", "postgres": {"dsn": "postgresql://u:p@localhost/db"}}
_IDS = itertools.count(1)


class FakeE2EE:
    """Stands in for bridge.e2ee.E2EE: rooms in ``encrypted`` are
    encrypted, ``decrypted`` maps event IDs to what decrypt returns."""

    bot_mxid = BOT

    def __init__(self) -> None:
        self.encrypted = {ENC}
        self.decrypted: dict[str, dict] = {}
        self.transactions: list[dict] = []
        self.asked: list[str] = []

    async def handle_transaction(self, body):
        self.transactions.append(body)

    async def decrypt(self, event):
        self.asked.append(event.get("event_id"))
        return self.decrypted.get(event.get("event_id"))

    async def encrypt_if_needed(self, room_id, event_type, content):
        if room_id not in self.encrypted:
            return event_type, content
        return "m.room.encrypted", {"algorithm": "m.megolm.v1.aes-sha2", "ciphertext": "C:" + content.get("body", "")}

    async def is_encrypted(self, room_id):
        return room_id in self.encrypted

    async def stop(self):
        pass


def _encrypted(event_id: str, *, room: str = ENC, sender: str = ALICE) -> dict:
    return {"type": "m.room.encrypted", "event_id": event_id, "room_id": room, "sender": sender,
            "origin_server_ts": 1_700_000_000_000, "content": {"algorithm": "m.megolm.v1.aes-sha2", "ciphertext": "x"}}


def _clear(event_id: str, body: str, *, room: str = ENC, sender: str = ALICE, decrypted: bool = True,
           **content) -> dict:
    """A plaintext message: as ``decrypt`` returns it, or with
    ``decrypted=False`` as a transaction carries it."""
    event = {"type": "m.room.message", "event_id": event_id, "room_id": room, "sender": sender,
             "origin_server_ts": 1_700_000_000_000, "content": {"msgtype": "m.text", "body": body, **content}}
    return {**event, "decrypted": True} if decrypted else event


def _put(client, *events, **extra):
    body = {"events": list(events), **extra}
    response = client.put(f"/_matrix/app/v1/transactions/t{next(_IDS)}", json=body, headers=AUTH)
    assert response.status_code == 200
    settle(client)


def _bot_messages(hs: FakeHomeserver, room: str) -> list[dict]:
    return [content for room_id, content, sender in hs.sent if room_id == room and sender == BOT]


# transactions


def test_encrypted_command_is_answered(config, repository, relay_pool) -> None:
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        fake = FakeE2EE()
        client.app.state.e2ee = fake
        fake.decrypted["$c1"] = _clear("$c1", "[help")
        _put(client, _encrypted("$c1"), **{"de.sorunome.msc2409.to_device": [{"type": "m.room_key"}]})
        assert fake.transactions and fake.transactions[0]["de.sorunome.msc2409.to_device"] == [{"type": "m.room_key"}]
        assert fake.asked == ["$c1"]
        assert _bot_messages(hs, ENC), "the decrypted command got no answer"


def test_encrypted_command_in_a_thread_is_answered_there(config, repository, relay_pool) -> None:
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        fake = FakeE2EE()
        client.app.state.e2ee = fake
        fake.decrypted["$t1"] = _clear("$t1", "[help", **{"m.relates_to": {"rel_type": "m.thread", "event_id": "$root"}})
        _put(client, _encrypted("$t1"))
        [answer, *_] = _bot_messages(hs, ENC)
        assert answer["m.relates_to"]["event_id"] == "$root"


def test_decrypted_messages_are_never_published(config, repository, relay_pool) -> None:
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        _put(client, _clear("$cp", "[create profile", room="!room:example.org", decrypted=False))
        [q] = client.portal.call(repository.list_ids_for_user, ALICE)
        profile_room = q.profile_room_id
        published = len(relay_pool.of_kind(1))
        fake = FakeE2EE()
        client.app.state.e2ee = fake
        fake.decrypted["$p1"] = _clear("$p1", "hello from an encrypted room", room=profile_room)
        _put(client, _encrypted("$p1", room=profile_room))
        assert len(relay_pool.of_kind(1)) == published
        # A plaintext post in the same room still goes out.
        _put(client, _clear("$p2", "hello in the clear", room=profile_room, decrypted=False))
        assert len(relay_pool.of_kind(1)) == published + 1


def test_undecryptable_and_own_events_take_the_old_path(config, repository, relay_pool) -> None:
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        fake = FakeE2EE()
        client.app.state.e2ee = fake
        fake.decrypted["$own"] = _clear("$own", "[help", sender=BOT)
        _put(client, _encrypted("$nokey"), _encrypted("$own", sender=BOT))
        assert fake.asked == ["$nokey"]  # the bot's own echo is never decrypted
        assert _bot_messages(hs, ENC) == []


def test_a_pasted_secret_is_still_caught(config, repository, relay_pool) -> None:
    from bridge.nostr import nip19

    nsec = nip19.nsec_encode(bytes(range(1, 33)))
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        fake = FakeE2EE()
        client.app.state.e2ee = fake
        fake.decrypted["$s1"] = _clear("$s1", f"my key {nsec}")
        _put(client, _encrypted("$s1"))
        assert (ENC, "$s1", BOT) in hs.redactions
        assert not relay_pool.published


def test_late_decrypted_command_is_answered(config, repository, relay_pool) -> None:
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        client.portal.call(appservice_routes.dispatch_late_decrypted, client.app, _clear("$late", "[help"))
        settle(client)
        assert _bot_messages(hs, ENC)


def test_encryption_off_leaves_encrypted_events_alone(config, repository, relay_pool) -> None:
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        assert client.app.state.e2ee is None
        assert getattr(hs, "e2ee", None) is None
        _put(client, _encrypted("$off"))
        assert hs.sent == []


def test_encrypted_confirm_reply_runs_the_action(config, repository, relay_pool) -> None:
    from bridge import confirm

    ran = []

    async def executor(app, room_id, sender, args):
        ran.append((room_id, sender, args))

    confirm.register("test_e2ee_action", executor)
    hs = FakeHomeserver()
    with make_client(config, repository, hs, relay_pool) as client:
        fake = FakeE2EE()
        client.app.state.e2ee = fake
        # The bot's question, as the fake stores it (plaintext): the real
        # client decrypts it on the way back (get_event(decrypt=True), below).
        warning = client.portal.call(lambda: confirm.ask(
            client.app, ENC, action="test_e2ee_action", user=ALICE, args={"n": 1}, plain="Go?", rich="Go?"))
        fake.decrypted["$yes"] = _clear("$yes", "confirm", **{"m.relates_to": {"m.in_reply_to": {"event_id": warning}}})
        _put(client, _encrypted("$yes"))
        assert ran == [(ENC, ALICE, {"n": 1})]


# invites


def _invite(room: str) -> dict:
    return {"type": "m.room.member", "event_id": f"$i{next(_IDS)}", "room_id": room, "sender": ALICE,
            "state_key": BOT, "content": {"membership": "invite", "is_direct": True}}


def test_invite_to_an_encrypted_room(config, repository, relay_pool) -> None:
    hs = FakeHomeserver()
    hs.room_state[(ENC, "m.room.encryption")] = {"algorithm": "m.megolm.v1.aes-sha2"}
    with make_client(config, repository, hs, relay_pool) as client:
        _put(client, _invite(ENC))
        [warning] = _bot_messages(hs, ENC)
        assert "encrypted" in warning["body"]
        hs.sent.clear()
        client.app.state.e2ee = FakeE2EE()
        _put(client, _invite(ENC))
        [greeting] = _bot_messages(hs, ENC)
        assert "encrypted" not in greeting["body"] and "create profile" in greeting["body"]


# the homeserver client


def _client(handler) -> HomeserverClient:
    homeserver = HomeserverClient("http://hs.invalid", as_token="AS")
    homeserver._client = httpx.AsyncClient(base_url="http://hs.invalid", transport=httpx.MockTransport(handler))
    return homeserver


async def test_bot_sends_are_encrypted_only_in_encrypted_rooms() -> None:
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        sent.append((path.split("/send/")[1].split("/")[0], json.loads(request.content), request.url.params.get("user_id")))
        return httpx.Response(200, json={"event_id": "$s"})

    homeserver = _client(handler)
    await homeserver.send_message_event(ENC, {"msgtype": "m.notice", "body": "off"}, as_user_id=BOT)
    assert sent[-1][0] == "m.room.message" and sent[-1][1]["body"] == "off"

    fake = FakeE2EE()
    homeserver.e2ee = fake
    await homeserver.send_message_event(ENC, {"msgtype": "m.notice", "body": "hi"}, as_user_id=BOT)
    assert sent[-1][0] == "m.room.encrypted" and sent[-1][1]["ciphertext"] == "C:hi" and sent[-1][2] == BOT
    await homeserver.send_message_event(PLAIN, {"msgtype": "m.notice", "body": "p"}, as_user_id=BOT)
    assert sent[-1][0] == "m.room.message" and sent[-1][1]["body"] == "p"
    await homeserver.send_message_event(ENC, {"msgtype": "m.text", "body": "g"}, as_user_id=GHOST)
    assert sent[-1][0] == "m.room.message" and sent[-1][2] == GHOST

    # A domain's own bot acting for the bot in its room has no device.
    async def room_bot(room_id):
        return "@nostrbot:example.com" if room_id == "!dom:example.org" else None

    homeserver.use_domain_bots(BOT, {"@nostrbot:example.com": "AS2"}, room_bot)
    fake.encrypted.add("!dom:example.org")
    await homeserver.send_message_event("!dom:example.org", {"msgtype": "m.notice", "body": "d"}, as_user_id=BOT)
    assert sent[-1][0] == "m.room.message" and sent[-1][2] == "@nostrbot:example.com"

    async def broken(*args):
        raise RuntimeError("olm exploded")

    fake.encrypt_if_needed = broken
    await homeserver.send_message_event(ENC, {"msgtype": "m.notice", "body": "fallback"}, as_user_id=BOT)
    assert sent[-1][0] == "m.room.message" and sent[-1][1]["body"] == "fallback"


async def test_get_event_decrypts_only_when_asked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"type": "m.room.encrypted", "event_id": "$w", "sender": BOT, "content": {}})

    homeserver = _client(handler)
    fake = FakeE2EE()
    fake.decrypted["$w"] = _clear("$w", "Go?", sender=BOT)
    assert (await homeserver.get_event(ENC, "$w", as_user_id=BOT, decrypt=True))["type"] == "m.room.encrypted"
    homeserver.e2ee = fake
    assert (await homeserver.get_event(ENC, "$w", as_user_id=BOT))["type"] == "m.room.encrypted"
    assert (await homeserver.get_event(ENC, "$w", as_user_id=GHOST, decrypt=True))["type"] == "m.room.encrypted"
    assert (await homeserver.get_event(ENC, "$w", as_user_id=BOT, decrypt=True))["content"]["body"] == "Go?"


# config, registration, settings


def test_encryption_is_off_by_default(config) -> None:
    assert config.bridge.encryption.enabled is False and config.bridge.encryption.pickle_key is None
    assert notifications.can_encrypt(config) is False
    registration = build_registration(config)
    assert not {"receive_ephemeral", "de.sorunome.msc2409.push_ephemeral", "org.matrix.msc3202",
                "io.element.msc4190"} & registration.keys()


def test_sqlite_with_encryption_is_refused() -> None:
    with pytest.raises(ConfigError, match="Postgres"):
        parse_config(raw_config(bridge={"encryption": {"enabled": True, "pickle_key": "k"}}))


def test_missing_pickle_key_is_refused() -> None:
    with pytest.raises(ConfigError, match="pickle_key"):
        parse_config(raw_config(bridge={"encryption": {"enabled": True}}, storage=PG))
    with pytest.raises(ConfigError, match="true or false"):
        parse_config(raw_config(bridge={"encryption": {"enabled": "yes", "pickle_key": "k"}}, storage=PG))


def test_encryption_on() -> None:
    config = parse_config(raw_config(
        bridge={"encryption": {"enabled": True, "pickle_key": "secret-pickle", "device_display_name": "Nostr bot"}},
        storage=PG,
    ))
    assert config.bridge.encryption.enabled and config.bridge.encryption.device_display_name == "Nostr bot"
    assert "secret-pickle" not in repr(config)
    assert notifications.can_encrypt(config) is True
    registration = build_registration(config)
    for key in ("receive_ephemeral", "de.sorunome.msc2409.push_ephemeral", "org.matrix.msc3202", "io.element.msc4190"):
        assert registration[key] is True


def test_encryption_settings_are_listed_config_only() -> None:
    by_key = {d.key: d for d in known_settings()}
    enabled, pickle_key, name = (by_key[f"bridge.encryption.{k}"] for k in ("enabled", "pickle_key", "device_display_name"))
    assert not enabled.editable and not enabled.sensitive
    assert not pickle_key.editable and pickle_key.sensitive
    assert not name.editable


def test_postgres_url_for_the_crypto_store() -> None:
    assert PostgresSection().url_dsn() == "postgresql://matrix_appservice_nostr@localhost:5432/matrix_appservice_nostr"
    assert PostgresSection(dsn="postgresql://u@db.example.org/n").url_dsn() == "postgresql://u@db.example.org/n"
    assert PostgresSection(password="p@ss w", host="/run/postgresql").url_dsn() == (
        "postgresql://matrix_appservice_nostr:p%40ss%20w@/matrix_appservice_nostr?host=%2Frun%2Fpostgresql&port=5432"
    )
    pytest.importorskip("psycopg2")
    assert PostgresSection(dsn="host=db.example.org port=5433 dbname=n user=u password='a b' sslmode=require").url_dsn() == (
        "postgresql://u:a%20b@db.example.org:5433/n?sslmode=require"
    )


def test_encryption_off_never_imports_mautrix() -> None:
    code = (
        "import sys, asyncio\n"
        "import bridge.server, bridge.appservice_routes, bridge.homeserver_client, bridge.notifications, bridge.confirm\n"
        "from tests.conftest import raw_config\n"
        "from bridge.config import parse_config\n"
        "from types import SimpleNamespace\n"
        "app = SimpleNamespace(state=SimpleNamespace(homeserver=None))\n"
        "assert asyncio.run(bridge.server.start_e2ee(app, parse_config(raw_config()))) is None\n"
        "print('mautrix' in sys.modules, 'bridge.e2ee' in sys.modules)\n"
    )
    root = Path(__file__).resolve().parent.parent
    out = subprocess.run([sys.executable, "-W", "ignore", "-c", code], capture_output=True, text=True, cwd=root)
    assert out.stdout.strip() == "False False", out.stderr[-2000:]


async def test_failure_to_start_logs_an_error_and_runs_without(monkeypatch, caplog) -> None:
    pytest.importorskip("mautrix")
    from types import SimpleNamespace

    from bridge import e2ee

    async def refuse(self):
        raise e2ee.E2EEError("no MSC4190 here")

    stopped = []

    async def stop(self):
        stopped.append(True)

    monkeypatch.setattr(e2ee.E2EE, "start", refuse)
    monkeypatch.setattr(e2ee.E2EE, "stop", stop)
    config = parse_config(raw_config(bridge={"encryption": {"enabled": True, "pickle_key": "k"}}, storage=PG))
    homeserver = SimpleNamespace()
    app = SimpleNamespace(state=SimpleNamespace(homeserver=homeserver))
    with caplog.at_level(logging.ERROR):
        assert await start_e2ee(app, config) is None
    assert stopped and not hasattr(homeserver, "e2ee")
    assert any(r.levelno == logging.ERROR and "running without it" in r.getMessage() for r in caplog.records)


# real olm


class _FakeMatrix:
    """Just enough of the Client-Server API for two olm devices."""

    def __init__(self) -> None:
        self.devices: dict[str, dict] = {}
        self.otks: dict[tuple, dict] = {}
        self.inbox: dict[tuple, list] = {}
        self.cross: dict[str, dict] = {}
        self.uploads: dict[tuple, int] = {}
        self.account_data: dict[str, dict] = {}
        self.log: list[tuple] = []
        self.encrypted = {ENC}
        self.members = {ENC: {BOT: "join", ALICE: "join", GHOST: "join"}, PLAIN: {BOT: "join", ALICE: "join"}}

    async def handle(self, request):
        from aiohttp import web

        path = unquote(request.path)
        body = await request.json() if request.can_read_body else None
        user, device = request.query.get("user_id"), request.query.get("org.matrix.msc3202.device_id")
        self.log.append((request.method, path, user, device))
        p = path.replace("/_matrix/client/v3", "")
        if request.method == "PUT" and p.startswith("/devices/"):
            self.devices.setdefault(user, {}).setdefault(p.split("/")[2], None)
            return web.json_response({})
        if p == "/keys/upload":
            self.uploads[(user, device)] = self.uploads.get((user, device), 0) + 1
            if body.get("device_keys"):
                self.devices.setdefault(user, {})[device] = body["device_keys"]
            self.otks.setdefault((user, device), {}).update(body.get("one_time_keys") or {})
            count = sum(1 for key in self.otks[(user, device)] if key.startswith("signed_curve25519"))
            return web.json_response({"one_time_key_counts": {"signed_curve25519": count}})
        if p == "/keys/query":
            keys = {"master_keys": {}, "self_signing_keys": {}, "user_signing_keys": {}}
            devices = {}
            for queried in body["device_keys"]:
                devices[queried] = {d: k for d, k in self.devices.get(queried, {}).items() if k}
                for usage, value in self.cross.get(queried, {}).items():
                    keys[f"{usage}_keys"][queried] = value
            return web.json_response({"device_keys": devices, "failures": {}, **keys})
        if p == "/keys/claim":
            claimed: dict = {}
            for claimed_user, devices in body["one_time_keys"].items():
                for claimed_device in devices:
                    pool = self.otks.get((claimed_user, claimed_device)) or {}
                    if pool:
                        key_id = next(iter(pool))
                        claimed.setdefault(claimed_user, {})[claimed_device] = {key_id: pool.pop(key_id)}
            return web.json_response({"one_time_keys": claimed, "failures": {}})
        if request.method == "PUT" and p.startswith("/sendToDevice/"):
            event_type = p.split("/")[2]
            for to_user, devices in body["messages"].items():
                for to_device, content in devices.items():
                    self.inbox.setdefault((to_user, to_device), []).append(
                        {"type": event_type, "sender": user, "content": content,
                         "to_user_id": to_user, "to_device_id": to_device})
            return web.json_response({})
        if p == "/keys/device_signing/upload":
            self.cross[user] = {"master": body["master_key"], "self_signing": body["self_signing_key"],
                                "user_signing": body["user_signing_key"]}
            return web.json_response({})
        if p == "/keys/signatures/upload":
            for signed_user, devices in body.items():
                for signed_device, signed in devices.items():
                    keys = self.devices.get(signed_user, {}).get(signed_device)
                    if keys:
                        for signer, signatures in signed.get("signatures", {}).items():
                            keys.setdefault("signatures", {}).setdefault(signer, {}).update(signatures)
            return web.json_response({"failures": {}})
        if "/account_data/" in p:
            if request.method == "PUT":
                self.account_data[p] = body
                return web.json_response({})
            if p in self.account_data:
                return web.json_response(self.account_data[p])
            return web.json_response({"errcode": "M_NOT_FOUND"}, status=404)
        if p.startswith("/rooms/"):
            room = p.split("/")[2]
            if "/state/m.room.encryption" in p:
                if room in self.encrypted:
                    return web.json_response({"algorithm": "m.megolm.v1.aes-sha2"})
                return web.json_response({"errcode": "M_NOT_FOUND", "error": "none"}, status=404)
            if p.endswith("/members"):
                members = self.members.get(room)
                if members is None or members.get(user) != "join":
                    return web.json_response({"errcode": "M_FORBIDDEN", "error": "not in room"}, status=403)
                return web.json_response({"chunk": [
                    {"type": "m.room.member", "room_id": room, "state_key": member, "sender": member,
                     "event_id": f"$m{i}", "origin_server_ts": 1, "content": {"membership": membership}}
                    for i, (member, membership) in enumerate(members.items())]})
        return web.json_response({"errcode": "M_UNRECOGNIZED", "error": path}, status=404)

    def transaction(self, user: str, device: str, events=(), **extra) -> dict:
        return {"events": list(events), "de.sorunome.msc2409.to_device": self.inbox.pop((user, device), []), **extra}


def _stores(mxid: str):
    from mautrix.client.state_store.memory import MemoryStateStore
    from mautrix.crypto.store.memory import MemoryCryptoStore

    class StateStore(MemoryStateStore):
        async def find_shared_rooms(self, user_id):
            return [room for room, members in self.members.items()
                    if user_id in members and await self.is_encrypted(room)]

    class CryptoStore(MemoryCryptoStore):
        # mautrix 0.21.2's memory store can't update a known cross-signing key.
        async def put_cross_signing_key(self, user_id, usage, key):
            current = self._cross_signing_keys.get(user_id, {}).get(usage)
            if current is None:
                return await super().put_cross_signing_key(user_id, usage, key)
            self._cross_signing_keys[user_id][usage] = current._replace(key=key)

    return CryptoStore(mxid, "pickle-" + mxid), StateStore()


async def test_real_olm_round_trip() -> None:
    pytest.importorskip("olm")
    from aiohttp import web

    from bridge.e2ee import DECRYPTED_FLAG, E2EE, E2EEError

    with pytest.raises(E2EEError):
        E2EE(homeserver_url="http://hs", as_token="t", bot_mxid=BOT, server_name="example.org",
             database_dsn="sqlite:///bridge.db", pickle_key="k")

    matrix = _FakeMatrix()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", matrix.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    def make(mxid: str) -> E2EE:
        crypto_store, state_store = _stores(mxid)
        return E2EE(homeserver_url=url, as_token="AS", bot_mxid=mxid, server_name="example.org", database_dsn="",
                    pickle_key="pickle-" + mxid, device_display_name="Test bot", ghost_user_prefix="@nostr_",
                    crypto_store=crypto_store, state_store=state_store)

    bot, alice = make(BOT), make(ALICE)
    try:
        await bot.start()
        await alice.start()
        device = bot.device_id
        assert ("PUT", f"/_matrix/client/v3/devices/{device}", BOT, None) in matrix.log
        assert bot.cross_signed and "master" in matrix.cross[BOT]

        content = {"msgtype": "m.notice", "body": "plain"}
        assert await bot.encrypt_if_needed(PLAIN, "m.room.message", content) == ("m.room.message", content)

        # Alice -> bot: a command.
        event_type, ciphertext = await alice.encrypt_if_needed(ENC, "m.room.message", {"msgtype": "m.text", "body": "[help"})
        assert event_type == "m.room.encrypted"
        event = {"type": event_type, "room_id": ENC, "sender": ALICE, "event_id": "$cmd",
                 "origin_server_ts": 1, "content": ciphertext, "unsigned": {}}
        uploads = matrix.uploads.get((BOT, device), 0)
        await bot.handle_transaction({"events": [], "org.matrix.msc3202.device_one_time_keys_count": {
            BOT: {"OTHERDEVICE": {"signed_curve25519": 0}}, ALICE: {alice.device_id: {"signed_curve25519": 0}}}})
        assert matrix.uploads.get((BOT, device), 0) == uploads  # other devices' counts are ignored
        await bot.handle_transaction(matrix.transaction(BOT, device, [event], **{
            "org.matrix.msc3202.device_one_time_keys_count": {BOT: {device: {"signed_curve25519": 0}}}}))
        assert matrix.uploads.get((BOT, device), 0) > uploads  # its own low count: more keys
        decrypted = await bot.decrypt(event)
        assert decrypted is not None and decrypted["content"]["body"] == "[help" and decrypted[DECRYPTED_FLAG] is True
        assert decrypted["sender"] == ALICE and decrypted["room_id"] == ENC and decrypted["event_id"] == "$cmd"

        # Bot -> Alice: the answer, encrypted; the ghost gets no key.
        event_type, reply = await bot.encrypt_if_needed(ENC, "m.room.message", {"msgtype": "m.notice", "body": "Here"})
        assert event_type == "m.room.encrypted" and "ciphertext" in reply
        assert not any(user == GHOST for user, _ in matrix.inbox)
        await alice.handle_transaction(matrix.transaction(ALICE, alice.device_id))
        back = await alice.decrypt({"type": event_type, "room_id": ENC, "sender": BOT, "event_id": "$reply",
                                    "origin_server_ts": 2, "content": reply, "unsigned": {}})
        assert back is not None and back["content"]["body"] == "Here"
    finally:
        await bot.stop()
        await alice.stop()
        await runner.cleanup()
        await asyncio.sleep(0)
