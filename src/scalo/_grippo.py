#  Project:   scalo
#  File:      src/scalo/_grippo.py
#  Purpose:   Turn a grippo panic into an Exception the callers' guards catch
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A Rust panic inside grippo raises ``grippo.PanicError``.

:func:`panics_as_errors` turns it into :class:`GrippoPanic` at the call into grippo, so
callers and the logger's fallback line name one type.
"""

from collections.abc import Generator
from contextlib import contextmanager

import grippo

__all__ = ["GrippoPanic", "is_panic", "panics_as_errors"]


class GrippoPanic(RuntimeError):
    """grippo panicked on the input it was given."""


def is_panic(exc: BaseException) -> bool:
    """Return True when ``exc`` is grippo's ``PanicError``."""
    return isinstance(exc, grippo.PanicError)


@contextmanager
def panics_as_errors() -> Generator[None]:
    """Raise :class:`GrippoPanic` in place of a grippo panic, and let everything else through."""
    try:
        yield
    except BaseException as exc:
        if is_panic(exc):
            raise GrippoPanic(f"grippo panicked: {exc}") from exc
        raise
