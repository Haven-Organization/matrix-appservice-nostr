"""[refresh counts, or a bare [refresh as a reply to another account's
post: refetch that post's counts, within the per-post cooldown."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bridge import commands, post_counts

POST = "a" * 64


def run(coroutine):
    return asyncio.new_event_loop().run_until_complete(coroutine)


class Repo:
    async def get_event_by_matrix_event(self, event_id):
        if event_id in ("$post", "$root"):
            return SimpleNamespace(id=POST, kind=1, pubkey="remote")
        if event_id == "$mine":
            return SimpleNamespace(id="b" * 64, kind=1, pubkey="ours")
        if event_id == "$dm":
            return SimpleNamespace(id="c" * 64, kind=14, pubkey="remote")
        return None

    async def get_id_by_pubkey(self, pubkey):
        return object() if pubkey == "ours" else None


@pytest.fixture
def setup(monkeypatch):
    said, asked = [], []
    app = SimpleNamespace(state=SimpleNamespace(
        repository=Repo(), config=SimpleNamespace(appservice=SimpleNamespace(command_prefix="["))))

    async def notice(_app, _room, message, **_kwargs):
        said.append(message)

    monkeypatch.setattr(commands, "notice", notice)
    answers = iter([0.0, 200.0, None])
    monkeypatch.setattr(post_counts, "refresh_counts", lambda app, post_id, **kw: asked.append(post_id) or next(answers))
    return app, said, asked


def ask(app, content, explicit):
    token = commands._command_content.set(content)
    try:
        return run(commands._handle_counts_refresh(app, "!r", explicit=explicit))
    finally:
        commands._command_content.reset(token)


def reply_to(event_id, *, thread=None):
    relates = {"m.in_reply_to": {"event_id": event_id}}
    if thread:
        relates.update({"rel_type": "m.thread", "event_id": thread})
    return {"body": "[refresh", "m.relates_to": relates}


def test_counts_refetch_then_cooldown_then_nothing(setup):
    app, said, asked = setup
    assert ask(app, reply_to("$post"), False)
    assert ask(app, reply_to("$other", thread="$root"), True)
    assert ask(app, reply_to("$post"), True)
    assert asked == [POST, POST, POST]
    assert said[0] == "Fetching its likes and reposts now."
    assert "again in about 3 minutes" in said[1]
    assert said[2] == "There are no counts to refresh on that post."


def test_not_another_accounts_post(setup):
    app, said, asked = setup
    # A bare [refresh replying to anything else is still the account refresh.
    for event_id in ("$nothing", "$mine", "$dm"):
        assert ask(app, reply_to(event_id), False) is False
    assert ask(app, reply_to("$mine"), True) and "post from here" in said[-1]
    assert ask(app, {}, True) and "Reply to a post" in said[-1]
    assert asked == []


def test_refresh_counts_says_what_it_did(monkeypatch):
    started = []
    monkeypatch.setattr(post_counts, "_in_background", lambda coroutine: started.append(coroutine.close()))
    monkeypatch.setattr(post_counts, "_last_refresh", {})
    monkeypatch.setattr(post_counts, "_waiting", set())
    bridge = SimpleNamespace(post_counts=True, post_counts_refresh_seconds=300)
    app = SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(bridge=bridge)))
    assert post_counts.refresh_counts(app, POST) == 0.0
    wait = post_counts.refresh_counts(app, POST)
    assert 290 < wait <= 300 and len(started) == 2  # the second is queued for the cooldown's end
    bridge.post_counts = False
    assert post_counts.refresh_counts(app, "d" * 64) is None
