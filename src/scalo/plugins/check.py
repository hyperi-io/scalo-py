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

    def test_acme_push():
        results = check.metrics(AcmePush("test", {"address": address}))
        assert [str(result) for result in results if result.failed] == []

A check can't know what your backend holds, so assert the values themselves in your own tests. A result
never quotes an error, which can hold a secret: it gives the error's type and the line that raised it.
"""

import asyncio
import contextlib
import functools
import importlib.resources
import json
import re
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar

from scalo._aliases import renamed_section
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

if TYPE_CHECKING:
    from scalo.kafka import KafkaProvider
    from scalo.logger.scrub import Scrubber
    from scalo.metrics import MetricsBackend

__all__ = ["CheckResult", "Outcome", "kafka", "metrics", "run", "scrubber", "secrets"]

_AT_ONCE = 20
_START_TIMEOUT_SECONDS = 60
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


class _Checks:
    """The checks of one part, a method for each id in checks.json."""

    needed: ClassVar[str | None] = None
    """The check the others are skipped without."""
    unmet: ClassVar[str] = "no example could be read"
    """Why the others are skipped when that one fails."""
    last: ClassVar[str | None] = None
    """The check that ends the plug-in, and always runs."""


class _SecretsCheck(_Checks):
    """The checks of a secrets provider."""

    needed = "found"
    last = "close"

    def __init__(
        self,
        provider: SecretProvider,
        examples: Sequence[SourceConfig],
        other: SecretProvider | None,
        names: Sequence[str] = (),
    ):
        self._provider = provider
        self._examples = examples
        # What a result calls each example, because its path may be a name the app's scrubber masks.
        self._names = names or [f"example {number}" for number in range(1, len(examples) + 1)]
        self._own_async = type(provider).get_async is not SecretProvider.get_async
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
        for named, example in zip(self._names, self._examples, strict=True):
            if not self._path(example):
                raise _Broken(f"{named} has no path or secret_id")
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
        reads = [self._read, self._read_async] if self._own_async else [self._read]
        for example in self._examples:
            path, name = self._path(example), self._provider.name
            values = _values_in(self._read(example).data)
            whole = replace(example, key=None)
            with contextlib.suppress(Exception):  # A backend may read by key alone.
                values |= _values_in(self._read(whole).data)
            wrong = (whole, replace(example, key=_ABSENT), self._absent(example))
            errors = [self._error_of(read, asked) for read in reads for asked in wrong]
            # A value an honest error could hold anyway proves nothing.
            missing = SecretNotFoundError(f"{path}[{example.key}]", name)
            honest = f"{missing!r} {SecretPermissionError(name, 'read', path)!r} {_ABSENT} {example.options}"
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
        start = threading.Barrier(_AT_ONCE, timeout=_START_TIMEOUT_SECONDS)

        def read(index: int) -> bool:
            # Every other read is of a missing secret, so one example is enough to show answers getting mixed up.
            chosen = index // 2 % len(expected)
            example = self._examples[chosen]
            start.wait()
            if index % 2:
                return type(self._error_of(self._read, self._absent(example))) is refused[chosen]
            return self._read(example).data == expected[chosen]

        with ThreadPoolExecutor(_AT_ONCE, thread_name_prefix="scalo-check") as pool:
            right = list(pool.map(read, range(_AT_ONCE)))
        if not all(right):
            raise _Broken(f"{right.count(False)} of {_AT_ONCE} reads got another answer")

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
            try:
                self._loop.run(self._provider.close())
            finally:
                if self._other is not None and self._other is not self._provider:
                    self._loop.run(self._other.close())
        finally:
            self._loop.close()


_PROMETHEUS_PAGES = ("text/plain", "application/openmetrics-text")
_UNREAD = "it serves no page to read the number back from"
_NONE: Mapping[str, float] = MappingProxyType({})
_KINDS = ("a", 'quote " and \\ slash', "two\nlines", "")


def _must_have(metric: object, *calls: str) -> None:
    """Fail when ``metric`` lacks one of the less used calls an app may make."""
    if missing := [call for call in calls if not callable(getattr(metric, call, None))]:
        raise _Broken(f"it has no {' or '.join(missing)}")


class _MetricsCheck(_Checks):
    """The checks of a metrics backend. Every metric they record starts with ``scalo_check_``."""

    last = "stop"

    def __init__(self, backend: MetricsBackend):
        self._backend = backend

    def _served(self, name: str) -> dict[str, float] | None:
        """Return the value of each ``kind`` of ``name``, ``""`` for one without, or None when no Prometheus page is served."""
        page, content_type = self._backend.get_metrics(), self._backend.get_content_type()
        if not isinstance(page, bytes) or not isinstance(content_type, str):
            return None  # The page check names this one.
        text = page.decode("utf-8", errors="replace")
        # A page of comments alone is a notice from a backend that pushes.
        if not content_type.startswith(_PROMETHEUS_PAGES) or not re.search(r"^[^#\s]", text, re.MULTILINE):
            return None
        try:
            from prometheus_client.parser import text_string_to_metric_families
        except ImportError:
            return None
        try:
            families = list(text_string_to_metric_families(text))
        except Exception as error:
            raise _Broken(f"Prometheus can't read its page: {type(error).__name__}") from error
        found: dict[str, float] = {}
        for sample in (sample for family in families for sample in family.samples if sample.name == name):
            kind = sample.labels.get("kind", "")
            if kind in found:
                raise _Broken(f"{name} is on the page twice")
            found[kind] = sample.value
        return found

    def _must_serve(self, name: str, expected: Mapping[str, float], before: Mapping[str, float] = _NONE) -> bool:
        """Compare what the page has for each kind of ``name``, and return False when there is no page to compare."""
        served = self._served(name)
        if served is None:
            return False
        for kind, amount in expected.items():
            named = f"{name} of kind {kind!r}" if kind else name
            if kind not in served:
                raise _Broken(f"{named} isn't on the page")
            if (got := served[kind] - before.get(kind, 0)) != amount:
                raise _Broken(f"the page has {got:g} for {named}, where {amount:g} was recorded")
        return True

    def _must_add(self, expected: Mapping[str, Mapping[str, float]], record: Callable[[], object]) -> bool:
        """Record something and compare what it adds to each name, because a page can outlive one check."""
        before = {name: self._served(name) or {} for name in expected}
        record()
        return all(self._must_serve(name, kinds, before[name]) for name, kinds in expected.items())

    def counter(self) -> None:
        plain = self._backend.counter("scalo_check_plain_total", "Plug-in check")
        by_kind = self._backend.counter("scalo_check_kinds_total", "Plug-in check", ["kind"])
        for counter in (plain, by_kind.labels(kind="a")):
            _must_have(counter, "count_exceptions")
        # scalo's own metrics have two labels, and an app may give their values by position.
        two = self._backend.counter("scalo_check_pairs_total", "Plug-in check", ["kind", "other"])

        def record() -> None:
            plain.inc()
            for kind in _KINDS:
                by_kind.labels(kind=kind).inc(2)
            two.labels(kind="a", other="b").inc()
            two.labels("a", "b").inc()

        self._must_add(
            {
                "scalo_check_plain_total": {"": 1},
                "scalo_check_kinds_total": dict.fromkeys(_KINDS, 2),
                "scalo_check_pairs_total": {"a": 2},
            },
            record,
        )

    def gauge(self) -> None:
        plain = self._backend.gauge("scalo_check_gauge", "Plug-in check")
        by_kind = self._backend.gauge("scalo_check_kinds_now", "Plug-in check", ["kind"])
        for gauge in (plain, by_kind.labels(kind="a")):
            _must_have(gauge, "set_function", "set_to_current_time", "time", "track_inprogress")
            gauge.set(100)
            gauge.set(5)
            gauge.inc()
            gauge.inc(4)
            gauge.dec()
            gauge.dec(2)
        self._backend.gauge("scalo_check_info", "Plug-in check", ["kind", "other"]).labels(kind="a", other="b").set(1)
        self._must_serve("scalo_check_gauge", {"": 7})
        self._must_serve("scalo_check_kinds_now", {"a": 7})
        self._must_serve("scalo_check_info", {"a": 1})

    def histogram(self) -> None:
        plain = self._backend.histogram("scalo_check_seconds", "Plug-in check")
        by_kind = self._backend.histogram("scalo_check_kinds_seconds", "Plug-in check", ["kind"], (0.1, 1.0))

        def observe() -> None:
            for histogram in (plain, by_kind.labels(kind="a")):
                histogram.observe(0.5)
                with histogram.time():
                    pass

        self._must_add({"scalo_check_seconds_count": {"": 2}, "scalo_check_kinds_seconds_count": {"a": 2}}, observe)

    def same_name(self) -> None:
        def twice() -> None:
            for _ in range(2):
                self._backend.counter("scalo_check_same_total", "Plug-in check").inc()

        if not self._must_add({"scalo_check_same_total": {"": 2}}, twice):
            raise _Skipped(_UNREAD)

    def concurrent(self) -> None:
        start = threading.Barrier(_AT_ONCE, timeout=_START_TIMEOUT_SECONDS)

        def record(_index: int) -> None:
            start.wait()
            self._backend.counter("scalo_check_threads_total", "Plug-in check").inc()

        def all_at_once() -> None:
            with ThreadPoolExecutor(_AT_ONCE, thread_name_prefix="scalo-check") as pool:
                list(pool.map(record, range(_AT_ONCE)))

        if not self._must_add({"scalo_check_threads_total": {"": _AT_ONCE}}, all_at_once):
            raise _Skipped(_UNREAD)

    def page(self) -> None:
        page, content_type = self._backend.get_metrics(), self._backend.get_content_type()
        if not isinstance(page, bytes) or not isinstance(content_type, str):
            raise _Broken("get_metrics must return bytes, and get_content_type a string")
        counter = self._backend.counter("scalo_check_page_total", "Plug-in check")
        if self._must_add({"scalo_check_page_total": {"": 7}}, lambda: counter.inc(7)):
            return
        if not page or content_type.startswith(_PROMETHEUS_PAGES):
            raise _Skipped("it serves no metrics")
        if b"scalo_check_page_total" not in self._backend.get_metrics():
            raise _Broken("scalo_check_page_total isn't on the page")

    def stop(self) -> None:
        self._backend.stop_auto_update()
        self._backend.stop_auto_update()
        self._backend.counter("scalo_check_plain_total", "Plug-in check").inc()


_PROTOCOLS = frozenset({"PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"})
_MECHANISMS = frozenset({"", "GSSAPI", "OAUTHBEARER", "PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"})
_BUILD_THE_CLIENTS = """
import json, sys
given = json.load(sys.stdin)
sys.path[:] = given["path"]
from confluent_kafka import Consumer, KafkaException, Producer
try:
    Producer(given["producer"])
    Consumer(given["consumer"])
except KafkaException as error:
    print(error.args[0].str())
"""


class _KafkaCheck(_Checks):
    """The checks of a Kafka provider. None of them connects to a broker."""

    needed = "auth"
    unmet = "its auth isn't sound"

    def __init__(self, provider: KafkaProvider):
        self._provider = provider

    def auth(self) -> None:
        from scalo.kafka.providers import KafkaProviderError, validate

        match self._provider.auth():
            case (str(protocol), str(mechanism)):
                if protocol.upper() not in _PROTOCOLS or mechanism.upper() not in _MECHANISMS:
                    # A provider that returns the login itself would have it quoted here.
                    raise _Broken("auth must return a security.protocol and a sasl.mechanism that Kafka has")
                try:
                    validate(security_protocol=protocol, sasl_mechanism=mechanism)
                except KafkaProviderError as error:
                    raise _Broken(str(error)) from error
            case _:
                raise _Broken("auth must return a security.protocol and a sasl.mechanism, both strings")

    def facts(self) -> None:
        from scalo.kafka.providers import AuthKind, MetadataMode, ProviderCapabilities, SchemaRegistry, login

        facts = self._provider.capabilities()
        for given, wanted in (
            (facts, ProviderCapabilities),
            (getattr(facts, "auth_kind", None), AuthKind),
            (self._provider.metadata_mode(), MetadataMode),
            (self._provider.schema_registry(), SchemaRegistry),
        ):
            if not isinstance(given, wanted):
                raise _Broken(f"it gave a {type(given).__name__} where {wanted.__name__} belongs")
        for field in fields(facts):
            if field.name != "auth_kind" and not isinstance(flag := getattr(facts, field.name), bool):
                raise _Broken(f"{field.name} is a {type(flag).__name__}, and must be True or False")
        protocol, mechanism = login(self._provider)
        kind = {"": AuthKind.NONE, "OAUTHBEARER": AuthKind.IAM}.get(mechanism, AuthKind.USER_PASSWORD)
        if facts.auth_kind is not kind:
            raise _Broken(f"auth_kind is {facts.auth_kind.name}, and its auth makes it {kind.name}")
        if facts.requires_tls and "SSL" not in protocol:
            raise _Broken(f"requires_tls is set, and {protocol} runs none")

    def overrides(self) -> None:
        from scalo.kafka.providers import KafkaProviderError, tuning

        # An error of the provider's own may quote its login, where one from the rules never does.
        self._provider.transport_overrides()
        try:
            tuning(self._provider)
        except KafkaProviderError as error:
            raise _Broken(str(error)) from error

    def client(self) -> None:
        from scalo.kafka.config import CONSUMER_DEFAULTS, PRODUCER_DEFAULTS, merge_config
        from scalo.kafka.providers import KafkaProviderError, login, tuning

        protocol, mechanism = login(self._provider)
        # An empty `tls` and a named CA keep this machine's own certificates out of it.
        settings = {"security.protocol": protocol, "ssl.ca.location": "probe", "tls": {}}
        if mechanism:
            settings |= {"sasl.mechanisms": mechanism, "sasl.username": "check", "sasl.password": "check"}
        try:
            overrides = tuning(self._provider)
        except KafkaProviderError:
            raise _Skipped("its overrides broke a rule") from None
        # librdkafka refuses some settings only beside another, so each goes in with scalo's defaults.
        clients = {
            "producer": merge_config({**overrides, **settings}, PRODUCER_DEFAULTS),
            "consumer": merge_config({"group.id": "check", **overrides, **settings}, CONSUMER_DEFAULTS),
        }
        # The first client in a process sets the TLS versions and suites of every later one.
        ran = subprocess.run(
            [sys.executable, "-P", "-c", _BUILD_THE_CLIENTS],
            input=json.dumps({"path": sys.path, **clients}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_START_TIMEOUT_SECONDS,
            check=True,
        )
        if ran.stdout:
            named = [key for key in overrides if f'"{key}"' in ran.stdout or f"`{key}`" in ran.stdout]
            raise _Broken(f"one on scalo's defaults doesn't take {' with '.join(named) or 'them'}")


# scalo's own marks, which no scrubber should change.
_KEPT = (
    "[EMAIL_REDACTED]",
    "password=[CREDENTIAL_FIELD_REDACTED]",
    "[EMAIL_a3f5b2c4d6e8f0019c27e4b1d05a6f38]",
    "<elided>",
)
_ANY_TEXT = (
    "",
    " ",
    "two\nlines\t",
    "na\u00efve \u5317\u4eac \U0001f389",
    "\x00\x1b[31m",
    '{"a": ["b", 1]}',
    "x" * 65536,
)


class _ScrubberCheck(_Checks):
    """The checks of a log scrubber."""

    needed = "text"
    unmet = "it didn't take the text"

    def __init__(self, scrubber: Scrubber, examples: Sequence[str]):
        self._scrubber = scrubber
        self._examples = examples
        self._texts = (*_ANY_TEXT, *_KEPT, *examples)

    def text(self) -> None:
        for text in self._texts:
            if not isinstance(out := self._scrubber.scrub(text), str):
                raise _Broken(f"scrub returned a {type(out).__name__}")

    def examples(self) -> None:
        if not self._examples:
            raise _Skipped("give check.scrubber(examples=) text it must change")
        kept = [str(n) for n, text in enumerate(self._examples, 1) if self._scrubber.scrub(text) == text]
        if kept:
            raise _Broken(f"example {', '.join(kept)} came back as it was")

    def twice(self) -> None:
        for text in self._texts:
            once = self._scrubber.scrub(text)
            if self._scrubber.scrub(once) != once:
                raise _Broken("a second scrub changed it")

    def marks(self) -> None:
        for text in _KEPT:
            if self._scrubber.scrub(text) != text:
                raise _Broken(f"it changed {text!r}")

    def concurrent(self) -> None:
        expected = [self._scrubber.scrub(text) for text in self._texts]
        start = threading.Barrier(_AT_ONCE, timeout=_START_TIMEOUT_SECONDS)

        def scrub(index: int) -> bool:
            chosen = index % len(expected)
            start.wait()
            return self._scrubber.scrub(self._texts[chosen]) == expected[chosen]

        with ThreadPoolExecutor(_AT_ONCE, thread_name_prefix="scalo-check") as pool:
            right = list(pool.map(scrub, range(_AT_ONCE)))
        if not all(right):
            raise _Broken(f"{right.count(False)} of {_AT_ONCE} got another answer")


def _where(error: BaseException) -> str:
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
    except (Exception, asyncio.CancelledError) as error:
        return Outcome.FAILED, _where(error)
    return Outcome.OK, ""


def _outcomes(part: str, name: str, build: Callable[[], _Checks]) -> list[CheckResult]:
    """Build a plug-in's checks and run each. One that can't be built, or fails the check the rest need, fails once."""
    sentences = _sentences(part)
    built: list[_Checks] = []
    ended = _end(lambda: built.append(build()))
    if built:
        checks = built[0]
        ends: dict[str, tuple[Outcome, str]] = {}
        for check_id in sentences:
            if check_id != checks.last and ends.get(checks.needed or "", ended)[0] is Outcome.FAILED:
                ends[check_id] = Outcome.SKIPPED, checks.unmet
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
    """Check a secrets provider. It is only read from, and closed at the end, as ``other`` is.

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


def metrics(backend: MetricsBackend, *, name: str | None = None) -> list[CheckResult]:
    """Check a metrics backend. It records metrics that start with ``scalo_check_``, and is stopped at the end.

    Args:
        backend: The backend, built from a config that works.
        name: What to call it in the results. None takes its class's name.

    Returns:
        One result a check.
    """
    return _outcomes("metrics", name or type(backend).__name__, lambda: _MetricsCheck(backend))


def kafka(provider: KafkaProvider, *, name: str | None = None) -> list[CheckResult]:
    """Check a Kafka provider, connecting to no broker.

    Args:
        provider: The provider.
        name: What to call it in the results. None takes the provider's own name.

    Returns:
        One result a check.
    """
    return _outcomes("kafka", name or provider.name(), lambda: _KafkaCheck(provider))


def scrubber(scrubber: Scrubber, examples: Sequence[str] = (), *, name: str | None = None) -> list[CheckResult]:
    """Check a log scrubber.

    Args:
        scrubber: The scrubber, built from a config that works.
        examples: Text it must change. A result gives an example's number, never its text.
        name: What to call it in the results. None takes its class's name.

    Returns:
        One result a check.
    """
    return _outcomes("scrubber", name or type(scrubber).__name__, lambda: _ScrubberCheck(scrubber, examples))


def _scrubbers_to_check(
    plugins: Plugins, config: Mapping[str, Any], name: str | None
) -> dict[str, Callable[[], _Checks]]:
    """Return how to build each scrubber the logger would run or config has a section for.

    Raises:
        TypeError: ``logger.scrub``, or the section of the scrubber it picks, isn't a mapping.
    """
    if name is not None and name not in plugins.scrubber:
        return {}
    from scalo.logger.scrub_resolver import parse_scrub_config

    logger = renamed_section(config.get("logger") or {}, config.get("logging") or {}, "logger", "logging")
    given = logger.get("scrub")
    section = lower_keys(given) if isinstance(given, Mapping) else given
    runs = parse_scrub_config(section).type if section is not None else None
    section = section or {}

    def build(chosen: str) -> _ScrubberCheck:
        settings = section.get(chosen)
        if not isinstance(settings, Mapping | None):
            raise _Broken(f"logger.scrub.{chosen} must be a mapping of settings")
        return _ScrubberCheck(plugins.scrubber[chosen](lower_keys(settings)), ())

    return {
        known: functools.partial(build, known)
        for known in sorted(plugins.scrubber)
        if (known == runs or known in section) and name in (None, known)
    }


def _metrics_to_check(
    plugins: Plugins, config: Mapping[str, Any], name: str | None, app_name: str
) -> dict[str, Callable[[], _Checks]]:
    """Return how to build each metrics plug-in the app would run on or config has a section for."""
    from scalo.metrics.manager import backend_section, chosen_backend, running_backend, section_key

    given = config.get("metrics")
    section = lower_keys(given if isinstance(given, Mapping) else None)
    runs_on = running_backend(chosen_backend(section), plugins.metrics)

    def build(chosen: str) -> _MetricsCheck:
        return _MetricsCheck(plugins.metrics[chosen](app_name, backend_section(chosen, section)))

    return {
        known: functools.partial(build, known)
        for known in sorted(plugins.metrics)
        if (known == runs_on or {section_key(known), known} & section.keys()) and name in (None, known)
    }


def _secrets_to_check(
    plugins: Plugins, config: Mapping[str, Any], name: str | None, alone: bool
) -> dict[str, Callable[[], _Checks]]:
    """Return how to build each secrets plug-in config has a section for or a source names.

    Raises:
        ValueError: The section is one ``SecretsManager.from_config`` refuses, or no source names a plug-in
            and it is ``alone``, so there is nothing to check.
    """
    constructors = plugins.secrets
    if name is not None and name not in constructors:
        return {}
    sections = read_sections(config.get("secrets"), constructors)
    sources = {
        f"secrets.sources.{key}": read_source(key, source, plugins)
        for key, source in (sections.get("sources") or {}).items()
    }
    wanted = {*sections, *(str(source.provider) for source in sources.values())}
    configured = [known for known in sorted(constructors) if known in wanted and name in (None, known)]
    examples = {
        chosen: {named: source for named, source in sources.items() if source.provider == chosen}
        for chosen in configured
    }
    if configured and alone and not any(examples.values()):
        raise ValueError(
            f"no entry of secrets.sources has provider {' or '.join(configured)}, so there is none to read"
        )

    def build(chosen: str) -> _SecretsCheck:
        if not examples[chosen]:
            raise _Skipped("no entry of secrets.sources names it")
        if chosen not in sections:
            raise _Broken(f"{next(iter(examples[chosen]))} names it, and config has no secrets.{chosen}")
        provider = constructors[chosen](lower_keys(sections[chosen]))
        return _SecretsCheck(provider, list(examples[chosen].values()), None, list(examples[chosen]))

    return {chosen: functools.partial(build, chosen) for chosen in configured}


def run(
    plugins: Plugins, config: Mapping[str, Any], name: str | None = None, *, app_name: str = "app"
) -> list[CheckResult]:
    """Check the plug-ins an app registered, each built from the app's own config.

    A secrets provider's examples are the entries of ``secrets.sources`` that name it. One that none names has
    every check skipped. A Kafka provider has no section, so every one is checked. A metrics backend sends what the check records to wherever config points it.

    Args:
        plugins: The app's plug-ins.
        config: The app's loaded config.
        name: The one to check. None checks every one the config picks or has a section for.
        app_name: What a metrics backend is told the app is called.

    Returns:
        One result a check.

    Raises:
        ValueError: The config is one ``SecretsManager.from_config`` refuses, or there is nothing to check: no
            such plug-in, no section for it, or no source that names one.
    """
    parts = {
        "kafka": plugins.kafka,
        "logger.scrub": plugins.scrubber,
        "metrics": plugins.metrics,
        "secrets": plugins.secrets,
    }
    known = sorted({registered for part in parts.values() for registered in part})
    if name is not None and name not in known:
        raise ValueError(f"no plug-in is registered as {name!r}: {', '.join(known) or 'there are none'}")
    found: dict[str, dict[str, Callable[[], _Checks]]] = {
        "kafka": {
            known: functools.partial(_KafkaCheck, provider)
            for known, provider in sorted(plugins.kafka.items())
            if name in (None, known)
        }
    }
    if plugins.metrics:
        found["metrics"] = _metrics_to_check(plugins, config, name, app_name)
    if plugins.scrubber:
        found["scrubber"] = _scrubbers_to_check(plugins, config, name)
    if plugins.secrets:
        found["secrets"] = _secrets_to_check(plugins, config, name, alone=not any(found.values()))
    if not any(found.values()):
        # The backend that replaces opentelemetry reads metrics.otel.
        keys = {(part, name): f"{part}.{name}" for part in parts} | {("metrics", "opentelemetry"): "metrics.otel"}
        wanted = " or ".join(keys[part, name] for part, registered in parts.items() if name in registered)
        raise ValueError(f"config has no {wanted or 'section for any registered plug-in'}")
    return [
        result
        for part, builds in found.items()
        for chosen, build in builds.items()
        for result in _outcomes(part, chosen, build)
    ]
