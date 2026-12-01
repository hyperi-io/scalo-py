#  Project:   scalo
#  File:      src/scalo/grippo.py
#  Purpose:   Re-export grippo so an app reaches it through its scalo pin
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The grippo package scalo scrubs and matches with, re-exported.

An app importing from ``scalo.grippo`` gets the grippo release scalo was tested
against and needs no grippo pin of its own. ``__all__`` is grippo's, so every
public name grippo adds arrives here unchanged.
"""

import grippo as _grippo
from grippo import *  # noqa: F403

__all__ = list(_grippo.__all__)
