#  Project:   scalo
#  File:      src/scalo/cli/_held_log.py
#  Purpose:   Hold log records made before the logger is set up
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The logger reads its settings from the config, so whatever loading the config logs has no sink yet."""

import logging
from collections.abc import Generator
from contextlib import contextmanager

__all__ = ["hold_log"]


class _Holder(logging.Handler):
    """Keeps each record it is given."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextmanager
def hold_log() -> Generator[None]:
    """Hold stdlib log records until the block ends, then log each through whatever handlers it set up.

    With a root handler in place already, nothing is held. With none at the end either, as when the
    config failed to load, each record goes to stderr as :mod:`logging` writes one by default.
    """
    root = logging.getLogger()
    if root.handlers:
        yield
        return
    holder = _Holder()
    root.addHandler(holder)
    try:
        yield
    finally:
        root.removeHandler(holder)
        for record in holder.records:
            logging.getLogger(record.name).handle(record)
