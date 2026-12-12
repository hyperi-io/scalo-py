#  Project:   scalo
#  File:      tests/common/hostile.py
#  Purpose:   Hostile-input corpora and an isolated runner for scalo's parsing entry points
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Hostile-input corpora, generators, and a runner that survives the input killing Python.

A C parser given deep nesting can overflow the stack and kill the process before any
``except`` runs, so every case runs in a child process (``_hostile_child.py``) with
an address-space cap and a timeout. The corpora in ``tests/fixtures/hostile/`` are
copied at pinned commits, each beside its MIT licence.
"""

import base64
import json
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "hostile"
_CHILD = Path(__file__).resolve().parent / "_hostile_child.py"


@dataclass(frozen=True, slots=True)
class CaseResult:
    """One case's outcome in the child.

    Attributes:
        case: The case id.
        raised: The raised exception's MRO as ``module.qualname`` strings, empty
            when the entry point returned.
        seconds: Time the entry point took on this case.
        peak_kib: The child's peak resident memory after this case.
    """

    case: str
    raised: tuple[str, ...]
    seconds: float
    peak_kib: int


@dataclass(frozen=True, slots=True)
class Run:
    """Everything one child process reported.

    Attributes:
        baseline_kib: Peak resident memory after importing the entry point.
        results: One entry per case that finished.
        died_on: The case running when the child died or timed out, else None.
        returncode: The child's exit code, negative for a signal, None on timeout.
        stderr: The child's stderr, for the failure message.
    """

    baseline_kib: int
    results: tuple[CaseResult, ...]
    died_on: str | None
    returncode: int | None
    stderr: str


def run_cases(
    target: str,
    cases: Mapping[str, bytes],
    *,
    timeout: float = 120.0,
    address_space_mib: int = 4096,
    stack_mib: int | None = None,
) -> Run:
    """Run every case through *target* in one child process.

    Args:
        target: The entry point as ``module:function``. It takes one ``bytes``.
        cases: Case id to input bytes.
        timeout: Seconds the whole run may take before the child is killed.
        address_space_mib: The child's address-space cap (Linux only).
        stack_mib: The child's stack limit (Linux only), else the parent's. Python
            sizes its recursion guard from it, so how deep a parser gets depends on it.

    Returns:
        The child's report.
    """
    payload = json.dumps({name: base64.b64encode(data).decode("ascii") for name, data in cases.items()})
    tests_dir = str(_CHILD.parent.parent)
    command = [sys.executable, "-I", str(_CHILD), target, str(address_space_mib), tests_dir]
    if stack_mib is not None:
        command.append(str(stack_mib))
    try:
        done = subprocess.run(
            command,
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        stdout, stderr, returncode = done.stdout, done.stderr, done.returncode
    except subprocess.TimeoutExpired as expired:
        stdout = _text(expired.stdout)
        stderr = _text(expired.stderr)
        returncode = None
    return _parse(stdout, stderr, returncode)


def _text(captured: str | bytes | None) -> str:
    if captured is None:
        return ""
    if isinstance(captured, bytes):
        return captured.decode("utf-8", errors="replace")
    return captured


def _parse(stdout: str, stderr: str, returncode: int | None) -> Run:
    baseline = 0
    started: str | None = None
    results: list[CaseResult] = []
    for line in stdout.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            break  # a line cut short when the child was killed
        if "baseline_kib" in record:
            baseline = record["baseline_kib"]
        elif "start" in record:
            started = record["start"]
        else:
            results.append(
                CaseResult(
                    case=record["case"],
                    raised=tuple(record["raised"]),
                    seconds=record["seconds"],
                    peak_kib=record["peak_kib"],
                )
            )
            started = None
    died_on = started if returncode != 0 else None
    return Run(baseline, tuple(results), died_on, returncode, stderr[-2000:])


def failures(
    run: Run,
    *,
    expected: int,
    allowed: frozenset[str],
    max_case_seconds: float,
    max_growth_mib: int,
) -> list[str]:
    """List every way *run* broke the survival contract, empty when it held.

    Args:
        run: The child's report.
        expected: How many cases were sent.
        allowed: Exception classes (``module.qualname``) the entry point may raise
            on bad input. A subclass of one counts.
        max_case_seconds: The longest any one case may take.
        max_growth_mib: How far peak memory may rise above the post-import baseline.

    Returns:
        One line per broken rule.
    """
    problems: list[str] = []
    if run.returncode != 0:
        how = "timed out" if run.returncode is None else f"exited {run.returncode}"
        problems.append(f"child {how} on case {run.died_on!r}: {run.stderr}")
    if len(run.results) != expected and run.returncode == 0:
        problems.append(f"{len(run.results)} of {expected} cases reported")
    for result in run.results:
        if result.raised and not allowed.intersection(result.raised):
            problems.append(f"{result.case}: raised {result.raised[0]}")
        if result.seconds > max_case_seconds:
            problems.append(f"{result.case}: took {result.seconds:.2f}s")
    if run.results:
        growth_mib = (max(r.peak_kib for r in run.results) - run.baseline_kib) // 1024
        if growth_mib > max_growth_mib:
            problems.append(f"peak memory rose {growth_mib} MiB over the baseline")
    return problems


@cache
def json_test_suite() -> dict[str, bytes]:
    """Every JSONTestSuite parsing case by file name (``y_``, ``n_`` and ``i_``)."""
    packed = json.loads((FIXTURES / "json_test_suite.json").read_text(encoding="utf-8"))
    return {name: base64.b64decode(data) for name, data in packed["cases"].items()}


@cache
def yaml_test_suite() -> dict[str, bytes]:
    """Every yaml-test-suite ``in.yaml`` by case id, error cases included."""
    packed = json.loads((FIXTURES / "yaml_test_suite.json").read_text(encoding="utf-8"))
    return {name: base64.b64decode(c["yaml"]) for name, c in packed["cases"].items()}


@cache
def naughty_strings() -> dict[str, bytes]:
    """Every string in the big list of naughty strings, keyed ``blns:<line>``."""
    packed = json.loads((FIXTURES / "blns.json").read_text(encoding="utf-8"))
    return {name: base64.b64decode(data) for name, data in packed["cases"].items()}


def nested_json(depth: int) -> bytes:
    """A JSON array nested *depth* deep."""
    return b"[" * depth + b"]" * depth


def nested_json_objects(depth: int) -> bytes:
    """A JSON object nested *depth* deep, one key per level."""
    return b'{"a":' * depth + b"1" + b"}" * depth


def nested_yaml_flow(depth: int) -> bytes:
    """A YAML flow sequence nested *depth* deep."""
    return b"[" * depth + b"]" * depth


def nested_yaml_block(depth: int) -> bytes:
    """A YAML block mapping nested *depth* deep, one key per level."""
    return b"".join(b"  " * level + b"a:\n" for level in range(depth)) + b"  " * depth + b"1\n"


def yaml_alias_bomb(levels: int) -> bytes:
    """A YAML document whose aliases expand to 10 ** *levels* leaves if copied out."""
    lines = [b"l0: &l0 [x, x, x, x, x, x, x, x, x, x]"]
    for level in range(1, levels + 1):
        refs = b", ".join([b"*l%d" % (level - 1)] * 10)
        lines.append(b"l%d: &l%d [%s]" % (level, level, refs))
    return b"\n".join(lines) + b"\n"
