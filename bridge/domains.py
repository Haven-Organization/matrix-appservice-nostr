"""Which domain a Nostr ID is on (``bridge.domain`` or one of
``bridge.additional_domains``), and the addresses that go with it.

An ID's stored name says it: a name on the primary domain is stored bare
(``alice``), as it always was, and one on an additional domain with it
(``alice@example.com``). Names are separate per domain: ``alice`` and
``alice@example.com`` are two different IDs. Everything that shows a name
goes through ``handle``; everything that takes one typed by a user goes
through ``requested``.

Whose IDs are on which domain: users of an additional domain's
``matrix_server_name`` get their new IDs there. A user of another
homeserver whose grant (``[allow ... domain <d>``) names a domain gets
them on that one: their own mxid grant's domain if it names one, else
their homeserver grant's. Everyone else gets them on the primary domain.
That only decides where new IDs go: an existing ID stays where it is.
Who may have an ID at all is unchanged (grants for users of other
homeservers). An entry with ``same_homeserver`` names another server
name of the bridge's own homeserver, so its users are local users and
need no grant. The grants' domains are kept in memory
(``set_grant_domains``), refreshed whenever a grant changes, since
``user_domain`` is asked synchronously.
"""

from __future__ import annotations

from typing import Any, Iterable

from bridge.additional_domains import AdditionalDomain, is_local_server


def _entries(config: Any) -> tuple[AdditionalDomain, ...]:
    return tuple(getattr(config.bridge, "additional_domains", ()) or ())


def entry(config: Any, domain: str) -> AdditionalDomain | None:
    """The additional domain ``domain``, or None (the primary, or unknown)."""
    domain = domain.lower().rstrip(".")
    return next((d for d in _entries(config) if d.domain == domain), None)


def all_domains(config: Any) -> list[str]:
    """Every domain IDs live on, the primary first."""
    return [config.bridge.domain, *(d.domain for d in _entries(config))]


def is_ours(config: Any, domain: str) -> bool:
    return domain.lower().rstrip(".") in all_domains(config)


def _grant_map(config: Any) -> dict:
    found = getattr(config, "grant_domains", None)
    return found if isinstance(found, dict) else {}


def set_grant_domains(config: Any, grants: Iterable[Any]) -> None:
    """Remember the domain each grant (``ThirdPartyAllow`` rows) chose.
    Changes the dict every config derived from the same file shares, in
    place."""
    found = getattr(config, "grant_domains", None)
    if not isinstance(found, dict):
        return
    chosen = {(g.rule_type, g.value.lower()): g.domain for g in grants
              if g.rule_type in ("mxid", "homeserver") and getattr(g, "domain", None)}
    found.clear()
    found.update(chosen)


def granted_domain(config: Any, mxid: str) -> str | None:
    """The domain ``mxid``'s grant chose: their own mxid grant's if it
    names one, else their homeserver grant's. None for a user of this
    bridge's own homeserver (any of its server names), with no grant naming
    a domain, or one naming a domain this bridge no longer has."""
    server = mxid.partition(":")[2].lower()
    if not server or is_local_server(config, server):
        return None
    grants = _grant_map(config)
    for key in (("mxid", mxid.lower()), ("homeserver", server)):
        domain = grants.get(key)
        if domain and is_ours(config, domain):
            return domain.lower().rstrip(".")
    return None


def user_domain(config: Any, mxid: str) -> str:
    """The domain ``mxid``'s new IDs go on: their homeserver's own
    additional domain, else the one their grant chose, else the primary."""
    server = mxid.partition(":")[2].lower()
    found = next((d for d in _entries(config) if d.matrix_server_name == server), None)
    if found is not None:
        return found.domain
    return granted_domain(config, mxid) or config.bridge.domain


def has_own_domain(config: Any, mxid: str) -> bool:
    """Whether ``mxid``'s new IDs go on an additional domain (their
    homeserver's own, or one their grant chose)."""
    return user_domain(config, mxid) != config.bridge.domain


def stored(config: Any, local: str, domain: str) -> str:
    """The stored name of ``local`` on ``domain``."""
    return local if domain == config.bridge.domain else f"{local}@{domain}"


def split(config: Any, name: str) -> tuple[str, str]:
    """A stored name as ``(local part, domain)``."""
    local, at, domain = name.partition("@")
    return (local, domain) if at else (name, config.bridge.domain)


def local_part(name: str) -> str:
    return name.partition("@")[0]


def domain_of(config: Any, name: str) -> str:
    return split(config, name)[1]


def handle(config: Any, name: str) -> str:
    """A stored name as people see it: ``alice@example.org``."""
    local, domain = split(config, name)
    return f"{local}@{domain}"


def requested(config: Any, mxid: str, text: str, domain: str | None = None) -> str | None:
    """What ``mxid`` typed as a name of theirs (``q``, ``Q``, ``q@<their
    domain>``), as a stored name. None if it names another domain.
    ``domain`` is the one a bare name is on (default: where ``mxid``'s new
    IDs go)."""
    domain = domain or user_domain(config, mxid)
    name = text.strip().lower().removeprefix("@")
    if "@" in name:
        name, _, at_domain = name.partition("@")
        if at_domain.rstrip(".") != domain:
            return None
    return stored(config, name, domain)


def domain_relay_url(config: Any, domain: str) -> str:
    """The relay of ``domain``: the one its IDs' events are found on."""
    found = entry(config, domain)
    return f"wss://{found.host}" if found is not None else config.nostr.relay_url


def relay_url(config: Any, name: str) -> str:
    """The relay an ID's events are found on: its domain's."""
    return domain_relay_url(config, domain_of(config, name))


def http_base(config: Any, name: str) -> str:
    """Where an ID's media is served (Blossom): its domain's relay host."""
    found = entry(config, domain_of(config, name))
    return found.public_base_url if found is not None else config.nostr.relay_http_base


def all_relay_urls(config: Any) -> list[str]:
    """This bridge's relay at every address it has, the primary first."""
    return [config.nostr.relay_url, *(f"wss://{d.host}" for d in _entries(config))]


def all_http_bases(config: Any) -> list[str]:
    return [config.nostr.relay_http_base, *(d.public_base_url for d in _entries(config))]


def for_host(config: Any, host: str) -> str | None:
    """The domain whose NIP-05 a request to ``host`` asks about: an
    additional domain's own name gives that domain, its bridge address
    (where NIP-05 isn't served) gives None, any other host the primary."""
    host = host.lower()
    for d in _entries(config):
        if host == d.domain:
            return d.domain
        if host == d.host:
            return None
    return config.bridge.domain


def relay_for_host(config: Any, host: str) -> tuple[str, str]:
    """``(domain, relay URL)`` of the relay address ``host`` is."""
    host = host.lower()
    found = next((d for d in _entries(config) if d.host == host), None)
    if found is not None:
        return found.domain, f"wss://{found.host}"
    return config.bridge.domain, config.nostr.relay_url
