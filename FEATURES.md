# Features

How each thing is bridged. For the commands, see [COMMANDS.md](COMMANDS.md); for the settings, [CONFIG.md](CONFIG.md); for how it's built, [DESIGN.md](DESIGN.md).

## Contents

- [Nostr IDs](#nostr-ids)
- [Shadow IDs and third-party access](#shadow-ids-and-third-party-access)
- [Your Profile Room](#your-profile-room)
- [Sharing a room with other bridges](#sharing-a-room-with-other-bridges)
- [Publishing, and when it doesn't work](#publishing-and-when-it-doesnt-work)
- [Handles](#handles)
- [Following Nostr accounts](#following-nostr-accounts)
- [What comes in from Nostr](#what-comes-in-from-nostr)
- [Acting on Nostr posts from Matrix](#acting-on-nostr-posts-from-matrix)
- [Direct messages](#direct-messages)
- [Polls](#polls)
- [Notifications](#notifications)
- [Encrypted rooms (bot only)](#encrypted-rooms-bot-only)
- [Blocking](#blocking)
- [Keys: bringing your own, taking it with you](#keys-bringing-your-own-taking-it-with-you)
- [The widget](#the-widget)
- [The bridge's relay](#the-bridges-relay)
- [Media server](#media-server)
- [Spam protection](#spam-protection)
- [Moderation for admins](#moderation-for-admins)
- [Games](#games)
- [Communities (Concord)](#communities-concord)
- [Groups (NIP-29)](#groups-nip-29)
- [Backstage space](#backstage-space)
- [Not supported](#not-supported)

## Nostr IDs

Each Matrix user can hold several Nostr IDs (`[create profile`, `[id` to list them and pick the Active one, `[rename`, and `[delete profile`, which asks every relay to delete the identity's posts and destroys the bridge's copy of its key). An ID's Profile Room can be moved to an existing room with `[link`, unlinked with `[unlink`, or replaced with a fresh one with `[create room`. Each ID has its own key, its own NIP-05 handle (`name@<bridge.domain>`), and its own **Profile Room**. One of them is your **active** ID: it's the one that follows, reacts and replies when you're not inside a room that belongs to a particular ID (see [COMMANDS.md](COMMANDS.md#ids-and-which-one-is-used)).

Each ID also publishes, and keeps up to date:

- its **profile** (kind 0), from the Profile Room,
- its **relay list** (kind 10002): the bridge's relay for reading and writing, plus `nostr.publish_relays` for writing,
- its **DM relay list** (kind 10050): the bridge's relay,
- its **media server list** (kind 10063): the bridge,
- its **pinned posts** (kind 10001), from the Profile Room's pins,
- its **follow list** (kind 3) and **mute list** (kind 10000), from `[follow` and `[block`.

## Shadow IDs and third-party access

The same scheme as matrix-appservice-activitypub. Every ID starts out **shadow**: made automatically the first time its Matrix user does something that goes out to Nostr (`[follow`, `[join`, a reply, a reaction, a vote), with no Profile Room of its own. Its Nostr profile always mirrors the user's current Matrix display name and avatar, republished when they change (checked every 20 minutes). Running `[create profile` with the default name **upgrades** that same ID in place (same key, handle and followers) into a **full** one, with a Profile Room the user controls. A user of this homeserver always starts shadow and can always upgrade; no grant is involved. An ID made from a key you brought is never given a mirrored profile. A shadow ID doesn't take Nostr DMs unless `bridge.shadow_id_dms` is on (off by default): they're mostly people who never asked for a Nostr identity, and what reaches them is mostly spam.

A user of a **different** Matrix homeserver needs a bridge admin's grant to do anything here, through `[allow`/`[disallow`/`[allowed` (see [COMMANDS.md](COMMANDS.md#allow-mxidhomeserverroom-value-fullshadowmatrix-only)) or the widget's Third-party access card, under the master `bridge.third_party_access` switch (see [CONFIG.md](CONFIG.md)):

- An exact MXID or a whole homeserver can be granted **full** (the ability to make real profiles, the same way a local user does; granting it doesn't make one) or **shadow** (the default: everything but the commands that make or change a profile, and DMs; following, replying and reacting all work), or **matrix-only** (into the bridge's rooms like anyone granted, knocks accepted, but no Nostr identity: no shadow ID is made, nothing they do is bridged, no command but `[help` and no widget action works, and they get no welcome or Notifications room). The most specific grant wins, so a matrix-only `mxid` or `homeserver` grant outranks a room grant too.
- A single already-bridged room can be granted too, whoever is posting: anyone gets a shadow ID just by replying, reacting or voting in that room. Always shadow, and only for passive things in that room: it doesn't let them run commands, not even `[follow`.
- The most specific grant wins: an MXID grant (or ban) over a homeserver grant, over a room grant for the room the action happens in.
- Taking a grant away, demoting full to shadow or to matrix-only, or banning someone never deletes anything. At matrix-only an ID from an earlier tier is just unused: none of its activity or profile updates go out, and its owner can still `[delete profile` it. A demoted full ID keeps its Profile Room, parked: nothing posted there goes out and its profile mirrors Matrix again, until full access is restored and the same room picks up where it left off.

## Your Profile Room

**Its name, topic, avatar and banner are the ID's Nostr profile.** Change any of them and a new profile (kind 0) is published. The avatar and banner are cleaned first: rotation applied, EXIF metadata (which often holds GPS coordinates) removed, and re-encoded if needed. The cleaned copy is stored back in Matrix and served at `https://<relay host>/<sha256>.<ext>`. An ID made from an imported key keeps the website and Lightning address its old profile had.

**Profile sync:** the room's name, avatar and banner can follow your global Matrix profile (the widget's Create Profile has a box for it, and the "Sync name, avatar and banner" switch on its Profile page or [`[sync profile on`](COMMANDS.md#sync-profile-onoff) turns it on or off later). A name or avatar change in the room is checked against your global profile (a per-room nickname changes nothing), and a check every `bridge.profile_sync_interval_minutes` also catches banner changes. A removed global avatar or banner removes the room's. The bot only sets what you could set in the room yourself, and never sends a change the room already has.

**Pinning** one of the ID's own posts in the room (Matrix's pinned messages) publishes it as a pinned note (NIP-51). Pins of anything else are left out.

**What you post there is published on Nostr**, as that room's ID, whichever ID is active:

- **Text and emotes** become notes (kind 1). Nostr has no length limit, so a long message stays one note. An emote (`/me waves`) is published as `*waves*`.
- **Images** become notes with the image's URL and an `imeta` tag (type, hash, size, dimensions). They're cleaned the same way as avatars, and are at most 5 MB after cleaning.
- **Video, audio and other files** are published as they are, up to `nostr.max_media_mb` (50 MB by default). Their metadata isn't stripped, so a video can still carry its location.
- **Captions** become the note's text, with the file's URL on the next line.
- **Mentions:** a pill of a local user who has a Nostr ID becomes a `nostr:npub…` reference and a `p` tag, pointing at the ID that user had active at the time. A pill of a Nostr account's ghost does the same for that account.
- **Quotes:** a post that links to a Nostr post (a `nostr:note…`/`nevent…` link, a link on any Nostr website, or a matrix.to link to a bridged post) quotes it (`q` tag), tagging its author.
- **Replies cross-posted by another bridge** (MSC4501, a reply to a fediverse or Bluesky post shared into your Profile Room) start with the siblings' header, "⤵️ Reply to *name*'s post:", with the link to that post after the reply, so they make sense on their own. One that answers a post that's on Nostr is a Nostr reply instead.
- **Links** written as Markdown (`[text](url)`, which Element sends as the plain text) go out as `text (url)`, or just the url when that's all the text says, since Nostr notes are plain text and most clients show Markdown as typed.
- **Custom emoji** from your image packs go out as `:name:` with NIP-30 emoji tags pointing at their images, so Nostr apps show them as images, in posts and replies alike. One copied in from Nostr goes back out at its own address.
- **Hashtags** (`#word`) also become `t` tags (lowercase, NIP-24), so the post shows up when people browse that hashtag on Nostr. Reposts carry the original's hashtags.
- **Spoilers** add a `content-warning` tag, with the spoiler's reason if it has one.
- **Polls** become Nostr polls. See [Polls](#polls).
- **Replies and threads:** a rich reply or thread message answering a Nostr post becomes a reply to it, so threads stay threads on Nostr. A reply to anything else is an ordinary post.
- **Redacting** a published message publishes a deletion (kind 5) for it, with the redaction's reason as the deletion's text.
- **Editing** a published post or reply replaces it on Nostr, where notes can't change: a deletion (kind 5) of the old note, then a new note with the edited text, still answering what it answered. Its reactions and replies stay with the old note. Edit again as often as you like.

**Not published:**

- edits of messages that weren't published
- commands, and anything else addressed to the bot
- notices
- empty messages
- files forwarded from end-to-end encrypted rooms, until you agree to a decrypted copy (below)
- files over the size limit (the bot tells you why)

**Files forwarded from encrypted rooms** are encrypted with a key that's in the message itself. Posting one needs a decrypted copy on your homeserver, so the bot asks first, in the post's thread: reply "confirm", or react with 👍 (any skin tone), and it's decrypted, uploaded once and posted. React 🔓 instead and you are never asked again (the [`auto_decrypt_media`](COMMANDS.md#set) preference). With the ActivityPub and ATProto bridges on the same server (`encrypted_media.bridges`), you're asked once, by one of them, and they all post the same copy. Forward the same file again and it goes straight out. In a NIP-29 group or Concord channel room nobody is asked: the copy is made in the background and the message goes out, with a notice only if that fails.

**Videos Nostr apps can't play** (anything but MP4 and WebM, like a QuickTime `.mov`) are converted to MP4 before they're posted, up to [`bridge.video_conversion_max_mb`](CONFIG.md#bridge) (10 MB by default). A larger video, or one that can't be converted, is posted as it is, and the bot says in the post's thread that people on Nostr may not be able to watch it. With the ActivityPub and ATProto bridges on the same server (`encrypted_media.bridges`), one MP4 is made and they all post it. Edits use an MP4 already made, and are never converted.

**External post counts:** a mirrored post also carries the like, repost, reply and emoji reaction counts the bridge finds for it on the relays, in a hidden `software.haven.post_counts` event related to it, which a client like Haven can show in place of the Matrix-only reactions. Nostr has no server holding the total, so it's a tally of the relays asked (each event, and each author's reaction, counted once). Likes, reposts and reactions are net of what the post's Matrix reactions already show (`matrix_excluded`), so a client adds the two. Fetched when the post is imported and refreshed when someone here interacts with it, at most every [`bridge.post_counts_refresh_seconds`](CONFIG.md#bridge); only stored when there's something to count. Turn it off with `bridge.post_counts`. The bot also lists itself in the room's `software.haven.post_counts.senders` state event (`{"senders": [...]}`, kept alongside other bridges' bots), and requires power level 100 to change it where it can, so a client counts only those senders' counts events and not one any member could send.

**Other people in your Profile Room:** someone who replies to one of your posts publishes that reply from *their own* active ID, as a reply to your post: a shadow ID is made for them if they have none (for a user of another homeserver, only with a grant). Anything else they say there is conversation and stays in Matrix.

**Allowed posters:** the owner can let other Matrix users, from any homeserver, post as the room's ID from that room ([`[posters`](COMMANDS.md#posters-addremove-user)). Everything they post there goes out signed as the ID, and they can edit or delete only their own posts.

**Your key in other Nostr apps:** if you brought your own key, or exported your ID's key (`[export key`), and use it in another Nostr app, what you do there shows here as if you'd done it in Matrix, sent by the bot under your ID's name and avatar (MSC4144). The bridge watches its publish and fallback relays for events signed by your IDs, as well as its own relay, so it doesn't depend on which relays the other app picks.

- **Posts** go in the ID's Profile Room; **replies** go in the thread of the post they answer, in whichever room that post is shown in. Both carry the `software.haven.posted_elsewhere` marker naming you, so sibling bridges sharing your Profile Room can publish them on their networks too.
- **Reactions** and **reposts** appear on the post like a Matrix reaction or 🔁 would, and a repost gets its card in your Profile Room.
- **Deletions** redact what they delete.
- **Profile edits** change the Profile Room's name, topic, avatar, banner, website and lightning address, and the profile is republished from the room as usual. A shadow ID's profile is always its Matrix profile, so edits to it elsewhere aren't taken.
- **Follow and mute lists**: your follows and blocks here are made to match. The bridge doesn't republish the list over yours, and when it next publishes one, it keeps what it doesn't model (like followed hashtags).
- **DMs you send** show in the DM room with that account.
- **Concord channels and NIP-29 groups** already show your messages from other apps, as yours.

The bridge's own events coming back from relays are recognised and skipped, and a list or profile older than the bridge's is ignored.

**Posts from your other networks' apps:** the other way round, a post or reply you made in a Bluesky or fediverse app, shown in your Profile Room by that network's bridge bot with the `software.haven.posted_elsewhere` marker, is published on Nostr as your ID's post, as if you'd posted it from Matrix ([`posts_from_other_apps`](CONFIG.md)). Only a bot listed by its exact Matrix ID in `appservice.other_bot_users` is trusted with the marker, only in your own Profile Room, and only when the marker and the per-message profile both name you. Anyone else putting the marker on a message gets nothing from it, and a marked message is never run as a command.

## Sharing a room with other bridges

One room can be your Profile Room on several networks at once: link it with this bridge's `[link` and the sibling bridges' own link commands (matrix-appservice-activitypub, matrix-appservice-atproto). Its name, topic and avatar are then your profile on each network, and what you post there goes to each.

- **Commands:** give each bridge a different `command_prefix` (the defaults already differ: `[` Nostr, `;` ActivityPub, `]` Bluesky). List the other bridges' prefixes in `appservice.other_command_prefixes`, and their bots in `appservice.other_bot_users`, so a command for one bridge is never posted by another. Do the same in each sibling bridge's config.
- **Replies:** a reply to something that isn't on Nostr and isn't your own message, such as a reply mirrored from Bluesky or another bridge's "reply confirm" question, stays in Matrix. Only replies to Nostr posts, and to your own messages, are published.
- **Other bridges' users:** list their ghosts in `appservice.other_bridge_users` and their bots in `other_bot_users`. Nothing they say is acted on: a Bluesky reply mirrored into the room that happens to start with `[create profile` doesn't make the ghost a Nostr ID. Changes they make to the room's name or avatar still update your Nostr profile.
- **Power:** each bridge's bot needs enough power to set the room's profile state (50 in most rooms). The MSC4501 "whose profile this is" state is shared: once one bridge has set it, the others don't need the power to set it again, and unlinking one bridge leaves it in place for the rest.
- **Reposts:** reposting a fediverse or Bluesky post (through that bridge, which posts a "🔁 q reposted …" card in the room, or from an MSC4501 client) publishes a Nostr note too. Nostr reposts can only point at Nostr events, so the note starts `🔁 reposted JoeBravo77's post:`, then the original's text and media, and ends with `RT: ` and the post's own link (Nostr notes are plain text, so the link can't sit behind the word "post"; apps make it clickable and often show a preview card). A quote puts your own words (and any picture or file you attached) first; editing it republishes the note. Undoing the repost deletes the note. Reposting a post that's already on Nostr from an MSC4501 client is a real Nostr repost; a quote of it is a note with your words, your media and a `q` tag. The client's 🔁 reaction that comes with either waits `bridge.repost_reaction_grace_seconds` and does nothing if the record came, so only one goes out. A reply the client posts both in the thread and as a copy in your Profile Room is published once, as whichever arrived first.
- **Profile sync with several bridges:** with sync on in each bridge sharing the room, a change to your global profile is applied once. Each bridge waits its own delay first (ActivityPub 0 seconds, Bluesky 15, Nostr 30), reads the room again, and sends only what is still different; the others then find nothing to do.
- **Giving each other power:** when you invite a bridge's bot (listed in `appservice.other_bot_users`) into a Profile Room this bridge runs, this bridge raises that bot's power level to what setting the profile needs there, never above its own or yours. The widget's Create Profile, adopting a room another bridge already runs, waits up to 30 seconds for that before saying the bot needs more power.
- **Linking:** `[link` says which other bridges are already in the room. Without `keep`, the room takes on the Nostr ID's profile, which changes the profile on those networks too; `[link <id> keep` uses the room's own.

## Publishing, and when it doesn't work

A post is published once the bridge has it: its own relay (`nostr.relay_url`) serves it to anyone who looks your ID up. Copies also go to `nostr.publish_relays`, for reach, and replies, reactions and reposts also go to the inbox relays of the account they're aimed at:

- **No public relay took it:** the bot replies to your message saying so. The bridge keeps retrying (after 1 minute, 5 minutes, 30 minutes, then every 6 hours), and the retries survive a restart. While no relay at all can be reached, as when your internet connection is down, it tries at least every 5 minutes for as long as that lasts.
- **A relay refuses an ID by policy** (`blocked:` or `restricted:`, like a web-of-trust relay that doesn't know the ID yet): you're told once. That relay is skipped for that ID for `nostr.refused_relay_retry_hours` (24 by default), rather than being asked again on every post.
- **The key is with a remote signer that doesn't answer:** the bot replies saying the post wasn't published, and why.

The bridge stores no post content of its own. When a post has to be sent again, it is rebuilt from the Matrix message, and must hash to the same Nostr event ID.

## Handles

Every ID's handle is answered at `https://<bridge.domain>/.well-known/nostr.json?name=<name>`, along with the bridge's relay as the place to find its events. Only the name asked for is answered, never the full list. After a rename, the old handle keeps answering for `bridge.renamed_id_grace_days`.

The bridge itself is `_@<bridge.domain>`, shown by Nostr apps as just the domain.

**More than one domain** (`bridge.additional_domains`): users of another homeserver, or of another server name of the bridge's own homeserver (`same_homeserver`, then local users needing no grant), can have their IDs on a domain of their own, `name@<their domain>`, with names separate per domain, and an admin's grant can put another homeserver's users' new IDs on any of the bridge's domains. That domain answers NIP-05 for its own IDs only, and its relay address (the same relay) is the one their profiles, relay lists and media links name. With a bot of its own (see [INSTALL.md](INSTALL.md#an-additional-domains-own-bot)), that bot makes and runs the rooms its users have alone: their notifications room, Profile Rooms (made, or adopted from the widget's Create Profile, which invites it), space, DM rooms, Games room and the Concord communities they create. It also invites them into the rooms everyone shares (Remote User Rooms, and groups and communities joined from Nostr): it joins the room for that and stays, at the room's invite level, while the room stays the bridge's bot's.

**Who may invite:** new Profile Rooms and Remote User Rooms let people invite from power level 10 (Haven's "Trusted"), set by `bridge.profile_room_invite_level` and `bridge.ghost_room_invite_level`. A room the bridge made before, or before a change of setting, is brought in line the next time someone joins or leaves it; a room linked or adopted as a Profile Room keeps its own levels.

## Following Nostr accounts

**`[follow` takes an account however you paste it:** `npub1…`, `nprofile1…`, a hex key, a handle (`name@domain`, or a bare `domain` for `_@domain`), or a profile link from a Nostr website. It follows as your active ID, and publishes that ID's new follow list.

**Each followed account gets one Matrix room**, its **Remote User Room**, shared by everyone here who follows it, and a ghost user (`@nostr_<hex key>`) who posts in it:

- The room's name, topic and avatar, and the ghost's display name and avatar, follow the account's profile.
- With `bridge.use_msc4589_formatted_displayname`, custom emoji in the account's name show as images in the ghost's formatted display name, and in the header line ("🔁 reposted X's post:", "⤵️ Reply to X's post:") of the reposts, quotes and replies that name it. Custom emoji in the account's bio show as images in its Remote User Room's topic.
- The account's NIP-05 handle is only shown once checked: the bridge fetches it and makes sure it points back to the same key.
- With `bridge.set_msc4501_profile_room`, the ghost's Matrix profile points at its room (MSC4501). With `bridge.msc4607_profile_connections`, its handle (or `npub`) is a profile connection (MSC4462/MSC4607), and the bot puts a verified copy in its room (`software.haven.verified_connection`). Both need MSC4133 profile fields on the homeserver, and are skipped quietly where it doesn't have them.
- You're invited to the room, and it's filed in your Nostr space. Other local users (and users of other homeservers an admin has allowed) can knock and are let straight in; anyone else from another homeserver only with `bridge.accept_federated_knocks`.
- **Backfill:** on following, the account's latest `nostr.backfill_on_follow` posts (20 by default) are brought in. `[backfill [N]` in its room brings in more.
- **Leaving the room unfollows** the account from each of your IDs that followed it.

New posts arrive through subscriptions on the relays the account says it writes to (its NIP-65 relay list, or `nostr.fallback_relays` if it has none). The bridge remembers how far it has read on each relay, so a restart catches up rather than starting over.

## What comes in from Nostr

**A followed account's posts** appear in its room, from its ghost, with the original's web link (`external_url`, on `nostr.web_viewer_url`, `https://ditto.pub/` by default):

- **Notes, pictures and videos** (kinds 1, 20, 21, 22). The first image or video becomes the Matrix message, copied into the media repository, with the text as its caption. Further attachments are listed as links. A video gets a thumbnail so clients show a poster frame before playing it: the post's own preview image (`imeta` `image`) when it has one, else a frame decoded with `ffmpeg`, which handles codecs a client may not (e.g. H.264 4:4:4), along with its size and duration.
- **Text:** URLs are linked; `nostr:npub…` becomes a pill when it's someone here, else a link; `nostr:note…`/`nevent…` becomes a link to the post in Matrix if it's here, else on the web viewer; custom `:emoji:` (NIP-30) are shown as inline images; a `content-warning` becomes a spoiler. Markdown isn't rendered, since Nostr notes are plain text.
- **Long-form articles** (kind 30023) are shown as 📰 the title, the summary (or the start of the text), the cover image, and a link to read it, rather than pages of markdown.
- **Replies** by a followed account are threaded under the post they answer, if that post is in Matrix (it's brought in first, if need be), with a copy in the replier's own room. Otherwise they're shown in its room as "⤵️ Reply to a post".
- **Reposts** (kinds 6 and 16) are shown as "🔁 reposted X's post", followed by the post.
- **Quotes** get a footer, "🔁 reposted X's post", with a preview of the quoted post. Whether a quoted post that isn't in Matrix yet is brought in follows `bridge.quote_import_policy`.
- **Polls** (NIP-88) become Matrix polls.
- **Deletions** (kind 5) redact the Matrix event, if it was the author's own.
- **Profile changes** (kind 0) update the ghost and the room. An account nobody here follows has its profile looked up when it posts, replies or reacts in a room here, at most every 6 hours.

**What's aimed at your IDs** comes in whether you follow its author or not, from the bridge's own relay and from the public relays it watches for anything tagging a local ID:

- **Replies** to your posts, including NIP-22 comments (kind 1111), are threaded under the post in your Profile Room, from the replier's ghost.
- **Reactions** (kind 7) to your posts become Matrix reactions from the reacter's ghost: `+` as 👍, custom emoji as images (MSC4027). Dislikes (`-`) aren't shown.
- **Reposts** of your posts become a 🔁 reaction on the post.
- **Mentions and quotes** in posts that have no other home here are shown in your notifications room, which then holds the post.
- **Zaps** (zap receipts) and **new followers** become notifications. A zap receipt only counts if it is signed by the Lightning provider of the ID's `lud16` address (its LNURL `nostrPubkey`), so an ID without a Lightning address gets no zap notifications.
- **DMs**: see [Direct messages](#direct-messages).

Everything that comes in is checked first: see [Spam protection](#spam-protection).

## Acting on Nostr posts from Matrix

In any room a Nostr post appears in (an account's room, your Profile Room, a notification):

- **React** to like it. 👍 (any skin tone) is sent as `+`; any other emoji as itself; a custom image reaction (MSC4027) as a custom emoji with its image. A client that leaves out the shortcode (reusing a reaction already on the post) gets the name from that reaction or the post's counts, and an emoji copied in from Nostr goes back out at its own address.
- **React with 🔁** to repost it (kind 6, or kind 16 for anything but a note).
- **Reply** (rich reply or thread) to reply on Nostr: a reply (kind 1) to a note, a comment (kind 1111) to anything else.
- **Quote** it by linking to it from a post in your Profile Room.
- **Redact** your reaction, repost or reply to undo it: a deletion is published, signed by whichever ID did it.

Outside your Profile Rooms and DM rooms, these are done as your active ID.

## Direct messages

**`[dm <account>`** opens a DM room with a Nostr account, as your active ID: one room per (ID, account), with the bot, you and the account's ghost.

- **Sending:** your messages go out as NIP-17 private DMs (NIP-44 encrypted, gift wrapped), to the account's DM relays (kind 10050), with a copy for your own Nostr apps. Files are sent encrypted (kind 15), up to `nostr.max_media_mb`. Edits can't be sent.
- **Receiving:** NIP-17 DMs, and old-style NIP-04 DMs, arrive in the DM room from the ghost. A DM from someone new arrives as an invite to a new room, which you can just decline.
- **Filtering DM requests** (`[dmfilter`): a first DM from someone you don't follow can be dropped quietly by keywords in it, its language, the sender having no display name, or their NIP-05 domain. Conversations already open, and accounts you follow, are never filtered.
- On the bridge's relay, DMs are readable only by their recipient, after logging in (NIP-42).
- DMs between two IDs on this server aren't bridged: message each other in Matrix.
- DM rooms aren't flagged as Matrix direct chats unless `bridge.dm_rooms_as_direct` is on.

## Polls

- **A poll you start in your Profile Room** becomes a Nostr poll (NIP-88, kind 1068): the question, each answer as an option, single or multiple choice. Its votes are sent to the bridge's relay, so they come back as Matrix votes.
- **Voting** on any bridged poll from Matrix sends a vote (kind 1018) as your acting ID.
- **A followed account's poll** appears in its room as a Matrix poll from its ghost, and Nostr votes on any poll that's in Matrix appear as votes from the voters' ghosts.
- The results are Matrix's own tally of those votes.

## Notifications

Each Matrix user has one **notifications room**, a private room with the bot, filed in their Nostr space. It's kept apart from Profile Rooms, so other people in a Profile Room can't see who is interacting with its owner. It is a direct message with the bot by default; `bridge.notifications_room_as_dm: false` makes new ones ordinary rooms. If the homeserver forces encryption on new DMs, the bridge makes an unencrypted room instead, since it can't send encrypted messages unless `bridge.encryption` is on. With several IDs, each notification names the ID it's for.

A notification leads with an emoji for its type (👤 follow, 👍 like, 🔁 repost, ⤵️ reply, 🔔 mention, 🔁 quote, ⚡ zap; a reaction leads with the reaction itself), then a pill of who did it (custom emoji in their name as images), then what they did, with "your post" linking to the post in Matrix. Under that is a quote: their words for a reply, mention or quote; your post's for a like, reaction or repost. If the quoted post has an image or video, the notification shows it at preview size.

A local user replying to or reacting to another local user's post notifies them the same way.

## Encrypted rooms (bot only)

- With `bridge.encryption` on (off by default, needs homeserver setup, see [INSTALL.md](INSTALL.md#bot-encryption)), the bot has its own cross-signed device: it reads commands and "confirm" replies sent to it in encrypted rooms and DMs, answers them encrypted, and encrypts what it posts into an encrypted room it serves, such as a notifications room on a homeserver that forces encryption.
- Ghosts get no devices and nothing is bridged out of an encrypted room: posts, replies, reactions and DMs there still don't go to Nostr, and a Profile Room or DM room still can't be encrypted. An `nsec` pasted into an encrypted room the bot is in is still redacted.

## Blocking

**`[block <account>`** blocks an account for your active ID: its replies, mentions, reactions, reposts and DMs stop reaching you, and it doesn't show as a new follower. The account is added to the ID's public mute list (kind 10000), so your other Nostr apps honour it too. `[unblock` undoes it.

## Keys: bringing your own, taking it with you

**Keys never go through chat.** A room message is stored by the homeserver unencrypted. Importing and exporting keys is done in the [widget](#the-widget), over HTTPS. If someone pastes an `nsec` into a room the bot can see, the bot redacts the message straight away (where it has the power to), never publishes it, and says the key should be considered exposed.

Every key the bridge holds is encrypted at rest with `nostr.key_encryption_secret`.

**Bringing a key you already have**, as a new ID or in place of an existing ID's key:

- an `nsec`, or a password-protected `ncryptsec` (NIP-49),
- or a **remote signer** (NIP-46, `bunker://`): the key stays in your signer app, and the bridge asks it to sign each event. If the signer asks you to approve the connection on a web page, the widget shows the link. Old-style NIP-04 DMs can't be read for such an ID.

A new ID made from an existing key starts its Profile Room from the key's existing profile. Optionally, your existing follows and up to 100 recent posts are brought in too.

Replacing an existing ID's key keeps its name and Profile Room, but **not its followers**: they follow the key, not the handle. The widget asks you to type the ID's name to confirm.

**Exporting** gives an ID's key back as an `nsec`, or as an `ncryptsec` if you give a password. Key imports and exports are limited to 10 tries per 10 minutes per user.

## The widget

The bridge has a room widget, a small web page that widget-capable clients (Element, ...) show beside a room. The bridge adds it by itself only to your Profile Room and notifications room, and `[widget` adds it to any other room.

It looks and works like the sibling bridges' widgets, which are styled after Haven Desktop's Social app and Element's controls: a sidebar of sections (dragged narrower down to icons only; a full-page menu on narrow screens), the account you post as at the bottom of it (click to switch to another identity or your own key, or to add one), and purple as its color. The page proves who you are with a Matrix OpenID token from your client, checked with your homeserver. Sessions last while the widget is used, up to a day after its last use, and survive a bridge restart.

- **Home** browses Nostr: posts from the accounts your Active identity follows, recent posts on the relays ticked in its list (Global, up to 10), or on any relay you pick. The list starts as the bridge's relays; you can add, untick and delete any, and "Reset to default" brings the bridge's back. Relays that require logging in even to read (NIP-42) work: the widget logs in as your Active identity. Every event is checked before it's shown. Posts that are only encrypted-looking data (programs use relays to pass such messages) are left out of feeds and search. Nothing is stored; results are kept in memory for a minute. A post shows who reposted it, what it replies to, its media, and counts of replies, reposts and reactions. Names and bios show their custom emoji (NIP-30) as images. **Import** brings it into Matrix (as `[import`), and then becomes **View on Matrix**, as it is for any post already there. Clicking a post opens its thread (its ancestors and replies); clicking an author opens their profile, with Follow, DM, Block and their posts. The search box finds people and posts (NIP-50, on `nostr.search_relays`), looks up an npub or `name@domain`, and opens a pasted post link's thread.
- **Posts in the widget have working Reply, Repost, Quote and Like buttons** for anyone signed in to the bridge, laid out like Haven Desktop's. Clicking again undoes a like or a repost. Import (or Open in Matrix, once it's there) sits by the post's time, beside the open button. A post that isn't in Matrix yet is imported first, without inviting you to its room (replies may import with a shadow ID; reposts and quotes need a Profile Room, as importing does). The events follow MSC4501: a reply is an `m.thread` reply in the post's room (sent by you when you're in the room, otherwise by the bot with your name and picture as an MSC4144 per-message profile, and published as your Active identity's either way), a repost or quote carries `org.matrix.msc4501.social.relates_to`, and a 👍 is a like. Quotes go to the room you pick ("Post to", your Profile Room first, the Social Rooms filter on), and a reply can also be posted to your profile (`org.matrix.msc4501.social.reply`) once it has gone out. A like or reaction on a post you aren't in the room of goes to Nostr only (a kind 7 from your Active identity, taken back with a kind 5), kept by the bridge so the widget shows it as liked; a React button beside Like (grayed, saying why, until you're signed in) offers emoji reactions (Nostr takes any emoji, and custom ones as NIP-30), with the room emoji packs the client lets the widget read. A post's emoji reactions show under it, custom ones (NIP-30) as their images; clicking one reacts with it too, or takes yours back, through the bridge or your own key, and a custom one goes out by its own image, which the bridge never fetches.
- **Attachments in replies and quotes:** the composer takes one picture, video or sound, uploaded through the user's Matrix client (MSC4039 `upload_file`) and sent as a Matrix media event with the words as its caption, so it goes out to Nostr as the note's media (a reply the bot carries too).
- **Your own Nostr key** can act instead of the bridge: connect a signer from the widget, a remote signer (NIP-46) by pasting its `bunker://` address or by giving it a `nostrconnect://` one (as a QR code to scan, or as text), or the browser's Nostr extension (NIP-07) where the widget's frame has one, and Reply, Repost, Quote and Like are signed by that key and sent to its relays (its NIP-65 write relays, and the post author's read relays the widget may use). The key stays in the signer: the widget keeps only how to reach it, in the browser, and the bridge never sees any of it. For someone no signer works for, the widget also takes a pasted nsec, the least secure way: it then signs in the page itself, and forgets the key when your Matrix client is closed unless told to stay signed in. The account at the bottom of the sidebar is the one that acts: click it to switch between your bridge identities and these keys, add another, forget one, or make a new bridge identity. A like is a kind 7 (`+`), hovering it offers emoji reactions (without the room packs, whose pictures are Matrix ones), a repost a kind 6 (16 for anything but a note), and clicking again takes either back with a kind 5; what the key already did shows from its own events on its relays. Replies are notes with NIP-10's marked `e` tags (NIP-22 comments to anything but a note), tag everyone the post did, and can carry a content warning (NIP-36); quotes are notes with a `q` tag and the post's `nostr:nevent`; `nostr:npub` mentions get `p` tags. A file goes to the key's own Blossom server (its kind 10063 list, with a kind 24242 authorization the key signs), and without one the post isn't sent. Reposts and quotes ask whether to go to Nostr, to Matrix (as the same card as without the bridge) or both, unless told not to ask again. Home gets a Following list for the key: posts from whom its kind 3 names, from its relays. Amber on Android connects with either address; signing through Amber straight from Haven needs a Haven widget action that doesn't exist yet.
- **Your own posts have Edit and Delete** in the widget (the "..." beside the buttons). Through the bridge, a post you sent in Matrix is changed by your client through the widget API, and a reply the bot sent for you by the bridge (`/widget/api/post/edit`, `/widget/api/post/delete`), which tells Nostr as it does for your own edits and redactions: an edit is a kind 5 deletion of the old note and a new note, a delete a kind 5. Haven uses the same routes for such replies, signed in the way the widget is. As your own Nostr key, Delete only (Nostr has no edits): a kind 5 of the post, signed by the key and sent to its relays. The post buttons, and these, are open to users of other homeservers with a shadow grant for their user or homeserver; a grant for a room is never enough.
- **Without the bridge** (signed out, or a user it doesn't serve) the widget, opened in a Matrix client, can still repost and quote into Matrix, as the user, through the client: a card of its own with the post's text and a link to it, never tied to a Matrix copy of the post (no MSC4501 relation), since without the bridge the widget can't know whether or where the post is in Matrix. Reposts go to the user's profile room, or to a Default Repost Room picked in Settings (kept in the browser); with neither, a dialog offers to quote instead, pick a repost room, sign in to a bridge, or create a profile, which asks the client to open its own Create Profile with the `software.haven.create_profile` widget action (Haven; other clients are told it needs an MSC4501 client). Reply and Like need the bridge. Bridge users' reposts always go to their Profile Room, which the bridge sends out as Nostr reposts.
- **Your relay list follows you.** The relays you add, delete or untick on Home are kept by the bridge for your Matrix account as well as in your browser, so any app or device that opens the widget shows the same list. A list made before this is taken over the first time the widget opens where it was made. Without a bridge, it stays in that browser. Whether a relay may be loaded directly is still asked in each browser.
- **The widget can load from relays itself.** It asks first, naming them (each then sees your IP address); until it has an answer, nothing that depends on it is loaded. Signatures are checked in the browser. Following, relays that need signing in to, and anything the allowed relays don't have still come through the bridge.
- **Without a profile**, Home still browses, Communities says what it is for, and Profile shows what yours would look like, with a button that creates it (or bring a key). Create Profile asks, in one dialog, for the name (your username or another), the room (a new one, or an existing room of yours marked as your profile room, which the bot, or your domain's own bot if it has one, is invited into and adopts), whether to sync the name, avatar and banner with your Matrix profile, and the profile itself (banner, avatar, display name and bio). It checks everything before anything changes, then does it all at once; if adopting a room fails, the bot leaves it again.
- **The widget isn't tied to a room.** It is the same wherever it is opened, in a room or not: it shows the bot's answers itself, and those that come later, or have to be confirmed, go to the Notifications Room. What is about a room is where that room is: renaming, unlinking or deleting your identity, replacing your notifications room, and replacing your space with a fresh one holding the same rooms, are under the "..." of each in Settings, General, Room recovery; bringing in older posts is on the account's profile page; and an admin has a "..." on every room in Admin, Rooms, with "Invite me" to get into it. You (and the bot) have to be in the room, and the bot answers there.
- **Users of other homeservers** can be let in (`bridge.widget_other_homeservers`, off by default), to do what they have been granted. Without a grant they can only browse, and their browsers load everything from relays themselves.
- **Users of other homeservers sign in to their own bridge.** A room widget opened by someone this bridge treats as an outsider signs them in to the bridge their homeserver lists in `/.well-known/matrix/client` under `software.haven.bridges` instead, when it speaks the same widget API, so posts link to that bridge's Matrix copies. The address always comes from their homeserver, never from the widget's URL.
- **An app can ship the widget with its own files**, so it loads without the bridge's server: `python -m bridge.widget_export <folder>` writes it there (with a README.txt). Its `config.json` names the bridge and the homeservers whose users use it; everyone else, or everyone if there's none, gets it without a bridge: browsing only, straight from the relays, nothing sent to any bridge; its "relays", "discovery_relays" and "search_relays" replace the bridge's defaults. Made with `--live <bridge origin>`, a copy runs that bridge's current page instead for the homeservers its `config.json` lists under "live", so fixes reach those users between app releases; if the bridge's page doesn't load or start in time, it uses its own bundled files. An app can also run it from its own files in a sandboxed frame, with no address of its own: who opened it is given after "#", which no server sees, and the app keeps the widget's settings and sign-ins for it (the README.txt says how). The bridge's own `/widget` is unchanged, and lets such copies call its API and load its current page from elsewhere.
- **The client's own Back works in the widget** where the client supports it (Haven Android's Back button): it closes what is open over the page, then goes back through the posts, accounts, feeds and sections you came through, each where you left it, before it leaves the widget. The widget's own **← Back** goes back one step the same way, in every client. An answer to "Load posts straight from…?" lasts until you leave the widget, even if the client reloads it meanwhile.
- **Profile** is your Active identity's profile: its banner, avatar, name, bio, website and lightning address, editable (the Profile Room's name, topic, avatar and banner, published straight away), with who it follows (Unfollow, Import follows) and its posts. Below are all your identities, and the key handling that must never go through chat: importing a key, connecting a remote signer, exporting a key.
- **Communities** lists your Concord communities and NIP-29 groups, with their Space and rooms. Join one from an invite link or group reference, create a Concord community, and **Leave** one (as [`[leave`](COMMANDS.md#leave-community-or-group)). A community's page lists its channels; its owner makes and revokes invite links there, anyone who manages channels can make a room they choose a channel, and any member can invite someone.
- **Settings** has two tabs. **General** (the one it opens on): room recovery (an invite back into your Profile Room, notifications room or space if you left one, under the Profile Room's "...", renaming, unlinking or deleting its identity, and under the notifications room's and the Space's, replacing them; a notifications room a server admin pointed several people at, one person's accounts on two homeservers say, can't be replaced, since the others would be left behind), and your DM request filters (as `[dmfilter`). **Notifications**: a toggle for each kind of notification the bot sends and for whether they mention you, as [`[set`](COMMANDS.md#set).
- **Admin**, for bridge admins only (checked on every request), has: **Access** (third-party grants, as `[allow`/`[disallow`, where each listed grant's Revoke button, Unban on a ban, deletes it outright rather than banning, and the relay's bans, as `[ban`/`[unban`), **Identities** (every Nostr identity on the bridge), **Rooms** (the backstage space, with a button to receive an invite to it, and every room the bridge keeps), and **Settings** (every setting, documented, and changeable where [CONFIG.md](CONFIG.md) allows; changes apply straight away).

Actions that are also commands run the command's own handler, whose answer the widget shows.

## The bridge's relay

The bridge is a Nostr relay at `nostr.relay_url` (NIP-01, NIP-11 information document, NIP-42 login, `COUNT`). It's your IDs' home relay: their handles point there, and it's where the rest of the network finds their posts.

**It accepts** events that have a home in Matrix: anything signed by a local ID, and replies, comments, mentions, quotes, reactions, reposts, zap receipts and DMs aimed at a local ID, after the [spam checks](#spam-protection). Deletions of events it holds are applied, and so are requests to vanish (NIP-62) that name it or `ALL_RELAYS`: everything the key signed up to then leaves the relay (a remote account's posts are redacted in Matrix too), DMs to it leave the index, and none of it is taken again. Follow lists that add or drop a local ID are noted (a "followed you" notification) but not stored. Anything else is refused with `restricted:`. Protected events (NIP-70) are only taken from their author, logged in.

**It serves**, rebuilding each event from Matrix on request:

- **public:** local IDs' events, and the replies, reactions and mentions aimed at them, to anyone,
- **DMs:** only to a connection logged in as their recipient,
- **followed accounts' posts:** only with `nostr.serve_followed_to_local_clients` on, and only to a connection logged in as a local ID that follows the account. That lets your own Nostr apps read your timeline through the bridge. It's off by default, since every such read is fetched from the homeserver.

**Hashtag and full-text search aren't supported.** A filter only `#t` could narrow, or any NIP-50 `search`, is closed with `CLOSED` and `error: hashtag and full-text search aren't supported by this relay`, so clients try another relay. A `#t` alongside something else (an author, say) works.

## Media server

Published media is served at `https://<relay host>/<sha256>.<ext>`, the Blossom (BUD-01) shape, so Blossom-aware clients can find files by hash. The files stay in the Matrix media repository; only the ones the bridge has published can be fetched, so it isn't an open proxy to your media.

Your own Nostr apps can also upload media through the bridge (BUD-02, `PUT /upload`), since each ID's media server list names it. The upload must be authorized by a kind 24242 event signed by a local ID's key, and is at most `nostr.max_media_mb`. The file is stored in the Matrix media repository like everything else.

## Spam protection

Everything strangers send the bridge, through its relay or through the relays it watches, goes through the spam guard before the bridge does anything with it. The layers, cheapest first:

- **Bans** of keys and IP addresses, kept across restarts.
- **Content checks:** event size, timestamps (not from the future, and replies and reactions not days old), mass mentions ("hellthreads"), media embedded as base64, the operator's own patterns (which a DM's text answers to as well), and the same text arriving from several accounts at once.
- **Rate limits** per IP address, per key, and per key and local ID. Accounts someone here follows get larger allowances.
- **Trust tiers:** local IDs; accounts someone here follows; the accounts those follow (the **web of trust**, refreshed every few hours); and strangers. Depending on `spam.inbound_policy`, strangers are let in (`open`), must show proof of work (`pow`, NIP-13), or are refused (`web_of_trust`).
- **Strikes:** every refusal by the content checks or rate limits is a strike against the key and IP. Enough strikes within a window ban them automatically, for longer each time. A reply redacted from a Profile Room counts as a strike against its author.
- **Shields up:** many never-seen accounts reaching for people here (mentioning a local user, or replying to, reacting to or quoting a post this relay holds) in a few minutes looks like a bot wave. Strangers' posts that merely pass through, as services that copy every public post to every relay send, don't count. The relay then tightens to `spam.wave_policy` until things have been quiet for an hour (by default), and bridge admins are told in their notifications rooms when the shields go up and down.
- **Bot tells:** from accounts nobody here follows, a reply that comes within a minute of the post (bots watch for new posts; people take longer), or a link sold with crypto-giveaway wording ("airdrop", "verify your wallet"), is refused, in a post or a DM. Both can be switched off or changed (`spam.stranger_fast_reply_seconds`, `spam.stranger_scam_patterns`), and `spam.enabled: false` turns off spam checks altogether.
- **Shared block lists:** the relay can honour the public mute lists (kind 10000) and reports (kind 1984) of accounts you trust (`nostr.shared_block_lists`). Anyone on them is refused, unless someone here follows them.

A refusal reaches the sender as a standard `OK false` with a `blocked:`, `rate-limited:`, `pow:`, `restricted:` or `invalid:` reason. Every limit is a setting: see [CONFIG.md](CONFIG.md#spam).

## Moderation for admins

Bridge admins are listed in `bridge.admins` (or, optionally, are Synapse server admins: `bridge.use_synapse_admin_api`).

- **From Matrix:** `[ban` a key, handle or IP address (for a time or for good, optionally removing everything they have here), `[unban`, and `[bans`.
- **From Nostr tools:** the relay speaks NIP-86 relay management (`POST` to the relay's address with `Content-Type: application/nostr+json+rpc`). Each request needs a NIP-98 authorization (kind 27235) signed by an ID owned by a bridge admin. Methods: `supportedmethods`, `banpubkey`, `unbanpubkey`, `listbannedpubkeys`, `blockip`, `unblockip`, `listblockedips`, `banevent` (removes the event from Matrix and the relay), `listbannedevents`. Bans made this way are permanent until lifted.
- Redacting a stranger's event in Matrix takes it off the relay too.

## Games

Off unless `webxdc.enabled`. Webxdc mini apps (games, polls, shared editors) over Nostr, as Ditto and poster.place run them (NIP-DC), so a game is playable from any of them.

- **Game posts** show where any post does, with "🎮 *name*: reply `[play` to open". Both forms NIP-DC allows work: a post with the game attached, and a NIP-94 file post (kind 1063, how Ditto posts games), shown with the game's icon. The game file isn't copied into Matrix. A `.xdc` file you post (or forward) in your Profile Room is published as a game the way Ditto publishes them: a NIP-94 file post (kind 1063), which Ditto shows as a cartridge and lists in its gallery, and poster.place lists too. Clients that don't know webxdc apps (Damus, Primal) don't show it, as with Ditto's own. The name comes from the game's `manifest.toml` and its icon is the picture. Redacting the post deletes it; editing it keeps the game's identifier.
- **`[play`**, as a reply to a game post anywhere (or `[play <link>` with a link to one), opens it in your **Games room**: a room the bridge makes for you, where it plays in the Nostr Games widget. Opening another game replaces it; the game's state is on Nostr, so nothing is lost. Games need a Matrix client with widgets, such as Element Web or Desktop.
- **The Nostr Games widget** is in every Games room (`[play` on its own puts it back), and games play in it: pick one and it plays right there, with "← All games" to go back. It signs in through your client and has:
  - **Open:** paste a link to a game post, or its `nevent`/`naddr`, and it opens in the room.
  - **On Nostr:** the games announced on Nostr, as Ditto's and poster.place's galleries list them (NIP-94 files under any webxdc type, and posts tagged `#webxdc`), from `webxdc.catalog_relays` and the bridge's relays. Signatures are checked, and a game announced twice is credited to its first announcement. Each shows as its cartridge, with its author and description; search narrows the list.
  - **In this room:** game posts and cards in the room's recent timeline (the last 1,000 events), its pinned games, games its widgets point at, and `.xdc` files uploaded to it. Going back to the list from a game the widget was opened into (`[play`, a card's 🎮) points the widget at the list again, so it doesn't reopen that game later.
  Opening a game from it puts its card in the room, for anyone who may change the room's widgets. `[play` and a card's 🎮 make the widget play their game: at once if it's open, or as soon as you open it; coming back from a game from a card lands on "In this room".
- **A room's own games:** an `.xdc` file uploaded to a room, and not on Nostr, can be played by the room's members. Its moves stay in the room, in a thread under the file, and never go to Nostr; players are their Matrix selves.
- **Saves follow you.** A game's saved data (what it keeps in `localStorage`, as Flash games under Ruffle do) is kept in your Games room as a hidden state event, one per game, and loaded when the game starts on any device. Each game gets storage of its own instead of sharing the sandbox's. A save made before this is copied in the first time the game opens. If you play on two devices at once, the last save wins.
- **Names** of games uploaded to a room come from their `manifest.toml`, not the file's name; a card showing an old name is corrected the next time the game opens.
- **All three webxdc file types** (`application/x-webxdc`, `application/vnd.webxdc+zip`, `application/webxdc+zip`) are recognised, as poster.place does.
- **A card for each game opened** goes in the Games room: the game drawn as a cartridge, as Ditto shows games (a colour of its own, its picture as the label: the post's `image`, or the icon inside the game file), with its name, its whole description (as Ditto shows it) and author. The bot puts 🎮 on it: toggle your own 🎮 on the card (add it or take it away) to load the game again. Each game gets one card per Games room, reused by later `[play`s, and its picture is made once. Other reactions on the card go to the game post.
- **Moves** are Nostr events signed as your Active identity, sent out at once and then kept in Matrix as hidden events in a thread under the game post, which is a place to talk about the game. Everyone playing the same post plays the same game, here or in another Nostr app.
- **Realtime** (for games that need it) uses a key made for each session, not yours, and goes only to the bridge's relay and the game author's relays.
- **Safety:** a game runs on its own hostname (`webxdc.sandbox_domain`), so it can't reach your Matrix or bridge session, and it has no network access at all: every file it asks for comes from the game file itself. All games share that hostname, so one game could read another's saved data.
- **Chess and other bot-refereed games** (poster.place's #chesstr, say) need nothing special: they're ordinary posts, replies and DMs with a bot.

## Communities (Concord)

Concord is the end-to-end encrypted, Discord-style community protocol of Armada, Vector, Amethyst and others: a community with channels, roles and an owner, whose messages relays only ever see encrypted.

- **`[join <invite link>`** joins one as your Active identity: a Matrix Space for the community, and a room for each channel you can read (#general, #git, …). You're invited to the Space only, and join the channels you want from it; new channels show up there without an invite. The rooms' names follow the community's own, and new channels appear as they're made. A **Direct Invite** to one of your identities (sent to its npub from a Concord app) is announced in your notifications room, and `[join <community name>` accepts it as that identity. Accepting it instead in a Concord app signed in as that identity (poster.place, Armada) works too: within a couple of minutes the bridge sees it in the identity's Community List or the community's guestbook, and invites you to the Space. If another app takes a community you're still in off that list (leaving there and accepting a new invite can), the bridge puts it back within the hour, so your other apps show it again.
- **Messages both ways**: messages, replies, threads, reactions, edits and deletes. A Matrix reply is a Concord inline quote (a `q` tag) and the other way round; a message in a Matrix thread is a Concord threaded reply (kind 1111) and the other way round. Members' messages are shown by their ghosts, the same Nostr users as everywhere else. Attachments are encrypted for the community both ways, as Armada does. Concord messages are plain text, but Markdown typed there (bold, italics, headings, lists, quotes, code) shows formatted in Matrix. A mention of a Nostr account (its ghost, or a local user's identity) goes out as a `nostr:npub` reference with a `p` tag; a Matrix user with no Nostr identity is just named.
- **Readable on this homeserver.** The bridge decrypts messages into Matrix rooms, which it can't encrypt, so they're stored readable like any bridged room. The community's keys are kept in the bridge's database, encrypted like Nostr keys.
- **Members and roles.** A member's ghost joins a channel's room with their first message or reaction there, and the Guestbook's leaves and kicks take it out of them. Roles show as power levels: the owner 90, those who can ban or manage roles 75, other staff 50. Display only: nothing is enforced from Matrix.
- **Moderation from the community.** A kick by staff who outrank the target is honoured; if it's you, you're told and taken out of the rooms. Banned members are silenced: nothing of theirs is shown. Banned or kicked, what you send in its rooms stays in Matrix (you're told once, and reminded at most monthly) until you join again with a new invite: talking there doesn't bring you back.
- **Rekeys and refoundings** (CORD-06): when a community re-founds or a channel's key changes, the bridge picks up the new keys, checked against the key it holds and against the rotator's authority. If every part of a rotation is in and none has a key for you, you've been removed, and you're told. A rotation that has keys for some of your server's members but not for you takes you out the same way, as Armada does, even though the bridge holds the new key through someone else: you're told, and a new invite brings you back.
- **Disappearing messages** (CORD-08): expired messages aren't brought in, and messages with an expiry are redacted in Matrix when it passes. Messages sent from Matrix carry the community's timer. Timer changes are shown when they come from staff.
- **Custom emoji** (NIP-30) both ways: in messages, as inline images in Matrix and `:name:` with emoji tags on Nostr, and as reactions (image reactions in Matrix with `bridge.msc4027_custom_reactions` on, as on posts). Animated emoji stay animated: up to 5 MB they go out untouched, and bigger ones are shrunk, frames and all.
- **Making your own** (`[concord create <name>`): a community owned by your identity, with a Space and `#general`, listed in your Concord community list for your other apps.
- **Existing rooms as channels** (`[concord channel <name>`): a Matrix room becomes a new channel, keeping its own name, avatar, join rules and power levels; its topic becomes the channel's and follows changes. You have to be able to change the room's settings. Works in your own communities, and in joined ones where your identity has a role that can manage channels (communities from before Concord's staff keys). `[concord rename` renames a channel.
- **Git repositories** (NIP-34): repositories attached to a community's channels (as Armada does it) get a room each, in a **Git** Space inside the community's Space. Every issue, pull request or patch is a thread: its title, labels and description from its author, its comments as replies, and its status (open, resolved, closed, draft; from its author or a maintainer) as a line in the thread and a marker on the issue. Reply in an issue's thread to comment on it; react to react. A new message in the room (not a reply) opens an issue: the first line is its title, the rest its description. When a repository's room is made, its open issues and anything active in the last 30 days come in, with their comments. Unlike channel messages, a repository's issues and comments are public on Nostr.
- **Invites:** links (`[concord link`, listed with `[concord links`, retired with `[concord revoke`) that open in Armada, Vector and poster.place, and direct invites to one person (`[concord invite <npub, name@domain or a mention>`, or inviting their ghost to the community's rooms in Matrix), delivered encrypted over Nostr.
- **Detaching** (`[concord detach`, bridge admins, after a confirm): a community off the bridge for everyone. Its identities here (shadow ones too) post a Leave and take it off their community lists, and its Space and rooms stop being bridged both ways, with a notice in each; nobody is taken out of them, and room grants for them are removed. A bridge admin's `[join` with a new invite brings it back in the same rooms.
- **Not yet:** moderation from Matrix, roles and private channels in communities you own, voice and video. Identities on a remote signer can't join.

## Groups (NIP-29)

NIP-29 groups are open chat groups hosted by a relay, which keeps the group's rules: who's a member, who's an admin, what it's called. Flotilla, Chachi, 0xchat, Coracle and Armada use them. Nothing is encrypted.

- **`[join <group>`** joins one as your Active identity, by its `naddr1…` link (from any app, with `?invite=<code>` if it has one) or as `relay.example'groupid`. The bridge asks the relay to let you in (kind 9021), makes a room for the group in a Space for its relay, and brings in its recent messages and its members. A closed group needs an invite link. If the relay leaves the request for an admin to approve, you're told when you're in.
- **Messages both ways**: messages, replies (`q` tags), threads (kinds 11 and 1111), reactions (custom emoji too) and deletes. Files are published like a post's. The bridge authenticates to the relay as you (NIP-42), so members-only groups work.
- **From the relay and its admins**: renames and new pictures change the room's name, topic and avatar. Admins are shown at power level 50, for display only. Members added or removed come and go from the room; if it's you who's removed, you're told and taken out. Messages admins delete are redacted.
- **Readable on this homeserver.** A `private` group's relay only lets members read, but the room can't be encrypted. The bot says so when you join.
- **Not yet:** moderating from Matrix, leaving the group from Matrix, editing messages, subgroups as nested Spaces, and live audio/video.

## Backstage space

With `bridge.backstage_space_enabled` on (off by default), the bridge keeps one hidden space that every ghost joins once. Rooms that ghosts get added to (Remote User Rooms, NIP-29 group rooms, Concord channels, Git repo rooms) get a `restricted`/`knock_restricted` join rule pointing at that space, added alongside any rule a community already has. A ghost then joins with one membership event instead of an invite plus a join, which adds up on a busy homeserver. Remote User Rooms are created that way, and other rooms are converted the first time a ghost needs in; a room whose join rule the bridge isn't allowed to change keeps using invites. DM and notification rooms are never changed. Additional domains' own bots join the space too, so they can join a room to invite their users there.

## Not supported

- **Edits from Nostr:** Nostr notes can't be edited.
- **Hashtag and full-text search** on the bridge's relay.
- **Sending zaps.** Zaps you receive are shown.
- **Encrypted Matrix rooms:** nothing is bridged out of or into them. With [`bridge.encryption`](CONFIG.md#bridge-encryption) on, the bot alone reads and answers commands there.
