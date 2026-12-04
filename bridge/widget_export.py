"""Writes the widget as files an app can ship with (``widget_ui.export_bundle``):

    python -m bridge.widget_export <empty folder> [--live https://bridge.example.org ...]

--live names a bridge's origin whose current page the copy may run in
place of its own, for the users its config.json "live" names (once per
origin; nothing else can be used). See README.txt in the folder it writes
for how an app uses them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from bridge.widget_page import DEFAULT_SOURCES, PAGE
from bridge.widget_ui import export_bundle

_NOTES = """"relays" are the ones Home's Global feed and relay list start with,
"discovery_relays" where accounts' relay lists are looked up, "search_relays"
where Search asks, and "web_viewer_url" where "Open" links go. Each left out
is the bridge's own default, as in config.example.json."""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m bridge.widget_export", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("folder", help="an empty folder to write the copy to")
    parser.add_argument("--live", action="append", default=[], metavar="ORIGIN",
                        help="a bridge origin whose current page the copy may run (repeatable)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        written = export_bundle(PAGE, Path(args.folder), name="Nostr", config=DEFAULT_SOURCES,
                                config_notes=_NOTES, live=args.live)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
