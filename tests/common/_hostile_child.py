#  Project:   scalo
#  File:      tests/common/_hostile_child.py
#  Purpose:   Child process that feeds hostile cases to one scalo entry point
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Feed hostile cases to one entry point and report each outcome as a JSON line.

Run by :func:`common.hostile.run_cases` as
``python -I <this file> <module:function> <address space MiB> <tests dir> [<stack MiB>]``
with ``{"<case id>": "<base64 bytes>"}`` on stdin. A ``start`` line goes out before
each case, so a crash that kills the process still names the case that caused it.
"""

import base64
import importlib
import json
import os
import resource
import sys
import time

# The report channel, set up in main(). Anything else written to stdout goes to stderr.
_REPORT = sys.stdout


def _emit(record: dict) -> None:
    _REPORT.write(json.dumps(record) + "\n")
    _REPORT.flush()


def _peak_kib() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak // 1024 if sys.platform == "darwin" else peak


def _restart_with_stack(wanted: int) -> None:
    # Python sizes the main thread's stack guard at startup, so the limit only takes after an exec.
    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    target = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
    if soft != target:
        resource.setrlimit(resource.RLIMIT_STACK, (target, hard))
        os.execv(sys.executable, [sys.executable, "-I", *sys.argv])  # noqa: S606


def main() -> None:
    """Run every case on stdin through the entry point named in argv."""
    global _REPORT
    if sys.platform == "linux" and len(sys.argv) > 4:
        _restart_with_stack(int(sys.argv[4]) * 1024 * 1024)
    if sys.platform == "linux":
        cap = int(sys.argv[2]) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    sys.path.insert(0, sys.argv[3])
    # A C library writes to fd 1 directly, so fd 1 becomes stderr and the report gets its own copy.
    _REPORT = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    module_name, _, function_name = sys.argv[1].partition(":")
    target = getattr(importlib.import_module(module_name), function_name)
    cases = json.load(sys.stdin)
    _emit({"baseline_kib": _peak_kib()})
    for case_id, encoded in cases.items():
        data = base64.b64decode(encoded)
        _emit({"start": case_id})
        began = time.perf_counter()
        try:
            target(data)
        except BaseException as exc:
            outcome = "raised"
            raised = [f"{c.__module__}.{c.__qualname__}" for c in type(exc).__mro__]
        else:
            outcome, raised = "ok", []
        _emit(
            {
                "case": case_id,
                "outcome": outcome,
                "raised": raised,
                "seconds": time.perf_counter() - began,
                "peak_kib": _peak_kib(),
            }
        )


if __name__ == "__main__":
    main()
