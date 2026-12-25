# Installing matrix-appservice-nostr

Setting the bridge up, natively or in Docker. For what the bridge does, see [README.md](README.md).

## Contents

- [Requirements](#requirements)
- [1. DNS and TLS for the relay](#1-dns-and-tls-for-the-relay)
- [2. nginx](#2-nginx)
- [3. Install and configure](#3-install-and-configure)
  - [Using PostgreSQL](#using-postgresql)
- [4. Register the AppService with your homeserver](#4-register-the-appservice-with-your-homeserver)
  - [An additional domain's own bot](#an-additional-domains-own-bot)
  - [Bot encryption](#bot-encryption)
- [5. Run the bridge](#5-run-the-bridge)
- [6. Verify](#6-verify)
- [Letting apps find the bridge](#letting-apps-find-the-bridge)
- [Things to know before going live](#things-to-know-before-going-live)

## Requirements

- A Matrix homeserver that supports Application Services. Any spec-compliant one works (Synapse, Dendrite, conduwuit/continuwuity, ...): the bridge uses only the Client-Server and Application Service APIs. Synapse's Admin API is used only if you turn on `bridge.use_synapse_admin_api`, to count Synapse server admins as bridge admins; otherwise list admins in `bridge.admins`.
- A **handle domain** (`bridge.domain`) whose web server you control: handles are `name@<domain>`, and that domain must answer `/.well-known/nostr.json` by proxying it to the bridge. This is often the homeserver's own domain.
- A **relay hostname** (`nostr.relay_url`), e.g. `nostr.example.org`, with its own TLS certificate.
- A reverse proxy (nginx in the examples) in front of the bridge.
- Python 3.12 or newer (developed on 3.14), or Docker.
- `ffmpeg` on the `PATH` (optional, already in the Docker image): a video copied into Matrix gets a thumbnail, size and duration when the post has no preview image of its own. Without it such videos come in without a thumbnail.
- Optionally, PostgreSQL. SQLite works out of the box and is fine for a small server.

## 1. DNS and TLS for the relay

Point the relay hostname (an `A`/`AAAA` record) at the server your reverse proxy runs on, and get a certificate for it, e.g. `certbot certonly --nginx -d nostr.example.org`.

The handle domain needs nothing new beyond a web server you can add a `location` to.

## 2. nginx

`deploy/nginx.conf.example` has both parts:

1. A `location = /.well-known/nostr.json` block for the server that serves your handle domain (`bridge.domain`). It must **proxy**, not redirect: NIP-05 forbids redirects, and clients ignore them.
2. A server block for the relay hostname, which passes everything to the bridge:
   - the relay itself: a WebSocket on `/`, so the `Upgrade`/`Connection` headers must be passed on, with long read and send timeouts (relay connections stay open),
   - its NIP-11 document: `GET /` with `Accept: application/nostr+json`,
   - NIP-86 relay management: `POST /`,
   - published media: `GET`/`HEAD /<sha256>.<ext>`,
   - uploads from users' own Nostr apps: `PUT /upload`, as large as `nostr.max_media_mb`, so `client_max_body_size` must be at least that (`50m` by default),
   - the room widget: `/widget`.

   Don't limit the methods allowed. Pass `X-Forwarded-For`: the relay's rate limits and bans are per client IP, and it believes that header only from `bridge.trusted_proxies` (localhost by default). If nginx runs on another machine or in another container, add its address there. The example also hides `/_matrix/` on the relay host, since only the homeserver needs the AppService API, and reaches it directly.

**Games (optional, `webxdc.enabled`).** Games run on a hostname of their own, `webxdc.sandbox_domain` (`xdc.<your domain>` by default). Give it a DNS record and a certificate (a wildcard certificate for the domain covers it), and proxy it to the bridge exactly like the relay host, passing the `Host` header through: the bridge recognises the sandbox by it, and serves only the game loader there. The example has a server block for it.

Don't add CORS headers yourself, on either host: the bridge sets them, and browsers reject a doubled header.

## 3. Install and configure

**Natively:**

```
./scripts/setup.sh
```

creates a virtualenv, installs the dependencies, and writes `config.yaml` from `config.example.yaml` with fresh random AppService tokens and a fresh `nostr.key_encryption_secret`. Then edit `config.yaml`. At minimum, set:

- `bridge.domain`: the handle domain
- `homeserver.base_url` and `homeserver.server_name`
- `nostr.relay_url`

**Docker:** build the image from the `Dockerfile`, and mount your `config.yaml` at `/config/config.yaml` and a volume at `/data`. In that config, set `storage.data_dir: /data` and `bridge.listen_host: 0.0.0.0`. Generate the secrets yourself:

```
python3 -c "import secrets; print(secrets.token_hex(32))"
```

once each for `hs_token`, `as_token` and `key_encryption_secret`.

### Using PostgreSQL

Create a database and a user for the bridge, for example:

```
sudo -u postgres createuser -P matrix_appservice_nostr
sudo -u postgres createdb -O matrix_appservice_nostr matrix_appservice_nostr
```

Then set `storage.backend: postgresql` and fill in `storage.postgres` (or give a full `dsn`). The bridge creates its tables on first start. `psycopg2` is in `requirements.txt`.

To move an existing SQLite database to Postgres: stop the bridge, run `.venv/bin/python -m bridge.storage migrate config.yaml`, set `backend: postgresql`, and start it again. The SQLite file is only read, so it remains as a backup.

### Back up

**Back up `config.yaml` with the database.** Without `nostr.key_encryption_secret`, the keys in the database can't be decrypted, and every identity they belong to is lost.

## 4. Register the AppService with your homeserver

Generate the registration file:

```
.venv/bin/python -m bridge.appservice config.yaml appservice-registration.yaml
```

Then register it. How depends on the homeserver:

- **Synapse:** add the file's path to `app_service_config_files` in `homeserver.yaml` and restart Synapse.
- **Dendrite:** add it to `app_service_api.config_files` in `dendrite.yaml` and restart Dendrite.
- **conduwuit / continuwuity:** in the admin room, send `!admin appservices register` followed by the file's contents in a code block.
- **Others:** see your homeserver's documentation for registering an Application Service.

The registration's `url` is where the homeserver pushes events: `http://<listen_host>:<listen_port>` by default. If the homeserver can't reach that address (it runs in another container, say), set `bridge.internal_base_url` and generate the file again.

### An additional domain's own bot

A homeserver that serves more than one server name can give an additional domain (`bridge.additional_domains`) a bot of its own, `@nostrbot:example.com` next to `@nostrbot:example.org`. Its users then get the rooms the bridge has for them alone from it: their notifications room, Profile Rooms (new ones, and rooms they adopt: the widget's Create Profile invites this bot), space, DM rooms, Games room and the Concord communities they create. It runs those rooms, and greets and answers them in the chats they start with it. So do users of other homeservers whose grant puts their IDs on that domain (`[allow ... domain example.com`; greeted only at full tier). Ghosts and the rooms everyone shares (Remote User Rooms, groups and communities joined from Nostr) stay with the bridge's bot, but it is the domain's bot that invites its users into them: it joins such a room for that (through the backstage space if that's on) and is given the room's invite level if it needs it. The bot has no encryption device: if the homeserver forces encryption on a room it makes and the bridge's bot can encrypt (`bridge.encryption`), the bridge's bot makes that room instead. Rooms made by the bridge's bot before this stay its own.

With the sibling bridges in the same rooms, list their additional domains' bots too, in `appservice.other_bot_users` and `encrypted_media.bridges`, as they run those domains' users' Profile Rooms.

It takes a second registration, for that bot alone. Make up two new random tokens, put them in the domain's entry as `as_token` and `hs_token`, and register a file like this one next to the first (same `url`, the bridge's own `sender_localpart`):

```yaml
id: nostr-example-com
url: http://127.0.0.1:8092
as_token: <the entry's as_token>
hs_token: <the entry's hs_token>
sender_localpart: nostrbot
rate_limited: false
namespaces:
  users:
    - exclusive: true
      regex: '@nostrbot:example\.com'
  aliases: []
  rooms: []
```

How a registration is placed on one of the homeserver's other server names depends on the homeserver: a key in the registration file such as `synaxis_server_name: example.com`. See its documentation.

The bridge's own registration must then claim only its own server name, or it would also cover the second bot: its regexes become `'@nostr_.*:example\.org'` and `'@nostrbot:example\.org'`. `python -m bridge.appservice` writes them that way once an entry has its tokens, so generate the first file again too, and restart the homeserver.

<a id="bot-encryption"></a>

### Bot encryption

Optional, off by default. With it on, the bot reads and answers commands in encrypted rooms and DMs, and posts encrypted into encrypted rooms it serves (see [CONFIG.md](CONFIG.md#bridge-encryption)). It needs:

1. The Postgres storage backend (`storage.backend: postgresql`).
2. The encryption libraries, in the bridge's virtualenv: `.venv/bin/pip install -r requirements-e2ee.txt` (mautrix with python-olm, which needs libolm). The Docker image doesn't include them.
3. Homeserver support for to-device events and device lists in appservice transactions (MSC2409, MSC3202) and for appservice-created devices (MSC4190). On Synapse, in `homeserver.yaml`:

   ```yaml
   experimental_features:
     msc3202_transaction_extensions: true
     msc2409_to_device_messages_enabled: true
   ```

4. The bridge's settings in `config.yaml`:

   ```yaml
   bridge:
     encryption:
       enabled: true
       pickle_key: "<a long random string, never changed afterwards>"
   ```

5. These keys in the registration file. Generating it again as above adds them once encryption is enabled, or add them by hand:

   ```yaml
   receive_ephemeral: true
   de.sorunome.msc2409.push_ephemeral: true
   org.matrix.msc3202: true
   io.element.msc4190: true
   ```

Restart the homeserver, then the bridge. On its first start the bridge creates the bot's device, uploads its keys and cross-signs it; the device is reused on every later start. An additional domain's own bot gets no device.

## 5. Run the bridge

```
.venv/bin/python main.py
```

or install `deploy/matrix-appservice-nostr.service` to run it under systemd.

On startup the bridge waits for the homeserver, registers its bot user, and creates its own Nostr identity, `_@<domain>`, on first start. It then runs two checks and logs the results:

- **AppService ping:** whether the homeserver can reach the bridge. Homeservers without the ping endpoint (spec v1.7) are skipped.
- **NIP-05 self-check:** whether `https://<domain>/.well-known/nostr.json?name=_` reaches this bridge, with CORS.

## 6. Verify

- `curl -H 'Accept: application/nostr+json' https://nostr.example.org/` returns the relay's NIP-11 document.
- `curl 'https://<domain>/.well-known/nostr.json?name=_'` returns `{"names": {"_": "<hex key>"}, "relays": {...}}`, with `access-control-allow-origin: *` among the headers.
- Start a direct chat with the bot (`@nostrbot:<server_name>`) and say `[status`. It shows whether the handle check passes. Bridge admins also see the outgoing relay connections.

## Letting apps find the bridge

An app that ships this bridge's widget (see `python -m bridge.widget_export`) lets someone without a bridge sign in to one: their own homeserver's, or any address they type. To be found that way, list the bridge in your homeserver's `/.well-known/matrix/client`, which homeservers already serve to apps with CORS open, under `software.haven.bridges`, keyed `nostr`. Your homeserver's users then find it by choosing "Your homeserver", and anyone else by typing your server's address, which finds all three of these bridges:

```json
{
  "m.homeserver": {"base_url": "https://matrix.example.org"},
  "software.haven.bridges": {
    "activitypub": "https://bridge.example.org",
    "atproto": "https://pds.example.org",
    "nostr": "https://nostr.example.org"
  },
  "software.haven.bridge_bots": {
    "activitypub": "@fediverse:example.org",
    "atproto": "@bluesky:example.org",
    "nostr": "@nostr:example.org"
  }
}
```

`software.haven.bridge_bots` names each bridge's bot (its `sender_localpart` on your server name). Apps trust a remote user's handle (`software.haven.verified_connection`, see [`bridge.msc4607_profile_connections`](CONFIG.md#bridge)) only when that bot sent it, so list it here if you turn that setting on. Users of another server name of the same homeserver have the same bots.

Each value is the address the bridge serves `/widget` at: its main one, or in an additional domain's own well-known that domain's `public_base_url`. Typing the bridge's own address also works: the widget checks that `/widget/bundle/manifest.json` there names a Nostr bridge (`"bridge": "nostr"`).

## Things to know before going live

- **Pick `appservice.user_prefix` and `appservice.bot_localpart` now.** Changing them later orphans the existing users and needs a new registration.
- **The handle domain can move later.** Followers follow the key, not the handle, so nobody is lost. But handles under the old domain stop working unless that domain keeps proxying `/.well-known/nostr.json` to the bridge.
- **Encrypted rooms:** the bridge can't bridge encrypted rooms. Start chats with the bot with encryption off, unless [bot encryption](#bot-encryption) is on: then the bot reads and answers commands in encrypted rooms too. Either way `bridge.dm_rooms_as_direct` is off by default, since many clients encrypt direct chats and DM rooms with Nostr accounts can't be encrypted.
- **Admins:** list bridge admins in `bridge.admins`. They can ban from the relay (`[ban`, or NIP-86 tools signed by one of their IDs), and they're told in their notifications rooms when the relay raises its shields against a bot wave.
- **Spam rules:** the defaults let strangers reply to and mention your users freely, within rate limits. To make strangers show proof of work, set `spam.inbound_policy: pow`; to follow other people's block lists, set `nostr.shared_block_lists`. See [CONFIG.md](CONFIG.md).
- **Serving followed accounts' posts** to users' own Nostr apps (`nostr.serve_followed_to_local_clients`) is off by default, because every such read is fetched from the homeserver.
