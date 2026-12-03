"""A ghost's join carries its MSC4589 formatted display name, so it's one member event."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx

from bridge import remote
from bridge.homeserver_client import HomeserverClient

FIELD = "org.matrix.msc4589.formatted_displayname"
FORMATTED = {"format": "org.matrix.custom.html", "formatted_body": "<img> name"}


def _joins(profile: dict, *, enabled: bool = True, who: str = "@nostr_abc:example.org") -> list:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/profile/" in request.url.path:
            return httpx.Response(200, json=profile)
        bodies.append(json.loads(request.content) if request.content else None)
        return httpx.Response(200, json={"room_id": "!r:example.org"})

    homeserver = HomeserverClient("http://hs", as_token="t")
    homeserver._client = httpx.AsyncClient(base_url="http://hs", transport=httpx.MockTransport(handler))
    config = SimpleNamespace(bridge=SimpleNamespace(use_msc4589_formatted_displayname=enabled),
                             appservice=SimpleNamespace(user_prefix="nostr_"), homeserver=SimpleNamespace(server_name="example.org"))
    app = SimpleNamespace(state=SimpleNamespace(config=config, homeserver=homeserver))
    homeserver.join_content = lambda ghost: remote.join_content(app, ghost)
    asyncio.run(homeserver.join_room("!r:example.org", as_user_id=who))
    return bodies


def test_a_ghost_joins_with_its_formatted_name() -> None:
    assert _joins({"displayname": "name", FIELD: FORMATTED}) == [{FIELD: FORMATTED}]


def test_nothing_extra_without_one_or_for_others() -> None:
    assert _joins({"displayname": "name"}) == [None]
    assert _joins({FIELD: FORMATTED}, enabled=False) == [None]
    assert _joins({FIELD: FORMATTED}, who="@someone:example.org") == [None]
