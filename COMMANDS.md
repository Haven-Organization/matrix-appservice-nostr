# Commands

A message is a command when it starts with the command prefix (`[` by default, `appservice.command_prefix`) followed straight away by a command, or when it tags the bot (`@nostrbot:example.org status`). Only the first line counts, and case doesn't matter. A `[` followed by anything else (`[citation needed]`) is an ordinary message. A command sent in a Profile Room is never published.

- Every command **except `[help` and `[delete profile`** only works for users of the bridge's own homeserver, unless a bridge admin has allowed them: an exact MXID or a whole homeserver (see [`[allow`](#allow-mxidhomeserverroom-value-fullshadowmatrix-only)). Anyone else is told commands aren't available to them. The whole feature can be switched off with `bridge.third_party_access` (on by default, see [CONFIG.md](CONFIG.md)). This stops someone on another server from squatting names on your domain or using your bridge's reputation, while letting an admin open it up to people they trust.
- An allowed user of another homeserver gets one of three tiers, set per grant: **shadow** (the default): `[follow`, `[join` and replying, reacting and voting, as a Nostr ID the bridge makes for them that always mirrors their Matrix display name and avatar; no `[create profile`/`[create room`/`[link`/`[unlink`/`[rename`, no `[dm`, no `[backfill`. Or **full**: the ability to make their own profiles with `[create profile`, after which they're like a local user. Or **matrix-only**: into the bridge's rooms, but no Nostr identity, nothing they do bridged and no commands but `[help`. A local user goes through the same shadow stage automatically, with no grant involved: it's how every ID starts until `[create profile` (see [Shadow IDs](#shadow-ids)).

The same sections are shown by `[help`, laid out like matrix-appservice-activitypub's. Keep this file and `_help_sections` in `bridge/commands.py` in sync.

Where a command takes an `<account>`, any of these work: `npub1…`, `nprofile1…`, a 64-character hex key, a handle (`name@domain`, or a bare `domain` for `_@domain`), or a link to a profile on a Nostr website. Or a mention (pill) of the account's user, or of a local user (their Active ID). Left out, the account is the one whose message the command replies to (a reply, not just a message in its thread), or in a Nostr account's room, or a DM room with one, that account: `[follow`, `[unfollow`, `[block`, `[unblock` and `[dm` then mean it.

## Contents

- [Profile](#profile)
  - [`[create profile`](#create-profile)
  - [`[create profile <id>`](#create-profile-id)
  - [`[id [<number|id>]`](#id-numberid)
  - [`[create room <number or id>`](#create-room-number-or-id)
  - [`[posters [add|remove <user>]`](#posters-addremove-user)
  - [`[sync profile [on|off]`](#sync-profile-onoff)
- [General](#general)
  - [`[help [section]`](#help-section)
  - [`[ <message>`](#-message)
  - [`[follow <account>`](#follow-account)
  - [`[unfollow <account>`](#unfollow-account)
  - [`[following`](#following)
  - [`[dm <account>`](#dm-account)
  - [`[join <invite link>`](#join-invite-link)
  - [`[leave [<community or group>]`](#leave-community-or-group)
  - [`[concord`](#concord)
  - [`[play [<link>]`](#play-link)
  - [`[import <link|nevent|note|naddr>`](#import-linkneventnotenaddr)
  - [`[refresh counts`](#refresh-counts-reply-to-a-post)
- [Advanced/Maintenance](#advancedmaintenance)
  - [`[backfill [N]`](#backfill-n)
  - [`[block <account>`](#block-account)
  - [`[unblock <account>`](#unblock-account)
  - [`[dmfilter`](#dmfilter)
  - [`[widget`](#widget)
  - [`[import key`](#import-key)
  - [`[export key`](#export-key)
  - [`[status`](#status)
  - [`[set`](#set)
- [Admin](#admin)
  - [`[ban <npub, handle or IP> [duration] [purge] [reason]`](#ban-npub-handle-or-ip-duration-purge-reason)
  - [`[unban <npub, handle or IP>`](#unban-npub-handle-or-ip)
  - [`[bans`](#bans)
  - [`[refresh [npub or handle]`](#refresh-npub-or-handle)
  - [`[allow`](#allow-mxidhomeserverroom-value-fullshadowmatrix-only)
  - [`[disallow`](#disallow-mxidhomeserverroom-value)
  - [`[allowed`](#allowed)
  - [`[concord detach [<community>]`](#concord-detach-community)
- [⚠️ Danger Zone](#️-danger-zone)
  - [`[link <number or id> [keep]`](#link-number-or-id-keep)
  - [`[unlink <number or id>`](#unlink-number-or-id)
  - [`[rename <number or id> <new id>`](#rename-number-or-id-new-id)
  - [`[delete profile [<number|id>]`](#delete-profile-numberid)
- [IDs, and which one is used](#ids-and-which-one-is-used)
- [Shadow IDs](#shadow-ids)

## Profile

Setting up and maintaining your own Nostr identities.

### `[create profile`

Creates a Nostr ID named after your Matrix username: `@alice:example.org` gets `alice@<bridge.domain>`. The ID gets:

- a new key,
- a **Profile Room**, whose name, topic and avatar (and banner, MSC4221) are the ID's Nostr profile. Change them and the profile on Nostr follows.
- a NIP-05 handle that Nostr apps can look up.

You're invited to the Profile Room, your space and your notifications room. Your first ID becomes your active one.

If your Matrix username can't be a Nostr ID (Nostr IDs can only contain lowercase letters, digits, dashes, underscores and dots), or someone else already has that name, the bot says why and offers a close alternative (`q+test` → `q-test`, or `bob` → `bob-2`). Reply **confirm** to that message to take it, or choose any name with `[create profile <id>`.

Run it again for one you already have, and you're re-invited to its Profile Room and your other bridge rooms. That's the way back in if you left one.

To make an ID from a key you already have, use the [widget](#widget) instead.

### `[create profile <id>`

The same, with a name you choose: `[create profile qart` creates `qart@<bridge.domain>`. The name must:

- use only lowercase letters, digits, dashes, underscores and dots, starting and ending with a letter or digit,
- be between `bridge.id_min_length` and `bridge.id_max_length` characters (1 to 32 by default),
- not be reserved (`admin`, `support`, `nostr`, ... and `bridge.reserved_ids`), though a name on the built-in list is yours if it is your own Matrix username (`@root` may take `root`),
- not be taken by another ID, or retired from someone else's,
- not be another user's Matrix username: `bob` is kept for `@bob`.

Each user can have up to `bridge.max_ids_per_user` IDs (5 by default; bridge admins aren't limited). An ID after your first isn't made Active; use `[id` for that. Its Profile Room is named after the ID rather than after you, since a second identity is usually meant to look different.

### `[id [<number|id>]`

Lists your Nostr identities, numbered in the order you created them, with the Active one marked:

```
Your Nostr identities:
1. q@example.org (active)
2. qbot@example.org
Switch with "[id <number|id>".
```

`[id <number|id>` makes one of them Active: `[id 2`, `[id qbot` or `[id qbot@example.org`. `[id list` is the same as `[id`. The numbers are also what `[rename`, `[link`, `[unlink` and `[create room` take. (`[profiles` and `[switch` are older names for these.)

### `[create room <number or id>`

Makes a new Profile Room for an ID that has none (after `[unlink`), starting from the ID's current profile, and invites you to it.

### `[posters [add|remove <user>]`

**Syntax:** `[posters`, `[posters add @user:example.org` or `[posters remove @user:example.org`, run in a Profile Room.

Lets other Matrix users, from this homeserver or any other, post as the room's ID from that room. `[posters` lists them (anyone in the room can ask); `add` and `remove` are for the ID's owner or a bridge admin. Someone added who isn't in the room is invited. You can't add yourself (the owner already posts as the ID) or the bridge's bot or ghosts.

An allowed poster's messages in that room are handled exactly like the owner's: posts, replies, polls, media and votes all go out signed as the room's ID, never as their own. Their reactions are the exception: a like, an emoji reaction or a 🔁 repost is theirs, signed by their own ID (made for them if they have none), so the room's ID never likes or reposts something just because a poster reacted. They can edit or delete only what they posted; the owner can still delete anything there. Nothing changes for them anywhere else. Removing someone stops it at once, and what they already posted stays. If the owner's ID is parked (a user of another homeserver without full access), its posters are parked too. Deleting the ID forgets its list.

### `[sync profile [on|off]`

**Syntax:** `[sync profile` (says whether it's on), `[sync profile on` or `[sync profile off`, run in a Profile Room.

Profile sync keeps the room's name, avatar and banner following its owner's global Matrix profile (the banner is the `chat.commet.profile_banner` profile field). Turning it on applies the global profile straight away; after that, a change is picked up when your name or avatar changes in the room, and by a check every `bridge.profile_sync_interval_minutes`, which also catches banner changes. The topic (your bio) is never touched. Only the room's owner or a bridge admin can turn it on or off. The widget's Create Profile turns it on with its "Sync name, avatar and banner" box. The bot only sets what you could set in the room yourself, and says so if it needs more power there.

## General

Following, messaging, and everyday commands. These act as your Active identity, or as the room's identity inside one of your Profile Rooms or DM rooms.

### `[help [section]`

Without a section, lists the sections with a line about each. `[help <section>` shows that section's commands, as a table: `[help profile`, `[help general`, `[help advanced`, `[help admin` (bridge admins only) or `[help danger`. `[help all` shows every section but Admin.

Help only lists what you can run. The Admin section is shown to bridge admins only. A third party at shadow tier doesn't see the commands that tier blocks; one at matrix-only tier sees only `[help`, asides and (if they have an ID from an earlier tier) `[delete profile`; and one without a grant (or while third-party access is off) sees only `[help`, asides and `[delete profile`. A section with nothing left in it isn't listed, and asking for it shows the list of sections, as an unknown section name does.

### `[ <message>`

An aside. A message that starts with `[` and a space (or with one of the other bots' prefixes and a space, or is just a prefix) stays in Matrix: it isn't posted to Nostr, and no bot answers it. `[ help` is an aside too, not a command.

Replies don't need it: a reply (or an explicit reply inside a thread) to a message that isn't a Nostr post stays in Matrix as well. So you can chat with someone you've invited to your Profile Room without posting by accident. A message an app marks as chat (`"software.haven.social.chat": true`, as Haven's Profile Room chat does) also stays in Matrix, reply or not. The bot's own messages (answers, warnings, the welcome) carry the same mark, so they show in the chat and not among the posts, except in a thread, where they stay with the thread.

### `[follow <account>`

Follows a Nostr account: `[follow npub1…`, `[follow alice@example.com`. The bot answers with a link to the account's room, where its posts arrive, and invites you to it. Its latest posts (`nostr.backfill_on_follow`, 20 by default) are brought in. The ID's follow list is published with the account in it.

An ID on this server can't be followed this way: join its Profile Room instead.

### `[unfollow <account>`

Stops following the account, and publishes the ID's follow list without it. Leaving the account's room does the same, for each of your IDs that followed it.

### `[following`

Lists the accounts the ID follows, with links to their rooms.

### `[dm <account>`

Opens a DM room with the account, as the ID, and invites you to it. Run it again to be re-invited. Messages there are sent as NIP-17 private DMs. An ID on this server can't be DMed this way: message its owner in Matrix.


### `[join <invite link | group>`

Joins a Concord community (the encrypted, Discord-style communities of Armada, Vector and other apps) from its invite link (`https://armada.buzz/invite/naddr1…#…`, or any other site's), as your Active identity. The bridge makes a Space for the community and a room for each channel you can read, invites you to the Space (join the channels you want from there; nobody is invited to them), and brings in each channel's recent messages. What you say in those rooms goes to the community, encrypted for it.

When someone invites one of your identities directly from a Concord app (a Direct Invite, sent to its npub rather than as a link), the bot tells you in your notifications room. `[join <community name>` accepts it, as the identity that was invited. Accepting it in a Concord app signed in as that identity (poster.place, Armada) works too: the bridge notices within a couple of minutes and invites you to the community's Space. Nothing is joined until you accept it one way or the other.

Concord communities are end-to-end encrypted, but the bridge can't encrypt Matrix rooms, so their messages are stored readable on this homeserver. The bot says so when you join. Identities that sign through a remote signer (NIP-46) can't join yet. To make a community of your own, add channels, or invite people, see [`[concord`](#concord).

It also joins NIP-29 groups (the relay-hosted groups of Flotilla, Chachi, 0xchat and others), by their `naddr1…` link (with `?invite=<code>` for a closed group) or as `relay.example'groupid`. The bridge sends the relay your join request, makes a room for the group in a Space for its relay, and brings in its recent messages. What you say there goes to the group as you.

### `[leave [<community or group>]`

Leaves a Concord community or NIP-29 group, with every identity of yours that's in it. Name it, or run it in one of its rooms. For a NIP-29 group, the bridge sends the relay a leave request (kind 9022); for a Concord community, it posts a Leave on the community's Guestbook and takes it off your identity's Concord community list, so your other Concord apps stop showing it. Either way you're taken out of its rooms. The owner of a community made here can't leave it. The widget's Communities section has a Leave button too.

### `[concord`

Making and running Concord communities (the encrypted, Discord-style communities of Armada, Vector and poster.place), and inviting people to them. `[concord` on its own lists the communities you own and these commands.

**`[concord create <name>`** makes a community owned by your Active identity: a Space with a `#general` room, readable in Armada, Vector and other Concord apps. It's also added to your Concord community list, so those apps, signed in as the same identity, show it.

**`[concord channel <name> [in <community>]`**, run in an existing room, adds a channel to a community and makes that room its Matrix side. `<name>` is what the channel is called in Concord apps.

- It works in a community you made here, and in one you joined where your identity has a role that can manage channels. A joined community has to be one from before Concord's staff keys, as made by older versions of Armada; newer ones aren't supported yet.
- `in <community>` names the community, by its full name (any case). Leave it out if you manage channels in only one, or if the room is already in the community's Space.
- The room keeps its name, avatar, join rules and power levels, and is added to the community's Space. Its topic becomes the channel's topic.
- Messages from then on go to the channel; earlier ones stay in Matrix. Anyone on this homeserver who talks there joins the community with their Nostr identity (a shadow one is made for anyone without one). People from other homeservers need [`[allow room`](#allow-mxidhomeserverroom-value-fullshadowmatrix-only) there too.
- Nobody is invited to it: like every channel, it's listed in the community's Space, and members join it from there if they want.
- You have to be able to change the room's settings. It can't be end-to-end encrypted, or already bridged as something else.

**`[concord move <channel> [in <community>]`**, run in a room you moderate (or anywhere, by a bridge admin), makes that room a channel's Matrix side in place of the room it has, in any community you're in (not only ones you manage: nothing changes in the community itself). The new room goes into the community's Space and the old one comes out of it, keeping its history; nothing said there reaches the community any more. The new room can be on another homeserver once the bot is in it, as long as it isn't end-to-end encrypted; people from other homeservers need [`[allow room`](#allow-mxidhomeserverroom-value-fullshadowmatrix-only) there before their messages go out.

**`[concord rename <new name>`**, run in a channel's room, renames the channel in the community. It needs the same right as adding one. A room you attached keeps its own Matrix name.

**`[concord topic`**, run in a room you attached, gives the channel the room's current topic. It happens on its own too: when someone who can manage the community's channels changes the room's topic in Matrix, the channel's topic follows. It's written as both the channel's `topic` and its `description`, which is the field Armada-based apps like poster.place show.

**`[concord link [label] [in <community>]`** makes an invite link to a community you own (`https://armada.buzz/invite/naddr1…#…`), which opens in Armada, Vector, poster.place, or here with `[join`. Anyone with it can join. **`[concord links`** lists the live ones by number, and **`[concord revoke <number>`** retires one; people who already joined with it stay members.

**`[concord invite <who> [in <community>]`** invites one person directly, to a community you own or joined. `<who>` is an npub, a NIP-05 name (`name@domain`), a mention (pill) of their Matrix ghost, or a reply to one of their messages. The invite goes to them over Nostr, encrypted for them, and shows up in their Concord app. Inviting their ghost to the community's Space or one of its rooms from your Matrix client does the same. Someone with an identity on this server is invited to the Space in Matrix instead.

A bridge admin can take a whole community off the bridge with [`[concord detach`](#concord-detach-community).

Not supported yet: roles, bans, private channels and rekeys. A community you joined before this bridge kept its owner's details can't be invited to with `[concord invite` until you `[join` it again.

### `[play [<link>]`

`[play` on its own (not as a reply) puts the Nostr Games widget back in your Games room, if you took it out.

Send it as a reply to a game post (a webxdc mini app, marked 🎮) in any room, or give a link to a game post (on ditto.pub, say), or its `nevent`/`note`/`naddr`: the post is brought in as `[import` would, then opened. The game opens in your Games room, a room the bridge makes for you the first time and invites you back to if you left. It plays in the room's Nostr Games widget, and the next `[play` replaces it. Games need a Matrix client with widgets, such as Element Web or Desktop. Moves are posted as your Active identity. Only when `webxdc.enabled` is on.

The first time a game is opened, it gets a card in the Games room (its cartridge picture, name and description), with the bot's 🎮 on it. Toggle your own 🎮 on the card to load that game again, without a new message.

### `[import <link|nevent|note|naddr>`

Brings one Nostr post into Matrix without following its author, like matrix-appservice-activitypub's `;import <url>`. Give a link to the post on any Nostr website (`https://njump.me/nevent1…`, `https://ditto.pub/naddr1…`), or the `nevent`, `note` or `naddr` itself (`nostr:` in front works too). An `naddr` is a long-form article: its newest version is brought in.

- A reply is threaded into its conversation: its ancestors are fetched up the thread (up to 10) until one is already here, or the root is reached and goes into its author's room. `[backfill` in that room brings in more.
- Anything else goes into its author's room, which is made if needed.
- A post that's already here isn't brought in twice.

You're invited to the room, and the bot replies with a link to the post. It needs a Profile Room of your own (a shadow ID isn't enough), as does the widget's Import button. `[import key` is still about keys.

### `[refresh counts` (reply to a post)

**Syntax:** `[refresh counts` sent as a reply to another account's mirrored post, or to anything inside its thread. A bare `[refresh` sent the same way does this too.

**What it does:** Refetches the post's like, repost, reply and zap counts from relays and updates the counts Haven shows (`software.haven.post_counts`, see `bridge.post_counts` in [CONFIG.md](CONFIG.md#bridge)).

**Who can run it:** Anyone the bridge answers, as in matrix-appservice-activitypub.

**Notes:** At most once per post every `bridge.post_counts_refresh_seconds` (5 minutes by default), the same limit likes and reposts use. Asked again sooner, the bridge says how long until the next fetch and does it then.

## Advanced/Maintenance

Keys, moderating your own feed, and other things almost nobody needs day to day. Keys never go through chat messages: a homeserver stores those unencrypted. Importing and exporting is done in the widget. A message containing an `nsec` is redacted by the bot as soon as it sees it.

### `[backfill [N]`

In a Nostr account's room: brings in its latest `N` posts (20 by default; at most 100, except for bridge admins). It runs in the background, and the bot says how many posts it found.

Inside a thread whose root is a Nostr post (send it in the thread, or as a reply to the post in clients without threads), it brings in that conversation's replies instead, like matrix-appservice-activitypub's `;backfill`: replies and comments (NIP-10 and NIP-22) from the root author's relays and the fallback relays, oldest first, each threaded under the reply it answers. This works in any room, your Profile Room included. Replies already here are skipped.

### `[block <account>`

Blocks an account for the ID: its replies, mentions, reactions, reposts and DMs stop reaching you. The account is added to the ID's public mute list (kind 10000).

### `[unblock <account>`

Unblocks it.

### `[dmfilter`

Screens DM requests: a first private message from an account the identity doesn't follow and has no DM room with yet, the kind that opens a new room and invites you. The settings are yours, for all your identities. Open conversations, and accounts you follow, are never filtered. A filtered request is dropped quietly: no room, no invite, nothing stored, and the sender isn't told.

- `[dmfilter`: show your filters and how many requests they've caught.
- `[dmfilter keyword add|remove <word or phrase>`: filter messages containing it (whole words, any case).
- `[dmfilter language <codes>|any`: only let through these languages, e.g. `en de`. Judged only when a message is long enough to tell (about 25 letters) and the guess is confident; anything shorter passes.
- `[dmfilter noname on|off`: filter senders whose Nostr profile has no display name (or no profile at all).
- `[dmfilter domain add|remove <domain>`: filter senders whose profile claims a NIP-05 handle at that domain or a subdomain of it.
- `[dmfilter clear`: remove every filter.

### `[widget`

Adds the bridge's widget to the room. The bot needs permission to change the room's settings. The widget lists your IDs and does what the commands do, plus importing and exporting keys and connecting a remote signer. Its posts' Reply, Repost, Quote and Like buttons do what replying, reposting (a 🔁) and reacting in Matrix do, for posts in Matrix or not (see [FEATURES.md](FEATURES.md#the-widget)).

### `[import key`

Explains how to bring a key you already have (`nsec`, `ncryptsec`, or a `bunker://` remote signer): in the widget, never in chat.

### `[export key`

Explains how to get an ID's key out: also only in the widget.

### `[status`

Shows:

- your Nostr IDs, numbered, with their `npub`s, and which is active,
- the handle domain, and whether the bridge's NIP-05 self-check passes (`https://<domain>/.well-known/nostr.json` reaching the bridge),
- the bridge's relay URL.

Bridge admins also see each outgoing relay connection and whether it is connected.

### `[set`

**Syntax:** `[set` or `[set list` (every setting and its value), `[set <setting>` (one, explained), `[set <setting> on|off`, `[set <setting> default`.

Your own preferences, as matrix-appservice-activitypub's `;set`. They belong to your Matrix account, not to one Nostr ID, so it works from any room the bot is in. Only a setting you've changed from its default is stored. Current settings:

- `notification_mentions` (default on): whether the bot's notifications of someone's follow, reply, mention, reaction, repost, zap or community invite tag you, so they show in your client's Notifications panel (Element's bell) and highlight like a mention. A notifications room set to "Mentions & keywords" then pings for each; a muted room stays muted. Off, they're plain messages and the room's own notification setting alone decides. Command replies are never tagged.
- `notify_follows`, `notify_likes`, `notify_reactions`, `notify_reposts`, `notify_quotes`, `notify_replies`, `notify_mentions`, `notify_zaps`, `notify_invites` (default on): which of the bot's notifications you get: new followers, likes, emoji reactions, reposts, quotes, replies (to your posts or your reactions), mentions, zaps and Concord community invites. Off, that kind isn't sent at all. A mention or zap that reaches the relay only to notify you is then refused rather than stored.
- `auto_decrypt_media` (default off): encrypted files you forward out of an end-to-end encrypted room are sent without asking you first, the decrypted copy being made in the background (a failure is still said). Reacting with 🔓 to the bot's question turns it on, here and in the other bridges listed in `encrypted_media.bridges`; `set` and the widget change only this bridge's, so turn it off in each. The widget's Settings > General tab has a toggle for it.

The widget's Settings > Notifications tab has a toggle for each of the notification ones.

## Admin

Only bridge admins (`bridge.admins`, or Synapse server admins with `bridge.use_synapse_admin_api` on) can use these. Anyone else is told so.

### `[ban <npub, handle or IP> [duration] [purge] [reason]`

Bans an account (any `<account>` form) or an IP address from the relay: whatever it sends is refused.

- `duration` is `1h`, `6h`, `1d`, `7d`, `30d` or `forever`. Without one, the ban lasts `7d`.
- `purge` also redacts everything the account has in the bridge's rooms, which takes it off the relay too.
- The rest of the line is the reason. Without one, it's "banned by" and your Matrix ID.

`[ban npub1… 1d spam`, `[ban 203.0.113.7 forever`, `[ban bot@example.com 30d purge`.

### `[unban <npub, handle or IP>`

Lifts a ban, including an automatic one.

### `[bans`

Lists the current bans, manual and automatic, with when each ends and why.

### `[refresh [npub or handle]`

**Syntax:** `[refresh` inside an account's Remote User Room, or `[refresh npub1...` (or a handle, link or pill) anywhere. Sent as a reply to another account's post, a bare `[refresh` refreshes that post's counts instead (see [`[refresh counts`](#refresh-counts-reply-to-a-post)); a reply to anything else of theirs, such as a DM, still refreshes their profile.

**What it does:** Re-reads a known account's profile and relay lists and applies them now, even if the profile hasn't changed:

- The ghost's display name, avatar and verified NIP-05 handle.
- The room's name, avatar, topic and banner, made first if it has none.
- The ghost's MSC4501 profile room field, brought into line with `bridge.set_msc4501_profile_room`.
- With `bridge.msc4607_profile_connections`, the ghost's profile connections and the room's `software.haven.verified_connection` state. This is how a ghost from before the setting was turned on is cut over.

**Who can run it:** Bridge admins.

### `[allow mxid|homeserver|room <value> [full|shadow|matrix-only]`

**Syntax:** `[allow mxid @user:example.org [full|shadow|matrix-only] [domain <domain>]`, `[allow homeserver example.org [full|shadow|matrix-only] [domain <domain>]` (the tier is `shadow` if you don't say), or `[allow room [!roomid:example.org|#alias:example.org]` (no tier: always `shadow`; the room is optional).

Lets users of another homeserver use the bridge:

- `mxid`/`homeserver`: one Matrix user, or everyone on a homeserver, at `full` (their own Profile Rooms, DMs, every command) or `shadow` (a Nostr ID the bridge makes for them, mirroring their Matrix display name and avatar; `[follow`, `[join`, replying and reacting everywhere, but nothing that makes or changes a profile) or `matrix-only` (see below). An `mxid` grant takes effect at once. A `homeserver` grant (trusting everyone on a server you don't control) asks for a **confirm** reply first, which must come from a bridge admin.
- `room`: anyone at all, from any homeserver, gets a shadow ID just by replying, reacting or voting in this one already-bridged room, with no vetting of who they are or where they're from. Always `shadow`, and **only** for that room and only for those passive things: it does **not** let them run commands, not even `[follow` (that would follow an account as this bridge, into a room the grant was never meant to cover). Getting in through one room's grant gives nothing in any other room. It's stored even if the bot isn't in the room yet (you're warned, and it applies once the bot is). Takes a room ID, a `#alias:example.org`, or nothing at all, meaning the room you're in, as long as the bridge already uses it for something (a Profile Room, an account's room, a DM, a Concord channel, a group, ...).

- `domain <domain>` (`mxid` and `homeserver` only, one of the bridge's domains: `bridge.domain` or one of `bridge.additional_domains`): the domain the granted users' **new** Nostr IDs go on. Their default name keeps their homeserver in it wherever it is (`@alice:other.org` gets `alice_other.org@example.com`), so it is never the name of that domain's own users; that domain's names are separate from the primary's. Leave it out to keep the grant's current domain (none means the primary domain); name `bridge.domain` to go back to the primary. Their own `mxid` grant's domain counts first, then their homeserver grant's. Users of a homeserver that has an additional domain of its own always get that one. IDs they already have never move: `[rename` keeps an ID on its domain. A room grant can't take a domain, and a ban clears it. Re-running `[allow` to change only the domain still sets the tier, so say `full` again if it was.

Once an `mxid` or `homeserver` grant is made, knocks its users made on account rooms before it are let in too (checked in the background; a follow-up message says how many).

The most specific grant wins: an `mxid` grant (a ban included, see `[disallow`) over a `homeserver` grant, over a `room` grant for the room the action happens in (which only counts for passive things, never commands).

Granting `full` only allows making a profile; it doesn't make one. Until they run `[create profile`, a full-granted user acts through their shadow ID like anyone else.

`matrix-only` is the most limited grant: the user gets into the bridge's rooms like anyone granted (their knocks on account rooms are accepted, by their domain's bot where their grant's domain has one), but has no Nostr identity at all. No shadow ID is ever made for them, and nothing they do (messages, replies, reactions, edits, poll votes, game moves, leaving an account's room) goes out to Nostr. Every command but `[help` is refused with "Your access to this bridge is Matrix-only: you can join its rooms, but nothing you do is bridged.", and so is every widget action (they can sign in to browse). They get no welcome when they start a chat with the bot, and no Notifications room. As with any tier, the most specific grant wins, so a `matrix-only` `mxid` or `homeserver` grant also outranks a `room` grant: their replies in a granted room stay in Matrix too. An ID they already have from an earlier tier isn't deleted; it is simply unused (nothing it had goes out, not even profile updates) until they're granted `shadow` or `full` again, and `[delete profile` stays available to them.

### `[disallow mxid|homeserver|room <value>`

**Syntax:** `[disallow mxid @user:example.org`, `[disallow homeserver example.org`, or `[disallow room [!roomid:example.org|#alias:example.org]` (the room is optional, as for `[allow room`).

For a `homeserver` or `room`, removes the grant, at once, no confirm needed. For an `mxid`, it **bans** that user instead: a stored ban that outranks any homeserver or room grant they'd otherwise get, so one bad actor can be kept out of an allowed homeserver or room. To lift a ban, `[allow mxid` them again at `full`, `shadow` or `matrix-only`.

Either way, nothing they already have is deleted: their IDs, keys, followers, follows and any Profile Room stay, just unused. A full ID that loses full access keeps its Profile Room, parked: its posts there stop going to Nostr and its profile goes back to mirroring Matrix, until full access is granted again. [`[delete profile`](#delete-profile-numberid) (which anyone with an ID can always run, allowed or not) actually removes an ID.

### `[allowed`

Lists every grant, by kind, with its tier (`banned` for a banned user), the domain its new IDs go on where it names one, and who granted it, and whether `bridge.third_party_access` is on.

The [widget](#widget) has the same for admins: a **Third-party access** card listing grants, with a form to add or disallow one and a button on each listed grant to revoke it. Revoke (labelled Unban on a ban) deletes the grant outright, whatever its kind or tier, so an `mxid` grant revoked there is gone rather than turned into a ban; the form's Disallow works as `[disallow` does.

### `[concord detach [<community>]`

Takes a Concord community off the bridge for everyone, so nothing more goes between its Matrix rooms and the community. Run it in the community's Space or one of its channel rooms, or name one of those rooms from anywhere (a room ID, a `#alias` or a matrix.to link), or name the community itself (its name in any case, or its id). It warns first and waits for your "confirm" reply. Then:

- Each identity on this bridge that's in the community (full IDs and shadow IDs alike) posts a Leave on the community's Guestbook, and the community comes off its Concord community list. An identity on a remote signer can't sign one, so it's skipped.
- Its Space, channel rooms and repository rooms stop being bridged: nothing anyone says there (local users, shadow IDs, guests with a room grant) goes out, and nothing from the community comes in. Each gets a notice saying so. Nobody is taken out of the rooms, and their history stays. Disappearing-message timers of those rooms and Direct Invites to it waiting here are dropped.
- Room grants ([`[allow room`](#allow-mxidhomeserverroom-value-fullshadowmatrix-only)) for those rooms are removed.

It can't detach a community made here whose owner is an identity on this bridge (nobody could write for it after), as its owner can't leave it either.

To bring it back, a bridge admin runs `[join <link>` with a new invite: the same Space and rooms are bridged again (any that are gone are made again). Until then, nobody else can join it here, and Direct Invites to it aren't offered.

## ⚠️ Danger Zone

Commands that change what a room or an identity is, in ways that are hard to undo. Each says what will happen and waits for you to reply **confirm** to its message.

### `[link <number or id> [keep]`

Makes an existing room the ID's Profile Room. Invite the bot to the room first (on a domain with a bot of its own, that domain's bot), then send the command there. Reply **confirm** to the bot's message to go ahead.

- You must be an admin of the room (power level 100). The bot needs a power level high enough to change the room's name, topic, avatar and the bridge's own state (50 in most rooms). If it doesn't have that, nothing is linked: the bot says which level it needs, what it can't do without it, and the exact command to send again once you've raised its level. That's checked again when you confirm.
- The room can't be encrypted, a space, your notifications room, or another ID's Profile Room.
- From then on, everything you post in the room is published on Nostr as that ID. So are replies to your posts there from other local users who have Nostr IDs. Nothing already in the room is published.
- By default the room takes on the ID's current profile (name, topic, avatar, banner, website and Lightning address), so the ID's Nostr profile doesn't change. With `keep`, the room keeps its own name, topic and avatar, and they become the ID's Nostr profile. The website and Lightning address, which a room has no place to show, still come along.
- If the ID already has a Profile Room, it moves here. The old room stays, with its history, and is no longer published from.

### `[unlink <number or id>`

Stops a room being the ID's Profile Room. Sent in the Profile Room itself, the ID can be left out. The bot says what will happen. Reply **confirm** to that message to go ahead.

- The room and its history stay. Nothing said there is published any more, and posts already published stay on Nostr.
- The ID keeps its key, handle, followers and Nostr profile.
- The ID has no Profile Room until you give it one with `[link` or `[create room`. None is made for it automatically.

### `[rename <number or id> <new id>`

Gives an ID a new name and keeps its key, so its followers, posts and Profile Room all stay. The bot says what will change. Reply **confirm** to that message to go ahead.

- The new name follows the same rules as `[create profile <id>`.
- The old handle keeps working for `bridge.renamed_id_grace_days` (30 by default). After that, it stays reserved for you: nobody else can take it, and you can take it back.
- An ID can be renamed once every `bridge.rename_cooldown_days` (7 by default).

### `[delete profile [<number|id>]`

Deletes an identity for good. Nostr keys can't be revoked, so this does everything the protocol allows. The bot lists exactly what will happen, and nothing changes until you reply **confirm** to that message within 10 minutes. With more than one identity, name the one to delete: without a name, the bot lists them instead of guessing.

- Every relay the bridge knows is sent a request to vanish (NIP-62, tagged `ALL_RELAYS`), asking it to delete everything the identity ever posted. Relays that don't support NIP-62 may keep copies, and people who saved posts still have them.
- A last profile marked `"deleted": true` and an empty follow list are published, so apps show the account as gone.
- The bridge destroys its copy of the key. If you brought the key yourself (or use a remote signer), the key still exists wherever you keep it.
- The handle stops answering, and is never given to anyone else.
- Its followers, follows, blocks and DM rooms are forgotten by the bridge, and if it was your Active identity, your next one becomes Active.
- Its Profile Room stays, with its history, but nothing said there is published any more.

## IDs, and which one is used

When you do something on Nostr, the bridge uses:

1. **Inside one of your Profile Rooms:** that room's ID, always.
2. **Inside a DM room:** the ID that conversation belongs to.
3. **Anywhere else:** your active ID.

Undoing something (removing a reaction, say) always uses the ID that did it in the first place.

## Shadow IDs

Everyone's first Nostr ID can come about without asking: the first time you do something that goes out to Nostr without having an ID (`[follow`, `[join`, replying to a Nostr post, reacting to one, voting in a Nostr poll), the bridge makes one for you and says so once:

> I've created the Nostr identity alice@example.org for you so your messages are automatically bridged to Nostr.

A shadow ID:

- is named like a bare `[create profile` would name it: your Matrix username (`alice`), or for a user of another homeserver, username and homeserver (`@alice:other.org` → `alice_other.org`). If that's taken or can't be used, the nearest free name.
- has no Profile Room. Its Nostr profile is your Matrix display name and avatar, with "`@you:server` is a Matrix user, here through https://github.com/Haven-Organization/matrix-appservice-nostr" as its bio, and it's updated within 20 minutes when you change them.
- otherwise works like any ID: it follows, replies, reacts and gets notifications. It doesn't take Nostr DMs unless the bridge's `shadow_id_dms` setting is on (off by default; see [CONFIG.md](CONFIG.md)).

`[create profile` (with no name) turns it into a full ID **in place**: same key, same handle, same followers, now with a Profile Room whose name and avatar start from your Matrix profile. An ID with a key you brought yourself is never given a mirrored profile: its profile is yours from before.

A user of another homeserver needs a grant first (see [`[allow`](#allow-mxidhomeserverroom-value-fullshadowmatrix-only)), and at shadow tier can't run `[create profile`.

