"""Loader for the bridge's ``config.yaml``.

Parses the YAML file described in ``config.example.yaml`` into typed,
validated dataclasses so the rest of the codebase never touches raw dicts.
Every setting is documented in CONFIG.md.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import yaml

from bridge import additional_domains
from bridge.additional_domains import AdditionalDomain
from bridge.defaults import (
    DEFAULT_DISCOVERY_RELAYS,
    DEFAULT_FALLBACK_RELAYS,
    DEFAULT_PUBLISH_RELAYS,
    DEFAULT_SEARCH_RELAYS,
    DEFAULT_SKIP_RELAYS,
    DEFAULT_WEB_VIEWER_URL,
)

DEFAULT_CONFIG_PATH = "config.yaml"
CONFIG_PATH_ENV_VAR = "BRIDGE_CONFIG"

# Smallest secret accepted for encrypting keys at rest (see bridge.key_vault).
_MIN_KEY_SECRET_LENGTH = 32


class ConfigError(Exception):
    """Raised when ``config.yaml`` is missing required fields or malformed."""


@dataclass(frozen=True)
class EncryptionSection:
    """The bot's end-to-end encryption (``bridge.e2ee``): lets it read and
    answer commands in encrypted rooms. Off by default; needs the Postgres
    backend and the homeserver setup described in INSTALL.md."""

    enabled: bool = False
    # Encrypts the bot's keys in the database and derives its cross-signing
    # keys. Never change it once set. Never shown anywhere.
    pickle_key: str | None = field(default=None, repr=False)
    # Name of the bot's device, as other users see it.
    device_display_name: str | None = None


@dataclass(frozen=True)
class BridgeSection:
    # The domain NIP-05 handles live under: an ID named "q" is
    # q@<domain>. Doesn't have to be the homeserver's server_name, but its
    # web server must proxy /.well-known/nostr.json to this bridge.
    domain: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 8092
    # Address the homeserver pushes AppService transactions to. Defaults
    # to http://{listen_host}:{listen_port}.
    internal_base_url: str | None = None
    # MXIDs treated as bridge admins.
    admins: list[str] = field(default_factory=list)
    # Also count Synapse server admins as bridge admins, by asking
    # Synapse's Admin API. Synapse-only, so off by default; everything
    # else works on any homeserver. Needs homeserver.synapse_admin_token.
    use_synapse_admin_api: bool = False
    # Let bridge admins change settings from the widget (Admin, Settings),
    # stored in the database over this file. Off: stored changes are
    # ignored (not deleted) and the editor is read-only.
    allow_db_setting_overrides: bool = True
    # Master switch for users of OTHER homeservers. Who among them may use
    # the bridge, and at which tier, is set by the [allow / [disallow
    # grants (bridge.shadow_ids); this only says whether those grants count
    # right now. Turning it off deletes nothing.
    third_party_access: bool = True
    # Name and avatar (mxc://) of the space the bridge keeps for each user,
    # and of their notifications room. Without an avatar, the bot's is used.
    space_name: str = "Nostr"
    space_avatar_mxc: str | None = None
    notifications_room_name: str = "Nostr Notifications"
    notifications_room_avatar_mxc: str | None = None
    # Create each notifications room as a direct message with the bot
    # (true) or as an ordinary private room. Only affects rooms created
    # after the change.
    notifications_room_as_dm: bool = True
    # Where a ghost's real Nostr handle is recorded (MSC4503): "profile"
    # (an MSC4133 profile field; needs MSC4133 on the homeserver), "events"
    # (on every event the ghost sends), "both", or "off". Same setting as
    # the sibling bridges. Takes effect once ghosts exist (following).
    msc4503_external_handle: str = "off"
    # Whether a custom-emoji reaction from Nostr (NIP-30: ":name:" with an
    # image) is shown as an MSC4027 image reaction: the image's mxc:// as
    # the reaction key, and the ":name:" in a "shortcode" field, as Element
    # does it. Off by default, as in matrix-appservice-activitypub: a client
    # that doesn't know MSC4027 shows the mxc:// text itself, so turn it on
    # once your users' clients support it. Off, the reaction is ":name:".
    msc4027_custom_reactions: bool = False
    # Name put in a NIP-89 "client" tag on public events (posts, replies,
    # reposts, reactions, polls), which clients like Ditto show next to the
    # time. Empty: no tag. Never added to DMs or other private events.
    client_name: str = "matrix-appservice-nostr"
    # The icon and link apps show for that client, in the bridge's NIP-89
    # app announcement (kind 31990, signed by _@<domain>). Empty: left out.
    client_picture: str = "https://raw.githubusercontent.com/Haven-Organization/haven-desktop/HEAD/assets/logo_512.png"
    client_website: str = "https://github.com/Haven-Organization/matrix-appservice-nostr"
    # Join rule of a Remote User Room: "knock" (default: anyone may ask, and
    # is let straight in), "invite" or "public".
    ghost_room_join_rule: str = "knock"
    # Power level needed to invite in new Remote User Rooms (0-100). 10 is
    # Haven's "Trusted" level.
    ghost_room_invite_level: int = 10
    # Remote User Rooms readable without joining (history_visibility:
    # world_readable). Off by default.
    world_readable_remote_rooms: bool = False
    # Let in knocks from users on other homeservers too. Off by default.
    accept_federated_knocks: bool = False
    # Whether the bridge maintains a single "backstage" Matrix space that
    # every ghost joins once, then points rooms a ghost is added to (Remote
    # User Room replies, NIP-29 group rooms, Concord channels, Git repo
    # rooms, ...) at it via a restricted/knock_restricted join rule, so
    # ghosts can self-join directly instead of needing an invite every
    # time, see bridge.backstage_space. Off by default.
    backstage_space_enabled: bool = False
    # How many feed pages, searches, threads and the like one user's widget
    # may ask for each minute. 0: no limit.
    widget_requests_per_minute: int = 120
    # Let users of other homeservers sign in to the widget. Without a grant
    # they can only browse, loading everything from its source.
    widget_other_homeservers: bool = False
    # More domains this bridge serves, each for one homeserver's users
    # (bridge.additional_domains, see bridge.additional_domains).
    additional_domains: tuple[AdditionalDomain, ...] = ()
    # MSC4501 (same settings and defaults as the sibling bridges).
    set_msc4501_relates_to: bool = True
    use_msc4501_content_inline: bool = True
    use_msc4501_post_event_type: bool = False
    set_msc4501_profile_room: bool = False
    msc4144_per_message_profiles: bool = True
    # Publish a post its owner made in another network's app, shown in their
    # Profile Room by a sibling bridge's bot with the
    # software.haven.posted_elsewhere marker, here too, as if posted from Matrix.
    posts_from_other_apps: bool = True
    # How long a 🔁 reaction waits before reposting, in case the same user's
    # MSC4501 repost or quote record of the post follows (only one of them
    # goes out). 0 to 10 seconds; 0 reposts at once.
    repost_reaction_grace_seconds: float = 3.0
    # Largest video, in MB, converted to MP4 when Nostr apps can't play its
    # format (bridge.converted_video). 0: never converted.
    video_conversion_max_mb: float = 10.0
    # Keep the like, repost, reply and reaction counts mirrored posts have
    # on the relays, in a hidden event on each (bridge.post_counts).
    post_counts: bool = True
    # The least time (seconds) between two refreshes of one post's counts.
    post_counts_refresh_seconds: int = 300
    # Minutes between checks of the owners' global Matrix profiles for
    # Profile Rooms with profile sync on (bridge.profile_sync). 0: off.
    profile_sync_interval_minutes: int = 20
    # Formatted names for ghosts whose profile name has :shortcode: custom
    # emoji with images: the displayname (draft MSC4589) and, together
    # with it, their Remote User Room's name (draft MSC4591). Off by
    # default: an extra write per room the ghost is in.
    use_msc4589_formatted_displayname: bool = False
    # The homeserver can skip copying a profile change into a user's rooms
    # (MSC4069), so a ghost with a formatted name gets one member event per
    # change, not a second to put that name back. Needs homeserver support.
    use_msc4069_inhibit_propagation: bool = False
    # Whether a quoted post that isn't in Matrix is imported: "known" (only
    # if its author already has a room here), "always" or "never".
    quote_import_policy: str = "known"
    # Create DM rooms as Matrix direct messages (is_direct). Off by
    # default; only turn on where DMs aren't end-to-end encrypted by default.
    dm_rooms_as_direct: bool = False
    # Whether a shadow ID (no Profile Room of its own: made automatically
    # for a reply, reaction or [join, or for anyone a room grant lets in)
    # takes Nostr DMs. Off by default: such IDs are mostly people who never
    # asked for a Nostr identity, and what reaches them is mostly spam.
    shadow_id_dms: bool = False
    # Tell someone, in the room, when a shadow ID was just made for them.
    shadow_id_notice: bool = True
    # Addresses of reverse proxies whose X-Forwarded-For is trusted for the
    # relay's per-IP limits and bans.
    trusted_proxies: list[str] = field(default_factory=lambda: ["127.0.0.1", "::1"])
    # Join rule of a Profile Room: "knock" (only its owner's knock is let
    # in), "invite" or "public".
    local_profile_room_join_rule: str = "knock"
    # Power level needed to invite in new Profile Rooms (0-100). 10 is
    # Haven's "Trusted" level.
    profile_room_invite_level: int = 10
    # -- Nostr IDs (see DESIGN.md, "Nostr IDs") --
    # How many IDs one Matrix user may hold. Bridge admins are exempt.
    max_ids_per_user: int = 5
    id_min_length: int = 1
    id_max_length: int = 32
    # Names nobody may take, on top of the built-in list. Exact names or
    # shell-style globs ("admin*").
    reserved_ids: list[str] = field(default_factory=list)
    # Who may have IDs: MXID globs ("@*:example.org"). Empty: every local user.
    id_allowed_users: list[str] = field(default_factory=list)
    # After a rename, how long the old name still resolves to the ID.
    renamed_id_grace_days: int = 30
    # Minimum time between two renames of the same ID.
    rename_cooldown_days: int = 7
    # The bot's end-to-end encryption, see EncryptionSection.
    encryption: EncryptionSection = field(default_factory=EncryptionSection)

    def resolved_internal_base_url(self) -> str:
        return self.internal_base_url or f"http://{self.listen_host}:{self.listen_port}"


@dataclass(frozen=True)
class HomeserverSection:
    # Client-Server API base URL, as reachable from the bridge process.
    base_url: str
    # The homeserver's server_name (the part after the colon in
    # @user:server.name). Only its users can have Nostr IDs.
    server_name: str
    # Access token of a Synapse server admin. Only used, and only
    # required, with bridge.use_synapse_admin_api on.
    synapse_admin_token: str | None = None


@dataclass(frozen=True)
class AppserviceSection:
    registration_path: str
    id: str
    hs_token: str
    as_token: str
    # Localpart prefix of ghosts of remote Nostr accounts: @nostr_<hex>.
    user_prefix: str = "nostr_"
    # The bridge's bot: who users talk to, and who creates rooms.
    bot_localpart: str = "nostrbot"
    bot_display_name: str | None = None
    bot_avatar_mxc: str | None = None
    # What a command starts with when the bot isn't tagged: "[help".
    # matrix-appservice-activitypub uses ";", matrix-appservice-atproto "]".
    command_prefix: str = "["
    # Other bots sharing rooms with this one (the sibling bridges, say):
    # their command prefixes, and their MXIDs. Messages meant for them are
    # never published or answered here.
    other_command_prefixes: tuple[str, ...] = ()
    other_bot_users: tuple[str, ...] = ()
    # Regexes over the whole MXID matching other bridges' ghosts
    # ("@atproto_.*:example\.org"). Their messages are never acted on.
    other_bridge_users: tuple[str, ...] = ()


@dataclass(frozen=True)
class PostgresSection:
    dsn: str | None = None
    host: str = "localhost"
    port: int = 5432
    database: str = "matrix_appservice_nostr"
    user: str = "matrix_appservice_nostr"
    password: str | None = None

    def resolved_dsn(self) -> str:
        if self.dsn:
            return self.dsn

        def quoted(value: object) -> str:
            escaped = str(value).replace("\\", "\\\\").replace("'", "\\'")
            return f"'{escaped}'"

        parts = {"host": self.host, "port": self.port, "dbname": self.database, "user": self.user}
        if self.password:
            parts["password"] = self.password
        return " ".join(f"{key}={quoted(value)}" for key, value in parts.items())

    def url_dsn(self) -> str:
        """The same database as a ``postgresql://`` URL, the only form
        asyncpg (and so ``bridge.e2ee``) takes."""
        if self.dsn and self.dsn.startswith(("postgres://", "postgresql://")):
            return self.dsn
        if self.dsn:
            from psycopg2.extensions import parse_dsn

            params = {key: str(value) for key, value in parse_dsn(self.dsn).items()}
        else:
            params = {"host": self.host, "port": str(self.port), "dbname": self.database, "user": self.user}
            if self.password:
                params["password"] = self.password
        user = quote(params.pop("user", ""), safe="")
        password = params.pop("password", "")
        userinfo = f"{user}:{quote(password, safe='')}@" if password else (f"{user}@" if user else "")
        host = params.pop("host", "")
        port = params.pop("port", "")
        query: dict[str, str] = {}
        if host.startswith("/"):
            query["host"] = host  # a Unix socket directory
            host = ""
        location = f"{host}:{port}" if host and port else host
        if not host and port:
            query["port"] = port
        database = quote(params.pop("dbname", ""), safe="")
        # libpq's TLS settings, which asyncpg also reads from the URL.
        query.update({key: value for key, value in params.items() if key.startswith("ssl")})
        return f"postgresql://{userinfo}{location}/{database}" + (f"?{urlencode(query)}" if query else "")


@dataclass(frozen=True)
class StorageSection:
    backend: str = "sqlite"
    data_dir: str = "./data"
    postgres: PostgresSection = field(default_factory=PostgresSection)


@dataclass(frozen=True)
class NostrSection:
    # The bridge's own relay, as clients reach it: wss://nostr.example.org.
    # Also where its NIP-11 document and media are served.
    relay_url: str
    # Secret the Nostr secret keys in the database are encrypted with
    # (bridge.key_vault). Losing it loses every key; changing it needs a
    # re-encryption, so treat it like the database itself.
    key_encryption_secret: str
    # Public relays local IDs' events are copied to, for reach.
    publish_relays: list[str] = field(default_factory=lambda: list(DEFAULT_PUBLISH_RELAYS))
    skip_relays: list[str] = field(default_factory=lambda: list(DEFAULT_SKIP_RELAYS))
    # Relays asked for accounts' relay lists (kind 10002) and profiles.
    discovery_relays: list[str] = field(default_factory=lambda: list(DEFAULT_DISCOVERY_RELAYS))
    # Relays read for accounts that publish no relay list.
    fallback_relays: list[str] = field(default_factory=lambda: list(DEFAULT_FALLBACK_RELAYS))
    # Relays the widget's search box asks for accounts and posts (NIP-50).
    search_relays: list[str] = field(default_factory=lambda: list(DEFAULT_SEARCH_RELAYS))
    # How many of an account's latest posts are mirrored when it's followed.
    backfill_on_follow: int = 20
    # Let local IDs' own Nostr apps read their followed accounts' posts
    # through the bridge's relay (after NIP-42 auth). Off by default: it
    # costs homeserver load.
    serve_followed_to_local_clients: bool = False
    # Largest REQ result and most open subscriptions per relay connection.
    relay_max_limit: int = 500
    # poster.place opens up to 100 on one connection.
    relay_max_subscriptions: int = 100
    # Accounts whose public mute lists (kind 10000) and reports (kind 1984)
    # the relay honours: anyone on them is refused (unless someone here
    # follows them). npub or hex.
    shared_block_lists: list[str] = field(default_factory=list)
    # Web page a Nostr profile or event can be opened on, followed by its
    # NIP-19 identifier (npub1..., nevent1...).
    web_viewer_url: str = DEFAULT_WEB_VIEWER_URL
    # Largest file (image, video, audio, document) published from Matrix,
    # and later the largest copied into Matrix, in MB.
    max_media_mb: int = 50
    # A relay that refuses an ID by policy isn't tried again for that ID
    # for this long.
    refused_relay_retry_hours: int = 24
    # Let the bridge connect to private, loopback and link-local addresses
    # (relays, media, NIP-05 lookups). Only for local development.
    allow_private_addresses: bool = False

    @property
    def relay_http_base(self) -> str:
        """``relay_url`` as the https:// URL its HTTP side is served at,
        without a trailing slash."""
        parts = urlsplit(self.relay_url)
        scheme = "https" if parts.scheme == "wss" else "http"
        return f"{scheme}://{parts.netloc}{parts.path}".rstrip("/")


@dataclass(frozen=True)
class LoggingSection:
    level: str = "INFO"


@dataclass(frozen=True)
class WebxdcSection:
    """Games: webxdc mini apps over Nostr (NIP-DC). See DESIGN.md."""

    enabled: bool = False
    # The sandbox origin apps run on: a hostname of its own, never the
    # bridge's or the homeserver's. Default: "xdc." + bridge.domain.
    sandbox_domain: str = ""
    # How long after a game was last opened its moves are followed.
    active_days: int = 14
    # Largest move (sendUpdate payload) accepted, in KB.
    max_update_kb: int = 128
    # Largest app the bridge fetches for a player whose browser can't fetch
    # it directly (a host without CORS), in MB. Never stored.
    max_app_mb: int = 100
    # Where the Nostr Games widget finds games to browse, besides the
    # bridge's own relays. Public relays that serve reads without auth.
    catalog_relays: tuple[str, ...] = ("wss://relay.ditto.pub", "wss://relay.nostr.net")
    # Avatar (mxc://) of the Games rooms and the Nostr Games widget. Empty: the bot's.
    avatar_mxc: str | None = None


@dataclass(frozen=True)
class EncryptedMediaSection:
    """Files forwarded from end-to-end encrypted rooms (see DESIGN.md,
    "Encrypted media"). ``bridges``: the bot MXIDs of this server's bridges
    that share one decrypted copy, in the order they ask for confirmation,
    this one included. Empty: this bridge asks on its own."""

    bridges: tuple[str, ...] = ()
    wait_seconds: float = 5.0


@dataclass(frozen=True)
class BridgeConfig:
    bridge: BridgeSection
    homeserver: HomeserverSection
    appservice: AppserviceSection
    storage: StorageSection
    nostr: NostrSection
    logging: LoggingSection
    # The relay's spam rules (bridge.spam.SpamConfig); see CONFIG.md.
    spam: Any = None
    webxdc: WebxdcSection = field(default_factory=WebxdcSection)
    encrypted_media: EncryptedMediaSection = field(default_factory=EncryptedMediaSection)
    # Not from config.yaml: the domain each [allow grant chose, kept by
    # bridge.domains.set_grant_domains. One dict, shared by every config
    # derived from this one (dataclasses.replace carries it over).
    grant_domains: dict = field(default_factory=dict, compare=False, repr=False, metadata={"runtime": True})


def _invite_level(raw: dict[str, Any], key: str) -> int:
    """``bridge.<key>``: a power level from 0 to 100, 10 when unset."""
    value = raw.get(key, 10)
    if value is None or value == "":
        return 10
    if isinstance(value, bool):
        raise ConfigError(f"bridge.{key} must be a whole number from 0 to 100")
    try:
        level = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"bridge.{key} must be a whole number from 0 to 100") from None
    if not 0 <= level <= 100:
        raise ConfigError(f"bridge.{key} must be a whole number from 0 to 100")
    return level


def _video_conversion_max_mb(raw: dict[str, Any]) -> float:
    """``bridge.video_conversion_max_mb``: 0, null or blank turns it off."""
    value = raw.get("video_conversion_max_mb", 10)
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ConfigError("bridge.video_conversion_max_mb must be a number of MB (0 turns it off)") from None
    if parsed < 0:
        raise ConfigError("bridge.video_conversion_max_mb must not be negative")
    return parsed


def _encrypted_media_section(raw: dict[str, Any]) -> EncryptedMediaSection:
    bridges = raw.get("bridges") or []
    if not isinstance(bridges, list) or not all(isinstance(b, str) and _MXID_RE.match(b) for b in bridges):
        raise ConfigError("encrypted_media.bridges must be a list of bot MXIDs (e.g. \"@nostr:example.org\")")
    wait = float(raw.get("wait_seconds", 5))
    if not 0 <= wait <= 60:
        raise ConfigError("encrypted_media.wait_seconds must be between 0 and 60")
    return EncryptedMediaSection(bridges=tuple(bridges), wait_seconds=wait)


def _webxdc_section(raw: dict[str, Any], domain: str) -> WebxdcSection:
    sandbox = str(raw.get("sandbox_domain") or f"xdc.{domain}").strip().lower().rstrip(".")
    if not _DOMAIN_RE.match(sandbox) or sandbox == domain:
        raise ConfigError("webxdc.sandbox_domain must be a hostname of its own (e.g. xdc.example.org)")
    active_days = int(raw.get("active_days", 14))
    max_update_kb = int(raw.get("max_update_kb", 128))
    if active_days < 1 or max_update_kb < 1:
        raise ConfigError("webxdc.active_days and webxdc.max_update_kb must be at least 1")
    return WebxdcSection(enabled=bool(raw.get("enabled", False)), sandbox_domain=sandbox,
                         active_days=active_days, max_update_kb=max_update_kb,
                         max_app_mb=max(1, int(raw.get("max_app_mb", 100))),
                         catalog_relays=_catalog_relays(raw),
                         avatar_mxc=raw.get("avatar_mxc") or None)


def _catalog_relays(raw: dict[str, Any]) -> tuple[str, ...]:
    value = raw.get("catalog_relays")
    if value is None:
        return WebxdcSection.catalog_relays
    if not isinstance(value, list) or not all(isinstance(v, str) and v.startswith(("wss://", "ws://")) for v in value):
        raise ConfigError("webxdc.catalog_relays must be a list of wss:// relay URLs")
    return tuple(value)


def _require(section: dict[str, Any], key: str, section_name: str) -> Any:
    if key not in section or section[key] in (None, ""):
        raise ConfigError(f"Missing required config field: {section_name}.{key}")
    return section[key]


def _section(raw: dict[str, Any], name: str, *, required: bool = False) -> dict[str, Any]:
    if name not in raw:
        if required:
            raise ConfigError(f"Missing required top-level config section: {name}")
        return {}
    value = raw[name] or {}
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a mapping")
    return value


def _pubkeys(section: dict[str, Any], key: str) -> list[str]:
    from bridge.nostr import nip19

    out = []
    for value in _string_list(section, key, "nostr"):
        value = value.strip()
        try:
            out.append(nip19.npub_decode(value) if value.startswith("npub1") else bytes.fromhex(value).hex())
        except (nip19.Nip19Error, ValueError) as exc:
            raise ConfigError(f"nostr.{key}: {value!r} isn't an npub or hex key") from exc
    return out


def _choice(section: dict[str, Any], key: str, choices: tuple[str, ...], default: str) -> str:
    value = str(section.get(key, default))
    if value not in choices:
        raise ConfigError(f"bridge.{key} must be one of {', '.join(choices)}; got {value!r}")
    return value


def _string_list(section: dict[str, Any], key: str, section_name: str) -> list[str]:
    value = section.get(key) or []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{section_name}.{key} must be a list of strings")
    return list(value)


def _relay_url(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{where} must be a relay URL (wss://...)")
    url = value.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("wss", "ws") or not parts.hostname:
        raise ConfigError(f"{where} must be a ws:// or wss:// URL, got {value!r}")
    return url


def _relay_list(section: dict[str, Any], key: str, default: tuple[str, ...]) -> list[str]:
    value = section.get(key)
    if value is None:
        return list(default)
    if not isinstance(value, list):
        raise ConfigError(f"nostr.{key} must be a list of relay URLs")
    return list(dict.fromkeys(_relay_url(item, f"nostr.{key}") for item in value))


_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")
_MXID_RE = re.compile(r"^@[^:\s]+:[^\s]+$")


def _additional_domains(bridge_raw: dict[str, Any], primary_domain: str, primary_base_url: str) -> tuple[AdditionalDomain, ...]:
    try:
        return additional_domains.parse(
            bridge_raw.get("additional_domains"), primary_domain=str(primary_domain), primary_base_url=str(primary_base_url),
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def load_config(path: str | os.PathLike[str] | None = None) -> BridgeConfig:
    """Load and validate ``config.yaml``.

    Resolution order for the path: explicit ``path`` argument, then the
    ``BRIDGE_CONFIG`` environment variable, then ``./config.yaml``.
    """
    resolved = Path(path or os.environ.get(CONFIG_PATH_ENV_VAR, DEFAULT_CONFIG_PATH))
    if not resolved.is_file():
        raise ConfigError(
            f"Config file not found at {resolved}. Copy config.example.yaml to "
            f"{DEFAULT_CONFIG_PATH} and fill in your values."
        )
    with resolved.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{resolved} must contain a YAML mapping at the top level")
    return parse_config(raw)


def _encryption_section(bridge_raw: dict[str, Any]) -> EncryptionSection:
    raw = bridge_raw.get("encryption") or {}
    if not isinstance(raw, dict):
        raise ConfigError("bridge.encryption must be a mapping (enabled, pickle_key, device_display_name).")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError(f"bridge.encryption.enabled must be true or false, got {enabled!r}")
    pickle_key = raw.get("pickle_key") or None
    if enabled and not pickle_key:
        raise ConfigError("bridge.encryption.pickle_key is required when bridge.encryption.enabled is true.")
    return EncryptionSection(
        enabled=enabled,
        pickle_key=str(pickle_key) if pickle_key else None,
        device_display_name=raw.get("device_display_name") or None,
    )


def parse_config(raw: dict[str, Any]) -> BridgeConfig:
    bridge_raw = _section(raw, "bridge", required=True)
    homeserver_raw = _section(raw, "homeserver", required=True)
    appservice_raw = _section(raw, "appservice", required=True)
    nostr_raw = _section(raw, "nostr", required=True)

    domain = str(_require(bridge_raw, "domain", "bridge")).strip().lower().rstrip(".")
    if not _DOMAIN_RE.match(domain):
        raise ConfigError(f"bridge.domain must be a domain name like example.org, got {domain!r}")
    local_profile_room_join_rule = str(bridge_raw.get("local_profile_room_join_rule", "knock"))
    if local_profile_room_join_rule not in ("public", "invite", "knock"):
        raise ConfigError(
            "bridge.local_profile_room_join_rule must be 'public', 'invite' or 'knock', "
            f"got {local_profile_room_join_rule!r}"
        )
    msc4503_external_handle = str(bridge_raw.get("msc4503_external_handle", "off"))
    if msc4503_external_handle not in ("off", "profile", "events", "both"):
        raise ConfigError(
            "bridge.msc4503_external_handle must be one of 'off', 'profile', 'events', 'both', "
            f"got {msc4503_external_handle!r}"
        )
    id_min_length = int(bridge_raw.get("id_min_length", 1))
    id_max_length = int(bridge_raw.get("id_max_length", 32))
    if not 1 <= id_min_length <= id_max_length <= 64:
        raise ConfigError("bridge.id_min_length and id_max_length must satisfy 1 <= min <= max <= 64")
    notifications_room_as_dm = bridge_raw.get("notifications_room_as_dm", True)
    if not isinstance(notifications_room_as_dm, bool):
        raise ConfigError(f"bridge.notifications_room_as_dm must be true or false, got {notifications_room_as_dm!r}")
    bridge_section = BridgeSection(
        domain=domain,
        listen_host=str(bridge_raw.get("listen_host", "127.0.0.1")),
        listen_port=int(bridge_raw.get("listen_port", 8092)),
        internal_base_url=(str(bridge_raw.get("internal_base_url") or "")).rstrip("/") or None,
        admins=[str(mxid) for mxid in bridge_raw.get("admins") or []],
        use_synapse_admin_api=bool(bridge_raw.get("use_synapse_admin_api", False)),
        allow_db_setting_overrides=bool(bridge_raw.get("allow_db_setting_overrides", True)),
        third_party_access=bool(bridge_raw.get("third_party_access", True)),
        space_name=str(bridge_raw.get("space_name") or "Nostr"),
        space_avatar_mxc=bridge_raw.get("space_avatar_mxc") or None,
        notifications_room_name=str(bridge_raw.get("notifications_room_name") or "Nostr Notifications"),
        notifications_room_avatar_mxc=bridge_raw.get("notifications_room_avatar_mxc") or None,
        notifications_room_as_dm=notifications_room_as_dm,
        local_profile_room_join_rule=local_profile_room_join_rule,
        msc4503_external_handle=msc4503_external_handle,
        msc4027_custom_reactions=bool(bridge_raw.get("msc4027_custom_reactions", False)),
        client_name=str(bridge_raw.get("client_name", "matrix-appservice-nostr") or "").strip()[:100],
        client_picture=str(bridge_raw.get("client_picture", BridgeSection.client_picture) or "").strip(),
        client_website=str(bridge_raw.get("client_website", BridgeSection.client_website) or "").strip(),
        ghost_room_join_rule=_choice(bridge_raw, "ghost_room_join_rule", ("public", "invite", "knock"), "knock"),
        ghost_room_invite_level=_invite_level(bridge_raw, "ghost_room_invite_level"),
        profile_room_invite_level=_invite_level(bridge_raw, "profile_room_invite_level"),
        world_readable_remote_rooms=bool(bridge_raw.get("world_readable_remote_rooms", False)),
        accept_federated_knocks=bool(bridge_raw.get("accept_federated_knocks", False)),
        backstage_space_enabled=bool(bridge_raw.get("backstage_space_enabled", False)),
        widget_requests_per_minute=int(bridge_raw.get("widget_requests_per_minute", 120)),
        widget_other_homeservers=bool(bridge_raw.get("widget_other_homeservers", False)),
        additional_domains=_additional_domains(bridge_raw, domain, str(nostr_raw.get("relay_url") or "").replace("wss://", "https://", 1)),
        set_msc4501_relates_to=bool(bridge_raw.get("set_msc4501_relates_to", True)),
        use_msc4501_content_inline=bool(bridge_raw.get("use_msc4501_content_inline", True)),
        use_msc4501_post_event_type=bool(bridge_raw.get("use_msc4501_post_event_type", False)),
        set_msc4501_profile_room=bool(bridge_raw.get("set_msc4501_profile_room", False)),
        msc4144_per_message_profiles=bool(bridge_raw.get("msc4144_per_message_profiles", True)),
        posts_from_other_apps=bool(bridge_raw.get("posts_from_other_apps", True)),
        repost_reaction_grace_seconds=min(10.0, max(0.0, float(bridge_raw.get("repost_reaction_grace_seconds", 3.0)))),
        video_conversion_max_mb=_video_conversion_max_mb(bridge_raw),
        post_counts=bool(bridge_raw.get("post_counts", True)),
        post_counts_refresh_seconds=max(0, int(bridge_raw.get("post_counts_refresh_seconds", 300))),
        profile_sync_interval_minutes=max(0, int(bridge_raw.get("profile_sync_interval_minutes", 20))),
        use_msc4589_formatted_displayname=bool(bridge_raw.get("use_msc4589_formatted_displayname", False)),
        use_msc4069_inhibit_propagation=bool(bridge_raw.get("use_msc4069_inhibit_propagation", False)),
        quote_import_policy=_choice(bridge_raw, "quote_import_policy", ("always", "known", "never"), "known"),
        dm_rooms_as_direct=bool(bridge_raw.get("dm_rooms_as_direct", False)),
        shadow_id_dms=bool(bridge_raw.get("shadow_id_dms", False)),
        shadow_id_notice=bool(bridge_raw.get("shadow_id_notice", True)),
        trusted_proxies=_string_list(bridge_raw, "trusted_proxies", "bridge") or ["127.0.0.1", "::1"],
        max_ids_per_user=int(bridge_raw.get("max_ids_per_user", 5)),
        id_min_length=id_min_length,
        id_max_length=id_max_length,
        reserved_ids=_string_list(bridge_raw, "reserved_ids", "bridge"),
        id_allowed_users=_string_list(bridge_raw, "id_allowed_users", "bridge"),
        renamed_id_grace_days=int(bridge_raw.get("renamed_id_grace_days", 30)),
        rename_cooldown_days=int(bridge_raw.get("rename_cooldown_days", 7)),
        encryption=_encryption_section(bridge_raw),
    )

    homeserver_section = HomeserverSection(
        base_url=str(_require(homeserver_raw, "base_url", "homeserver")).rstrip("/"),
        server_name=str(_require(homeserver_raw, "server_name", "homeserver")),
        synapse_admin_token=homeserver_raw.get("synapse_admin_token") or None,
    )
    if bridge_section.use_synapse_admin_api and not homeserver_section.synapse_admin_token:
        raise ConfigError(
            "homeserver.synapse_admin_token is required when bridge.use_synapse_admin_api is on. "
            "Set it, or turn bridge.use_synapse_admin_api off (the default) and list admins in bridge.admins."
        )

    command_prefix = str(appservice_raw.get("command_prefix", "[")).strip()
    if not command_prefix:
        raise ConfigError("appservice.command_prefix must not be empty")
    other_prefixes = tuple(dict.fromkeys(p.strip() for p in _string_list(appservice_raw, "other_command_prefixes", "appservice")))
    if "" in other_prefixes:
        raise ConfigError("appservice.other_command_prefixes must not contain an empty prefix")
    if command_prefix in other_prefixes:
        raise ConfigError("appservice.other_command_prefixes must not include this bridge's own command_prefix")
    other_bots = tuple(dict.fromkeys(u.strip() for u in _string_list(appservice_raw, "other_bot_users", "appservice")))
    for user in other_bots:
        if not re.fullmatch(r"@[^:\s]+:\S+", user):
            raise ConfigError(f"appservice.other_bot_users: {user!r} isn't a Matrix user ID (@name:server)")
    other_ghosts = tuple(dict.fromkeys(p.strip() for p in _string_list(appservice_raw, "other_bridge_users", "appservice")))
    for pattern in other_ghosts:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"appservice.other_bridge_users: {pattern!r} isn't a valid regex ({exc})") from exc
        if not pattern:
            raise ConfigError("appservice.other_bridge_users must not contain an empty pattern")
    user_prefix = str(appservice_raw.get("user_prefix", "nostr_"))
    bot_localpart = str(appservice_raw.get("bot_localpart", "nostrbot"))
    if bot_localpart.startswith(user_prefix):
        raise ConfigError("appservice.bot_localpart must not start with appservice.user_prefix")
    appservice_section = AppserviceSection(
        registration_path=str(_require(appservice_raw, "registration_path", "appservice")),
        id=str(_require(appservice_raw, "id", "appservice")),
        hs_token=str(_require(appservice_raw, "hs_token", "appservice")),
        as_token=str(_require(appservice_raw, "as_token", "appservice")),
        user_prefix=user_prefix,
        bot_localpart=bot_localpart,
        bot_display_name=appservice_raw.get("bot_display_name") or None,
        bot_avatar_mxc=appservice_raw.get("bot_avatar_mxc") or None,
        command_prefix=command_prefix,
        other_command_prefixes=other_prefixes,
        other_bot_users=other_bots,
        other_bridge_users=other_ghosts,
    )

    storage_raw = _section(raw, "storage")
    backend = str(storage_raw.get("backend", "sqlite"))
    if backend not in ("sqlite", "postgresql"):
        raise ConfigError(f"storage.backend must be 'sqlite' or 'postgresql', got {backend!r}")
    postgres_raw = storage_raw.get("postgres", {}) or {}
    postgres_section = PostgresSection(
        dsn=postgres_raw.get("dsn") or None,
        host=str(postgres_raw.get("host", "localhost")),
        port=int(postgres_raw.get("port", 5432)),
        database=str(postgres_raw.get("database", "matrix_appservice_nostr")),
        user=str(postgres_raw.get("user", "matrix_appservice_nostr")),
        password=str(postgres_raw["password"]) if postgres_raw.get("password") not in (None, "") else None,
    )
    storage_section = StorageSection(
        backend=backend, data_dir=str(storage_raw.get("data_dir", "./data")), postgres=postgres_section
    )
    if bridge_section.encryption.enabled and backend != "postgresql":
        raise ConfigError(
            "bridge.encryption needs the Postgres storage backend (storage.backend: postgresql); "
            "turn encryption off or switch backends."
        )

    key_secret = str(_require(nostr_raw, "key_encryption_secret", "nostr"))
    if len(key_secret) < _MIN_KEY_SECRET_LENGTH:
        raise ConfigError(
            f"nostr.key_encryption_secret must be at least {_MIN_KEY_SECRET_LENGTH} characters; "
            'generate one with: python3 -c "import secrets; print(secrets.token_hex(32))"'
        )
    nostr_section = NostrSection(
        relay_url=_relay_url(_require(nostr_raw, "relay_url", "nostr"), "nostr.relay_url"),
        key_encryption_secret=key_secret,
        publish_relays=_relay_list(nostr_raw, "publish_relays", DEFAULT_PUBLISH_RELAYS),
        skip_relays=_relay_list(nostr_raw, "skip_relays", DEFAULT_SKIP_RELAYS),
        discovery_relays=_relay_list(nostr_raw, "discovery_relays", DEFAULT_DISCOVERY_RELAYS),
        fallback_relays=_relay_list(nostr_raw, "fallback_relays", DEFAULT_FALLBACK_RELAYS),
        search_relays=_relay_list(nostr_raw, "search_relays", DEFAULT_SEARCH_RELAYS),
        web_viewer_url=str(nostr_raw.get("web_viewer_url") or DEFAULT_WEB_VIEWER_URL).rstrip("/") + "/",
        backfill_on_follow=int(nostr_raw.get("backfill_on_follow", 20)),
        shared_block_lists=_pubkeys(nostr_raw, "shared_block_lists"),
        serve_followed_to_local_clients=bool(nostr_raw.get("serve_followed_to_local_clients", False)),
        relay_max_limit=int(nostr_raw.get("relay_max_limit", 500)),
        relay_max_subscriptions=int(nostr_raw.get("relay_max_subscriptions", 100)),
        max_media_mb=int(nostr_raw.get("max_media_mb", 50)),
        refused_relay_retry_hours=int(nostr_raw.get("refused_relay_retry_hours", 24)),
        allow_private_addresses=bool(nostr_raw.get("allow_private_addresses", False)),
    )

    logging_raw = _section(raw, "logging")
    from bridge.spam import SpamConfig

    try:
        spam_section = SpamConfig.from_dict(_section(raw, "spam"))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    return BridgeConfig(
        spam=spam_section,
        webxdc=_webxdc_section(_section(raw, "webxdc"), domain),
        encrypted_media=_encrypted_media_section(_section(raw, "encrypted_media")),
        bridge=bridge_section,
        homeserver=homeserver_section,
        appservice=appservice_section,
        storage=storage_section,
        nostr=nostr_section,
        logging=LoggingSection(level=str(logging_raw.get("level", "INFO"))),
    )
