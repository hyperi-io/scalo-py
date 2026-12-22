#  Project:   scalo
#  File:      src/scalo/_ini.py
#  Purpose:   Read INI text with values as written, and errors that hold no values
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The INI reader scalo's own files go through."""

import configparser


def read_ini(text: str) -> configparser.ConfigParser:
    """Return ``text`` parsed, with a ``%`` in a value kept as written.

    Raises:
        configparser.Error: The text is not INI. The error gives line numbers, never a line's text.
    """
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.ParsingError as exc:
        # MissingSectionHeaderError has one line number and no list.
        lines = [number for number, _ in getattr(exc, "errors", ())] or [getattr(exc, "lineno", 0)]
    else:
        return parser
    # Raised out here, so the error that quotes the lines is not its __context__.
    raise configparser.Error(f"not a section header or a key on line {', '.join(map(str, lines))}")
