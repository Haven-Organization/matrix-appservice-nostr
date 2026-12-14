"""The author's MSC4589 formatted name in header lines ("🔁 reposted X's
post:"), written the same way Haven writes it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bridge.inbound import _name_pill
from bridge.render import FORMATTED_DISPLAYNAME_FIELD, formatted_name_message_html, profile_name_html

MXC = "mxc://example.org/abcDEF_123"


def _raw(body: str) -> dict:
    return {"format": "org.matrix.custom.html", "formatted_body": body}


def test_custom_emoji_and_formatting_are_written_out():
    body = f'Yule <b>Broker</b> <img data-mx-emoticon src="{MXC}" alt=":blob:" width="20"> 🇵🇸'
    assert formatted_name_message_html(_raw(body), "Yule Broker :blob: 🇵🇸") == (
        f'Yule <b>Broker</b> <img data-mx-emoticon height="32" src="{MXC}" alt=":blob:" title=":blob:" /> 🇵🇸'
    )


def test_text_is_escaped_and_other_tags_dropped():
    body = '<span style="x">A &amp; B</span> &lt;"\'&gt; <a href="https://x">C</a>'
    assert formatted_name_message_html(_raw(body), "A & B <\"'> C") == "A &amp; B &lt;&quot;&#39;&gt; C"


def test_an_image_that_isnt_a_custom_emoji_is_its_alt_text():
    body = '<img src="https://example.org/x.png" alt=":x:"> <img data-mx-emoticon src="https://e/y" alt="&lt;y&gt;" title="Y">'
    assert formatted_name_message_html(_raw(body), ":x: <y>") == ":x: &lt;y&gt;"


def test_title_is_kept_when_given():
    body = f'<img data-mx-emoticon src="{MXC}" alt=":a:" title="An &quot;a&quot;">'
    assert 'title="An &quot;a&quot;"' in formatted_name_message_html(_raw(body), ":a:")


def test_whitespace_is_normalized_for_the_match():
    assert formatted_name_message_html(_raw("  Bob \n <i>Smith</i> "), "Bob Smith") == "  Bob \n <i>Smith</i> "


def test_rejects():
    assert formatted_name_message_html(_raw("Alice"), "Bob") is None  # reads as another name
    assert formatted_name_message_html(_raw("x" * 1025), "x" * 1025) is None  # over 1024 bytes
    emoji = f'<img data-mx-emoticon src="{MXC}" alt="e">'
    assert formatted_name_message_html(_raw(emoji * 11), "e" * 11) is None  # more than 10 images
    assert formatted_name_message_html(_raw(emoji * 10), "e" * 10) is not None
    assert formatted_name_message_html(_raw("<b>" * 11 + "z" + "</b>" * 11), "z") is None  # nested too deep
    assert formatted_name_message_html(_raw("<b>" * 10 + "z" + "</b>" * 10), "z") is not None
    assert formatted_name_message_html({"format": "text/plain", "formatted_body": "Bob"}, "Bob") is None
    assert formatted_name_message_html("Bob", "Bob") is None
    assert formatted_name_message_html(_raw("Bob"), "") is None


def test_profile_name_falls_back_to_the_escaped_plain_name():
    profile = {"displayname": "<Bob>", FORMATTED_DISPLAYNAME_FIELD: _raw("Robert")}
    assert profile_name_html(profile, "<Bob>") == "&lt;Bob&gt;"
    stable = {"m.formatted_displayname": _raw("<b>Bob</b>")}
    assert profile_name_html(stable, "Bob") == "<b>Bob</b>"
    assert profile_name_html(stable, "Bob", formatted=False) == "Bob"


def _app(profile: dict, enabled: bool = True):
    async def get_profile(mxid):
        return profile

    return SimpleNamespace(state=SimpleNamespace(
        homeserver=SimpleNamespace(get_profile=get_profile),
        config=SimpleNamespace(bridge=SimpleNamespace(use_msc4589_formatted_displayname=enabled)),
    ))


def test_header_pill_uses_the_formatted_name_and_keeps_its_link():
    ghost = "@nostr_abc:example.org"
    profile = {"displayname": "Yule :blob:", FORMATTED_DISPLAYNAME_FIELD: _raw(f'Yule <img data-mx-emoticon src="{MXC}" alt=":blob:">')}
    pill = asyncio.run(_name_pill(_app(profile), ghost, "Yule :blob:"))
    assert pill == (f'<a href="https://matrix.to/#/{ghost}">Yule '
                    f'<img data-mx-emoticon height="32" src="{MXC}" alt=":blob:" title=":blob:" /></a>')
    off = asyncio.run(_name_pill(_app(profile, enabled=False), ghost, "Yule :blob:"))
    assert off == f'<a href="https://matrix.to/#/{ghost}">Yule :blob:</a>'
