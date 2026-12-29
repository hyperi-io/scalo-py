#  Project:   scalo
#  File:      src/scalo/plugins/check.py
#  Purpose:   Check a plug-in against the rules scalo's own parts keep
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Check a plug-in from your own tests, or with ``<app> plugins check``.

    from scalo.plugins import check
    from scalo.secrets import SourceConfig

    def test_acme_vault():
        results = check.secrets(vault, [SourceConfig("acme_vault", path="demo/db", key="password")])
        assert [str(result) for result in results if result.failed] == []

A check can't know what your backend holds, so assert the values themselves in your own tests. A result
never quotes an error, which can hold a secret: it gives the error's type and the line that raised it.
"""

import asyncio
import functools
import importlib.resources
import json
import threading
import traceback
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from scalo._env_compat import lower_keys
from scalo.plugins import Plugins
from scalo.secrets import (
    SecretNotFoundError,
    SecretPermissionError,
    SecretProvider,
    SecretValue,
    SourceConfig,
)
from scalo.secrets.manager import check_options, options_key, read_sections, read_source
from scalo.secrets.providers.base import json_key, read_async

__all__ = ["CheckResult", "Outcome", "run", "secrets"]

_READS_AT_ONCE = 20
_START_TIMEOUT_SECONDS = 10
# A name no backend is likely to hold.
_ABSENT = "scalo-check-no-such-name"
# A shorter value turns up in an error's own words by chance.
_SHORTEST_VALUE = 8


class Outcome(StrEnum):
    """How a check ended."""

    OK = "ok"
    FAILED = "FAILED"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One line of the check.

    Attributes:
        name: The plug-in.
        part: The part of scalo it is, such as ``secrets``.
        id: The check, which keeps its id when its text changes.
        text: What the check says.
        outcome: How it ended.
        detail: Why it failed or was skipped, with none of an error's text.
    """

    name: str
    part: str
    id: str
    text: str
    outcome: Outcome
    detail: str = ""

    @property
    def failed(self) -> bool:
        """Whether the plug-in broke the rule."""
        return self.outcome is Outcome.FAILED

    def __str__(self) -> str:
        ended = f"{self.outcome}: {self.detail}" if self.detail else str(self.outcome)
        return f"{self.name}  {self.part}  {self.text:<{_width(self.part)}}  {ended}"


class _Broken(Exception):
    """The plug-in broke the rule. The text never holds a secret's value."""


class _Skipped(Exception):
    """The check has nothing to work on."""


@functools.cache
def _sentences(part: str) -> dict[str, str]:
    text = importlib.resources.files("scalo.plugins").joinpath("data", "checks.json").read_text(encoding="utf-8")
    return {check["id"]: check["text"] for check in json.loads(text)[part]}


def _width(part: str) -> int:
    return max(len(text) for text in _sentences(part).values())


class _OwnLoop:
    """One event loop on a thread of its own, so a check works inside an async test and a client keeps its loop."""

    def __init__(self) -> None:
        self._thread = ThreadPoolExecutor(1)
        self._runner = asyncio.Runner()

    def run[T](self, work: Coroutine[Any, Any, T]) -> T:
        return self._thread.submit(self._runner.run, work).result()

    def close(self) -> None:
        try:
            self._thread.submit(self._runner.close).result()
        finally:
            self._thread.shutdown()


def _error_chain(error: BaseException | None) -> Iterator[BaseException]:
    """Yield an error and every one a traceback prints under it."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)


def _values_in(data: bytes) -> set[str]:
    """Return a secret as text and as escaped bytes, and each string at any depth when it is JSON."""
    text = data.decode("utf-8", "replace")
    values = {text, repr(data.strip())[2:-1]}
    try:
        left = [json.loads(text)]
    except ValueError, RecursionError:
        left = []
    while left:
        held = left.pop()
        if isinstance(held, str):
            values.add(held)
        elif isinstance(held, dict | list):
            left += held.values() if isinstance(held, dict) else held
    return values - {""}


def _forms(value: str) -> set[str]:
    """Return a value as an error can spell it: as it is, trimmed, or escaped by ``repr`` or JSON."""
    trimmed = value.strip()
    return {value, trimmed, repr(trimmed)[1:-1], repr(trimmed.encode())[2:-1], json.dumps(trimmed)[1:-1]} - {""}


class _SecretsCheck:
    """The checks of a secrets provider, one method for each id in checks.json."""

    def __init__(self, provider: SecretProvider, examples: Sequence[SourceConfig], other: SecretProvider | None):
        self._provider = provider
        self._examples = examples
        self._other = other
        self._loop = _OwnLoop()

    @staticmethod
    def _path(example: SourceConfig) -> str:
        return example.path or example.secret_id or ""

    def _read(self, example: SourceConfig) -> SecretValue:
        return self._provider.get_sync(self._path(example), example.key, **example.options)

    def _read_async(self, example: SourceConfig) -> SecretValue:
        return self._loop.run(read_async(self._provider, self._path(example), example.key, example.options))

    @staticmethod
    def _sound(value: SecretValue) -> bytes:
        if not isinstance(value, SecretValue) or not isinstance(value.data, bytes):
            raise _Broken("a read must return a SecretValue whose data is bytes")
        if value.fetched_at.tzinfo is None:
            raise _Broken("fetched_at has no time zone: use datetime.now(UTC)")
        return value.data

    @staticmethod
    def _error_of(read: Callable[[SourceConfig], SecretValue], example: SourceConfig) -> Exception | None:
        try:
            read(example)
        except Exception as error:
            return error
        return None

    def _absent(self, example: SourceConfig) -> SourceConfig:
        return replace(example, path=f"{self._path(example)}-{_ABSENT}")

    def _all_must_be_absent(self, examples: Iterable[SourceConfig]) -> None:
        denied = False
        for example in examples:
            error = self._error_of(self._read, example)
            if error is None:
                raise _Broken("it returned a value")
            if isinstance(error, SecretPermissionError):
                denied = True
            elif not isinstance(error, SecretNotFoundError):
                raise error
        if denied:
            raise _Skipped("the backend answers permission denied, which hides whether a secret exists")

    def _keyed(self) -> list[SourceConfig]:
        keyed = [example for example in self._examples if example.key]
        if not keyed:
            raise _Skipped("no example has a key")
        return keyed

    def found(self) -> None:
        for example in self._examples:
            named = f"the source that reads {self._path(example)!r}"
            try:
                check_options(named, example, self._provider)
                options_key(named, example)
            except ValueError as error:
                raise _Broken(str(error)) from None
            self._sound(self._read(example))

    def missing(self) -> None:
        self._all_must_be_absent(map(self._absent, self._examples))

    def json_key(self) -> None:
        compared = False
        for example in self._keyed():
            value = self._read(example).data
            try:
                whole = self._read(replace(example, key=None)).data
                expected = json_key(whole, self._path(example), example.key or "", self._provider.name)
            except Exception:
                continue  # A backend may read by key alone, or hold no JSON.
            if value != expected:
                raise _Broken("the value isn't the one under that key")
            compared = True
        if not compared:
            raise _Skipped("no example with a key can be read whole as JSON")

    def missing_key(self) -> None:
        self._all_must_be_absent(replace(example, key=_ABSENT) for example in self._keyed())

    def error_hides_value(self) -> None:
        looked_for = 0
        for example in self._examples:
            path = self._path(example)
            values = _values_in(self._read(example).data)
            try:
                values |= _values_in(self._read(replace(example, key=None)).data)
                errors: list[Exception | None] = []
            except Exception as error:
                errors = [error]  # A backend may read by key alone.
            errors += [self._error_of(self._read, replace(example, key=_ABSENT))]
            errors += [self._error_of(self._read, self._absent(example))]
            # A value an honest error could hold anyway proves nothing.
            honest = (
                f"{SecretNotFoundError(f'{path}[{example.key}]', self._provider.name)!r} {_ABSENT} {example.options}"
            )
            long_enough = [_forms(value) for value in values if len(value.strip()) >= _SHORTEST_VALUE]
            distinct = [forms for forms in long_enough if not any(form in honest for form in forms)]
            looked_for += len(distinct)
            for link in (link for error in errors for link in _error_chain(error)):
                # As a traceback prints it, so with its notes and a group's members.
                printed = f"{''.join(traceback.format_exception_only(link, show_group=True))} {link!r}"
                if any(form in printed for forms in distinct for form in forms):
                    raise _Broken(f"the value is in the text of a {type(link).__name__}")
        if not looked_for:
            raise _Skipped(f"no example's value is distinct and at least {_SHORTEST_VALUE} characters")

    def concurrent(self) -> None:
        expected = [self._read(example).data for example in self._examples]
        refused = [type(self._error_of(self._read, self._absent(example))) for example in self._examples]
        start = threading.Barrier(_READS_AT_ONCE, timeout=_START_TIMEOUT_SECONDS)

        def read(index: int) -> bool:
            # Every other read is of a missing secret, so one example is enough to show answers getting mixed up.
            chosen = index // 2 % len(expected)
            example = self._examples[chosen]
            start.wait()
            if index % 2:
                return type(self._error_of(self._read, self._absent(example))) is refused[chosen]
            return self._read(example).data == expected[chosen]

        with ThreadPoolExecutor(_READS_AT_ONCE, thread_name_prefix="scalo-check") as pool:
            right = list(pool.map(read, range(_READS_AT_ONCE)))
        if not all(right):
            raise _Broken(f"{right.count(False)} of {_READS_AT_ONCE} reads got another answer")

    def sync_async(self) -> None:
        for example in self._examples:
            if self._sound(self._read_async(example)) != self._read(example).data:
                raise _Broken("they differ")
            absent = self._absent(example)
            if type(self._error_of(self._read_async, absent)) is not type(self._error_of(self._read, absent)):
                raise _Broken("they differ on a missing secret")

    def cache_identity(self) -> None:
        salt = b"scalo.plugins.check"
        identity = self._provider.cache_identity(salt)
        if not isinstance(identity, tuple) or not all(isinstance(part, str) for part in identity):
            raise _Broken("cache_identity must return a tuple of strings")
        if not identity:
            return  # No identity keeps its secrets out of the disk cache.
        if self._other is None:
            raise _Skipped("give check.secrets(other=) a provider built from another config")
        if identity == self._other.cache_identity(salt):
            raise _Broken("both have the same cache_identity")

    def close(self) -> None:
        try:
            self._loop.run(self._provider.close())
        finally:
            self._loop.close()


def _where(error: Exception) -> str:
    """Name an error, those under it and the line that raised it, but none of its text, which can hold a secret."""
    raised = traceback.extract_tb(error.__traceback__)[-1]
    named = " from ".join(type(link).__name__ for link in _error_chain(error))
    return f"{named} at {Path(raised.filename).name}:{raised.lineno}"


def _end(work: Callable[[], object]) -> tuple[Outcome, str]:
    """Run one check and say how it ended."""
    try:
        work()
    except _Skipped as skipped:
        return Outcome.SKIPPED, str(skipped)
    except _Broken as broken:
        return Outcome.FAILED, str(broken)
    except Exception as error:
        return Outcome.FAILED, _where(error)
    return Outcome.OK, ""


def _outcomes(part: str, name: str, build: Callable[[], _SecretsCheck]) -> list[CheckResult]:
    """Build a plug-in's checks and run each. One that can't be built, or reads no example, fails once."""
    sentences = _sentences(part)
    built: list[_SecretsCheck] = []
    ended = _end(lambda: built.append(build()))
    if built:
        checks = built[0]
        ends: dict[str, tuple[Outcome, str]] = {}
        for check_id in sentences:
            if check_id != "close" and ends.get("found", ended)[0] is Outcome.FAILED:
                ends[check_id] = Outcome.SKIPPED, "no example could be read"
            else:
                ends[check_id] = _end(getattr(checks, check_id))
    else:
        rest = ended if ended[0] is Outcome.SKIPPED else (Outcome.SKIPPED, "it couldn't be built")
        ends = dict.fromkeys(sentences, rest) | {next(iter(sentences)): ended}
    return [CheckResult(name, part, check_id, text, *ends[check_id]) for check_id, text in sentences.items()]


def secrets(
    provider: SecretProvider,
    examples: Sequence[SourceConfig],
    *,
    other: SecretProvider | None = None,
    name: str | None = None,
) -> list[CheckResult]:
    """Check a secrets provider. It is only read from, and closed at the end.

    Args:
        provider: The provider, built from a config that works.
        examples: Secrets its backend has, at least one with a ``key``.
        other: The same provider built from another config, to check that the two never share a cached secret.
        name: What to call it in the results. None takes the provider's own name.

    Returns:
        One result a check.

    Raises:
        ValueError: There are no examples.
    """
    if not examples:
        raise ValueError("give the check at least one secret the backend has")
    return _outcomes("secrets", name or provider.name, lambda: _SecretsCheck(provider, examples, other))


def run(plugins: Plugins, config: Mapping[str, Any], name: str | None = None) -> list[CheckResult]:
    """Check the plug-ins an app registered, each built from the app's own config.

    The examples are the entries of ``secrets.sources`` that name the plug-in. One that none names has every
    check skipped.

    Args:
        plugins: The app's plug-ins.
        config: The app's loaded config.
        name: The one to check. None checks every one the config has a section for.

    Returns:
        One result a check.

    Raises:
        ValueError: The config is one ``SecretsManager.from_config`` refuses, or there is nothing to check: no
            such plug-in, no section for it, or no source that names one.
    """
    constructors = plugins.secrets
    if name is not None and name not in constructors:
        raise ValueError(f"no plug-in is registered as {name!r}: {', '.join(sorted(constructors)) or 'there are none'}")
    sections = read_sections(config.get("secrets"), constructors)
    configured = [known for known in sorted(constructors) if known in sections and name in (None, known)]
    if not configured:
        raise ValueError(f"config has no {f'secrets.{name}' if name else 'section for any registered plug-in'}")

    sources = [read_source(key, source, plugins) for key, source in (sections.get("sources") or {}).items()]
    examples = {chosen: [source for source in sources if source.provider == chosen] for chosen in configured}
    if not any(examples.values()):
        raise ValueError(
            f"no entry of secrets.sources has provider {' or '.join(configured)}, so there is none to read"
        )

    def build(chosen: str) -> _SecretsCheck:
        if not examples[chosen]:
            raise _Skipped("no entry of secrets.sources names it")
        return _SecretsCheck(constructors[chosen](lower_keys(sections[chosen])), examples[chosen], None)

    return [
        result for chosen in configured for result in _outcomes("secrets", chosen, functools.partial(build, chosen))
    ]
