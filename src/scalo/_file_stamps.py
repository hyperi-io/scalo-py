#  Project:      scalo
#  File:         _file_stamps.py
#  Purpose:      What a poll compares to tell that a watched file changed
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""What a poll compares to tell that a watched file changed."""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class FileStamp:
    """One file as a poll saw it.

    Attributes:
        target: The file a symlink at the watched path resolves to, so the
            ``..data`` swap of a projected ConfigMap or Secret reads as a change.
        device: Device of the file read.
        inode: Inode of the file read, so a file replaced by another reads as a change.
        mtime_ns: Modification time, compared for any move, back as well as forward.
        size: Size in bytes.
    """

    target: str
    device: int
    inode: int
    mtime_ns: int
    size: int


def read_stamps(paths: Sequence[Path]) -> dict[Path, FileStamp | None]:
    """Return each file's stamp, following symlinks, or None where it can't be read."""
    stamps: dict[Path, FileStamp | None] = {}
    for path in paths:
        try:
            stat = os.stat(path)
            target = os.path.realpath(path)
        except OSError:
            stamps[path] = None
            continue
        stamps[path] = FileStamp(target, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    return stamps
