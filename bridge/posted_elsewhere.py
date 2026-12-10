"""The posted-elsewhere marker: a post its owner made in another network's
app, shown in their Profile Room by a bridge's bot.

Shared by the three sibling bridges. The bot showing such a post puts
``software.haven.posted_elsewhere`` on it: ``{"user_id": <owner's Matrix ID>,
"network": "nostr" | "bluesky" | "fediverse"}``, next to the MSC4144
per-message profile showing it as theirs. Here, posts and replies made in
another Nostr app (``bridge.elsewhere``) carry it, and nothing else the bot
sends does.

A sibling bridge's marked post is published here as the owner's own
Profile Room post (``bridge.posts_from_other_apps``), but only when every
check in ``posted_elsewhere_by`` holds. The sender must be one of the
sibling bridges' bots, listed by exact Matrix ID in
``appservice.other_bot_users``: only that appservice can send as its bot,
so nobody else can use the marker. On anyone else's message it does
nothing at all.
"""

from __future__ import annotations

from typing import Any

from bridge.msc4501 import PER_MESSAGE_PROFILE_FIELD
from bridge.users import is_bridge_user

FIELD = "software.haven.posted_elsewhere"
NETWORK = "nostr"


def marker(owner_mxid: str) -> dict[str, Any]:
    """The marker for a post ``owner_mxid`` made in another Nostr app."""
    return {FIELD: {"user_id": owner_mxid, "network": NETWORK}}


def _is_edit(content: dict[str, Any]) -> bool:
    relates = content.get("m.relates_to")
    return "m.new_content" in content or (isinstance(relates, dict) and relates.get("rel_type") == "m.replace")


def posted_elsewhere_by(config: Any, event: dict[str, Any], owner_mxid: str | None) -> bool:
    """Whether ``event`` is a post that ``owner_mxid`` (the owner of the
    Profile Room it was sent in) made in another app, to be published as
    theirs. All must hold: the setting is on; it's a new message (not
    state, an edit or a redaction); its sender is listed in
    ``appservice.other_bot_users`` (an exact Matrix ID, never a pattern) and
    isn't this bridge's own bot or ghost; and the marker's ``user_id`` and
    the per-message profile's ``id`` are both the owner."""
    if not config.bridge.posts_from_other_apps or not isinstance(owner_mxid, str) or not owner_mxid:
        return False
    if "state_key" in event or event.get("type") == "m.room.redaction":
        return False
    sender = event.get("sender")
    if not isinstance(sender, str) or sender not in config.appservice.other_bot_users or is_bridge_user(config, sender):
        return False
    content = event.get("content")
    if not isinstance(content, dict) or _is_edit(content):
        return False
    mark = content.get(FIELD)
    profile = content.get(PER_MESSAGE_PROFILE_FIELD)
    if not isinstance(mark, dict) or not isinstance(profile, dict):
        return False
    user_id = mark.get("user_id")
    return isinstance(user_id, str) and user_id == owner_mxid and profile.get("id") == owner_mxid


async def accepted_owner(app: Any, event: dict[str, Any]) -> str | None:
    """The owner whose post ``event`` is, if it's a sibling bot's marked
    post in their Profile Room that ``posted_elsewhere_by`` accepts."""
    content = event.get("content")
    if not isinstance(content, dict) or FIELD not in content:
        return None
    if event.get("sender") not in app.state.config.appservice.other_bot_users:
        return None
    owner = await app.state.repository.get_id_for_profile_room(event.get("room_id", ""))
    if owner is None or not posted_elsewhere_by(app.state.config, event, owner.matrix_user_id):
        return None
    return owner.matrix_user_id
