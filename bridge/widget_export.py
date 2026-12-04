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

from bridge.widget_page import PAGE
from bridge.widget_ui import export_bundle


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
        written = export_bundle(
            PAGE, Path(args.folder), name="Fediverse", config={"instances": ["fosstodon.org", "mas.to"]},
            config_notes='"instances" are the ones Home lists to start with, as the bridge\'s\n'
                         "bridge.default_timeline_domains does for its own users.",
            live=args.live,
        )
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
