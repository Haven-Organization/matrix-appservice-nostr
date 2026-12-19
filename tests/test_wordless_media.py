"""A quote or reply that's only media gets an empty social.body, so an
MSC4501 client doesn't show the header and quoted post as its caption."""

import asyncio
from types import SimpleNamespace

from bridge import render
from bridge.msc4501 import SOCIAL_BODY_FIELD, SOCIAL_FORMATTED_BODY_FIELD

MEDIA = {"url": "mxc://example.org/own", "info": {"mimetype": "image/png"}, "filename": "own.png"}


def _content(monkeypatch, text: str, attachments: list) -> dict:
    async def fake_render(app, raw, *, skip_urls=frozenset(), markdown=False, skip_events=frozenset()):
        return render.Rendered(body=text, html=text)

    async def same(app, raw, as_user_id):
        return raw

    async def nobody(app, raw):
        return []

    monkeypatch.setattr(render, "render", fake_render)
    monkeypatch.setattr(render, "_emoji_in_matrix", same)
    monkeypatch.setattr(render, "attachments_of", lambda raw: attachments)
    monkeypatch.setattr(render, "mentioned_local_users", nobody)
    app = SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(webxdc=SimpleNamespace(enabled=False))))
    return asyncio.run(render.message_content(
        app, {"kind": 1, "content": text}, as_user_id="@nostr_a:example.org",
        footer_plain="🔁 reposted X's post:", footer_html="<p>🔁 reposted X's post:</p>",
        media=MEDIA, social_body=True,
    ))


def test_media_with_no_words_gets_an_empty_social_body(monkeypatch):
    content = _content(monkeypatch, "", [render.Attachment(url="https://example.org/own.png", mime="image/png")])
    assert content["msgtype"] == "m.image"
    assert content[SOCIAL_BODY_FIELD] == ""
    assert SOCIAL_FORMATTED_BODY_FIELD not in content
    assert "reposted" in content["body"]


def test_words_still_go_in_social_body(monkeypatch):
    content = _content(monkeypatch, "look", [render.Attachment(url="https://example.org/own.png", mime="image/png")])
    assert content[SOCIAL_BODY_FIELD] == "look"


def test_no_media_and_no_words_leaves_it_out(monkeypatch):
    content = _content(monkeypatch, "", [])
    assert SOCIAL_BODY_FIELD not in content
