"""Videos Nostr apps can't play, converted to MP4 once and shared with the
sibling bridges (bridge.converted_video)."""

from __future__ import annotations

import json

import pytest

from bridge import converted_video
from bridge.config import EncryptedMediaSection
from bridge.video_conversion import (
    ANNOUNCE_TYPE,
    RECORD_KEY,
    ConvertedVideo,
    notice_text,
)
from tests.conftest import make_client
from tests.test_posts import create_id, notes, post, run, transact

AP = "@fediverse:example.org"
MOV = b"quicktime video bytes"
MP4_BYTES = b"converted mp4 bytes"
NOTICE = notice_text("nostr")


@pytest.fixture
def conversions(monkeypatch):
    """convert_to_mp4, mocked: what it was given, and what it returns."""
    calls: list[bytes] = []
    result = {"value": ConvertedVideo(MP4_BYTES, 640, 360, 2500)}

    async def fake(data: bytes):
        calls.append(data)
        return result["value"]

    monkeypatch.setattr(converted_video, "convert_to_mp4", fake)
    return calls, result


def _video(homeserver, mime="video/quicktime", data=MOV, name="clip.mov", size=True, mxc="mxc://example.org/clip"):
    homeserver.media[mxc] = (data, mime)
    info = {"mimetype": mime, **({"size": len(data)} if size else {})}
    return {"msgtype": "m.video", "body": name, "url": mxc, "info": info}


def _imeta(note) -> dict[str, str]:
    [tag] = [t for t in note.tags if t[0] == "imeta"]
    return dict(part.split(" ", 1) for part in tag[1:])


def _notices(homeserver, room):
    return [c for c in homeserver.sent_to(room) if c.get("body") == NOTICE]


def _announces(homeserver, room):
    return homeserver.messages(room, ANNOUNCE_TYPE)


def _with_bridges(config, bridges):
    object.__setattr__(config, "encrypted_media", EncryptedMediaSection(bridges=tuple(bridges), wait_seconds=0))


def _set_max(client, value):
    object.__setattr__(client.app.state.config.bridge, "video_conversion_max_mb", value)


def _record(client, source):
    return run(client, client.app.state.repository.get_state, RECORD_KEY.format(source))


def test_the_setting(client) -> None:
    from bridge.bridge_settings import _REGISTRY
    from bridge.config import parse_config
    from tests.conftest import raw_config

    assert client.app.state.config.bridge.video_conversion_max_mb == 10
    setting = _REGISTRY["bridge.video_conversion_max_mb"]
    assert setting.editable and setting.value_type == "float"
    for off in (0, None, ""):
        assert parse_config(raw_config(bridge={"video_conversion_max_mb": off})).bridge.video_conversion_max_mb == 0


def test_converted_announced_and_published(client, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    room = create_id(client).profile_room_id
    message = post(client, homeserver, room, _video(homeserver))
    assert calls == [MOV]
    [note] = notes(relay_pool)
    imeta = _imeta(note)
    assert imeta["m"] == "video/mp4" and imeta["url"].endswith(".mp4")
    assert imeta["size"] == str(len(MP4_BYTES)) and imeta["dim"] == "640x360"
    [mp4] = [mxc for mxc, (data, _) in homeserver.media.items() if data == MP4_BYTES]
    # Alone, only the result is announced (nobody to tell it's under way).
    [announced] = _announces(homeserver, room)
    assert announced["sender"] == "@nostrbot:example.org"
    assert announced["content"] == {
        "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": message["event_id"]},
        "source_url": "mxc://example.org/clip", "url": mp4,
        "info": {"mimetype": "video/mp4", "size": len(MP4_BYTES), "w": 640, "h": 360, "duration": 2500}}
    assert json.loads(_record(client, "mxc://example.org/clip"))["url"] == mp4
    assert _notices(homeserver, room) == []


def test_a_known_copy_is_used(client, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    room = create_id(client).profile_room_id
    homeserver.media["mxc://example.org/known"] = (MP4_BYTES, "video/mp4")
    run(client, client.app.state.repository.set_state, RECORD_KEY.format("mxc://example.org/clip"),
        json.dumps({"url": "mxc://example.org/known", "info": {"mimetype": "video/mp4", "w": 4, "h": 2}}))
    post(client, homeserver, room, _video(homeserver))
    assert calls == []
    [note] = notes(relay_pool)
    assert _imeta(note)["m"] == "video/mp4" and _imeta(note)["dim"] == "4x2"
    assert _announces(homeserver, room) == [] and _notices(homeserver, room) == []


def test_unknown_size_is_measured(client, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    room = create_id(client).profile_room_id
    post(client, homeserver, room, _video(homeserver, size=False))
    assert calls == [MOV] and _imeta(notes(relay_pool)[0])["m"] == "video/mp4"


def test_over_the_limit_goes_out_as_it_is(client, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    _set_max(client, 0.00001)  # about 10 bytes
    room = create_id(client).profile_room_id
    message = post(client, homeserver, room, _video(homeserver))
    assert calls == []
    [note] = notes(relay_pool)
    assert _imeta(note)["m"] == "video/quicktime"
    [said] = _notices(homeserver, room)
    assert said["msgtype"] == "m.notice"
    assert said["m.relates_to"] == {"rel_type": "m.thread", "event_id": message["event_id"], "is_falling_back": True,
                                    "m.in_reply_to": {"event_id": message["event_id"]}}


@pytest.mark.parametrize("off", [0, None])
def test_turned_off(client, homeserver, relay_pool, conversions, off) -> None:
    calls, _ = conversions
    _set_max(client, off)
    room = create_id(client).profile_room_id
    post(client, homeserver, room, _video(homeserver))
    assert calls == [] and _imeta(notes(relay_pool)[0])["m"] == "video/quicktime"
    assert len(_notices(homeserver, room)) == 1


def test_a_failed_conversion(client, homeserver, relay_pool, conversions) -> None:
    calls, result = conversions
    result["value"] = None
    room = create_id(client).profile_room_id
    message = post(client, homeserver, room, _video(homeserver))
    assert calls == [MOV]
    [note] = notes(relay_pool)
    assert _imeta(note)["m"] == "video/quicktime"
    assert len(_notices(homeserver, room)) == 1
    [announced] = _announces(homeserver, room)
    assert announced["content"]["failed"] is True and "url" not in announced["content"]
    assert announced["content"]["m.relates_to"]["event_id"] == message["event_id"]


@pytest.mark.parametrize("mime", ["video/webm", "video/mp4"])
def test_playable_videos_are_untouched(client, homeserver, relay_pool, conversions, mime) -> None:
    calls, _ = conversions
    room = create_id(client).profile_room_id
    post(client, homeserver, room, _video(homeserver, mime=mime))
    assert calls == []
    assert _imeta(notes(relay_pool)[0])["m"] == mime
    assert _notices(homeserver, room) == [] and _announces(homeserver, room) == []


def test_no_notice_on_edits_or_replays(client, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    _set_max(client, 0)
    room = create_id(client).profile_room_id
    message = post(client, homeserver, room, _video(homeserver))
    assert len(_notices(homeserver, room)) == 1
    # The same event again (a replay): nothing more.
    transact(client, message)
    run(client, converted_video.tell, client.app, room, message["event_id"])
    assert len(notes(relay_pool)) == 1 and len(_notices(homeserver, room)) == 1
    # An edit with another unplayable video: republished as it is, no notice.
    other = _video(homeserver, mxc="mxc://example.org/other", name="other.mov")
    post(client, homeserver, room, {"msgtype": "m.video", "body": "* other.mov", "url": other["url"],
                                    "m.new_content": other,
                                    "m.relates_to": {"rel_type": "m.replace", "event_id": message["event_id"]}})
    assert len(notes(relay_pool)) == 2
    assert _imeta(notes(relay_pool)[-1])["m"] == "video/quicktime"
    assert len(_notices(homeserver, room)) == 1 and calls == []


def test_an_edit_uses_a_known_copy(client, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    room = create_id(client).profile_room_id
    message = post(client, homeserver, room, {"msgtype": "m.text", "body": "soon a video"})
    homeserver.media["mxc://example.org/known"] = (MP4_BYTES, "video/mp4")
    run(client, client.app.state.repository.set_state, RECORD_KEY.format("mxc://example.org/clip"),
        json.dumps({"url": "mxc://example.org/known", "info": {"mimetype": "video/mp4"}}))
    video = _video(homeserver)
    post(client, homeserver, room, {**video, "body": "* clip.mov", "m.new_content": video,
                                    "m.relates_to": {"rel_type": "m.replace", "event_id": message["event_id"]}})
    assert calls == [] and _imeta(notes(relay_pool)[-1])["m"] == "video/mp4"


def _shared_client(config, repository, homeserver, relay_pool, bridges):
    _with_bridges(config, bridges)
    return make_client(config, repository, homeserver, relay_pool)


def _sibling_announce(homeserver, room, post_id, **fields):
    return homeserver._store(room, ANNOUNCE_TYPE, {
        "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": post_id},
        "source_url": "mxc://example.org/clip", **fields}, AP)


def test_announces_in_progress_when_sharing(config, repository, homeserver, relay_pool, conversions) -> None:
    with _shared_client(config, repository, homeserver, relay_pool, [AP, "@nostrbot:example.org"]) as client:
        room = create_id(client).profile_room_id
        post(client, homeserver, room, _video(homeserver))
        first, done = _announces(homeserver, room)
        assert "url" not in first["content"] and "failed" not in first["content"]
        assert done["content"]["url"].startswith("mxc://")
        assert len(notes(relay_pool)) == 1


def test_a_siblings_copy_in_progress_then_done(config, repository, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    with _shared_client(config, repository, homeserver, relay_pool, [AP, "@nostrbot:example.org"]) as client:
        room = create_id(client).profile_room_id
        message = homeserver._store(room, "m.room.message", _video(homeserver), "@q:example.org")
        _sibling_announce(homeserver, room, message["event_id"])
        transact(client, message)
        assert notes(relay_pool) == [] and calls == []
        assert message["event_id"] in client.app.state.converted_videos.fallbacks

        homeserver.media["mxc://example.org/theirs"] = (MP4_BYTES, "video/mp4")
        info = {"mimetype": "video/mp4", "size": len(MP4_BYTES), "w": 320, "h": 240}
        done = _sibling_announce(homeserver, room, message["event_id"], url="mxc://example.org/theirs", info=info)
        transact(client, done)
        [note] = notes(relay_pool)
        assert _imeta(note)["m"] == "video/mp4" and _imeta(note)["dim"] == "320x240"
        assert calls == [] and _notices(homeserver, room) == []
        assert json.loads(_record(client, "mxc://example.org/clip"))["url"] == "mxc://example.org/theirs"
        assert client.app.state.converted_videos.fallbacks == {}
        # Announced again: already published.
        transact(client, _sibling_announce(homeserver, room, message["event_id"], url="mxc://example.org/theirs"))
        assert len(notes(relay_pool)) == 1


def test_a_siblings_finished_copy_is_used(config, repository, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    with _shared_client(config, repository, homeserver, relay_pool, [AP, "@nostrbot:example.org"]) as client:
        room = create_id(client).profile_room_id
        message = homeserver._store(room, "m.room.message", _video(homeserver), "@q:example.org")
        homeserver.media["mxc://example.org/theirs"] = (MP4_BYTES, "video/mp4")
        _sibling_announce(homeserver, room, message["event_id"], url="mxc://example.org/theirs",
                          info={"mimetype": "video/mp4"})
        transact(client, message)
        assert calls == [] and _imeta(notes(relay_pool)[0])["m"] == "video/mp4"


def test_a_siblings_failure(config, repository, homeserver, relay_pool, conversions) -> None:
    calls, _ = conversions
    with _shared_client(config, repository, homeserver, relay_pool, [AP, "@nostrbot:example.org"]) as client:
        room = create_id(client).profile_room_id
        message = homeserver._store(room, "m.room.message", _video(homeserver), "@q:example.org")
        _sibling_announce(homeserver, room, message["event_id"])
        transact(client, message)
        assert notes(relay_pool) == []
        transact(client, _sibling_announce(homeserver, room, message["event_id"], failed=True))
        [note] = notes(relay_pool)
        assert _imeta(note)["m"] == "video/quicktime" and calls == []
        assert len(_notices(homeserver, room)) == 1
        # Nothing announced here: the sibling was the one converting it.
        assert [a["sender"] for a in _announces(homeserver, room)] == [AP, AP]


def test_an_unlisted_senders_announcement_is_ignored(client, homeserver, relay_pool, conversions) -> None:
    room = create_id(client).profile_room_id
    transact(client, homeserver._store(room, ANNOUNCE_TYPE, {
        "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": "$x"},
        "source_url": "mxc://example.org/clip", "url": "mxc://example.org/evil"}, "@mallory:example.org"))
    assert _record(client, "mxc://example.org/clip") is None
