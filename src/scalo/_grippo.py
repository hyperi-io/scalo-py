#  Project:   scalo
#  File:      src/scalo/_grippo.py
#  Purpose:   Turn a grippo panic into an Exception the callers' guards catch
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A Rust panic inside grippo reaches Python as pyo3's ``PanicException``, a ``BaseException``.

``except Exception`` lets it through, so the logger would print a raw record and a rule
evaluation would unwind its caller. :func:`panics_as_errors` turns it into
:class:`GrippoPanic` at the call into grippo.
"""

from collections.abc import Generator
from contextlib import contextmanager

__all__ = ["GrippoPanic", "is_panic", "panics_as_errors"]


class GrippoPanic(RuntimeError):
    """grippo panicked on the input it was given."""


def is_panic(exc: BaseException) -> bool:
    """Return True when ``exc`` is pyo3's ``PanicException``."""
    kind = type(exc)
    return kind.__name__ == "PanicException" and kind.__module__ == "pyo3_runtime"


@contextmanager
def panics_as_errors() -> Generator[None]:
    """Raise :class:`GrippoPanic` in place of a grippo panic, and let everything else through."""
    try:
        yield
    except BaseException as exc:
        if is_panic(exc):
            raise GrippoPanic(f"grippo panicked: {exc}") from exc
        raise
