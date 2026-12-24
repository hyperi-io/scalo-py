"""Logging filters: credential masking by field name, and throttling of repeated messages.

- :func:`is_credential_name` says whether a field name holds a credential,
  counting the fields :meth:`SensitiveDataFilter.add_sensitive_fields` added.
- :class:`SensitiveDataFilter` is a stdlib ``logging.Filter`` that masks
  credential values in a record's message and arguments.
- :class:`ThrottleFilter` is ``setup()``'s log throttle: a token bucket per
  line signature, set by :class:`ThrottleConfig` or ``LOG_THROTTLE_*``.
- :class:`RateLimitFilter` holds back a message repeated inside a period, for
  one call site, and reports how many it held on the next one through.

grippo reads the names and values, as it does for the logger's own scrub (see
docs/core-pillars/scrubbing.md).
"""

import functools
import logging
import os
import re
import string
import threading
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

import grippo

from scalo._bools import FALSE_WORDS
from scalo._ignored import warn_ignored

# A name whose last words spell one of these is a credential.
SENSITIVE_FIELDS: frozenset[str] = grippo.SENSITIVE_FIELDS

# grippo's layer names.
type ScrubLayer = Literal["secret", "field", "text", "pii"]

# The layers that read a value by the name it sits under, in a structure or in text.
_CREDENTIAL_LAYERS: tuple[ScrubLayer, ...] = ("field", "text")


def is_credential_name(name: str, parent: str = "", *, extra: Iterable[str] = ()) -> bool:
    """Return whether a field called ``name`` holds a credential.

    A name is a credential when its last words, joined, spell one of
    :data:`SENSITIVE_FIELDS` or a field added with
    :meth:`SensitiveDataFilter.add_sensitive_fields`, case-insensitively, as
    grippo reads names. So ``db_password``, ``x-api-key`` and
    ``secretAccessKey`` are credentials and ``TokenElevationType``,
    ``tokens_used`` and ``tokenizer`` are not.

    Args:
        name: The field name as the record, dict or config spells it.
        parent: The name of the mapping or list holding the field. It counts
            only for a bare ``key`` or ``value``, so a ``key`` under ``tls``
            is a credential and one under ``kafka`` is not.
        extra: Further terms for this call only.

    Returns:
        True when the value under ``name`` must be masked.

    Raises:
        ValueError: A term in ``extra`` has no ASCII letter or digit.
    """
    return grippo.is_credential_name(name, parent, extra=SensitiveDataFilter._custom_fields | _ascii_terms(extra))


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _ascii_terms(fields: Iterable[str]) -> frozenset[str]:
    """Return ``fields`` lower-cased by ASCII rules, as scalo-rs does.

    A name with no ASCII letter or digit is refused, because grippo matches it to
    nothing and its values would log in clear.
    """
    terms = frozenset(fields)
    rejected = sorted(term for term in terms if not any(char.isascii() and char.isalnum() for char in term))
    if rejected:
        raise ValueError(
            f"sensitive field names {rejected!r} have no ASCII letter or digit, so grippo can't match them"
        )
    return frozenset(term.translate(_ASCII_LOWER) for term in terms)


def credential_terms(extra: Iterable[str] = ()) -> frozenset[str]:
    """Return :data:`SENSITIVE_FIELDS`, every field added process-wide, and ``extra``, lower-cased.

    Args:
        extra: Further terms, such as one filter's own fields.

    Returns:
        Every term a credential name may end in.
    """
    return SENSITIVE_FIELDS | SensitiveDataFilter._custom_fields | {term.lower() for term in extra}


@functools.cache
def _credential_rules() -> grippo.ScrubRules:
    """Return grippo's field and text layers, compiled once for every credential scrubber."""
    return grippo.ScrubRules(layers=_CREDENTIAL_LAYERS)


@functools.lru_cache(maxsize=16)
def credential_scrubber(terms: frozenset[str], layers: tuple[ScrubLayer, ...] = _CREDENTIAL_LAYERS) -> grippo.Scrubber:
    """Return a grippo scrubber that masks the value under every name ``terms`` make a credential.

    Args:
        terms: Every term a credential name may end in, from :func:`credential_terms`.
        layers: grippo's ``field`` layer for structures, ``text`` for pairs in text, or both.

    Returns:
        A policy running those layers alone, over rules compiled once per process.

    Raises:
        grippo.PanicError: grippo panicked building it.
    """
    return _credential_rules().policy(layers=layers, credential_terms=sorted(terms))


class SensitiveDataFilter(logging.Filter):
    """Mask credential values in a stdlib log record's message and arguments.

    A string is masked as the logger masks message text, and a dict as it masks
    record fields: the value under a credential name becomes
    ``[CREDENTIAL_FIELD_REDACTED]``, and so do URL passwords, bearer tokens,
    signed URL parameters and a header value an HTTP client refused. Any other
    argument is left as it is. A record with arguments is also checked as the
    line it formats to. It keeps its ``msg`` and masked ``args`` unless that
    line needs masking, and then ``msg`` is the masked line and ``args`` is empty.

    Fields added with :meth:`add_sensitive_fields` count for every masking path
    in the process, the logger's scrub included.
    """

    _custom_fields: ClassVar[set[str]] = set()
    # Bumped on each add, so a scrubber built from the terms knows to rebuild.
    _generation: ClassVar[int] = 0

    def __init__(self, extra_fields: Iterable[str] | None = None) -> None:
        """Build the filter.

        Args:
            extra_fields: Field names this filter alone also masks.

        Raises:
            ValueError: A name in ``extra_fields`` has no ASCII letter or digit.
        """
        super().__init__()
        self._instance_fields = _ascii_terms(extra_fields or ())

    @classmethod
    def add_sensitive_fields(cls, fields: Iterable[str]) -> None:
        """Mask the value under each of ``fields``, case-insensitively, in every masking path.

        Args:
            fields: Field names to add to :data:`SENSITIVE_FIELDS`.

        Raises:
            ValueError: A name has no ASCII letter or digit. None of ``fields`` is added.
        """
        cls._custom_fields.update(_ascii_terms(fields))
        cls._generation += 1

    def _scrubber(self) -> grippo.Scrubber:
        return credential_scrubber(credential_terms(self._instance_fields))

    def _mask(self, value: Any) -> Any:
        """Return ``value`` masked when it is a string, dict, list or tuple, else as it is."""
        if isinstance(value, str):
            return self._scrubber().scrub_text(value)[0]
        if isinstance(value, (dict, list, tuple)):
            masked = self._scrubber().scrub_value(value, max_strings=None)[0]
            return tuple(masked) if isinstance(value, tuple) and isinstance(masked, list) else masked
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask the record's arguments, then whatever of the line they format to still needs it.

        Args:
            record: The log record to filter.

        Returns:
            True, so the record is always logged. A record that cannot be
            masked is logged as a placeholder, because a filter that raises
            fails the caller's log call.
        """
        try:
            args = record.args
            if isinstance(args, dict):
                args = self._mask(args)
            elif isinstance(args, (tuple, list)):
                args = tuple(self._mask(arg) for arg in args)
            if args:
                # Masking the template alone can eat a `%s`, and logging then prints the raw arguments.
                msg = record.msg if isinstance(record.msg, str) else self._mask(record.msg)
                line = str(msg) % args
                masked = self._mask(line)
                if masked != line:
                    msg, args = masked, ()
            else:
                msg = self._mask(record.msg)
        except Exception as exc:
            record.msg = f"<message not logged: {type(exc).__name__} while scrubbing it>"
            record.args = ()
            return True
        record.msg = msg
        record.args = args
        return True


# Variable parts of a message, most specific first, and the placeholder each becomes.
_NORMALISE_PATTERNS = (
    (re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"), "<UUID>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<TIMESTAMP>"),
    (re.compile(r"(?:0x)?[0-9a-fA-F]{8,}"), "<HEX>"),
    (re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "<IP>"),
    (re.compile(r"\b\d{4,}\b"), "<NUM>"),
    (re.compile(r"(?<=[=#])\d+\b"), "<ID>"),
)


def _normalise_message(message: str) -> str:
    """Return ``message`` with UUIDs, ISO timestamps, long hex, IPv4, long numbers and ids after ``=`` or ``#`` as placeholders."""
    for pattern, replacement in _NORMALISE_PATTERNS:
        message = pattern.sub(replacement, message)
    return message


def _env_float(name: str, default: float) -> float:
    """Return environment variable ``name`` as a float, or ``default`` when it is unset or, with a warning, not a number."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        warn_ignored(name, raw, "a number", default)
        return default


_DEFAULT_BURST = 50.0
_DEFAULT_RATE = 1.0


@dataclass(frozen=True, slots=True)
class ThrottleConfig:
    """Settings for ``setup()``'s log throttle, a token bucket per line signature.

    A signature is the level, the call site, the logger name, the message and
    every field but ``excluded_fields``. Each signature starts with ``burst``
    tokens and gets ``rate`` back a second. A line takes one token, and a line
    that finds none is dropped. Nothing reports the dropped lines.

    Attributes:
        enabled: Throttle the console and file sinks. Off by default.
        burst: Lines one signature logs at once before throttling starts.
        rate: Tokens a signature gets back each second. A burst or rate of 0
            or less, or NaN, makes the filter use 50 and 1.
        max_signatures: Signatures tracked at once. Past it, the least recently
            seen is dropped and starts again with a full bucket.
        excluded_fields: Fields left out of the signature, so lines that differ
            only in them share one bucket.
    """

    enabled: bool = False
    burst: float = _DEFAULT_BURST
    rate: float = _DEFAULT_RATE
    max_signatures: int = 10_000
    excluded_fields: tuple[str, ...] = ("request_id", "trace_id", "span_id")

    def __post_init__(self) -> None:
        """Reject a signature limit below 1.

        Raises:
            ValueError: ``max_signatures`` is below 1.
        """
        if self.max_signatures < 1:
            raise ValueError(f"max_signatures must be at least 1, not {self.max_signatures}")

    @classmethod
    def from_env(cls) -> ThrottleConfig:
        """Return the settings ``LOG_THROTTLE_ENABLED``, ``LOG_THROTTLE_BURST`` and ``LOG_THROTTLE_RATE`` give.

        ``LOG_THROTTLE_ENABLED`` is on for ``1`` or ``true`` in any case. An
        unset or unparsable burst or rate takes its default. A value that
        can't be read logs a warning.

        Returns:
            The settings, the other fields at their defaults.
        """
        enabled = os.environ.get("LOG_THROTTLE_ENABLED", "").lower()
        if enabled.strip() and enabled not in {"1", "true"} | FALSE_WORDS:
            warn_ignored("LOG_THROTTLE_ENABLED", enabled, "1 or true", False)
        return cls(
            enabled=enabled in ("1", "true"),
            burst=_env_float("LOG_THROTTLE_BURST", _DEFAULT_BURST),
            rate=_env_float("LOG_THROTTLE_RATE", _DEFAULT_RATE),
        )


class ThrottleFilter:
    """Loguru filter that drops a line when its signature's token bucket is empty.

    :class:`ThrottleConfig` describes the signature and the bucket. One record
    reaching several sinks is counted once, because loguru hands every sink's
    filter the same record on the calling thread.
    """

    def __init__(
        self,
        config: ThrottleConfig,
        *,
        normalise_numbers: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Build the filter.

        Args:
            config: The bucket and signature settings. ``enabled`` is not read.
            normalise_numbers: Match messages with their UUIDs, timestamps,
                hex, IPs, long numbers and ids as placeholders, so lines
                differing only in those share a bucket.
            clock: Seconds from a monotonic clock.
        """
        burst, rate = config.burst, config.rate
        if not (burst > 0 and rate > 0):
            burst, rate = _DEFAULT_BURST, _DEFAULT_RATE
        self._burst = burst
        self._rate = rate
        self._max_signatures = config.max_signatures
        self._excluded = frozenset(config.excluded_fields)
        self._normalise_numbers = normalise_numbers
        self._clock = clock
        self._lock = threading.Lock()
        # Signature -> [tokens, last refill], least recently seen first.
        self._buckets: OrderedDict[tuple, list[float]] = OrderedDict()
        self._last = threading.local()

    def __call__(self, record: Mapping[str, Any]) -> bool:
        """Return whether the record's signature has a token, taking one when it does.

        Args:
            record: The loguru record.

        Returns:
            True to write the line. A record whose signature cannot be built is
            written, because a filter that raises makes loguru print the raw record.
        """
        stamp = record.get("time")
        last = self._last
        if stamp is not None and getattr(last, "stamp", None) is stamp and last.record_id == id(record):
            return last.allowed
        try:
            signature = self._signature(record)
        except Exception:
            return True
        allowed = self._take(signature)
        if stamp is not None:
            # The stamp is held, so a later record reusing this one's id never matches it.
            last.stamp, last.record_id, last.allowed = stamp, id(record), allowed
        return allowed

    def _signature(self, record: Mapping[str, Any]) -> tuple:
        message = record["message"]
        if self._normalise_numbers:
            message = _normalise_message(message)
        level = record["level"]
        site = record.get("file")
        extra = record.get("extra") or {}
        fields = sorted((str(key), str(value)) for key, value in extra.items() if key not in self._excluded)
        return (
            getattr(level, "name", level),
            record.get("name"),
            getattr(site, "path", site),
            record.get("line"),
            message,
            tuple(fields),
        )

    def _take(self, signature: tuple) -> bool:
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(signature)
            if bucket is None:
                bucket = [self._burst, now]
                self._buckets[signature] = bucket
                if len(self._buckets) > self._max_signatures:
                    self._buckets.popitem(last=False)
            else:
                self._buckets.move_to_end(signature)
                elapsed = now - bucket[1]
                if elapsed > 0:
                    bucket[0] = min(bucket[0] + elapsed * self._rate, self._burst)
                bucket[1] = now
            if bucket[0] >= 1.0:
                bucket[0] -= 1.0
                return True
            return False

    def reset(self) -> None:
        """Forget every signature, so each starts again with a full bucket."""
        with self._lock:
            self._buckets.clear()


class RateLimitFilter:
    """Hold back a message repeated inside a period, for one call site.

    ``setup()`` throttles with :class:`ThrottleFilter`. This filter is for code
    that puts a limit in front of one event itself. A message is held back when
    the same one went out less than ``period_sec`` ago, and the next one through
    after the period ends in ``(suppressed N similar)``.

    Messages match on the logger name, the level and the message, or with
    ``normalise_numbers`` on the message with its ids replaced by placeholders,
    so "Failed to process order 12345" and "Failed to process order 67890" match.

    Example:
        >>> from scalo.logger import logger
        >>> from scalo.logger.filters import RateLimitFilter
        >>> limit = RateLimitFilter(period_sec=30)
        >>> record = {"name": __name__, "level": logger.level("WARNING"), "message": "Connection failed"}
        >>> if limit(record):
        ...     logger.warning(record["message"])

    Attributes:
        period_sec: Minimum seconds between identical messages (default: 30)
        summary_enabled: Whether to append suppression count to resumed messages
        normalise_numbers: Normalise numbers/UUIDs for similar message matching
    """

    def __init__(
        self,
        period_sec: float = 30,
        summary_enabled: bool = True,
        normalise_numbers: bool = False,
        max_keys: int = 10_000,
    ):
        """Initialise the rate limit filter.

        Args:
            period_sec: Minimum seconds between identical messages
            summary_enabled: Append "(suppressed N similar)" when resuming
            normalise_numbers: Normalise numbers/UUIDs/timestamps for similar message matching
            max_keys: Messages tracked at once. Past it, the one least recently let
                through is forgotten, with its suppressed count.

        Raises:
            ValueError: ``max_keys`` is below 1.
        """
        if max_keys < 1:
            raise ValueError(f"max_keys must be at least 1, not {max_keys}")
        self.period_sec = period_sec
        self.summary_enabled = summary_enabled
        self.normalise_numbers = normalise_numbers
        self._max_keys = max_keys
        # Ordered by when each message was last let through, oldest first.
        self._last_seen: dict[tuple, float] = {}
        self._skip_counts: dict[tuple, int] = {}
        self._lock = threading.Lock()

    def _normalise_message(self, message: str) -> str:
        """Return ``message`` normalised when ``normalise_numbers`` is set, else as it is."""
        return _normalise_message(message) if self.normalise_numbers else message

    def __call__(self, record: dict) -> bool:
        """Filter function for Loguru.

        Args:
            record: Loguru log record dict

        Returns:
            True to allow the message, False to suppress
        """
        # Create unique key from logger name, level, and (optionally normalised) message
        message = record["message"]
        normalised = self._normalise_message(message)

        with self._lock:
            key = (
                record.get("name", ""),
                record["level"].no,
                normalised,
            )

            now = time.time()
            last_time = self._last_seen.get(key, 0.0)

            # Check if within rate limit period
            if last_time > 0 and (now - last_time) < self.period_sec:
                self._skip_counts[key] = self._skip_counts.get(key, 0) + 1
                return False  # Suppress this message

            # Message allowed - check if we need to add suppression summary
            skip_count = self._skip_counts.get(key, 0)
            if skip_count > 0 and self.summary_enabled:
                record["message"] = f"{message} (suppressed {skip_count} similar)"
                del self._skip_counts[key]

            self._last_seen.pop(key, None)
            self._last_seen[key] = now
            if len(self._last_seen) > self._max_keys:
                oldest = next(iter(self._last_seen))
                del self._last_seen[oldest]
                self._skip_counts.pop(oldest, None)
            return True

    def reset(self) -> None:
        """Reset all rate limit state (useful for testing)."""
        with self._lock:
            self._last_seen.clear()
            self._skip_counts.clear()

    def get_suppressed_count(self, name: str = "", level: int = 0, message: str = "") -> int:
        """Get current suppressed count for a specific message.

        Args:
            name: Logger name
            level: Log level number
            message: Log message (will be normalised if normalise_numbers=True)

        Returns:
            Number of suppressed messages since last emission
        """
        normalised = self._normalise_message(message)
        key = (name, level, normalised)
        return self._skip_counts.get(key, 0)
