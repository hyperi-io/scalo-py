#  Project:      scalo
#  File:         _cgroup.py
#  Purpose:      The cgroups this process is limited by, and the lowest limit among them
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The cgroups this process is limited by, found as scalo-rs finds them.

A container sees its own cgroup at the mount's root. A systemd service sees the
whole tree, with its limits further down it, and the slices above it can have
limits too. The kernel holds a process to every one of them. cgroup v2 alone.
"""

from pathlib import Path, PurePosixPath

CGROUP_ROOT = Path("/sys/fs/cgroup")
OWN_CGROUP = Path("/proc/self/cgroup")


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError, ValueError:
        return ""


def memory_max(cgroup: Path) -> int | None:
    """Return the cgroup's ``memory.max`` in bytes, or None where it has no limit."""
    limit = _text(cgroup / "memory.max").strip()
    return int(limit) if limit.isdecimal() else None


def cpu_cores(cgroup: Path) -> float | None:
    """Return the cgroup's CPU quota in cores, or None where it has none."""
    match _text(cgroup / "cpu.max").split():
        case [quota, period] if quota.isdecimal() and period.isdecimal() and int(period):
            return int(quota) / int(period)
    return None


def is_unlimited(limit_file: Path) -> bool:
    """Return whether the cgroup file says it sets no limit, which one that can't be read doesn't."""
    return _text(limit_file).split()[:1] == ["max"]


class Cgroups:
    """The cgroups this process is in, its own first and the mount's root last."""

    def __init__(self, root: Path | None = None) -> None:
        """Find them under ``root``, where cgroup v2 is mounted.

        The root is the only one when the cgroup the kernel names isn't there, as in a
        container that sees the host's names and has its own cgroup mounted.
        """
        root = CGROUP_ROOT if root is None else root
        named = next((line[4:] for line in _text(OWN_CGROUP).splitlines() if line.startswith("0::/")), "")
        parts = PurePosixPath(named).parts
        if ".." in parts or not root.joinpath(*parts).is_dir():
            parts = ()
        self._levels = [root.joinpath(*parts[:depth]) for depth in range(len(parts), -1, -1)]

    def memory(self) -> Path:
        """Return the cgroup with the lowest memory limit, else the mount's root."""
        limits = {level: limit for level in self._levels if (limit := memory_max(level)) is not None}
        return min(limits, key=limits.__getitem__, default=self._levels[-1])

    def cpu(self) -> Path:
        """Return the cgroup with the lowest CPU quota, else the mount's root."""
        quotas = {level: cores for level in self._levels if (cores := cpu_cores(level)) is not None}
        return min(quotas, key=quotas.__getitem__, default=self._levels[-1])
