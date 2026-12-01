#  Project:   scalo
#  File:      .github/scripts/scalo_rs_pin.py
#  Purpose:   Read or set the scalo-rs vendor ref in .hyperi-ci.yaml
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Read or set the scalo-rs vendor ref in .hyperi-ci.yaml, leaving every other line as written.

Usage: ``scalo_rs_pin.py get`` prints the ref. ``scalo_rs_pin.py set <sha>`` writes it.
``--file <path>`` names another config file.
"""

import argparse
import re
import sys
from pathlib import Path

_ENTRY = re.compile(r"(- source: hyperi-io/scalo-rs\n\s+ref: )([0-9a-f]{40})")
_SHA = re.compile(r"[0-9a-f]{40}")


def main(argv: list[str]) -> int:
    """Run the ``get`` or ``set`` command and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=Path(".hyperi-ci.yaml"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("get")
    setter = commands.add_parser("set")
    setter.add_argument("sha")
    args = parser.parse_args(argv[1:])

    text = args.file.read_text(encoding="utf-8")
    found = _ENTRY.findall(text)
    if len(found) != 1:
        print(f"expected one hyperi-io/scalo-rs vendor entry, found {len(found)}", file=sys.stderr)
        return 1
    if args.command == "get":
        print(found[0][1])
        return 0
    if not _SHA.fullmatch(args.sha):
        print(f"not a 40-character commit sha: {args.sha!r}", file=sys.stderr)
        return 2
    args.file.write_text(_ENTRY.sub(rf"\g<1>{args.sha}", text), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
