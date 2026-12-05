"""Who is who: the bot, the bridge's ghosts, and local users."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any


def bot_mxid(config: Any) -> str:
    return f"@{config.appservice.bot_localpart}:{config.homeserver.server_name}"


def all_bot_mxids(config: Any) -> list[str]:
    """The bot and every additional domain's own bot (``bridge.domain_bots``)."""
    from bridge.domain_bots import all_bots

    return [bot_mxid(config), *all_bots(config)]


def is_bot(config: Any, user_id: str) -> bool:
    """The bot, or an additional domain's own bot."""
    return user_id in all_bot_mxids(config)


def is_bridge_user(config: Any, user_id: str) -> bool:
    """Whether ``user_id`` is the bot (or a domain's own bot) or one of the
    bridge's ghosts, whose own messages must never be acted on."""
    return is_bot(config, user_id) or user_id.startswith(f"@{config.appservice.user_prefix}")


@lru_cache(maxsize=32)
def _ghost_patterns(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p) for p in patterns)


def is_other_bot(config: Any, user_id: str) -> bool:
    """Another bot or another bridge's ghost sharing rooms with this one
    (``appservice.other_bot_users`` / ``other_bridge_users``)."""
    section = config.appservice
    if user_id in section.other_bot_users:
        return True
    return any(p.fullmatch(user_id) for p in _ghost_patterns(tuple(section.other_bridge_users)))


def is_local_user(config: Any, user_id: str) -> bool:
    """A real user of this bridge's own homeserver, under any of its server
    names (``bridge.additional_domains`` entries with ``same_homeserver``)."""
    from bridge.additional_domains import is_local_server

    return (
        user_id.startswith("@")
        and ":" in user_id
        and is_local_server(config, user_id.split(":", 1)[1])
        and not is_bridge_user(config, user_id)
    )


def local_servers_text(config: Any) -> str:
    """This homeserver's server names for a message: ``example.org``, or
    ``example.org or example.com`` with another name (``same_homeserver``)."""
    primary = config.homeserver.server_name
    others = [d.matrix_server_name for d in getattr(config.bridge, "additional_domains", ()) or ()
              if d.same_homeserver and d.matrix_server_name != primary.lower()]
    return " or ".join([primary, *others])


def localpart(user_id: str) -> str:
    return user_id[1:].split(":", 1)[0] if user_id.startswith("@") else user_id
