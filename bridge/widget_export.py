"""Writes the widget as files an app can ship with (``widget_ui.export_bundle``):

    python -m bridge.widget_export <empty folder>

See README.txt in the folder it writes for how an app uses them.
"""

from __future__ import annotations

import sys
from pathlib import Path

from bridge.widget_page import DEFAULT_SOURCES, PAGE
from bridge.widget_ui import export_bundle

_NOTES = """"relays" are the ones Home's Global feed and relay list start with,
"discovery_relays" where accounts' relay lists are looked up, "search_relays"
where Search asks, and "web_viewer_url" where "Open" links go. Each left out
is the bridge's own default, as in config.example.json."""


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    for path in export_bundle(PAGE, Path(argv[0]), name="Nostr", config=DEFAULT_SOURCES, config_notes=_NOTES):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
