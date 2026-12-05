"""What the widget keeps on the bridge for each user (bridge.widget_prefs):
their relay list, wherever they open the page."""

from __future__ import annotations

import dataclasses

from bridge import widget
from bridge import widget_outsiders as wo
from bridge import widget_prefs
from tests.test_keys import run

USER = "@q:example.org"
OTHER = "@r:example.org"
RELAYS = {"added": ["wss://relay.example.org"], "removed": ["wss://old.example.org"], "off": []}


def auth(user=USER, **kwargs):
    return {"Authorization": "Bearer " + widget._new_session(user, **kwargs)}


def get(client, headers):
    return client.get("/widget/api/prefs", headers=headers)


def put(client, headers, name, value):
    return client.put("/widget/api/prefs", json={"name": name, "value": value}, headers=headers)


def test_empty_then_kept_then_dropped(client, repository):
    headers = auth()
    assert get(client, headers).json() == {"prefs": {}}
    assert put(client, headers, "relays", RELAYS).json() == {"ok": True}
    assert get(client, headers).json() == {"prefs": {"relays": RELAYS}}
    assert put(client, headers, "relays", None).status_code == 200
    assert get(client, headers).json() == {"prefs": {}}
    assert run(client, repository.get_state, f"widget_prefs:{USER}") is None


def test_only_known_names_and_well_formed_requests(client):
    headers = auth()
    assert put(client, headers, "instances", RELAYS).status_code == 400
    for body in ({"name": "relays"}, {"value": []}, {"name": None, "value": []}, ["relays", []]):
        assert client.put("/widget/api/prefs", json=body, headers=headers).status_code == 400
    assert client.put("/widget/api/prefs", content=b"[[[[", headers=headers).status_code == 400
    assert client.put("/widget/api/prefs", content=b'{"name": "relays", "value": Infinity}', headers=headers).status_code == 400
    assert get(client, headers).json() == {"prefs": {}}


def test_size_is_capped(client):
    headers = auth()
    big = {"added": ["wss://" + "a" * 100 + ".example.org"] * (widget_prefs.MAX_BYTES // 100)}
    assert put(client, headers, "relays", big).status_code == 413
    assert get(client, headers).json() == {"prefs": {}}
    huge = b'{"name": "relays", "value": "' + b"a" * (widget_prefs.MAX_BYTES * 2) + b'"}'
    assert client.put("/widget/api/prefs", content=huge, headers=headers).status_code == 413


def test_needs_a_session(client):
    assert client.get("/widget/api/prefs").status_code == 401
    assert client.put("/widget/api/prefs", json={"name": "relays", "value": RELAYS}).status_code == 401
    assert get(client, {"Authorization": "Bearer nothing"}).status_code == 401


def test_each_user_their_own(client):
    put(client, auth(USER), "relays", RELAYS)
    assert get(client, auth(OTHER)).json() == {"prefs": {}}
    put(client, auth(OTHER), "relays", {"added": [], "removed": [], "off": []})
    assert get(client, auth(USER)).json() == {"prefs": {"relays": RELAYS}}


def test_outsiders_too(client, monkeypatch):
    config = client.app.state.config
    monkeypatch.setattr(client.app.state, "config", dataclasses.replace(config, bridge=dataclasses.replace(config.bridge, widget_other_homeservers=True)))
    monkeypatch.setattr(wo, "_PREFS_PER_SERVER", 4)
    headers = auth("@u:them.example", foreign=True, outsider=True)
    assert put(client, headers, "relays", RELAYS).status_code == 200
    assert get(client, headers).json() == {"prefs": {"relays": RELAYS}}
    assert get(client, auth()).json() == {"prefs": {}}
    # As often as their homeserver's share allows.
    assert [get(client, headers).status_code for _ in range(4)][-1] == 429
