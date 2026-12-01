"""Logging filters: credential masking by field name, and rate limiting of repeated messages.

- :func:`is_credential_name` says whether a field name holds a credential,
  counting the fields :meth:`SensitiveDataFilter.add_sensitive_fields` added.
- :class:`SensitiveDataFilter` is a stdlib ``logging.Filter`` that masks
  credential values in a record's message and arguments.
- :class:`RateLimitFilter` suppresses a message repeated in a tight loop and
  reports how many it suppressed on the next one through.

grippo reads the names and values, as it does for the logger's own scrub (see
docs/core-pillars/scrubbing.md).
"""

import functools
import logging
import re
import time
from collections import defaultdict
from collections.abc import Iterable
from typing import Any, ClassVar

import grippo

from scalo._grippo import panics_as_errors

# A name whose last words spell one of these is a credential.
SENSITIVE_FIELDS: frozenset[str] = grippo.SENSITIVE_FIELDS

# The layers that read a value by the name it sits under, in a structure or in text.
_CREDENTIAL_LAYERS = ("field", "text")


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
    """
    return grippo.is_credential_name(name, parent, extra=SensitiveDataFilter._custom_fields.union(extra))


def credential_terms(extra: Iterable[str] = ()) -> frozenset[str]:
    """Return :data:`SENSITIVE_FIELDS`, every field added process-wide, and ``extra``, lower-cased.

    Args:
        extra: Further terms, such as one filter's own fields.

    Returns:
        Every term a credential name may end in.
    """
    return SENSITIVE_FIELDS | SensitiveDataFilter._custom_fields | {term.lower() for term in extra}


@functools.lru_cache(maxsize=16)
def credential_scrubber(terms: frozenset[str], layers: tuple[str, ...] = _CREDENTIAL_LAYERS) -> grippo.Scrubber:
    """Return a grippo scrubber that masks the value under every name ``terms`` make a credential.

    Args:
        terms: Every term a credential name may end in, from :func:`credential_terms`.
        layers: grippo's ``field`` layer for structures, ``text`` for pairs in text, or both.

    Returns:
        A scrubber running those layers alone.
    """
    return grippo.Scrubber(layers=layers, credential_terms=sorted(terms))


class SensitiveDataFilter(logging.Filter):
    """Mask credential values in a stdlib log record's message and arguments.

    A string is masked as the logger masks message text, and a dict as it masks
    record fields: the value under a credential name becomes
    ``[CREDENTIAL_FIELD_REDACTED]``, and so do URL passwords, bearer tokens,
    signed URL parameters and a header value an HTTP client refused. Any other
    argument is left as it is.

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
        """
        super().__init__()
        self._instance_fields = frozenset(field.lower() for field in extra_fields or ())

    @classmethod
    def add_sensitive_fields(cls, fields: Iterable[str]) -> None:
        """Mask the value under each of ``fields``, case-insensitively, in every masking path.

        Args:
            fields: Field names to add to :data:`SENSITIVE_FIELDS`.
        """
        cls._custom_fields.update(field.lower() for field in fields)
        cls._generation += 1

    def _scrubber(self) -> grippo.Scrubber:
        return credential_scrubber(credential_terms(self._instance_fields))

    def _mask(self, value: Any) -> Any:
        """Return ``value`` masked when it is a string, dict, list or tuple, else as it is."""
        if isinstance(value, str):
            with panics_as_errors():
                return self._scrubber().scrub_text(value)[0]
        if isinstance(value, (dict, list, tuple)):
            with panics_as_errors():
                masked = self._scrubber().scrub_value(value, max_strings=None)[0]
            return tuple(masked) if isinstance(value, tuple) and isinstance(masked, list) else masked
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask the record's message and arguments in place.

        Args:
            record: The log record to filter.

        Returns:
            True, so the record is always logged. A record that cannot be
            masked is logged as a placeholder, because a filter that raises
            fails the caller's log call.
        """
        try:
            msg = self._mask(record.msg)
            args = record.args
            if isinstance(args, dict):
                args = self._mask(args)
            elif isinstance(args, (tuple, list)):
                args = tuple(self._mask(arg) for arg in args)
        except Exception as exc:
            record.msg = f"<message not logged: {type(exc).__name__} while scrubbing it>"
            record.args = ()
            return True
        record.msg = msg
        record.args = args
        return True


class RateLimitFilter:
    """Rate-limit repeated log messages to prevent log spam from tight loops.

    This filter suppresses identical (or similar) log messages that occur more
    frequently than the configured period. When messages resume after suppression,
    the filter reports how many messages were skipped.

    **Exact matching (default):**
    Messages are identified by a composite key of (logger name, level, message).

    **Similar matching (normalise_numbers=True):**
    Numbers, UUIDs, and hex strings are normalised to placeholders before matching,
    so messages like "Failed to process order 12345" and "Failed to process order 67890"
    are treated as the same message.

    Example:
        >>> from scalo.logger import logger, setup
        >>> setup(rate_limit_sec=30)  # Suppress repeats within 30 seconds
        >>>
        >>> # In a tight loop with errors:
        >>> for i in range(1000):
        ...     logger.error("Connection failed")  # Only logs first, then summary
        >>> # Output:
        >>> # Connection failed
        >>> # Connection failed (suppressed 998 similar messages)

        >>> # With normalise_numbers=True (similar messages):
        >>> setup(rate_limit_sec=30, rate_limit_similar=True)
        >>> for order_id in range(1000):
        ...     logger.error(f"Failed to process order {order_id}")
        >>> # Output:
        >>> # Failed to process order 0
        >>> # Failed to process order 999 (suppressed 998 similar messages)

    Attributes:
        period_sec: Minimum seconds between identical messages (default: 30)
        summary_enabled: Whether to append suppression count to resumed messages
        normalise_numbers: Normalise numbers/UUIDs for similar message matching
    """

    # Patterns for normalising variable parts of messages
    # Order matters - more specific patterns first
    _NORMALISE_PATTERNS = [
        # UUIDs: 550e8400-e29b-41d4-a716-446655440000
        (re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"), "<UUID>"),
        # ISO timestamps: 2024-01-15T10:30:00.123Z or 2024-01-15T10:30:00+00:00
        (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<TIMESTAMP>"),
        # Hex strings (8+ chars): 0x1a2b3c4d or 1a2b3c4d5e6f
        (re.compile(r"(?:0x)?[0-9a-fA-F]{8,}"), "<HEX>"),
        # IP addresses: 192.168.1.100
        (re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "<IP>"),
        # Large numbers (4+ digits): 12345, 1234567890
        (re.compile(r"\b\d{4,}\b"), "<NUM>"),
        # Small numbers with context (after common prefixes): id=123, order 42, #99
        (re.compile(r"(?<=[=#])\d+\b"), "<ID>"),
    ]

    def __init__(self, period_sec: float = 30, summary_enabled: bool = True, normalise_numbers: bool = False):
        """Initialise the rate limit filter.

        Args:
            period_sec: Minimum seconds between identical messages
            summary_enabled: Append "(suppressed N similar)" when resuming
            normalise_numbers: Normalise numbers/UUIDs/timestamps for similar message matching
        """
        self.period_sec = period_sec
        self.summary_enabled = summary_enabled
        self.normalise_numbers = normalise_numbers
        self._last_seen: dict[tuple, float] = defaultdict(float)
        self._skip_counts: dict[tuple, int] = defaultdict(int)

    def _normalise_message(self, message: str) -> str:
        """Normalise variable parts of a message for similar matching.

        Replaces numbers, UUIDs, timestamps, IPs, and hex strings with placeholders
        so that messages differing only in these values are treated as identical.

        Args:
            message: Original log message

        Returns:
            Normalised message with placeholders
        """
        if not self.normalise_numbers:
            return message

        result = message
        for pattern, replacement in self._NORMALISE_PATTERNS:
            result = pattern.sub(replacement, result)
        return result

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

        key = (
            record.get("name", ""),
            record["level"].no,
            normalised,
        )

        now = time.time()
        last_time = self._last_seen[key]

        # Check if within rate limit period
        if last_time > 0 and (now - last_time) < self.period_sec:
            self._skip_counts[key] += 1
            return False  # Suppress this message

        # Message allowed - check if we need to add suppression summary
        skip_count = self._skip_counts[key]
        if skip_count > 0 and self.summary_enabled:
            record["message"] = f"{message} (suppressed {skip_count} similar)"
            self._skip_counts[key] = 0

        self._last_seen[key] = now
        return True

    def reset(self) -> None:
        """Reset all rate limit state (useful for testing)."""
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
