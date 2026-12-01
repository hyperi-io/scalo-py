#  Project:   scalo
#  File:      src/scalo/_bools.py
#  Purpose:   Read a config value as a bool, refusing anything that is not one
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""An env var's ``True`` or ``off`` reaches the cascade as text, so a flag read without this is truthy."""

__all__ = ["FALSE_WORDS", "TRUE_WORDS", "read_bool"]

TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
FALSE_WORDS = frozenset({"false", "0", "no", "off"})


def read_bool(value: object, key: str, default: bool | None = None) -> bool:
    """Read ``value`` as true/false, 1/0, yes/no or on/off in any case, and ``None`` as ``default``.

    Raises:
        ValueError: ``value`` is none of those, or ``None`` with no default.
    """
    if value is None and default is not None:
        return default
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise ValueError(f"{key}: {value!r} is not a boolean")
