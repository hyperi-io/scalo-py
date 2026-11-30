#!/usr/bin/env python3
#  Project:   scalo
#  File:      tools/bench_scrub.py
#  Purpose:   Time the log record scrub and the rules regex test
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Time the logger's record scrub and a rules ``regex`` row, per call.

Each case runs ``--rounds`` times and reports the best mean, which is the least
disturbed by other work on the host.

Usage:
    uv run python tools/bench_scrub.py
    uv run python tools/bench_scrub.py --rounds 7 --number 2000
"""

import argparse
import datetime
import time
from collections.abc import Callable

from scalo.expression import ProfileConfig
from scalo.logger.logger import _add_emoji_to_record
from scalo.logger.scrub import build_scrubber
from scalo.rules import CompileOptions, RuleSet


class _Level:
    name = "INFO"
    no = 20


def _record() -> dict:
    """Return a fresh loguru-shaped record: a message and fields as a service logs them."""
    return {
        "name": "bench",
        "level": _Level(),
        "exception": None,
        "message": "request failed for alice@example.com, retrying with password=hunter2-long-enough",
        "extra": {
            "request_id": "8f14e45f-ceea-467a-9575-0a1c2e3d4b5f",
            "status": 503,
            "elapsed_ms": 12.5,
            "at": datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC),
            "headers": [("authorization", "Bearer abc.def.ghi"), ("accept", "application/json")],
            "db": {"host": "db-1", "password": "s3cret-value", "pool": {"size": 10, "names": ["a", "b"]}},
            "tags": ["prod", "api", "eu"],
        },
    }


def _time(call: Callable[[], object], number: int, rounds: int) -> float:
    """Return the best mean seconds per call over ``rounds`` runs of ``number`` calls."""
    best = float("inf")
    for _ in range(rounds):
        start = time.perf_counter()
        for _ in range(number):
            call()
        best = min(best, (time.perf_counter() - start) / number)
    return best


def main() -> int:
    """Run each case and print microseconds per call."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--number", type=int, default=1000)
    args = parser.parse_args()

    record_filter = _add_emoji_to_record(False, convert_to_text=True, scrubber=build_scrubber())
    record_filter(_record())

    rules = RuleSet.compile(
        {
            "name": "bench",
            "targets": ["_source"],
            "rules": [
                {
                    "id": "web",
                    "match": {"field": "host", "op": "regex", "value": "^web-[0-9]+$"},
                    "set": {"_source": {"value": "web"}},
                }
            ],
        },
        CompileOptions(profile=ProfileConfig(allow_regex=True)),
    )
    hit, miss = {"host": "web-12"}, {"host": "db-12"}

    cases: list[tuple[str, Callable[[], object]]] = [
        ("record scrub (message + 7 fields)", lambda: record_filter(_record())),
        ("rules regex row, hit", lambda: rules.evaluate(hit)),
        ("rules regex row, miss", lambda: rules.evaluate(miss)),
    ]
    for name, call in cases:
        seconds = _time(call, args.number, args.rounds)
        print(f"{name:<36} {seconds * 1e6:10.1f} us/call")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
