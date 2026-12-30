"""MSC4501 ("Rooms as Social Media Pages") and related proposals, kept
identical to the sibling bridges' use of them, so a client that
understands one bridge's rooms understands all three.

https://github.com/matrix-org/matrix-spec-proposals/pull/4501

Everything is under its proposal's unstable name.
"""

from __future__ import annotations

import html
from typing import Any

# Room type of every room representing a profile: a Profile Room, and
# (later) a Remote User Room. A room's type can't change after creation.
SOCIAL_PROFILE_ROOM_TYPE = "org.matrix.msc4501.social.profile"

# Whose profile a room is. Only the bot may set it: at the default level
# any moderator could reassign a profile out from under its owner.
SOCIAL_PROFILE_USER_ID_STATE_TYPE = "org.matrix.msc4501.social.profile_user_id"
SOCIAL_PROFILE_USER_ID_POWER_LEVEL = 100

# MSC4144: lets a message the bot sends on a user's behalf show as theirs.
PER_MESSAGE_PROFILE_FIELD = "com.beeper.per_message_profile"

# MSC4221 (Room Banners), under that proposal's own unstable name. Content
# mirrors m.room.avatar's: {"url": "mxc://..."}.
PROFILE_BANNER_STATE_TYPE = "page.codeberg.everypizza.room.banner"

# MSC4462 (Links in Profile) with MSC4607 (rich profile connections): a
# ghost's account on Nostr as an MSC4133 profile field, set on ghosts only
# when bridge.msc4607_profile_connections is on. The older MSC4503 field
# (org.matrix.msc4503.external_handle) is no longer written, but is left
# alone on ghosts that already have it.
CONNECTIONS_FIELD = "fyi.cisnt.connections"
MSC4607_PREFIX = "org.matrix.msc4607."
CONNECTION_VALUE_MAX_CHARS = 200

# Room state the bridge bot sends in a ghost's profile room, state_key the
# platform: its connection, keys flat beside "user_id", so a client can show
# it as verified by the bridge rather than as whatever the profile now says.
VERIFIED_CONNECTION_EVENT = "software.haven.verified_connection"


def profile_connections(config, *, pubkey: str, nip05: str | None = None) -> list[dict]:
    """The ghost's connections: one entry for its Nostr account, its
    verified NIP-05 handle if it has one, else its npub, linked to the web
    viewer (an https link, as MSC4462 clients hide other schemes)."""
    from bridge.bridge_info import PROTOCOL_DISPLAY_NAME, PROTOCOL_ID
    from bridge.nostr import nip19

    npub = nip19.npub_encode(pubkey)
    entry: dict = {"description": PROTOCOL_DISPLAY_NAME}
    viewer = str(config.nostr.web_viewer_url or "")
    if viewer.startswith(("https://", "http://")):
        entry["uri"] = f"{viewer}{npub}"
    entry[MSC4607_PREFIX + "platform"] = PROTOCOL_ID
    if config.appservice.bot_avatar_mxc:
        entry[MSC4607_PREFIX + "icon"] = config.appservice.bot_avatar_mxc
    entry[MSC4607_PREFIX + "value"] = (nip05 or npub)[:CONNECTION_VALUE_MAX_CHARS]
    return [entry]


# Points one event at another: a repost, a quote-post, or the copy of a reply
# in the replier's own room.
SOCIAL_RELATES_TO_FIELD = "org.matrix.msc4501.social.relates_to"
REPOST_REL_TYPE = "org.matrix.msc4501.social.repost"
REPLY_REL_TYPE = "org.matrix.msc4501.social.reply"

# What a client that understands the relation shows in place of body and
# formatted_body: the author's own words, without the "⤵️ Reply to X's post:"
# or "🔁 reposted X's post:" lines the bridge adds for other clients. Only
# set together with a relation, and left out when there are no words.
SOCIAL_BODY_FIELD = "org.matrix.msc4501.social.body"
SOCIAL_FORMATTED_BODY_FIELD = "org.matrix.msc4501.social.formatted_body"


def set_social_body(content: dict[str, Any], plain: str, rich: str) -> None:
    plain = (plain or "").strip()
    if plain:
        content[SOCIAL_BODY_FIELD] = plain
        content[SOCIAL_FORMATTED_BODY_FIELD] = rich or html.escape(plain)


# Event TYPE (not a content field) for a "real" post, in place of
# m.room.message -- see bridge.inbound._post_event_type. MUST NOT be set
# together with SOCIAL_BODY_FIELD/SOCIAL_FORMATTED_BODY_FIELD: a dedicated
# post has no non-compliant room timeline to accommodate, so there's
# nothing for them to duplicate away from.
SOCIAL_POST_EVENT_TYPE = "org.matrix.msc4501.social.post"


def strip_social_body_for_post_event_type(content: dict[str, Any], event_type: str) -> None:
    """Enforces SOCIAL_POST_EVENT_TYPE's own MUST-NOT rule, right before
    sending. A no-op when the fields aren't present or ``event_type`` isn't
    the dedicated post type -- safe to call unconditionally."""
    if event_type == SOCIAL_POST_EVENT_TYPE:
        content.pop(SOCIAL_BODY_FIELD, None)
        content.pop(SOCIAL_FORMATTED_BODY_FIELD, None)


def own_words(content: dict[str, Any]) -> tuple[str, str]:
    """An event's own words for ``social.body``: its own ``social.body`` if
    it has one (a quote-post's or reply's text alone), else its body."""
    if SOCIAL_BODY_FIELD in content:
        plain = str(content.get(SOCIAL_BODY_FIELD) or "")
        return plain, str(content.get(SOCIAL_FORMATTED_BODY_FIELD) or "")
    if content.get("filename") and content.get("body") == content.get("filename"):
        return "", ""  # a file with no caption: the body is only its name
    return str(content.get("body") or ""), str(content.get("formatted_body") or "")


async def social_relation(
    app: Any, rel_type: str, *, room_id: str, event_id: str, sender: str,
    displayname: str | None = None, content_inline: bool = False,
) -> dict[str, Any] | None:
    """The relation to the event ``event_id`` in ``room_id``, if
    ``bridge.set_msc4501_relates_to`` is on. ``content_inline`` says the
    event carrying it already is a copy of that event (a plain repost);
    otherwise that event's own content goes inside, so a client can show it
    without access to its room. Never ``content_inline`` for a reply or a
    quote-post: their content is the author's own words."""
    from bridge.homeserver_client import HomeserverError
    from bridge.users import bot_mxid

    config = app.state.config
    if not config.bridge.set_msc4501_relates_to:
        return None
    value: dict[str, Any] = {"rel_type": rel_type, "event_id": event_id, "room_id": room_id, "sender": sender,
                             "via": [config.homeserver.server_name]}
    if displayname:
        value["displayname"] = displayname
    if content_inline:
        value["content_inline"] = True
        return value
    try:
        event = await app.state.homeserver.get_event(room_id, event_id, as_user_id=bot_mxid(config))
    except HomeserverError:
        event = None
    content = (event or {}).get("content")
    if isinstance(content, dict) and content:
        value["content"] = content
    return value


# Haven's mark on a message sent in a Profile Room's chat: the sender
# meant to talk there, not to post, so no bridge publishes it.
HAVEN_CHAT_FIELD = "software.haven.social.chat"


def is_chat_message(content: dict) -> bool:
    """Whether a message is marked as chat (``HAVEN_CHAT_FIELD``), never a
    post or a reply on another network."""
    return isinstance(content, dict) and content.get(HAVEN_CHAT_FIELD) is True


def as_chat(content: dict) -> dict:
    """``content``, something the bot itself says (an answer, a warning, a
    welcome), marked as chat: the bot has the power level to post, so an app
    would otherwise show it among the room's posts. A thread message is left
    alone, as it belongs wherever its thread does. Rooms without a chat
    ignore the mark."""
    relates_to = content.get("m.relates_to")
    if isinstance(relates_to, dict) and relates_to.get("rel_type") == "m.thread":
        return content
    return {**content, HAVEN_CHAT_FIELD: True}
