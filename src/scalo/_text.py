#  Project:   scalo
#  File:      src/scalo/_text.py
#  Purpose:   Escape control characters before text reaches a terminal or a line-based log
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Escape control and text-reordering characters before text reaches a terminal or a line-based log."""

# C0 and C1 controls, DEL and the Unicode line and paragraph separators.
_CONTROLS = (*range(0x20), *range(0x7F, 0xA0), 0x2028, 0x2029)
# Bidirectional embeddings, overrides and isolates, which show text in another order than it is stored in.
_REORDERING = (*range(0x202A, 0x202F), *range(0x2066, 0x206A))
_SHORT_FORMS = {0x09: "\\t", 0x0A: "\\n", 0x0D: "\\r"}


def control_escapes(*, keep: str = "") -> dict[int, str]:
    r"""Return a :meth:`str.translate` table writing each control character as JSON escapes it.

    Tab, LF and CR become ``\t``, ``\n`` and ``\r``, and the rest ``\uXXXX``,
    so text can't start a new line or send a terminal escape sequence. A
    bidirectional embedding, override or isolate is written as ``\uXXXX`` too.

    Args:
        keep: Characters left as they are, such as a tab.

    Returns:
        The translation table.
    """
    kept = {ord(char) for char in keep}
    return {code: _SHORT_FORMS.get(code, f"\\u{code:04x}") for code in (*_CONTROLS, *_REORDERING) if code not in kept}
