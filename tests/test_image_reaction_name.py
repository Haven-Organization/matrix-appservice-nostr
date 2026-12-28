"""An image reaction sent without a shortcode (a client reusing a reaction
pill) gets its name from another reaction with the same image, else from
the post's newest post counts.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bridge import domain_bots, interactions
from bridge.post_counts import COUNTS_EVENT_TYPE
from bridge.users import bot_mxid

CAT = "mxc://example.org/cat"


class Homeserver:
    def __init__(self, reactions, counts):
        self.reactions, self.counts = reactions, counts

    async def get_relations(self, room_id, event_id, rel_type, *, as_user_id, limit=100, from_token=None):
        return {"chunk": self.reactions}

    async def latest_relation(self, room_id, event_id, rel_type, event_type, *, as_user_id):
        assert event_type == COUNTS_EVENT_TYPE
        return self.counts


def _reaction(key, **extra):
    return {"type": "m.reaction", "content": {"m.relates_to": {"rel_type": "m.annotation", "key": key}, **extra}}


@pytest.fixture
def name_of(config, monkeypatch):
    async def bot(app, room_id):
        return bot_mxid(config)

    monkeypatch.setattr(domain_bots, "acting_bot", bot)

    def run(reactions, counts):
        app = SimpleNamespace(state=SimpleNamespace(config=config, homeserver=Homeserver(reactions, counts)))
        return asyncio.run(interactions._image_reaction_name(app, "!r:example.org", "$post", CAT))
    return run


def test_from_another_reaction(name_of) -> None:
    reactions = [_reaction(CAT), _reaction("mxc://example.org/dog", shortcode=":dog:"),
                 _reaction(CAT, **{"com.beeper.reaction.shortcode": ":cat:"})]
    assert name_of(reactions, None) == ":cat:"


def test_from_post_counts(name_of, config) -> None:
    counts = {"sender": bot_mxid(config), "content": {"reactions": [
        {"key": ":dog:", "count": 1, "mxc": "mxc://example.org/dog"}, {"key": ":cat:", "count": 2, "mxc": CAT},
    ]}}
    assert name_of([_reaction(CAT)], counts) == ":cat:"


def test_counts_from_someone_else_are_ignored(name_of) -> None:
    counts = {"sender": "@mallory:example.org", "content": {"reactions": [{"key": ":fake:", "count": 1, "mxc": CAT}]}}
    assert name_of([], counts) is None
