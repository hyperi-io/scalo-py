#  Project:   scalo
#  File:      src/scalo/_loguru.py
#  Purpose:   The loguru logger every scalo module imports, with its default sink's diagnose turned off
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The loguru singleton, for every scalo module that logs.

Importing it through here rebuilds loguru's import-time stderr sink with
``diagnose=False`` before scalo logs anything, whichever scalo module loads loguru first.
"""

import os
import sys

from loguru import logger


def _drop_default_diagnose() -> None:
    """Rebuild loguru's import-time stderr sink with ``diagnose=False``, unless ``LOGURU_DIAGNOSE`` chose otherwise.

    That sink prints whatever is logged before ``scalo.logger.setup()`` runs, and
    loguru's default renders every local variable of a logged traceback, secrets
    included. An app that already removed it gets nothing back.
    """
    if "LOGURU_DIAGNOSE" in os.environ:
        return
    try:
        logger.remove(0)
    except ValueError:
        return
    logger.add(sys.stderr, diagnose=False)


_drop_default_diagnose()

__all__ = ["logger"]
