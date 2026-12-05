"""MSC4501 records posted by a client in a Profile Room (plain reposts,
quotes, cross-posted replies) and the 🔁 reaction that comes with them:
each published once, from what its poster wrote."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from bridge.config import parse_config
from bridge.event_sources import rebuild
from bridge.msc4501_records import classify
from tests.conftest import make_client, raw_config
from tests.test_federation import _followed_post, run, transact

RELATION = "org.matrix.msc4501.social.relates_to"
REPOST = "org.matrix.msc4501.social.repost"
REPLY = "org.matrix.msc4501.social.reply"
BODY = "org.matrix.msc4501.social.body"
HTML = "org.matrix.msc4501.social.formatted_body"
FEDI_BOT = "@fediverse:example.org"
FEDI_ROOM = "!joebravo:example.org"
FEDI_GHOST = "@fedi_joebravo77_poa.st:example.org"
POST_URL = "https://poa.st/objects/e5307b57"


@pytest.fixture
def graceful(repository, homeserver, relay_pool):
    """A bridge whose 🔁 reactions wait a little for a record."""
    config = parse_config(raw_config(bridge={"repost_reaction_grace_seconds": 0.3}))
    with make_client(config, repository, homeserver, relay_pool) as client:
        yield client


@pytest.fixture
def shared(repository, homeserver, relay_pool):
    config = parse_config(raw_config(appservice={
        "other_command_prefixes": [";"], "other_bot_users": [FEDI_BOT],
        "other_bridge_users": [r"@fedi_.*:example\.org"],
    }))
    with make_client(config, repository, homeserver, relay_pool) as client:
        yield client


def png(homeserver, name="mine") -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 20, 20)).save(buffer, format="PNG")
    mxc = f"mxc://example.org/{name}"
    homeserver.media[mxc] = (buffer.getvalue(), "image/png")
    return mxc


def image(homeserver, body="mine.png", filename="mine.png") -> dict:
    return {"msgtype": "m.image", "body": body, "filename": filename, "url": png(homeserver),
            "info": {"mimetype": "image/png", "w": 40, "h": 30}}


def permalink(room, event_id) -> str:
    return f"https://matrix.to/#/{room}/{event_id}?via=example.org"


def relation(rel_type, room, event_id, **extra) -> dict:
    return {"rel_type": rel_type, "event_id": event_id, "room_id": room, "sender": "@x:example.org",
            "displayname": "Alice", **extra}


def quote_record(room, event_id, words, **extra) -> dict:
    """A quote as an MSC4501 client posts it: the body for other clients,
    the quoter's words in social.body."""
    link = permalink(room, event_id)
    return {"msgtype": "m.text", "body": f"{words}\n\n🔁 reposted Alice's post:\n> alice says hi\n{link}",
            BODY: words, HTML: words, RELATION: relation(REPOST, room, event_id, content={"body": "alice says hi"}),
            **extra}


def reply_record(room, event_id, words) -> dict:
    link = permalink(room, event_id)
    return {"msgtype": "m.text", "body": f"⤵️ Reply to Alice's post:\n\n{words}\n\n{link}", BODY: words, HTML: words,
            RELATION: relation(REPLY, room, event_id, content={"body": "alice says hi"})}


def reaction(homeserver, room, event_id, sender="@q:example.org") -> dict:
    return homeserver._store(room, "m.reaction", {"m.relates_to": {
        "rel_type": "m.annotation", "event_id": event_id, "key": "🔁"}}, sender)


def mine(relay_pool, q, kind):
    return [e for e in relay_pool.of_kind(kind) if e.pubkey == q.pubkey]


def same_on_rebuild(client, event) -> None:
    row = run(client, client.app.state.repository.get_event, event.id)
    assert run(client, rebuild, client.app, row).event == event.to_dict()


# -- the classification ---------------------------------------------------------


def test_classify() -> None:
    rel = relation(REPOST, "!r:example.org", "$orig")
    inline = {"msgtype": "m.image", "body": "a.png", "url": "mxc://x/y", BODY: "the original's words",
              RELATION: {**rel, "content_inline": True}}
    assert classify(inline).kind == "plain" and classify(inline).text == ""
    assert classify({"msgtype": "m.text", "body": "x", BODY: "", HTML: "", RELATION: rel}).kind == "plain"
    assert classify({"msgtype": "m.text", "body": permalink("!r:example.org", "$orig"), RELATION: rel}).kind == "plain"
    assert classify({"msgtype": "m.text", "body": "matrix:roomid/r:example.org/e/orig?via=example.org",
                     RELATION: rel}).kind == "plain"

    quote = classify(quote_record("!r:example.org", "$orig", "so true"))
    assert (quote.kind, quote.text, quote.own_media) == ("quote", "so true", False)
    media_only = classify({"msgtype": "m.image", "body": "mine.png", "filename": "mine.png", "url": "mxc://x/y",
                           RELATION: rel})
    assert (media_only.kind, media_only.text, media_only.own_media) == ("quote", "", True)
    older = classify({"msgtype": "m.text", "body": f"my words\n\n{permalink('!r:example.org', '$orig')}", RELATION: rel})
    assert (older.kind, older.text) == ("quote", "my words")
    assert classify({"msgtype": "m.text", "body": "bare words", RELATION: rel}).text == "bare words"

    reply = classify(reply_record("!r:example.org", "$orig", "agreed"))
    assert (reply.kind, reply.text) == ("reply", "agreed")
    assert classify({"msgtype": "m.text", "body": "just text",
                     RELATION: relation(REPLY, "!r:example.org", "$orig")}).text == "just text"
    assert classify({"msgtype": "m.text", "body": "a post"}).kind == "none"


# -- of a Nostr post --------------------------------------------------------------


@pytest.mark.parametrize("shape", ["inline_text", "inline_image", "empty_social_body", "bare_permalink"])
def test_plain_repost_record_of_a_nostr_post_is_one_kind_6(client, homeserver, relay_pool, shape) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    rel = relation(REPOST, remote.room_id, mirrored["event_id"])
    link = permalink(remote.room_id, mirrored["event_id"])
    content = {
        "inline_text": {"msgtype": "m.text", "body": link, BODY: "alice says hi", RELATION: {**rel, "content_inline": True}},
        "inline_image": {**image(homeserver, "d2bc.png", "d2bc.png"), BODY: "alice says hi",
                         RELATION: {**rel, "content_inline": True}},
        "empty_social_body": {"msgtype": "m.text", "body": f"🔁 reposted Alice's post:\n> alice says hi\n{link}",
                              BODY: "", HTML: "", RELATION: {**rel, "content": {"body": "alice says hi"}}},
        "bare_permalink": {"msgtype": "m.text", "body": link, RELATION: rel},
    }[shape]
    record = homeserver._store(q.profile_room_id, "m.room.message", content, "@q:example.org")
    transact(client, record, reaction(homeserver, remote.room_id, mirrored["event_id"]))
    assert mine(relay_pool, q, 1) == []
    [repost] = mine(relay_pool, q, 6)
    assert repost.content == "" and ["e", raw["id"], "wss://nostr.example.org"] in [list(t) for t in repost.tags]
    same_on_rebuild(client, repost)


def test_quote_of_a_nostr_post_with_its_own_media(client, homeserver, relay_pool) -> None:
    q, alice, raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    content = {**image(homeserver, body="so true", filename="mine.png"),
               **{k: v for k, v in quote_record(remote.room_id, mirrored["event_id"], "so true").items() if k != "msgtype"},
               "body": f"so true\n\n🔁 reposted Alice's post:\n> alice says hi\n{permalink(remote.room_id, mirrored['event_id'])}"}
    transact(client, homeserver._store(q.profile_room_id, "m.room.message", content, "@q:example.org"))
    [quote] = mine(relay_pool, q, 1)
    lines = quote.content.split("\n")
    assert lines[0] == "so true" and lines[1].endswith(".png") and lines[2].startswith("nostr:nevent1")
    assert len(lines) == 3 and "🔁" not in quote.content and "matrix.to" not in quote.content
    tags = [list(t) for t in quote.tags]
    assert ["q", raw["id"], "wss://nostr.example.org", alice.pubkey] in tags
    assert ["p", alice.pubkey] in tags and any(t[0] == "imeta" for t in tags)
    same_on_rebuild(client, quote)


def test_media_only_quote_of_a_nostr_post(client, homeserver, relay_pool) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    content = {**image(homeserver), RELATION: relation(REPOST, remote.room_id, mirrored["event_id"])}
    transact(client, homeserver._store(q.profile_room_id, "m.room.message", content, "@q:example.org"))
    [quote] = mine(relay_pool, q, 1)
    first, second = quote.content.split("\n")
    assert first.endswith(".png") and second.startswith("nostr:nevent1") and "mine.png" not in quote.content
    assert any(t[0] == "q" and t[1] == raw["id"] for t in quote.tags) and any(t[0] == "imeta" for t in quote.tags)
    same_on_rebuild(client, quote)


# -- of another network's post, or a plain Matrix one ------------------------------


def fedi_post(homeserver):
    return homeserver._store(FEDI_ROOM, "m.room.message",
                             {"msgtype": "m.text", "body": "the original words", "external_url": POST_URL}, FEDI_GHOST)


def test_quote_of_a_fediverse_post_has_the_card_once(shared, homeserver, relay_pool) -> None:
    transact(shared, {"type": "m.room.message", "event_id": "$create", "room_id": "!dm:example.org",
                      "sender": "@q:example.org", "content": {"msgtype": "m.text", "body": "[create profile"}})
    [q] = run(shared, shared.app.state.repository.list_ids_for_user, "@q:example.org")
    original = fedi_post(homeserver)
    transact(shared, homeserver._store(q.profile_room_id, "m.room.message",
                                       quote_record(FEDI_ROOM, original["event_id"], "so true"), "@q:example.org"))
    [note] = relay_pool.of_kind(1)
    assert note.content.split("\n\n") == ["so true", "🔁 reposted Alice's post:", "the original words", f"RT: {POST_URL}"]
    same_on_rebuild(shared, note)


def test_quote_of_a_matrix_post_with_media_and_media_only(client, homeserver, relay_pool) -> None:
    from tests.test_federation import create_id

    q = create_id(client)
    original = homeserver._store("!chat:example.org", "m.room.message", {"msgtype": "m.text", "body": "bob's words"},
                                 "@bob:example.org")
    homeserver.profiles["@bob:example.org"] = {"displayname": "Bob"}
    rel = relation(REPOST, "!chat:example.org", original["event_id"], displayname="Bob")
    captioned = {**image(homeserver, body="look", filename="mine.png"), BODY: "look", HTML: "look", RELATION: rel}
    transact(client, homeserver._store(q.profile_room_id, "m.room.message", captioned, "@q:example.org"))
    [note] = relay_pool.of_kind(1)
    parts = note.content.split("\n\n")
    assert parts[0] == "look" and parts[1].endswith(".png") and parts[2:] == ["🔁 reposted Bob's post:", "bob's words"]
    assert sum(1 for t in note.tags if t[0] == "imeta") == 1
    same_on_rebuild(client, note)

    media_only = {**image(homeserver), RELATION: rel}
    transact(client, homeserver._store(q.profile_room_id, "m.room.message", media_only, "@q:example.org"))
    parts = relay_pool.of_kind(1)[-1].content.split("\n\n")
    assert parts[0].endswith(".png") and parts[1:] == ["🔁 reposted Bob's post:", "bob's words"]
    same_on_rebuild(client, relay_pool.of_kind(1)[-1])


# -- cross-posted replies -------------------------------------------------------------


def test_cross_posted_reply_to_a_nostr_post(client, homeserver, relay_pool) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    transact(client, homeserver._store(q.profile_room_id, "m.room.message",
                                       reply_record(remote.room_id, mirrored["event_id"], "agreed"), "@q:example.org"))
    [reply] = mine(relay_pool, q, 1)
    assert reply.content == "agreed"
    tags = [list(t) for t in reply.tags]
    assert ["e", raw["id"], "wss://nostr.example.org", "root", raw["pubkey"]] in tags
    assert not any(t[0] == "q" for t in tags)
    same_on_rebuild(client, reply)


def test_cross_posted_reply_to_another_networks_post_has_one_header(client, homeserver, relay_pool) -> None:
    from tests.test_federation import create_id

    q = create_id(client)
    original = fedi_post(homeserver)
    content = reply_record(FEDI_ROOM, original["event_id"], "Tired of winning!")
    content[RELATION]["displayname"] = "GaryBussy"
    content[RELATION]["content"] = {"body": "the original words", "external_url": POST_URL}
    transact(client, homeserver._store(q.profile_room_id, "m.room.message", content, "@q:example.org"))
    [note] = relay_pool.of_kind(1)
    assert note.content == f"⤵️ Reply to GaryBussy's post:\n\nTired of winning!\n\n{POST_URL}"
    same_on_rebuild(client, note)


@pytest.mark.parametrize("thread_first", [True, False])
def test_thread_reply_and_its_feed_copy_publish_once(client, homeserver, relay_pool, thread_first) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    in_thread = homeserver._store(remote.room_id, "m.room.message", {
        "msgtype": "m.text", "body": "agreed",
        "m.relates_to": {"rel_type": "m.thread", "event_id": mirrored["event_id"], "is_falling_back": True,
                         "m.in_reply_to": {"event_id": mirrored["event_id"]}}}, "@q:example.org")
    feed = homeserver._store(q.profile_room_id, "m.room.message",
                             reply_record(remote.room_id, mirrored["event_id"], "agreed"), "@q:example.org")
    for event in ((in_thread, feed) if thread_first else (feed, in_thread)):
        transact(client, event)
    replies = [e for e in relay_pool.of_kind(1) if any(t[0] == "e" and t[1] == raw["id"] for t in e.tags)]
    assert len(replies) == 1 and replies[0].content == "agreed"
    # Another reply in the thread later still goes out.
    transact(client, homeserver._store(remote.room_id, "m.room.message", {
        "msgtype": "m.text", "body": "one more thing",
        "m.relates_to": {"rel_type": "m.thread", "event_id": mirrored["event_id"]}}, "@q:example.org"))
    assert relay_pool.of_kind(1)[-1].content == "one more thing"


# -- the 🔁 reaction that comes with a record ------------------------------------------


@pytest.mark.parametrize("reaction_first", [True, False])
def test_reaction_and_quote_publish_only_the_quote(graceful, homeserver, relay_pool, reaction_first) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(graceful, homeserver, relay_pool)
    record = homeserver._store(q.profile_room_id, "m.room.message",
                               quote_record(remote.room_id, mirrored["event_id"], "so true"), "@q:example.org")
    react = reaction(homeserver, remote.room_id, mirrored["event_id"])
    transact(graceful, *((react, record) if reaction_first else (record, react)))
    assert mine(relay_pool, q, 6) == []
    [quote] = mine(relay_pool, q, 1)
    assert quote.content.startswith("so true\nnostr:nevent1")


@pytest.mark.parametrize("reaction_first", [True, False])
def test_reaction_and_plain_record_are_one_repost(graceful, homeserver, relay_pool, reaction_first) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(graceful, homeserver, relay_pool)
    record = homeserver._store(q.profile_room_id, "m.room.message", {
        "msgtype": "m.text", "body": permalink(remote.room_id, mirrored["event_id"]), BODY: "alice says hi",
        RELATION: relation(REPOST, remote.room_id, mirrored["event_id"], content_inline=True)}, "@q:example.org")
    react = reaction(homeserver, remote.room_id, mirrored["event_id"])
    transact(graceful, *((react, record) if reaction_first else (record, react)))
    assert len(mine(relay_pool, q, 6)) == 1 and mine(relay_pool, q, 1) == []


def test_record_first_then_reaction_without_grace(client, homeserver, relay_pool) -> None:
    q, _alice, _raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    transact(client, homeserver._store(q.profile_room_id, "m.room.message",
                                       quote_record(remote.room_id, mirrored["event_id"], "so true"), "@q:example.org"))
    transact(client, reaction(homeserver, remote.room_id, mirrored["event_id"]))
    assert mine(relay_pool, q, 6) == [] and len(mine(relay_pool, q, 1)) == 1


def test_a_reaction_alone_still_reposts_after_the_grace(graceful, homeserver, relay_pool) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(graceful, homeserver, relay_pool)
    transact(graceful, reaction(homeserver, remote.room_id, mirrored["event_id"]))
    [repost] = mine(relay_pool, q, 6)
    assert ["e", raw["id"], "wss://nostr.example.org"] in [list(t) for t in repost.tags]
    card = homeserver.messages(q.profile_room_id)[-1]
    assert card["content"][RELATION]["event_id"] == mirrored["event_id"]


def test_a_redelivered_quote_is_published_once(client, homeserver, relay_pool) -> None:
    q, _alice, _raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    record = homeserver._store(q.profile_room_id, "m.room.message",
                               quote_record(remote.room_id, mirrored["event_id"], "so true"), "@q:example.org")
    transact(client, record)
    transact(client, record)
    assert len(mine(relay_pool, q, 1)) == 1


# -- edits -------------------------------------------------------------------------------


def edit_of(target, new_content) -> dict:
    return {"msgtype": "m.text", "body": f"* {new_content['body']}", "m.new_content": new_content,
            "m.relates_to": {"rel_type": "m.replace", "event_id": target["event_id"]}}


def test_edited_quote_of_a_nostr_post_keeps_its_q_tag(client, homeserver, relay_pool) -> None:
    q, alice, raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    record = homeserver._store(q.profile_room_id, "m.room.message",
                               quote_record(remote.room_id, mirrored["event_id"], "so ture"), "@q:example.org")
    transact(client, record)
    [old] = mine(relay_pool, q, 1)
    transact(client, homeserver._store(q.profile_room_id, "m.room.message", edit_of(
        record, quote_record(remote.room_id, mirrored["event_id"], "so true")), "@q:example.org"))
    assert ["e", old.id] in [list(t) for t in relay_pool.of_kind(5)[-1].tags]
    new = mine(relay_pool, q, 1)[-1]
    assert new.content.startswith("so true\nnostr:nevent1") and "🔁" not in new.content
    assert ["q", raw["id"], "wss://nostr.example.org", alice.pubkey] in [list(t) for t in new.tags]
    same_on_rebuild(client, new)


def test_edited_cross_posted_reply_keeps_its_e_tag(client, homeserver, relay_pool) -> None:
    q, _alice, raw, remote, mirrored = _followed_post(client, homeserver, relay_pool)
    record = homeserver._store(q.profile_room_id, "m.room.message",
                               reply_record(remote.room_id, mirrored["event_id"], "agred"), "@q:example.org")
    transact(client, record)
    [old] = mine(relay_pool, q, 1)
    transact(client, homeserver._store(q.profile_room_id, "m.room.message", edit_of(
        record, reply_record(remote.room_id, mirrored["event_id"], "agreed")), "@q:example.org"))
    new = mine(relay_pool, q, 1)[-1]
    assert new.id != old.id and new.content == "agreed"
    assert [t for t in new.tags if t[0] == "e"] == [t for t in old.tags if t[0] == "e"]
    assert not any(t[0] == "q" for t in new.tags)
    same_on_rebuild(client, new)


def test_edited_quote_of_a_fediverse_post_is_republished(shared, homeserver, relay_pool) -> None:
    transact(shared, {"type": "m.room.message", "event_id": "$create2", "room_id": "!dm:example.org",
                      "sender": "@q:example.org", "content": {"msgtype": "m.text", "body": "[create profile"}})
    [q] = run(shared, shared.app.state.repository.list_ids_for_user, "@q:example.org")
    original = fedi_post(homeserver)
    record = homeserver._store(q.profile_room_id, "m.room.message",
                               quote_record(FEDI_ROOM, original["event_id"], "so ture"), "@q:example.org")
    transact(shared, record)
    [old] = relay_pool.of_kind(1)
    transact(shared, homeserver._store(q.profile_room_id, "m.room.message", edit_of(
        record, quote_record(FEDI_ROOM, original["event_id"], "so true")), "@q:example.org"))
    assert ["e", old.id] in [list(t) for t in relay_pool.of_kind(5)[-1].tags]
    new = relay_pool.of_kind(1)[-1]
    assert new.content.split("\n\n") == ["so true", "🔁 reposted Alice's post:", "the original words", f"RT: {POST_URL}"]
    same_on_rebuild(shared, new)


# -- earlier versions are unchanged -------------------------------------------------------


def test_note_v8_and_share_v4_still_convert_records_as_before() -> None:
    from bridge.notes import note_v8, share_v4

    record = {"content": reply_record("!r:example.org", "$orig", "agreed")}
    text, _ = note_v8(record, {"mentions": [], "p": [], "reply": None, "relay_hint": "", "media": None})
    assert text == record["content"]["body"]
    quote = {"content": quote_record("!r:example.org", "$orig", "so true")}
    original = {"content": {"msgtype": "m.text", "body": "words", "external_url": POST_URL}}
    text, _ = share_v4(quote, original, {"author": "Alice", "media": None})
    assert text.startswith("so true\n\n🔁 reposted Alice's post:\n> alice says hi")
