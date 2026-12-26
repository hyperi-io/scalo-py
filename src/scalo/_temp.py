#  Project:   scalo
#  File:      src/scalo/_temp.py
#  Purpose:   The system temp directory, on a host with none
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The system temp directory, for a path that is only named until something writes to it."""

import tempfile
from pathlib import Path


def system_temp_dir() -> Path:
    """Return the system temp directory, or ``/tmp`` in a container whose whole file system is read-only."""
    try:
        return Path(tempfile.gettempdir())
    except FileNotFoundError:
        return Path("/tmp")  # noqa: S108
