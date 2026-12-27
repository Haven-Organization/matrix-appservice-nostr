"""Bot commands: how a Matrix user drives the bridge.

Same structure as the sibling bridges' commands. A message is a command
when it either

- tags the bot (a Matrix mention, or its MXID typed out) followed by the
  command (``@nostrbot:example.org help``), or
- starts with the command prefix immediately followed by a command
  (``[help``; ``appservice.command_prefix``). matrix-appservice-activitypub
  uses ``;`` and matrix-appservice-atproto ``]``, so all three can share a
  room without answering each other's commands.

Only the first line is looked at, and matching is case-insensitive.
Anything that addresses the bot is consumed here, recognized or not, so a
mistyped command sent in a Profile Room is never published as a post.

Commands are grouped into sections; ``help`` lists every section and
``help <section>`` one section. ``_help_sections`` and COMMANDS.md follow
the same breakdown: keep both in sync when adding a command.
"""

from __future__ import annotations

import contextvars
import html
import logging
import re
from functools import lru_cache
from typing import Any

from fastapi import FastAPI, Request

from bridge import domains
from bridge import confirm, id_deletion, ids, room_links, shadow_ids
from bridge.pending_knocks import accept_pending_knocks_later
from bridge.admins import is_admin
from bridge.homeserver_client import HomeserverError
from bridge.identity_events import sync_identity
from bridge.messages import notice, room_link_html
from bridge.nostr import nip19
from bridge.profile_rooms import create_profile_room, ensure_user_rooms
from bridge.repository import NostrId
from bridge.users import all_bot_mxids, bot_mxid, is_bridge_user, local_servers_text

logger = logging.getLogger(__name__)

# Longer keywords first where one is a prefix of another.
_COMMAND_KEYWORDS = (
    "profiles|create|switch|rename|unlink|link|delete|play|join|leave|concord|id|unfollow|following|follow|unblock|block|backfill|dmfilter|dm|unban|bans|ban|"
    "posters|allowed|allow|disallow|widget|import|export|status|set|sync|refresh|help"
)

_COMMAND_KEYWORD_SET = frozenset(_COMMAND_KEYWORDS.split("|"))

_COMMAND_RE = re.compile(rf"\b({_COMMAND_KEYWORDS})\b\s*(.*)", re.IGNORECASE)

CREATE_ID_ACTION = "create_id"
RENAME_ID_ACTION = "rename_id"


def _prefixed_command_re(prefix: str) -> re.Pattern[str]:
    # Anchored to the start of the line and requiring a known keyword right
    # after the prefix: a "[" followed by anything else is someone's
    # ordinary message ("[citation needed]"), which must not be swallowed.
    return re.compile(rf"^{re.escape(prefix)}\s*({_COMMAND_KEYWORDS})\b\s*(.*)", re.IGNORECASE)


def reply_target_event_id(content: dict) -> str | None:
    """The event a message is a reply to, if it is one."""
    target = ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id")
    return target if isinstance(target, str) and target else None


def first_line(content: dict) -> str:
    """The message's first line, past the quoted "> ..." fallback some
    clients prepend to a reply."""
    body = content.get("body")
    if not isinstance(body, str):
        return ""
    lines = body.split("\n")
    if reply_target_event_id(content) is not None:
        while lines and lines[0].startswith(">"):
            lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    return lines[0] if lines else ""


def _extract_prefixed_command(content: dict, config: Any) -> tuple[str, str] | None:
    match = _prefixed_command_re(config.appservice.command_prefix).match(first_line(content))
    return (match.group(1).lower(), match.group(2).strip()) if match else None


def _tags_bot(content: dict, config: Any) -> bool:
    """A proper Matrix mention of the bot, or its bare MXID in the text
    (some clients never send intentional mentions)."""
    mentioned = (content.get("m.mentions") or {}).get("user_ids") or []
    line = first_line(content)
    return any(mxid in mentioned or mxid in line for mxid in all_bot_mxids(config))


def message_addresses_bot(content: dict, config: Any) -> bool:
    """Whether a message is directed at the bot. Also used to make sure
    such a message is never published as a post."""
    return _tags_bot(content, config) or _extract_prefixed_command(content, config) is not None


@lru_cache(maxsize=32)
def _other_prefix_re(prefixes: tuple[str, ...]) -> re.Pattern[str] | None:
    # A prefix straight away followed by a word and then a space or the end
    # of the line: "]follow alice" or ";help", but not "[Update] ...".
    if not prefixes:
        return None
    alternatives = "|".join(re.escape(p) for p in sorted(prefixes, key=len, reverse=True))
    return re.compile(rf"^(?:{alternatives})[A-Za-z][\w-]*(?:\s|$)")


def message_addresses_other_bot(content: dict, config: Any) -> bool:
    """Whether a message is a command for another bot sharing the room
    (``appservice.other_command_prefixes`` and ``other_bot_users``)."""
    section = config.appservice
    pattern = _other_prefix_re(tuple(section.other_command_prefixes))
    line = first_line(content)
    if pattern is not None and pattern.match(line):
        return True
    if section.other_bot_users:
        mentioned = set((content.get("m.mentions") or {}).get("user_ids") or [])
        return any(bot in mentioned or bot in line for bot in section.other_bot_users)
    return False


@lru_cache(maxsize=32)
def _aside_re(prefixes: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(p) for p in sorted(prefixes, key=len, reverse=True))
    return re.compile(rf"^(?:{alternatives})(?:\s|$)")


def is_aside(content: dict, config: Any) -> bool:
    """A message starting with a command prefix and then a space ("[ hi"),
    or just a prefix: said in Matrix only. Never published, and no bot
    answers it."""
    section = config.appservice
    prefixes = (section.command_prefix, *section.other_command_prefixes)
    return bool(_aside_re(tuple(prefixes)).match(first_line(content).rstrip()))


def message_for_a_bot(content: dict, config: Any) -> bool:
    """Whether a message is meant for this bot or another one (or is an
    aside): either way, it's never published."""
    return (is_aside(content, config) or message_addresses_bot(content, config)
            or message_addresses_other_bot(content, config))


def _handle(app: FastAPI, nostr_id: NostrId) -> str:
    return domains.handle(app.state.config, nostr_id.name)


# -- help ---------------------------------------------------------------------
#
# Laid out like matrix-appservice-activitypub's ;help: bare "[help" shows a
# table of sections with a line about each, "[help <section>" that section's
# commands, "[help all" every section but Admin. Anything that asks for a
# "confirm" before acting lives in the Danger Zone. COMMANDS.md follows the
# same sections: keep both in sync when adding a command.


def _help_sections(config: Any) -> dict[str, tuple[str, str, list[tuple[str, str]]]]:
    """``{key: (title, blurb, [(command, description)])}``; ``[help <key>``."""
    p = config.appservice.command_prefix
    domain = config.bridge.domain
    return {
        "profile": (
            "Profile",
            "Setting up and maintaining your own Nostr identities.",
            [
                (f"{p}create profile [<id>]",
                 f"Set up a new Nostr identity (<id>@{domain}, or your Matrix username without <id>) and its "
                 "Profile Room in one step. Run it again for one you have to be invited back into your rooms."),
                (f"{p}id",
                 "List your Nostr identities (numbered, Active one marked), or switch which one is Active: "
                 f'"{p}id <number|id>". Active is used for anything that doesn\'t already have an identity '
                 "tied to it; in a Profile Room, that room's own identity is always used."),
                (f"{p}create room <number|id>",
                 "Give an identity that has no Profile Room (after unlinking it) a new one, starting from its "
                 "current profile."),
                (f"{p}sync profile [on|off]",
                 "Run in a Profile Room (owner or bridge admin): keep its name, avatar and banner following the "
                 "owner's global Matrix profile, or stop. On its own, says whether it's on."),
                (f"{p}posters [add|remove <user>]",
                 "Run in a Profile Room: list who besides its owner may post as its identity there, or (owner or "
                 "bridge admin only) allow or stop someone, from any homeserver, by their Matrix ID. Their posts, "
                 "replies, polls, reactions and reposts in that room go out as its identity; they're invited if "
                 "they aren't in it."),
            ],
        ),
        "general": (
            "General",
            "Following, messaging, and everyday commands.",
            [
                (f"{p}help", "Show this message, or run with a section name to see its commands."),
                (f"{p} <message>",
                 f'An aside: "{p}" and a space starts a message that stays in Matrix. It isn\'t posted to Nostr '
                 "and I don't answer it. Replies to messages that aren't Nostr posts (in a thread or not) stay "
                 "in Matrix too, so you can chat with guests in your Profile Room."),
                (f"{p}follow [<account>]",
                 "Follow a Nostr account (npub, nprofile, name@domain or a profile link) as your Active identity, "
                 f'in a room of its own for its posts. Undo it with "{p}unfollow", or by leaving that room. Run '
                 "in an account's room, the account can be left out (the same goes for unfollow, block, unblock "
                 "and dm)."),
                (f"{p}following", "List every account your Active identity follows."),
                (f"{p}dm [<account>]", "Start, or get back into, a private DM with a Nostr account."),
                (f"{p}join <invite link | group>",
                 "Join a Concord community (Armada, Vector, …) from its invite link, as your Active identity: a "
                 "Space with a room per channel. Its messages are stored readable on this homeserver. Or a NIP-29 "
                 "group (Flotilla, Chachi, 0xchat, …) by its naddr link or as relay.example'groupid: a room in "
                 "a Space for its relay."),
                (f"{p}leave [<community or group>]",
                 "Leave a Concord community or NIP-29 group, with every identity of yours in it. Run in one of "
                 "its rooms, the name can be left out."),
                (f"{p}concord create <name> | channel <name> | rename <name> | topic | link [label] | links | revoke <n> | invite <who>",
                 "Own a Concord community: make one (a Space with #general), make the room you're in one of its "
                 "channels (or rename the one you're in), and make, list or retire invite links that open in Armada, Vector or here. Invite "
                 "someone directly (an npub, name@domain, a mention or a reply; or invite their Matrix ghost to "
                 "the community's rooms) to any community you're in."),
                *([(f"{p}play [<link>]",
                    "Reply to a game post (a webxdc mini app, marked 🎮), or give a link to one, to open it in "
                    "your Games room. Games need a Matrix client with widgets, such as Element Web or Desktop.")]
                  if config.webxdc.enabled else []),
                (f"{p}import <link|nevent|note|naddr>",
                 "Bring one Nostr post (or article) into Matrix by its link, without following its author. A reply "
                 "is threaded into its conversation; anything else lands in its author's room. You're invited, "
                 "and I reply with a link to it."),
                (f"{p}refresh counts",
                 "Reply to a post to refetch its likes, reposts, replies and zaps, at most once every few minutes "
                 f'per post. A bare "{p}refresh" as a reply to a post does this too.'),
            ],
        ),
        "advanced": (
            "Advanced/Maintenance",
            "Keys, moderation of your own feed, and other things almost nobody needs day to day.",
            [
                (f"{p}backfill [N]",
                 "Run in an account's room: bring in its latest N posts (20 by default). Run inside a thread "
                 "(or as a reply to a post) of a Nostr conversation: bring in that conversation's replies instead. "
                 "Ones already here are skipped."),
                (f"{p}block [<account>]",
                 "Block an account for your Active identity: its replies, mentions and reactions stop reaching "
                 f'you. "{p}unblock" undoes it.'),
                (f"{p}dmfilter [...]",
                 "Screen DM requests (first messages from accounts you don't follow) for all your identities: "
                 f'"{p}dmfilter keyword add|remove <word or phrase>", "{p}dmfilter language en de|any" (only '
                 f'these languages), "{p}dmfilter noname on|off" (senders with no display name), "{p}dmfilter '
                 f'domain add|remove <domain>" (senders with a NIP-05 handle there), "{p}dmfilter clear". On its '
                 "own, shows your filters. Filtered requests are dropped quietly."),
                (f"{p}widget",
                 "Add the bridge's widget to this room: buttons for your identities, following, and bringing "
                 "your own key, for clients that support Matrix widgets."),
                (f"{p}import key",
                 "How to bring a Nostr key you already have. It's done in the widget over HTTPS, never in chat."),
                (f"{p}export key", "How to take an identity's key with you (also only in the widget)."),
                (f"{p}status", "Your Nostr identities, and whether the bridge's handles and relay are working."),
                (f"{p}set [setting] [on|off|default]",
                 f'Show or change your own preferences. "{p}set" lists them; "{p}set <setting>" explains one.'),
            ],
        ),
        "admin": (
            "Admin",
            "Moderating the bridge's relay and who may use the bridge, gated to bridge admins.",
            [
                (f"{p}allow mxid|homeserver|room <value> [full|shadow|matrix-only] [domain <domain>]",
                 "Let users of another homeserver use the bridge: one user (mxid) or a whole homeserver, at "
                 '"full" access (their own Profile Rooms, DMs, everything), "shadow" (the default: a Nostr '
                 "identity made for them that mirrors their Matrix name and avatar; following, replying and "
                 'reacting, but no profile of their own) or "matrix-only" (they can join the bridge\'s rooms, '
                 "but get no Nostr identity and nothing they do is bridged). A homeserver asks for a confirm "
                 "first. domain: which "
                 "of the bridge's domains their new IDs go on (existing IDs stay put; leaving it out keeps the "
                 "grant's current one). room: anyone "
                 "replying, reacting or voting in that one already-bridged room, always shadow, never covering "
                 "commands even there; takes a room ID or #alias, or nothing to mean this room."),
                (f"{p}disallow mxid|homeserver|room <value>",
                 "Remove a homeserver or room grant. For an mxid, bans that user instead, overriding any "
                 f'homeserver or room grant; "{p}allow mxid" lifts it. Nothing they already have is deleted.'),
                (f"{p}allowed", "List every grant, with its tier and domain, and whether third-party access is on."),
                (f"{p}ban <npub|handle|IP> [1h|6h|1d|7d|30d|forever] [purge] [reason]",
                 "Ban an account or address from the relay (7 days by default). purge also removes their "
                 "events from Matrix."),
                (f"{p}unban <npub|handle|IP>", "Lift a ban."),
                (f"{p}bans", "List current bans."),
                (f"{p}refresh [npub|handle]",
                 "Re-read an account's profile and bring its ghost and room up to date now, including its profile "
                 "connections when bridge.msc4607_profile_connections is on. Run in the account's room, or name it."),
                (f"{p}concord detach [<community>]",
                 "Take a Concord community off the bridge for everyone, after a confirm: its identities here leave "
                 "it on Nostr, and nothing said in its Space or rooms goes out or comes in any more (nobody is taken "
                 f'out of the rooms). Run in one of its rooms, or name one of its rooms (room ID or alias) or the community. "{p}join" with a new invite brings it back, '
                 "in the same rooms."),
            ],
        ),
        "danger": (
            "⚠️ Danger Zone",
            "Commands that change what a room or an identity IS, in ways that are hard to undo. Each sends a "
            'warning and requires a "confirm" reply before anything actually happens.',
            [
                (f"{p}link <number|id> [keep]",
                 "Run in an existing room you admin (invite me first): make it that identity's Profile Room. "
                 "Everything you post there is then published on Nostr. The room takes on the identity's "
                 "profile, or with keep, the identity takes on the room's name, topic and avatar."),
                (f"{p}unlink <number|id>",
                 "Stop a room being the identity's Profile Room. The room and its history stay; the identity "
                 f'keeps its key, handle and followers, but has no Profile Room until "{p}link" or '
                 f'"{p}create room".'),
                (f"{p}delete profile [<number|id>]",
                 "Delete an identity for good: every relay is asked to delete everything it posted (NIP-62), its "
                 "profile is marked deleted, the bridge destroys its key, and its handle is retired. Irreversible, "
                 "unlike everything else here. Its Profile Room stays, with its history. With more than one "
                 "identity, says which to pick rather than guessing."),
                (f"{p}rename <number|id> <new id>",
                 f"Change an identity's handle (<new id>@{domain}). Followers and posts stay, the old handle "
                 "keeps working for a while, and an identity can only be renamed once a week."),
            ],
        ),
    }


def _render_help_table(intro: str, intro_html: str, commands: list[tuple[str, str]]) -> tuple[str, str]:
    body = intro + "\n\n" + "\n\n".join(f"{cmd}\n  - {desc}" for cmd, desc in commands)
    rows = "".join(f"<tr><td>{html.escape(cmd)}</td><td>{html.escape(desc)}</td></tr>" for cmd, desc in commands)
    formatted = (f"<p>{intro_html}</p><table><thead><tr><th>Command</th><th>Description</th></tr></thead>"
                 f"<tbody>{rows}</tbody></table>")
    return body, formatted


async def _help_viewer(app: FastAPI, sender: str) -> tuple[bool, Any]:
    """Whether ``sender`` is a bridge admin, and a test for which help rows
    they can run. Admins see every row. Everyone else is tested with the
    same gate the commands go through (``_third_party_refusal``), so the
    help never lists a command they would be refused."""
    config = app.state.config
    if sender and await is_admin(config, app.state.homeserver, sender):
        return True, lambda _command: True
    if not sender or not shadow_ids.is_third_party(config, sender):
        return False, lambda _command: True
    standing = await _third_party_standing(app, sender)
    p = config.appservice.command_prefix
    # At matrix-only, "[delete profile" is only for an ID kept from an earlier tier.
    nothing_to_delete = standing == shadow_ids.MATRIX_ONLY and not await app.state.repository.list_ids_for_user(sender)

    def can_run(command: str) -> bool:
        words = command[len(p):].split(None, 1) if command.startswith(p) else []
        keyword = words[0].lower() if words else ""
        if keyword == "help" or keyword not in _COMMAND_KEYWORD_SET:
            return True  # "[help" itself and asides are open to anyone
        argument = words[1] if len(words) > 1 else ""
        if nothing_to_delete and keyword == "delete":
            return False
        return _third_party_refusal(config, standing, keyword, argument) is None

    return False, can_run


async def _handle_help(app: FastAPI, room_id: str, argument: str = "", sender: str = "") -> None:
    """Sent as an ordinary message, not a notice, so it stands out. Lists
    only what ``sender`` can run: the Admin section is for bridge admins,
    and a third party doesn't see what their grant (or lack of one) keeps
    them from. A section with nothing left in it isn't offered, and asking
    for one gets the overview, as an unknown section does."""
    config = app.state.config
    p = config.appservice.command_prefix
    admin, can_run = await _help_viewer(app, sender)
    sections = {
        key: (title, blurb, visible)
        for key, (title, blurb, commands) in _help_sections(config).items()
        if (admin or key != "admin") and (visible := [row for row in commands if can_run(row[0])])
    }
    key = argument.strip().lower()
    intro = (f'Hi, I\'m the Nostr bridge! Start a message with "{p}" to give me a command (e.g. "{p}help"). '
             f'You can also tag me in place of "{p}":')
    intro_html = (f"Hi, I'm the Nostr bridge! Start a message with <code>{html.escape(p)}</code> to give me a "
                  f"command (e.g. <code>{html.escape(p)}help</code>). You can also tag me in place of "
                  f"<code>{html.escape(p)}</code>:")
    if key == "all":
        rows = [row for k, (_t, _b, commands) in sections.items() if k != "admin" for row in commands]
    elif key in sections:
        rows = sections[key][2]
    else:
        rows = [(f"{p}help {k}", blurb) for k, (_title, blurb, _cmds) in sections.items()]
        intro += f'\n\nRun "{p}help <section>" to see a section\'s own commands.'
        intro_html += f"</p><p>Run <code>{html.escape(p)}help &lt;section&gt;</code> to see a section's own commands."
    body, formatted = _render_help_table(intro, intro_html, rows)
    await notice(app, room_id, body, html_message=formatted, msgtype="m.text")


# -- create profile -----------------------------------------------------------


async def _finish_creating(
    app: FastAPI, room_id: str, sender: str, nostr_id: NostrId, *, profile_event: dict | None = None
) -> None:
    """After the ID row exists: its Profile Room, the user's other rooms,
    the identity events, and telling the user."""
    repository = app.state.repository
    owned = await repository.list_ids_for_user(sender)
    first = len(owned) == 1
    handle = _handle(app, nostr_id)
    prefix = app.state.config.appservice.command_prefix
    try:
        nostr_id = await create_profile_room(app, nostr_id, first=first)
    except HomeserverError:
        logger.warning("Could not create the Profile Room of %s", handle, exc_info=True)
        await notice(
            app,
            room_id,
            f"{handle} exists, but I couldn't create its Profile Room. "
            f'Run "{prefix}create profile {nostr_id.name}" again to retry.',
        )
        return
    await ensure_user_rooms(app, sender)
    if profile_event is not None:
        from bridge.keys import seed_profile_room

        try:
            await seed_profile_room(app, nostr_id, profile_event)
        except HomeserverError:
            logger.info("Could not start %s's Profile Room from its existing profile", handle, exc_info=True)
    try:
        await sync_identity(app, nostr_id)
    except HomeserverError:
        logger.warning("Could not publish the identity of %s yet", handle, exc_info=True)
    npub = nip19.npub_encode(nostr_id.pubkey)
    explanation = (
        "Its name, topic and avatar are your Nostr profile. Anything published from it is public on Nostr, "
        "even though the room itself is private."
    )
    active = await ids.active_id(app, sender)
    if active is not None and active.id == nostr_id.id:
        active_line = "It's your Active identity."
    else:
        number = ids.id_number(await repository.list_ids_for_user(sender), nostr_id)
        active_line = f'It isn\'t your Active identity; make it so with "{prefix}id {number}".'
    assert nostr_id.profile_room_id is not None
    await notice(
        app,
        room_id,
        f"Created your Nostr ID {handle} ({npub}) and invited you to its Profile Room {nostr_id.profile_room_id}. "
        f"{explanation} {active_line}",
        html_message=f"<p>Created your Nostr ID <strong>{html.escape(handle)}</strong> "
        f"(<code>{html.escape(npub)}</code>) and invited you to its Profile Room "
        f"{room_link_html(nostr_id.profile_room_id)}.</p><p>{html.escape(explanation)} {html.escape(active_line)}</p>",
    )


async def _already_yours(app: FastAPI, room_id: str, sender: str, nostr_id: NostrId) -> None:
    """Re-running create for an ID you have: the way back into your rooms."""
    await ensure_user_rooms(app, sender)
    nostr_id = await app.state.repository.get_id(nostr_id.id) or nostr_id
    handle = _handle(app, nostr_id)
    if nostr_id.profile_room_id:
        if await shadow_ids.effective_tier(app, nostr_id) == "shadow":
            # A third party's parked room: kept, but not theirs to use now.
            await notice(
                app, room_id,
                "You already have a profile room, but profile access isn't currently enabled for you. "
                "It's parked, not deleted -- ask an admin to grant full access again to use it.",
            )
            return
        await notice(
            app,
            room_id,
            f"{handle} is already yours. I've re-invited you to its Profile Room {nostr_id.profile_room_id} "
            "and your other bridge rooms.",
            html_message=f"<strong>{html.escape(handle)}</strong> is already yours. I've re-invited you to its "
            f"Profile Room {room_link_html(nostr_id.profile_room_id)} and your other bridge rooms.",
        )
    else:
        # A shadow ID (or an unlinked one): it becomes a full one, in place.
        await _finish_creating(app, room_id, sender, nostr_id)


async def _create(app: FastAPI, room_id: str, sender: str, name: str) -> None:
    try:
        nostr_id = await ids.create_id(app, sender, name)
    except ids.IdRejected as exc:
        await notice(app, room_id, f"Couldn't create {domains.handle(app.state.config, name)}: {exc.rejection.message}")
        return
    await _finish_creating(app, room_id, sender, nostr_id)


async def _offer_suggestion(app: FastAPI, room_id: str, sender: str, wanted: str, problem: ids.Rejection) -> None:
    """The default ID can't be used: say why, offer a close name to accept
    with "confirm", and show how to pick any name instead."""
    config = app.state.config
    prefix = config.appservice.command_prefix
    if problem.kind is ids.RejectionKind.INVALID:
        headline = f'"{wanted}" can\'t be used as a Nostr ID: {problem.message}'
    else:
        headline = problem.message
    suggestion = await ids.suggest_available(app, wanted, sender)
    create_any = f"{prefix}create profile <id>"
    if suggestion is None:
        await notice(app, room_id, f"⚠️ {headline}\nPick any ID you like: {create_any}")
        return
    plain = (
        f"⚠️ {headline}\n"
        f"1. Use {domains.handle(config, suggestion)} instead: reply \"confirm\" to this message.\n"
        f"2. Or pick any ID you like: {create_any}"
    )
    rich = (
        f"<p>⚠️ {html.escape(headline)}</p><ol>"
        f"<li>Use <strong>{html.escape(domains.handle(config, suggestion))}</strong> instead: reply "
        "<strong>confirm</strong> to this message.</li>"
        f"<li>Or pick any ID you like: <code>{html.escape(create_any)}</code></li></ol>"
    )
    if not room_id:  # the widget, where another name is as easily given
        await notice(app, room_id, f"{headline} {domains.handle(config, suggestion)} is free.")
        return
    await confirm.ask(
        app, room_id, action=CREATE_ID_ACTION, user=sender, args={"name": suggestion}, plain=plain, rich=rich,
        add_instruction=False,
    )


async def _handle_create(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    config = app.state.config
    prefix = config.appservice.command_prefix
    words = argument.split()
    if words and words[0].lower() == "room":
        await room_links.handle_create_room(app, room_id, sender, words[1] if len(words) > 1 else "")
        return
    if not words or words[0].lower() not in ("profile", "id"):
        await notice(app, room_id, f'Did you mean "{prefix}create profile"?')
        return
    if not ids.user_allowed(config, sender):
        await notice(app, room_id, "This server hasn't enabled Nostr IDs for your account.")
        return
    requested = words[1] if len(words) > 1 else None
    if requested is not None:
        name = domains.requested(config, sender, requested)
        if name is None:
            await notice(app, room_id, f"Your Nostr IDs are always @{domains.user_domain(config, sender)}.")
            return
    else:
        name = shadow_ids.default_id_name(config, sender)
    own = await app.state.repository.get_id_by_name(name)
    if own is not None and own.matrix_user_id == sender:
        await _already_yours(app, room_id, sender, own)
        return
    if requested is None:
        # A shadow ID that had to take another name (the default was
        # taken): still the one a bare "create profile" upgrades.
        owned = await app.state.repository.list_ids_for_user(sender)
        if len(owned) == 1 and not owned[0].profile_room_id:
            await _already_yours(app, room_id, sender, owned[0])
            return
    limit = await ids.limit_problem(app, sender, is_admin=await is_admin(config, app.state.homeserver, sender))
    if limit is not None:
        await notice(app, room_id, limit.message)
        return
    problem = await ids.check_new_name(app, name, sender)
    if problem is None:
        await _create(app, room_id, sender, name)
    elif requested is None:
        await _offer_suggestion(app, room_id, sender, name, problem)
    else:
        await notice(app, room_id, f"Couldn't create {domains.handle(config, name)}: {problem.message}")


async def _execute_create(app: FastAPI, room_id: str, sender: str, args: dict[str, Any]) -> None:
    """A "confirm" to a suggested ID: everything is checked again."""
    name = args.get("name")
    if not isinstance(name, str):
        return
    own = await app.state.repository.get_id_by_name(name)
    if own is not None and own.matrix_user_id == sender:
        await _already_yours(app, room_id, sender, own)
        return
    config = app.state.config
    limit = await ids.limit_problem(app, sender, is_admin=await is_admin(config, app.state.homeserver, sender))
    if limit is not None:
        await notice(app, room_id, limit.message)
        return
    await _create(app, room_id, sender, name)


# -- id: listing your identities, and which one is Active ------------------------
# As matrix-appservice-activitypub's ;id. "[profiles" and "[switch <x>" are
# kept as old spellings of "[id" and "[id <x>".


async def _handle_id(app: FastAPI, room_id: str, sender: str, argument: str = "") -> None:
    config = app.state.config
    p = config.appservice.command_prefix
    owned = await app.state.repository.list_ids_for_user(sender)
    if not owned:
        await notice(app, room_id, f'You don\'t have a Nostr identity yet -- run "{p}create profile" first.')
        return
    arg = argument.strip()
    if not arg or arg.lower() == "list":
        active = await ids.active_id(app, sender)
        lines = ["Your Nostr identities:"]
        for number, nostr_id in enumerate(owned, start=1):
            marker = " (active)" if active is not None and nostr_id.id == active.id else ""
            lines.append(f"{number}. {_handle(app, nostr_id)}{marker}")
        if len(owned) > 1:
            lines.append(f'Switch with "{p}id <number|id>".')
        await notice(app, room_id, "\n".join(lines))
        return
    target = await ids.find_own_id(app, sender, arg.split()[0])
    if target is None:
        await notice(app, room_id, f'No identity matching "{arg}" -- run "{p}id list" to see yours.')
        return
    await app.state.repository.set_active_id(sender, target.id)
    await notice(app, room_id, f"Active identity is now {_handle(app, target)}.")


async def _handle_switch(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    """The old "[switch <x>" (and the widget's switch button)."""
    if not argument.strip():
        argument = "list"
    await _handle_id(app, room_id, sender, argument)


# -- rename -------------------------------------------------------------------


async def _handle_rename(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    config = app.state.config
    prefix = config.appservice.command_prefix
    words = argument.split()
    if len(words) != 2:
        await notice(app, room_id, f'Usage: "{prefix}rename <number or ID> <new ID>", e.g. "{prefix}rename 2 qart".')
        return
    target = await ids.find_own_id(app, sender, words[0])
    if target is None:
        await notice(app, room_id, f'You don\'t have an ID "{words[0]}". "{prefix}id" lists yours.')
        return
    # A bare new name stays on the ID's own domain: renaming never moves
    # an ID unless the new name says so (and then only to their domain).
    current = domains.domain_of(config, target.name)
    new_name = domains.requested(config, sender, words[1], domain=current) or domains.requested(config, sender, words[1])
    if new_name is None:
        mine = domains.user_domain(config, sender)
        where = f"@{mine}" if mine == current else f"@{current} or @{mine}"
        await notice(app, room_id, f"Your Nostr IDs are always {where}.")
        return
    problem = await ids.rename_problem(app, target, new_name)
    if problem is not None:
        await notice(app, room_id, f"Can't rename {_handle(app, target)}: {problem.message}")
        return
    old_handle = _handle(app, target)
    new_handle = domains.handle(config, new_name)
    days = config.bridge.renamed_id_grace_days
    details = (
        "Your followers, posts and Profile Room stay; Nostr apps will show the new handle once they see your "
        f"updated profile. The old handle keeps working for {days} days, and stays reserved for you after that."
    )
    await confirm.ask(
        app,
        room_id,
        action=RENAME_ID_ACTION,
        user=sender,
        args={"id": target.id, "from": target.name, "to": new_name},
        plain=f"Rename {old_handle} to {new_handle}?\n{details}",
        rich=f"<p>Rename <strong>{html.escape(old_handle)}</strong> to <strong>{html.escape(new_handle)}</strong>?</p>"
        f"<p>{html.escape(details)}</p>",
    )


async def _execute_rename(app: FastAPI, room_id: str, sender: str, args: dict[str, Any]) -> None:
    id_ref, old, new = args.get("id"), args.get("from"), args.get("to")
    if not isinstance(id_ref, int) or not isinstance(old, str) or not isinstance(new, str):
        return
    target = await app.state.repository.get_id(id_ref)
    config = app.state.config
    if target is None or target.matrix_user_id != sender or target.name != old:
        await notice(app, room_id, f"{domains.handle(config, old)} has changed since; nothing was renamed.")
        return
    try:
        renamed = await ids.rename_id(app, target, new)
    except ids.IdRejected as exc:
        await notice(app, room_id, f"Can't rename {domains.handle(config, old)}: {exc.rejection.message}")
        return
    try:
        await sync_identity(app, renamed)
    except HomeserverError:
        logger.warning("Could not republish the profile of %s", renamed.name, exc_info=True)
    await notice(app, room_id, f"Renamed {domains.handle(config, old)} to {domains.handle(config, renamed.name)}.")


confirm.register(CREATE_ID_ACTION, _execute_create)
confirm.register(RENAME_ID_ACTION, _execute_rename)


# -- following ----------------------------------------------------------------


async def _actor(app: FastAPI, room_id: str, sender: str) -> NostrId | None:
    from bridge.interactions import acting_id

    actor = await acting_id(app, sender, room_id)
    if actor is None:
        prefix = app.state.config.appservice.command_prefix
        await notice(app, room_id, f'You need a Nostr ID first: "{prefix}create profile".')
    return actor


# The command message being handled, for what its text alone doesn't say:
# the pills behind an account's display name, and what it replies to.
_command_content: contextvars.ContextVar[dict | None] = contextvars.ContextVar("command_content", default=None)


async def _pubkey_of_user(app: FastAPI, user_id: str) -> str | None:
    """A ghost's account, or a local user's Active ID."""
    from bridge.remote import pubkey_of_ghost

    ghost = pubkey_of_ghost(app, user_id)
    if ghost is not None:
        return ghost
    if is_bridge_user(app.state.config, user_id):
        return None
    active = await ids.active_id(app, user_id)
    return active.pubkey if active is not None else None


async def _named_by_pill(app: FastAPI, argument: str, content: dict) -> str | None:
    """The account a pill names, when the argument is that pill (its text is
    a display name, which says nothing by itself), or a bare MXID."""
    from bridge.notes import pills

    text = argument.strip()
    for user_id, label in pills(content):
        label = label.strip()
        if text == user_id or (label and (text == label or text.startswith(label + " "))):
            pubkey = await _pubkey_of_user(app, user_id)
            if pubkey is not None:
                return pubkey
    first = text.split()[0] if text else ""
    if first.startswith("@") and ":" in first:
        return await _pubkey_of_user(app, first)
    return None


async def _replied_to_account(app: FastAPI, room_id: str, content: dict) -> str | None:
    """The account whose message the command answers: a real reply, not a
    thread's fallback link to its latest message."""
    relation = content.get("m.relates_to") or {}
    if relation.get("rel_type") == "m.thread" and relation.get("is_falling_back", True):
        return None
    target = reply_target_event_id(content)
    if target is None:
        return None
    try:
        replied = await app.state.homeserver.get_event(room_id, target, as_user_id=bot_mxid(app.state.config))
    except HomeserverError:
        return None
    from bridge.remote import pubkey_of_ghost

    return pubkey_of_ghost(app, (replied or {}).get("sender", ""))


async def _resolve(app: FastAPI, room_id: str, argument: str):
    """The account a command names (as an npub, handle, link, or a pill), or
    with none named, the one whose message it replies to, or the one the room
    is about: a Nostr account's room, or the other side of a DM room."""
    from bridge.follows import Reference, ReferenceError, resolve_reference

    content = _command_content.get() or {}
    repository = app.state.repository
    pubkey = (await _named_by_pill(app, argument, content) if argument.strip()
              else await _replied_to_account(app, room_id, content))
    if pubkey is not None:
        remote = await repository.get_remote_account(pubkey)
        return Reference(pubkey, remote.write_relays if remote else (), remote.nip05 if remote else None)
    if not argument.strip():
        remote = await repository.get_remote_account_for_room(room_id)
        if remote is not None:
            return Reference(remote.pubkey, remote.write_relays, remote.nip05)
        dm = await repository.get_dm_room_info(room_id)
        if dm is not None:
            remote = await repository.get_remote_account(dm[1])
            return Reference(dm[1], remote.write_relays if remote else (), remote.nip05 if remote else None)
        await notice(app, room_id, "Which account? Give an npub, an nprofile, a handle (name@domain), a profile link "
                                   "or a mention (pill) of them, reply to one of their messages, or run this in that "
                                   "account's room.")
        return None
    try:
        return await resolve_reference(app, argument.split()[0])
    except ReferenceError as exc:
        await notice(app, room_id, str(exc))
        return None


async def _account_label(app: FastAPI, pubkey: str, nip05: str | None = None) -> str:
    from bridge.remote import short_npub

    remote = await app.state.repository.get_remote_account(pubkey)
    return nip05 or (remote.nip05 if remote else None) or short_npub(pubkey)


async def _handle_follow(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    from bridge.follows import safe_follow

    reference = await _resolve(app, room_id, argument)
    if reference is None:
        return
    # The one command that makes a shadow ID for someone who has none.
    actor = await shadow_ids.ensure_shadow_id_and_tell(app, sender, room_id)
    if actor is None:
        prefix = app.state.config.appservice.command_prefix
        await notice(app, room_id, f'You need a Nostr ID first: "{prefix}create profile".')
        return
    if await app.state.repository.get_id_by_pubkey(reference.pubkey) is not None:
        await notice(app, room_id, "That's an ID on this server: join its Profile Room to follow it in Matrix.")
        return
    await notice(app, room_id, f"Following {await _account_label(app, reference.pubkey, reference.nip05)}…")
    remote, new, problem = await safe_follow(app, actor, reference)
    if remote is None:
        await notice(app, room_id, problem or "Couldn't follow that account.")
        return
    label = await _account_label(app, reference.pubkey, reference.nip05)
    handle = _handle(app, actor)
    what = "Now following" if new else "Already following"
    await notice(
        app, room_id, f"{what} {label} as {handle}. Its posts arrive in {remote.room_id}.",
        html_message=f"{what} <strong>{html.escape(label)}</strong> as {html.escape(handle)}. Its posts arrive in "
        f"{room_link_html(remote.room_id or '', label)}.",
    )


async def _handle_unfollow(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    from bridge.follows import unfollow

    actor = await _actor(app, room_id, sender)
    reference = await _resolve(app, room_id, argument) if actor else None
    if actor is None or reference is None:
        return
    label = await _account_label(app, reference.pubkey, reference.nip05)
    if await unfollow(app, actor, reference.pubkey):
        await notice(app, room_id, f"{_handle(app, actor)} no longer follows {label}.")
    else:
        await notice(app, room_id, f"{_handle(app, actor)} doesn't follow {label}.")


async def _handle_following(app: FastAPI, room_id: str, sender: str) -> None:
    actor = await _actor(app, room_id, sender)
    if actor is None:
        return
    pubkeys = await app.state.repository.list_follows(actor.id)
    if not pubkeys:
        await notice(app, room_id, f"{_handle(app, actor)} doesn't follow anyone yet.")
        return
    plain = [f"{_handle(app, actor)} follows:"]
    rich = [f"<p>{html.escape(_handle(app, actor))} follows:</p><ul>"]
    for pubkey in pubkeys:
        label = await _account_label(app, pubkey)
        remote = await app.state.repository.get_remote_account(pubkey)
        plain.append(f"- {label}")
        link = room_link_html(remote.room_id, label) if remote and remote.room_id else html.escape(label)
        rich.append(f"<li>{link}</li>")
    rich.append("</ul>")
    await notice(app, room_id, "\n".join(plain), html_message="".join(rich))


async def _handle_block(app: FastAPI, room_id: str, sender: str, argument: str, *, blocked: bool) -> None:
    from bridge.follows import block

    actor = await _actor(app, room_id, sender)
    reference = await _resolve(app, room_id, argument) if actor else None
    if actor is None or reference is None:
        return
    label = await _account_label(app, reference.pubkey, reference.nip05)
    changed = await block(app, actor, reference.pubkey, blocked)
    if blocked:
        await notice(app, room_id, f"{'Blocked' if changed else 'Already blocked'} {label} for {_handle(app, actor)}.")
    else:
        await notice(app, room_id, f"{'Unblocked' if changed else 'Not blocked:'} {label} for {_handle(app, actor)}.")


async def _handle_backfill(app: FastAPI, room_id: str, sender: str, argument: str, content: dict | None = None) -> None:
    """In an account's room: its latest posts. Inside a thread (or as a
    reply to a post) that's a Nostr conversation: that conversation's
    replies, as matrix-appservice-activitypub's ;backfill does."""
    from bridge.follows import backfill_posts, backfill_thread, thread_root_row
    from bridge.tasks import run_in_background

    count = int(argument.split()[0]) if argument.split() and argument.split()[0].isdigit() else 20
    if count > 100 and not await is_admin(app.state.config, app.state.homeserver, sender):
        count = 100
    root = await thread_root_row(app, room_id, content or {})
    if root is not None:
        await notice(app, room_id, f"Bringing in up to {count} replies in this conversation…")

        async def run_thread() -> None:
            found = await backfill_thread(app, root, count)
            await notice(app, room_id, f"Done: {found} replies brought in." if found else "No more replies found.")

        run_in_background(app, run_thread(), name=f"backfill thread {root.id[:8]}")
        return
    remote = await app.state.repository.get_remote_account_for_room(room_id)
    if remote is None:
        await notice(app, room_id, "Run this in a Nostr account's room, or inside a thread of a Nostr post.")
        return
    await notice(app, room_id, f"Bringing in up to {count} posts…")

    async def run() -> None:
        found = await backfill_posts(app, remote, count)
        await notice(app, room_id, f"Done: {found} posts brought in." if found else "No more posts found.")

    run_in_background(app, run(), name=f"backfill {remote.pubkey[:8]}")


async def _handle_dm(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    from bridge.dms import open_dm

    actor = await _actor(app, room_id, sender)
    reference = await _resolve(app, room_id, argument) if actor else None
    if actor is None or reference is None:
        return
    if await app.state.repository.get_id_by_pubkey(reference.pubkey) is not None:
        await notice(app, room_id, "That's an ID on this server: message its owner directly in Matrix instead.")
        return
    try:
        dm_room = await open_dm(app, actor, reference.pubkey)
    except HomeserverError:
        await notice(app, room_id, "Couldn't create the DM room just now; try again in a minute.")
        return
    label = await _account_label(app, reference.pubkey, reference.nip05)
    await notice(
        app, room_id, f"DMs with {label}, as {_handle(app, actor)}: {dm_room}",
        html_message=f"DMs with <strong>{html.escape(label)}</strong>, as {html.escape(_handle(app, actor))}: "
        f"{room_link_html(dm_room, 'open the room')}",
    )


# -- admin: bans ----------------------------------------------------------------

_DURATIONS = {"1h": 3600, "6h": 21600, "1d": 86400, "7d": 604800, "30d": 2592000}


async def _handle_ban(app: FastAPI, room_id: str, sender: str, argument: str, *, ban: bool) -> None:
    import ipaddress
    from datetime import timedelta

    if not await is_admin(app.state.config, app.state.homeserver, sender):
        await notice(app, room_id, "Only bridge admins can do that.")
        return
    guard = getattr(app.state, "spam", None)
    words = argument.split()
    if guard is None or not words:
        await notice(app, room_id, "Give an npub, a handle or an IP address.")
        return
    target = words[0]
    try:
        ipaddress.ip_address(target)
        kind, key, label = "ip", target, target
    except ValueError:
        reference = await _resolve(app, room_id, target)
        if reference is None:
            return
        kind, key, label = "pubkey", reference.pubkey, await _account_label(app, reference.pubkey, reference.nip05)
    if not ban:
        await guard.unban(kind, key)
        await notice(app, room_id, f"Unbanned {label}.")
        return
    rest = words[1:]
    duration = None
    if rest and (rest[0] in _DURATIONS or rest[0] == "forever"):
        duration = timedelta(seconds=_DURATIONS[rest[0]]) if rest[0] != "forever" else None
        rest = rest[1:]
    else:
        duration = timedelta(days=7)
    purge = bool(rest) and rest[0] == "purge"
    if purge:
        rest = rest[1:]
    reason = " ".join(rest) or f"banned by {sender}"
    await guard.ban(kind, key, duration, reason)
    removed = await purge_pubkey(app, key) if purge and kind == "pubkey" else 0
    until = "for good" if duration is None else f"for {words[1] if len(words) > 1 and words[1] in _DURATIONS else '7d'}"
    await notice(app, room_id, f"Banned {label} {until}." + (f" Removed {removed} of their events." if purge else ""))


async def purge_pubkey(app: FastAPI, pubkey: str) -> int:
    """Redact everything an account has in bridge rooms (and so remove it
    from the relay). Returns how many events went."""
    repository = app.state.repository
    rows = await repository.query_events({"authors": [pubkey]}, limit=10000, now=0,
                                         dm_readers=frozenset({"*"}), followed_readers=frozenset())
    removed = 0
    for row in rows:
        places = [(row.room_id, row.matrix_event_id)] if row.room_id and row.matrix_event_id else []
        places += await repository.list_mirrored_copies(row.id)
        for place_room, place_event in places:
            try:
                await app.state.homeserver.redact_event(place_room, place_event, as_user_id=bot_mxid(app.state.config), reason="Banned from the relay")
            except HomeserverError:
                logger.info("Could not redact %s", place_event, exc_info=True)
        await repository.delete_event(row.id)
        removed += 1
    return removed


async def _handle_bans(app: FastAPI, room_id: str, sender: str) -> None:
    if not await is_admin(app.state.config, app.state.homeserver, sender):
        await notice(app, room_id, "Only bridge admins can do that.")
        return
    guard = getattr(app.state, "spam", None)
    bans = await guard.list_bans() if guard else []
    if not bans:
        await notice(app, room_id, "No bans.")
        return
    lines = ["Bans:"] + [f"- {b.kind} {b.key}: until {b.until or 'forever'} ({b.reason})" for b in bans]
    await notice(app, room_id, "\n".join(lines))


# -- status -------------------------------------------------------------------


def _replied_post_events(content: dict) -> list[str]:
    """The events a command answers: the message it replies to, then the
    root of the thread it was sent in."""
    relation = content.get("m.relates_to") or {}
    found = [reply_target_event_id(content)]
    if relation.get("rel_type") == "m.thread":
        found.append(relation.get("event_id"))
    return list(dict.fromkeys(e for e in found if isinstance(e, str) and e))


def _counts_refresh_text(wait: float | None) -> str | None:
    """What a refresh command says about a post's counts, given what
    ``refresh_counts`` returned."""
    if wait is None:
        return None
    if wait <= 0:
        return "Fetching its likes and reposts now."
    minutes = max(1, round(wait / 60))
    return (
        "Its likes and reposts were fetched in the last few minutes, so they'll be fetched again in about "
        f"{minutes} minute{'s' if minutes != 1 else ''}."
    )


async def _handle_counts_refresh(app: FastAPI, room_id: str, *, explicit: bool) -> bool:
    """``refresh counts``, or a bare ``refresh`` as a reply to a mirrored
    post (or anything in its thread): refetch its counts now, at most once
    per ``bridge.post_counts_refresh_seconds`` (``bridge.post_counts``).
    Anyone the bridge answers, as in matrix-appservice-activitypub. False if
    a bare ``refresh`` isn't about another account's post, so the account
    refresh runs instead."""
    from bridge.post_counts import _COUNTED_KINDS, refresh_counts

    repository = app.state.repository
    post = None
    for event_id in _replied_post_events(_command_content.get() or {}):
        row = await repository.get_event_by_matrix_event(event_id)
        if row is not None and row.kind in _COUNTED_KINDS:
            post = row
            break
    if post is None or await repository.get_id_by_pubkey(post.pubkey) is not None:
        if not explicit:
            return False
        p = app.state.config.appservice.command_prefix
        await notice(app, room_id, "That's a post from here: its Matrix reactions are its counts." if post else
                     f'Reply to a post with "{p}refresh counts" to refetch its likes and reposts.')
        return True
    text = _counts_refresh_text(refresh_counts(app, post.id))
    await notice(app, room_id, text or "There are no counts to refresh on that post.")
    return True


async def _handle_refresh(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    """Admin repair: re-read a known account's profile and relay lists and
    re-apply them, even an unchanged profile, then its room, profile fields
    and (with the setting on) profile connections. This is how an existing
    ghost is cut over to MSC4607 connections, which are otherwise only set
    when a room is made or a handle changes. ``refresh counts``, or a bare
    ``refresh`` as a reply to another account's post, refreshes that post's
    counts instead (``_handle_counts_refresh``), for anyone."""
    from dataclasses import replace

    from bridge.homeserver_client import HomeserverError
    from bridge.remote import apply_profile_connections, apply_profile_fields, ensure_room, refresh

    words = argument.split()
    if words == ["counts"] or not words:
        if await _handle_counts_refresh(app, room_id, explicit=bool(words)):
            return
    if not await is_admin(app.state.config, app.state.homeserver, sender):
        await notice(app, room_id, "Only bridge admins can do that.")
        return
    reference = await _resolve(app, room_id, argument)
    if reference is None:
        return
    repository = app.state.repository
    remote = await repository.get_remote_account(reference.pubkey)
    label = await _account_label(app, reference.pubkey, reference.nip05)
    if remote is None:
        await notice(app, room_id, f"The bridge doesn't know {label} yet, so there's nothing to refresh.")
        return
    # Forget which profile was applied, so even an unchanged one is again.
    await repository.save_remote_account(replace(remote, profile_at=0))
    remote = await refresh(app, replace(remote, profile_at=0), force=True)
    try:
        remote = await ensure_room(app, remote)
    except HomeserverError:
        await notice(app, room_id, f"Couldn't make a room for {label}.")
        return
    await apply_profile_fields(app, remote)
    await apply_profile_connections(app, remote)
    await notice(app, room_id, f"Refreshed {await _account_label(app, remote.pubkey)}.")


async def _handle_status(app: FastAPI, room_id: str, sender: str) -> None:
    config = app.state.config
    domain = domains.user_domain(config, sender)
    lines: list[str] = []
    owned = await app.state.repository.list_ids_for_user(sender)
    if owned:
        active = await ids.active_id(app, sender)
        lines.append("Your Nostr IDs:")
        for number, nostr_id in enumerate(owned, start=1):
            marker = "  ← active" if active is not None and nostr_id.id == active.id else ""
            lines.append(f"{number}. {domains.handle(config, nostr_id.name)} ({nip19.npub_encode(nostr_id.pubkey)}){marker}")
    else:
        lines.append("You don't have a Nostr ID yet.")
    lines.append("")
    lines.append(f"Handles: name@{domain}")
    check = getattr(app.state, "nip05_self_check", None)
    if check is None:
        lines.append("Handle check: not run yet")
    else:
        ok, explanation, _when = check
        lines.append(f"Handle check: {'working' if ok else 'NOT working'} ({explanation})")
    lines.append(f"Relay: {domains.domain_relay_url(config, domain)}")
    if await is_admin(config, app.state.homeserver, sender):
        lines.append("")
        lines.append("Outgoing relay connections (admin):")
        connections = app.state.relay_pool.connections()
        if not connections:
            lines.append("  none open")
        for connection in connections:
            state = "connected" if connection.is_connected else f"not connected ({connection.last_error or 'idle'})"
            lines.append(f"  {connection.url}: {state}")
    await notice(app, room_id, "\n".join(lines))


# -- third-party access ([allow / [disallow / [allowed) -------------------------------
# As matrix-appservice-activitypub's ;allow. See bridge.shadow_ids for what
# the grants and tiers mean.

# Blocked for a third party at shadow tier whatever follows them: they make
# or change a profile, or reach someone privately.
_SHADOW_TIER_BLOCKED_ANY_ARG = frozenset({"dm", "backfill", "link", "unlink", "rename", "sync"})
# Blocked only with this first word after them.
_SHADOW_TIER_BLOCKED_EXACT = frozenset({("create", "profile"), ("create", "id"), ("create", "room")})


async def _third_party_standing(app: FastAPI, sender: str) -> str | None:
    """Where a third party stands for commands: ``"off"`` (third-party
    access is off), ``"full"``, ``"shadow"``, ``"matrix-only"``, or
    ``None`` (no grant of their own, or banned)."""
    if not app.state.config.bridge.third_party_access:
        return "off"
    return await shadow_ids.resolve_third_party_tier(app, sender)


def _third_party_refusal(config: Any, standing: str | None, keyword: str, argument: str) -> str | None:
    """Why a third party standing where ``standing`` says can't run
    ``keyword argument``, or None if they can. Shared by the command gate
    and ``[help``, which hides what this refuses."""
    words = argument.lower().split()
    first = words[0] if words else ""
    if keyword == "delete" and first == "profile":
        return None
    if standing == "off":
        return "Third-party access is currently disabled."
    if standing is None:
        return f"Commands are only available to users on {local_servers_text(config)}."
    if standing == shadow_ids.MATRIX_ONLY:
        return shadow_ids.MATRIX_ONLY_REFUSAL
    if standing == "shadow":
        p = config.appservice.command_prefix
        if keyword in _SHADOW_TIER_BLOCKED_ANY_ARG:
            return f'"{p}{keyword}" is disabled for third-party accounts at shadow tier.'
        if (keyword, first) in _SHADOW_TIER_BLOCKED_EXACT:
            return f'"{p}{keyword} {first}" is disabled for third-party accounts at shadow tier.'
    return None


async def _third_party_refused(app: FastAPI, room_id: str, sender: str, keyword: str, argument: str) -> bool:
    """The command gate. Users of this homeserver pass. A third party needs
    third-party access on and their own grant (mxid or homeserver: a room
    grant never covers commands, see ``bridge.shadow_ids``); at shadow
    tier they can't run the commands that make or change a profile, and at
    matrix-only tier nothing but ``[help`` (run before this gate). ``[delete
    profile`` is exempt: revoking a grant never deletes an ID, so its owner
    must always be able to delete it themselves. True if refused (and
    told)."""
    config = app.state.config
    if not shadow_ids.is_third_party(config, sender):
        return False
    standing = await _third_party_standing(app, sender)
    refusal = _third_party_refusal(config, standing, keyword, argument)
    if refusal is None:
        return False
    if standing == "off":
        logger.info("Ignoring a command from %s: third-party access is off", sender)
    elif standing is None:
        logger.info("Ignoring a command from %s, who isn't on this homeserver or allowed", sender)
    await notice(app, room_id, refusal)
    return True


_ALLOW_RULE_TYPES = ("mxid", "homeserver", "room")
_ALLOW_TIERS = shadow_ids.GRANT_TIERS
_MXID_RE = re.compile(r"^@[^:\s]+:[A-Za-z0-9.\-]+(?::\d+)?$")
_ROOM_ID_RE = re.compile(r"^!\S+$")  # v12 room IDs have no ":server"
_ROOM_ALIAS_RE = re.compile(r"^#[^:\s]+:[A-Za-z0-9.\-]+(?::\d+)?$")
# A server name: a domain, maybe with a port. Just enough to keep obvious
# garbage out of the grants.
_HOMESERVER_RE = re.compile(r"^[A-Za-z0-9.\-]+(?::\d+)?$")
ALLOW_HOMESERVER_ACTION = "allow_homeserver"


def _allow_usage(p: str) -> str:
    return (
        f"Usage: {p}allow mxid @user:example.org [full|shadow|matrix-only] [domain <domain>] | "
        f"{p}allow homeserver example.org [full|shadow|matrix-only] [domain <domain>] (tier defaults to shadow "
        "if omitted; matrix-only lets them into the bridge's rooms with nothing they do bridged; "
        "domain is where their new Nostr IDs go, one of this bridge's, and is kept if omitted) | "
        f"{p}allow room [!roomid:example.org|#alias:example.org] (always shadow -- passive content only, "
        "doesn't cover commands; room is optional if the CURRENT room is already bridged as something)"
    )


def _disallow_usage(p: str) -> str:
    return (
        f"Usage: {p}disallow mxid @user:example.org | {p}disallow homeserver example.org | "
        f"{p}disallow room [!roomid:example.org|#alias:example.org] (room is optional if the CURRENT room is "
        "already bridged as something)"
    )


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


async def bridged_as(app: FastAPI, room_id: str) -> str | None:
    """What the bridge already uses ``room_id`` for, or ``None``."""
    repository = app.state.repository
    if await repository.get_id_for_profile_room(room_id) is not None:
        return "someone's Profile Room"
    if await repository.get_remote_account_for_room(room_id) is not None:
        return "a Nostr account's room"
    if await repository.get_dm_room_info(room_id) is not None:
        return "a DM room"
    if await repository.get_state(f"concord:room:{room_id}"):
        return "a Concord channel room"
    if await repository.get_state(f"nip29:room:{room_id}"):
        return "a NIP-29 group room"
    if await repository.get_notifications_room_owner(room_id) is not None:
        return "a Notifications room"
    return None


async def _target_room(app: FastAPI, room_id: str, value: str | None, verb: str) -> str | None:
    """The room ``[allow room``/``[disallow room`` is about: the one named
    (an ID or an #alias), or with none named, this one if it's bridged."""
    p = app.state.config.appservice.command_prefix
    if value is None:
        if await bridged_as(app, room_id) is None:
            await notice(
                app, room_id,
                "This room isn't bridged as anything, so there's no room to default to here -- run "
                f'"{p}{verb} room <room_id_or_#alias>" naming the room.',
            )
            return None
        return room_id
    if _ROOM_ALIAS_RE.match(value):
        try:
            return await app.state.homeserver.resolve_room_alias(value)
        except HomeserverError as exc:
            await notice(app, room_id, f"Couldn't resolve {value}: {exc}")
            return None
    if _ROOM_ID_RE.match(value):
        return value
    await notice(app, room_id, f"{value} doesn't look like a valid room ID or alias (e.g. !roomid:example.org or "
                               "#alias:example.org).")
    return None


async def _handle_allow(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    """Grant access to a user, a homeserver, or one room's passive content."""
    config = app.state.config
    p = config.appservice.command_prefix
    if not await is_admin(config, app.state.homeserver, sender):
        await notice(app, room_id, "Only a bridge admin can manage third-party access.")
        return
    parts = argument.split()
    if not parts or parts[0].lower() not in _ALLOW_RULE_TYPES:
        await notice(app, room_id, _allow_usage(p))
        return
    rule_type = parts[0].lower()
    repository = app.state.repository
    lowered = [part.lower() for part in parts]
    if "domain" in lowered[1:] and rule_type == "room":
        await notice(app, room_id, "A room grant can't choose a domain. Grant the user (mxid) or their "
                                   "homeserver with one instead.")
        return
    domain = None
    if "domain" in lowered[2:]:
        at = lowered.index("domain", 2)
        if at != len(parts) - 2:
            await notice(app, room_id, _allow_usage(p))
            return
        domain = parts[at + 1].lower().rstrip(".")
        parts = parts[:at]
        if not domains.is_ours(config, domain):
            await notice(app, room_id, f'"{domain}" isn\'t one of this bridge\'s domains '
                                       f"({', '.join(domains.all_domains(config))}).")
            return
    if rule_type == "room":
        if len(parts) > 2:
            await notice(app, room_id, _allow_usage(p))
            return
        target = await _target_room(app, room_id, parts[1] if len(parts) == 2 else None, "allow")
        if target is None:
            return
        await repository.add_third_party_allow("room", target, "shadow", granted_by=sender, now=_now_iso())
        try:
            from bridge.domain_bots import joined_rooms

            joined = target in await joined_rooms(app)
        except HomeserverError:
            joined = True
        note = "" if joined else " Note: the bot isn't currently in this room, so this won't take effect until it is."
        await notice(
            app, room_id,
            f"Allowed any third party to post/react/reply from {target} (shadow tier, passive content only -- "
            f"commands still need their own mxid/homeserver grant).{note}",
        )
        return
    if len(parts) not in (2, 3):
        await notice(app, room_id, _allow_usage(p))
        return
    value = parts[1]
    tier = parts[2].lower() if len(parts) == 3 else "shadow"
    if tier not in _ALLOW_TIERS:
        await notice(app, room_id, f'"{parts[2]}" must be "full", "shadow" or "matrix-only".')
        return
    if rule_type == "mxid":
        if not _MXID_RE.match(value):
            await notice(app, room_id, f"{value} doesn't look like a valid MXID (e.g. @user:example.org).")
            return
        await repository.add_third_party_allow("mxid", value, tier, granted_by=sender, now=_now_iso(), domain=domain)
        await shadow_ids.load_grant_domains(app)
        await notice(app, room_id, f"Allowed {value} to use this bridge at {tier} tier.{_domain_note(domain)}")
        accept_pending_knocks_later(app, room_id, "Let in {n} knock(s) of theirs from before the grant.", mxid=value)
        return
    # A whole homeserver: everyone on a server you don't control, so confirmed first.
    if not _HOMESERVER_RE.match(value):
        await notice(app, room_id, f"{value} doesn't look like a valid homeserver domain.")
        return
    value = value.lower()
    if _is_own_homeserver(config, value):
        await notice(app, room_id, f"{value} is this bridge's own homeserver: its users are local and don't need a grant.")
        return
    undo = f"{p}disallow homeserver {value}"
    plain = (
        f"⚠️ This will let EVERY user on {value} use this bridge at {tier} tier -- that's every account on a "
        f'server you don\'t control, not just people you already trust. This can be undone later with "{undo}" '
        f'(though any identity already provisioned under it stays around until deleted -- see "{p}delete profile").'
        f"{_domain_note(domain)}"
    )
    rich = (
        f"<p>⚠️ This will let EVERY user on <strong>{html.escape(value)}</strong> use this bridge at {tier} tier "
        "-- that's every account on a server you don't control, not just people you already trust. This can be "
        f"undone later with <code>{html.escape(undo)}</code> (though any identity already provisioned under it "
        f"stays around until deleted).{html.escape(_domain_note(domain))}</p>"
    )
    await confirm.ask(app, room_id, action=ALLOW_HOMESERVER_ACTION, user=sender,
                      args={"homeserver": value, "tier": tier, "domain": domain}, plain=plain, rich=rich)


def _is_own_homeserver(config: Any, server: str) -> bool:
    """One of the names whose users are this bridge's local users (the
    homeserver's, and each ``same_homeserver`` additional domain's), which
    a homeserver grant would mean nothing for."""
    from bridge.additional_domains import is_local_server

    return is_local_server(config, server.rstrip("."))


def _domain_note(domain: str | None) -> str:
    return f" Their new Nostr IDs go on {domain}." if domain else ""


async def _execute_allow_homeserver(app: FastAPI, room_id: str, sender: str, args: dict[str, Any]) -> None:
    """A "confirm" to "[allow homeserver": a bridge-wide admin action, so
    whoever confirms must (still) be an admin."""
    homeserver, tier, domain = args.get("homeserver"), args.get("tier"), args.get("domain")
    if not isinstance(homeserver, str) or tier not in _ALLOW_TIERS or _is_own_homeserver(app.state.config, homeserver):
        return
    if domain is not None and not (isinstance(domain, str) and domains.is_ours(app.state.config, domain)):
        await notice(app, room_id, f"{domain} is no longer one of this bridge's domains; nothing was changed.")
        return
    if not await is_admin(app.state.config, app.state.homeserver, sender):
        await notice(app, room_id, "Only a bridge admin can confirm this.")
        return
    await app.state.repository.add_third_party_allow(
        "homeserver", homeserver, tier, granted_by=sender, now=_now_iso(), domain=domain
    )
    await shadow_ids.load_grant_domains(app)
    await notice(app, room_id, f"Allowed every user on {homeserver} to use this bridge at {tier} tier.{_domain_note(domain)}")
    accept_pending_knocks_later(
        app, room_id, "Let in {n} knock(s) from that homeserver from before the grant.", homeserver=homeserver
    )


confirm.register(ALLOW_HOMESERVER_ACTION, _execute_allow_homeserver)


async def _handle_disallow(app: FastAPI, room_id: str, sender: str, argument: str) -> None:
    """Take a homeserver or room grant away, or ban one user (a stored ban
    outranks their homeserver's grant and any room's). Immediate: it can
    only narrow access. Never deletes an ID made under the grant."""
    config = app.state.config
    p = config.appservice.command_prefix
    if not await is_admin(config, app.state.homeserver, sender):
        await notice(app, room_id, "Only a bridge admin can manage third-party access.")
        return
    parts = argument.split()
    if not parts or parts[0].lower() not in _ALLOW_RULE_TYPES:
        await notice(app, room_id, _disallow_usage(p))
        return
    rule_type = parts[0].lower()
    repository = app.state.repository
    if rule_type == "room":
        if len(parts) > 2:
            await notice(app, room_id, _disallow_usage(p))
            return
        target = await _target_room(app, room_id, parts[1] if len(parts) == 2 else None, "disallow")
        if target is None:
            return
        await repository.remove_third_party_allow("room", target)
        await notice(
            app, room_id,
            f"Removed the room grant for {target}. Any identity already provisioned under it stays around until "
            f'deleted (see "{p}allowed" to see current grants).',
        )
        return
    if len(parts) != 2:
        await notice(app, room_id, _disallow_usage(p))
        return
    value = parts[1]
    if rule_type == "mxid":
        if not _MXID_RE.match(value):
            await notice(app, room_id, f"{value} doesn't look like a valid MXID (e.g. @user:example.org).")
            return
        await repository.set_third_party_ban(value, granted_by=sender, now=_now_iso())
        await shadow_ids.load_grant_domains(app)
        await notice(
            app, room_id,
            f"Banned {value} from this bridge. This overrides any homeserver- or room-level grant for them "
            f'specifically -- to lift it, run "{p}allow mxid {value} full|shadow" again.',
        )
        return
    value = value.lower()
    await repository.remove_third_party_allow("homeserver", value)
    await shadow_ids.load_grant_domains(app)
    await notice(
        app, room_id,
        f"Removed the homeserver grant for {value}. Any identity already provisioned under it stays around until "
        f'deleted (see "{p}allowed" to see current grants).',
    )


async def _handle_allowed(app: FastAPI, room_id: str, sender: str) -> None:
    config = app.state.config
    if not await is_admin(config, app.state.homeserver, sender):
        await notice(app, room_id, "Only a bridge admin can view third-party access grants.")
        return
    grants = await app.state.repository.list_third_party_allows()
    switch = "on" if config.bridge.third_party_access else "off"
    if not grants:
        await notice(app, room_id,
                     f"No third-party access grants (bridge.third_party_access is {switch}) -- everyone stays local-only.")
        return
    lines = [f"Third-party access is {switch}.", ""]
    for rule_type in _ALLOW_RULE_TYPES:
        matching = [g for g in grants if g.rule_type == rule_type]
        if matching:
            lines.append(f"{rule_type}:")
            lines.extend(f"- {g.value}: {g.tier}{f', on {g.domain}' if g.domain else ''} (by {g.granted_by})"
                         for g in matching)
    await notice(app, room_id, "\n".join(lines))


# -- dispatch -----------------------------------------------------------------


async def maybe_handle_command(request: Request, event: dict) -> bool:
    """Returns True if the message addressed the bot (and so is handled,
    whether or not a recognized command was found in it)."""
    if event.get("type") != "m.room.message":
        return False
    app = request.app
    config = app.state.config
    content = event.get("content") or {}
    sender = event.get("sender", "")
    room_id = event.get("room_id", "")
    if not sender or not room_id:
        return False
    if is_aside(content, config):
        return True  # "[ ...": kept out of Nostr, and not answered
    if not message_addresses_bot(content, config):
        # Another bot's command: not ours to answer, and never a post.
        return message_addresses_other_bot(content, config)
    if is_bridge_user(config, sender):
        return True

    prefix = config.appservice.command_prefix
    parsed = _extract_prefixed_command(content, config)
    if parsed is None:
        # Tagged: the keyword can be anywhere on the first line.
        match = _COMMAND_RE.search(first_line(content))
        parsed = (match.group(1).lower(), match.group(2).strip()) if match else None
    if parsed is None:
        residue = first_line(content)
        for mxid in all_bot_mxids(config):
            residue = residue.replace(mxid, "")
        for name in (config.appservice.bot_display_name, config.appservice.bot_localpart):
            if name:
                residue = residue.replace(name, "")
        if residue.strip(" \t@:,"):
            await notice(app, room_id, f'Not sure what you mean. Try "{prefix}help" to see what I can do.')
        else:
            await _handle_help(app, room_id, "", sender)
        return True

    keyword, argument = parsed
    token = _command_content.set(content)
    try:
        await _run_command(app, room_id, sender, keyword, argument, content)
    finally:
        _command_content.reset(token)
    return True


async def _run_command(app: FastAPI, room_id: str, sender: str, keyword: str, argument: str, content: dict) -> None:
    config = app.state.config
    prefix = config.appservice.command_prefix
    if keyword == "help":
        await _handle_help(app, room_id, argument, sender)
        return
    if await _third_party_refused(app, room_id, sender, keyword, argument):
        return
    if keyword == "allow":
        await _handle_allow(app, room_id, sender, argument)
    elif keyword == "disallow":
        await _handle_disallow(app, room_id, sender, argument)
    elif keyword == "allowed":
        await _handle_allowed(app, room_id, sender)
    elif keyword == "posters":
        from bridge.profile_posters import handle_command as handle_posters

        await handle_posters(app, room_id, sender, argument)
    elif keyword == "set":
        from bridge.user_settings import SettingError, describe

        try:
            message = await describe(app.state.repository, sender, argument.strip(), prefix)
        except SettingError as error:
            message = str(error)
        await notice(app, room_id, message)
    elif keyword == "status":
        await _handle_status(app, room_id, sender)
    elif keyword == "create":
        await _handle_create(app, room_id, sender, argument)
    elif keyword in ("id", "profiles"):
        await _handle_id(app, room_id, sender, argument)
    elif keyword == "switch":
        await _handle_switch(app, room_id, sender, argument)
    elif keyword == "rename":
        await _handle_rename(app, room_id, sender, argument)
    elif keyword == "join":
        from bridge import groups
        from bridge.concord import handle_join

        reference = groups.parse_reference(argument)
        if reference is not None:
            await groups.handle_join(app, room_id, sender, reference)
        else:
            await handle_join(app, room_id, sender, argument)
    elif keyword == "leave":
        from bridge.communities import handle_leave

        await handle_leave(app, room_id, sender, argument)
    elif keyword == "concord":
        from bridge.concord_owner import handle_command as handle_concord

        await handle_concord(app, room_id, sender, argument)
    elif keyword == "play":
        from bridge.games_room import handle_play

        await handle_play(app, room_id, sender, content, argument)
    elif keyword == "delete":
        await id_deletion.handle_delete(app, room_id, sender, argument)
    elif keyword == "sync":
        from bridge.profile_sync import handle_command as handle_sync

        await handle_sync(app, room_id, sender, argument)
    elif keyword in ("link", "unlink"):
        handler = room_links.handle_link if keyword == "link" else room_links.handle_unlink
        await handler(app, room_id, sender, argument)
    elif keyword == "follow":
        await _handle_follow(app, room_id, sender, argument)
    elif keyword == "unfollow":
        await _handle_unfollow(app, room_id, sender, argument)
    elif keyword == "following":
        await _handle_following(app, room_id, sender)
    elif keyword in ("block", "unblock"):
        await _handle_block(app, room_id, sender, argument, blocked=keyword == "block")
    elif keyword == "backfill":
        await _handle_backfill(app, room_id, sender, argument, content)
    elif keyword == "refresh":
        await _handle_refresh(app, room_id, sender, argument)
    elif keyword == "dmfilter":
        from bridge.dm_filters import handle_command

        await handle_command(app, room_id, sender, argument)
    elif keyword == "dm":
        await _handle_dm(app, room_id, sender, argument)
    elif keyword in ("ban", "unban"):
        await _handle_ban(app, room_id, sender, argument, ban=keyword == "ban")
    elif keyword == "bans":
        await _handle_bans(app, room_id, sender)
    elif keyword == "widget":
        from bridge.room_widget import add_bridge_widget

        added = await add_bridge_widget(app, room_id, sender)
        await notice(app, room_id, "Added the Nostr widget to this room." if added else
                     "Couldn't add the widget here: the bot needs permission to change room settings.")
    elif keyword == "import" and (not argument.split() or argument.split()[0].lower() not in ("key", "keys")):
        from bridge.importing import handle_import

        await handle_import(app, room_id, sender, argument)
    elif keyword in ("import", "export"):
        await notice(
            app, room_id,
            f"Keys never go through chat messages: a homeserver stores those unencrypted. Open the Nostr widget "
            f'(add it with "{prefix}widget" if this room doesn\'t have it) to {"import a key or connect a remote signer" if keyword == "import" else "export a key"}.',
        )
    return
