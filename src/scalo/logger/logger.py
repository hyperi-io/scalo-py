"""Structured logging: scalo's sinks, installed by :func:`setup`.

Importing this module installs nothing, so importing scalo never replaces a host
application's logging. ``ServiceApp`` calls :func:`setup`, which installs:

- RFC 3339 timestamps
- JSON lines when stderr is not a TTY, human-readable text when it is
- Keyword fields rendered in every format (``key=value`` in text)
- Colour only on a TTY unless configured otherwise
- Sensitive data masking
- stderr output, INFO level

Usage:
    from scalo import logger
    logger.setup()
    logger.info("started")
    logger.error("failed", database="prod", retry=3)

ENV overrides:
    LOG_LEVEL=DEBUG
    LOG_FORMAT=json       # json, text, auto
    LOG_COLOR=false       # also NO_COLOR=1
    LOG_THROTTLE_ENABLED=1  # Token bucket throttle, sized by LOG_THROTTLE_BURST and LOG_THROTTLE_RATE
    AUTO_LOGGER_CONFIG=1  # Run setup() on import, without span export
    NO_LOGGER_CONFIG=1    # Veto AUTO_LOGGER_CONFIG

See docs/core-pillars/logging.md for examples and configuration details.
"""

import contextlib
import inspect
import itertools
import json
import logging
import os
import secrets
import sys
import textwrap
import traceback
from collections.abc import Callable, Generator, Mapping
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

from scalo._env_compat import control_flag, control_var
from scalo._ignored import note_ignored
from scalo._loguru import logger as _logger
from scalo._text import control_escapes
from scalo.logger.buffer import (
    LogWriter,
    WriterConfig,
    cut_line,
    cut_written,
    escape_surrogates,
    flush,
    json_text,
    set_loguru_queued,
    tracing_level,
    utf8_length,
    written_length,
)
from scalo.logger.filters import (
    RateLimitFilter,
    ThrottleConfig,
    ThrottleFilter,
    credential_scrubber,
    credential_terms,
)

from .record_cap import (
    ELIDED,
    MAX_FIELD_DEPTH,
    MAX_FIELD_STRINGS,
    CappedRecord,
    Cutter,
    cap_record,
    written_size,
)
from .scrub import LayeredScrubber, ValueScrubber
from .scrub import Scrubber as _Scrubber
from .scrub.chain import scrub_strings
from .scrub_resolver import UnregisteredScrubberError, Withheld, resolve_scrubber


def _get_logging_config():
    """Import get_logging_config at call time.

    scalo.config imports this module (its directory store logs through it), so
    a module-level import of scalo.config here would be circular.
    """
    from ..config import get_logging_config

    return get_logging_config()


# Standard logger instance
logger = _logger

# Solarized color palette (https://ethanschoonover.com/solarized/)
SOLARIZED = {
    "base03": "#002b36",
    "base02": "#073642",
    "base01": "#586e75",
    "base00": "#657b83",
    "base0": "#839496",
    "base1": "#93a1a1",
    "base2": "#eee8d5",
    "base3": "#fdf6e3",
    "yellow": "#b58900",
    "orange": "#cb4b16",
    "red": "#dc322f",
    "magenta": "#d33682",
    "violet": "#6c71c4",
    "blue": "#268bd2",
    "cyan": "#2aa198",
    "green": "#859900",
}

# CHARS-POLICY.md approved emojis for log levels (terminal output only)
LOG_LEVEL_EMOJIS = {
    "CRITICAL": "💥",  # FATAL - Irrecoverable error
    "ERROR": "❌",  # ERROR - Blocking issue
    "WARNING": "⚠️ ",  # WARN - Non-blocking issue (extra space: variation selector eats one)
    "INFO": "",  # INFO - No emoji
    "SUCCESS": "✅",  # SUCCESS - Everything working
    "DEBUG": "",  # DEBUG - No emoji
    "TRACE": "",  # TRACE - No emoji
}

# Emoji to text replacements for machine-readable logs (CHARS-POLICY.md)
EMOJI_TO_TEXT = {
    "💥": "[FATAL]",
    "❌": "[ERROR]",
    "⚠️": "[WARN]",
    "✅": "[SUCCESS]",
    "🐞": "[BUG]",
    "⏳": "[PENDING]",
    "🚫": "[CANCELLED]",
    "🟢": "[PASS]",
    "🔴": "[FAIL]",
    "🔒": "[SECURITY]",
    "⚡": "[PERFORMANCE]",
    "➤": "->",
    "➔": "=>",
    "✔": "[OK]",
    "⛔": "[BLOCKED]",
    "🔁": "[RETRY]",
}


def strip_emojis(text: str) -> str:
    """Remove all emojis from text (for machine-readable logs).

    Args:
        text: Text that may contain emojis

    Returns:
        Text with emojis removed
    """
    result = text
    for emoji in EMOJI_TO_TEXT:
        result = result.replace(emoji, "")
    return result.strip()


def emojis_to_text(text: str) -> str:
    """Convert emojis to ASCII text equivalents (for machine-readable logs).

    This function converts CHARS-POLICY.md approved emojis to their
    ASCII text equivalents for use in log files and machine-readable output.

    Args:
        text: Text that may contain emojis

    Returns:
        Text with emojis replaced by ASCII equivalents

    Example:
        >>> emojis_to_text("✅ Success")
        "[SUCCESS] Success"
        >>> emojis_to_text("❌ Failed to connect")
        "[ERROR] Failed to connect"
    """
    result = text
    for emoji, replacement in EMOJI_TO_TEXT.items():
        result = result.replace(emoji, replacement)
    return result


def _is_ci_environment() -> bool:
    """Detect if running in a CI environment (GitHub Actions, GitLab CI, etc).

    Returns:
        True if running in a CI environment, False otherwise
    """
    return (
        os.getenv("CI") == "true"
        or os.getenv("GITHUB_ACTIONS") == "true"
        or os.getenv("GITLAB_CI") == "true"
        or os.getenv("JENKINS_URL") is not None
        or os.getenv("CIRCLECI") == "true"
        or os.getenv("TRAVIS") == "true"
    )


def _is_github_actions() -> bool:
    """Detect if running in GitHub Actions specifically.

    Returns:
        True if running in GitHub Actions, False otherwise
    """
    return os.getenv("GITHUB_ACTIONS") == "true"


def _is_interactive_console() -> bool:
    """Detect if console is interactive (NOT Docker/K8s/daemon).

    Interactive consoles (developer terminals) may use emojis.
    Non-interactive consoles (Docker/K8s/daemons) get none.

    Checks:
    1. Output is a TTY (not a pipe/file/container stdout)
    2. TERM is not 'dumb' or unset
    3. LANG/LC_ALL environment variables for UTF-8

    Returns:
        True if interactive terminal that supports emojis, False otherwise
    """
    # CI environments are non-interactive
    if _is_ci_environment():
        return False

    # Check if output is a TTY (Docker/K8s stdout is NOT a TTY)
    if not _stream_is_tty(sys.stderr):
        return False  # Non-interactive (container, pipe, file)

    # Check TERM environment variable
    term = os.getenv("TERM", "")
    if term == "dumb" or not term:
        return False  # Non-interactive or basic terminal

    # Check for UTF-8 locale
    lang = os.getenv("LANG", "")
    lc_all = os.getenv("LC_ALL", "")
    locale = lc_all or lang

    return "UTF-8" in locale.upper() or "UTF8" in locale.upper()


# Map loguru level names (uppercase per loguru convention) to the
# attribute names on ScrubConfig.log_levels (lowercase per the spec).
_LEVEL_NAME_TO_GATE = {
    "TRACE": "trace",
    "DEBUG": "debug",
    "INFO": "info",
    "SUCCESS": "info",  # loguru's SUCCESS is INFO-grade
    "WARNING": "warn",
    "ERROR": "error",
    "CRITICAL": "error",  # critical maps to error gate
}


_LEVEL_ALIASES = {
    "WARN": "WARNING",
    "FATAL": "CRITICAL",
    "1": "ERROR",
    "2": "WARNING",
    "3": "INFO",
    "4": "DEBUG",
    "5": "TRACE",
}
_LEVEL_NAMES = frozenset({"TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"})
_DROPPED_MESSAGE = "log lines dropped because the log writer fell behind"


def parse_level(name: str | None) -> str | None:
    """Return the loguru level an operator's level name means, or None when it is blank.

    Takes any case and surrounding spaces, ``warn`` and ``fatal``, and ``1`` (ERROR)
    to ``5`` (TRACE), the names scalo-rs reads.

    Raises:
        ValueError: ``name`` is no level.
    """
    if name is None or not name.strip():
        return None
    # upper() turns some letters outside ASCII into ASCII ones, a dotless i into I for one.
    key = name.strip()
    if key.isascii():
        key = key.upper()
    level = _LEVEL_ALIASES.get(key, key)
    if level not in _LEVEL_NAMES:
        raise ValueError(f"unknown log level {name!r}: use trace, debug, info, warn, error, critical or 1-5")
    return level


def _scrub_level_enabled(level_name: str, log_levels) -> bool:
    """Return True if scrubbing is enabled for this loguru level."""
    attr = _LEVEL_NAME_TO_GATE.get(level_name.upper(), "info")
    return bool(getattr(log_levels, attr, True))


class _Fields(dict):
    """A record's keyword fields, as loguru's ``record["extra"]`` once the scrub filter has run.

    Its items are the scrubbed fields as JSON-native data, so every reader sees
    plain data and an enqueued record pickles whatever the caller passed. The
    text formats render it with the ``{extra:fields}`` and ``{extra:exception}``
    format specs.

    Attributes:
        exception_text: The record's traceback, formatted and scrubbed; empty when none was logged.
        message: The scrubbed message before text escaping, which the JSON line writes.
        scrubbed_by: Identity of the scrubber that produced it, so a second sink skips the work.
        spans: The :func:`span` blocks open where the record was logged, outermost first, as
            (name, scrubbed fields) pairs.
        audit: True when the caller bound an ``audit`` field, which the line's cap may have left out.
    """

    __slots__ = ("audit", "exception_text", "message", "scrubbed_by", "spans")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.exception_text = ""
        self.message: str | None = None
        self.scrubbed_by = 0
        self.spans: tuple[tuple[str, Any], ...] = ()
        self.audit = False

    def __format__(self, spec: str) -> str:
        if spec == "fields":
            return _render_fields(self)
        if spec == "exception":
            text = getattr(self, "exception_text", "")
            # A record starts at column 0, so a line break in an exception message must not.
            return "\n" + textwrap.indent(text.translate(_TRACEBACK_ESCAPES), " " * _TRACEBACK_INDENT) if text else ""
        return super().__format__(spec)


# A text line's message keeps tab, but any other control or line separator would forge a line or a terminal escape.
_TEXT_ESCAPES = control_escapes(keep="\t")
# A traceback spans lines, and a field value is already a JSON string on one line.
_TRACEBACK_ESCAPES = control_escapes(keep="\t\n")


class _WholeMessage(traceback.TracebackException):
    """Formats an exception's message and notes as one string, so a cut can't split a secret over a note's lines."""

    def format_exception_only(self, **kwargs: Any) -> Generator[str]:
        yield "".join(super().format_exception_only(**kwargs))


def _exception_parts(exc_type, value, tb) -> list[str]:
    """Format an exception as the stdlib prints it, a string for each frame or message, without the trailing newline."""
    formatted = traceback.TracebackException(exc_type or type(value), value, tb, compact=True)
    pending = [formatted]
    while pending:
        one = pending.pop()
        # The stdlib builds each chained exception and group member as the base class.
        one.__class__ = _WholeMessage
        pending.extend(filter(None, (one.__cause__, one.__context__, *(one.exceptions or ()))))
    parts = list(formatted.format())
    parts[-1] = parts[-1].rstrip("\n")
    return parts


def _render_field_value(value) -> str:
    """Render one field key or value for a text line, quoting it when it would not parse back."""
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    # A space, `=` or `"` would split the pair; a control or separator character would break the line.
    if not text or not text.isprintable() or any(char in ' ="' for char in text):
        return escape_surrogates(json.dumps(text, ensure_ascii=False)).translate(_TEXT_ESCAPES)
    return text


def _render_fields(fields: dict) -> str:
    """Render fields as `` key=value`` pairs, each with a leading space; empty renders nothing."""
    return "".join(f" {_render_field_value(key)}={_render_field_value(value)}" for key, value in fields.items())


def _utc_rfc3339(moment) -> str:
    """Format an aware datetime as RFC 3339 UTC with microseconds and a ``Z`` suffix."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


# A field is never cut below this many bytes.
_MIN_CUT_BYTES = 64


def _cut_fields(fields: dict[str, Any], over: int) -> None:
    """Take ``over`` bytes out of ``fields``, from the longest top-level string first, the earlier of two equals."""
    lengths = {key: written_length(value) for key, value in fields.items() if isinstance(value, str)}
    while over > 0 and lengths:
        key = max(lengths, key=lengths.__getitem__)
        length = lengths.pop(key)
        if length <= _MIN_CUT_BYTES:
            return
        fields[key] = cut_written(fields[key], max(length - over, _MIN_CUT_BYTES))
        over -= length - written_length(fields[key])


def _message_field(taken: Mapping[str, Any]) -> str:
    """Return the name a caller's own ``message`` field is written under, beside the line's message."""
    names = itertools.chain(["message_field"], (f"message_field_{number}" for number in itertools.count(2)))
    return next(name for name in names if name not in taken)


def _json_line(record, root: Mapping[str, str], limit: int | None = None) -> str:
    """Render one record as scalo-rs's JSON log line, followed by a newline.

    Keys, in order: ``timestamp``, ``level`` (tracing's names), ``fields`` (the
    message, the record's fields, then ``exception`` when a traceback was
    logged), ``target``, ``filename``, ``line_number``, ``span`` and ``spans``
    inside a :func:`span`, then ``root``: ``service``, ``version`` and the pod keys.
    tests/fixtures/json_log_line_parity.json pins it against scalo-rs.

    A field the caller named ``message`` is written as ``message_field``. A line over ``limit``
    bytes has its longest strings in ``fields`` cut and ``fields.truncated`` set. It stays over
    when every string is down to 64 bytes.
    """
    extra = record["extra"]
    message = getattr(extra, "message", None)
    fields = {"message": record["message"] if message is None else message}
    fields.update((_message_field(extra) if key == "message" else key, value) for key, value in extra.items())
    exception_text = getattr(extra, "exception_text", "")
    if exception_text:
        fields["exception"] = exception_text
    if "truncated" in fields:
        # It ends the fields, as in scalo-rs.
        fields["truncated"] = fields.pop("truncated")
    entry: dict[str, Any] = {
        "timestamp": _utc_rfc3339(record["time"]),
        "level": tracing_level(record["level"].no),
        "fields": fields,
        "target": record["name"],
        "filename": record["file"].path,
        "line_number": record["line"],
    }
    spans = [{**span_fields, "name": name} for name, span_fields in getattr(extra, "spans", ())]
    if spans:
        entry["span"] = spans[-1]
        entry["spans"] = spans
    entry.update(root)
    line = json_text(entry) + "\n"
    if limit is not None and utf8_length(line) > limit:
        fields["truncated"] = True
        _cut_fields(fields, utf8_length(json_text(entry)) + 1 - limit)
        line = json_text(entry) + "\n"
    return line


def _reserved_bytes(root: Mapping[str, str]) -> int:
    """Return the bytes of a JSON line that hold no logged text, its module and file name aside."""
    entry = {
        "timestamp": "2026-01-01T00:00:00.000000Z",
        "level": "ERROR",
        "fields": {"message": "", "exception": "", "truncated": True},
        "target": "",
        "filename": "",
        "line_number": 1_000_000,
        "span": {},
        "spans": [],
        **root,
    }
    return utf8_length(json_text(entry)) + 1


# A text line's time, level, function and line number, with a 24-bit colour code around each.
_TEXT_RESERVED_BYTES = 320
# The spaces before each line of a traceback in a text line.
_TRACEBACK_INDENT = 4

_SERVICE_ACCOUNT_NAMESPACE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"


def _pod_fields() -> dict[str, str]:
    """Return the pod keys scalo-rs's runtime context adds to a JSON line, those with a value, in its order."""
    from ..config.config import detect_environment

    pod_name = os.environ.get("POD_NAME")
    if pod_name is None and detect_environment() != "bare_metal":
        pod_name = os.environ.get("HOSTNAME")
    namespace = os.environ.get("POD_NAMESPACE")
    if namespace is None:
        with contextlib.suppress(OSError):
            namespace = Path(_SERVICE_ACCOUNT_NAMESPACE).read_text("utf-8").strip()
    found = (("pod_name", pod_name), ("namespace", namespace), ("node_name", os.environ.get("NODE_NAME")))
    return {key: value for key, value in found if value is not None}


_DEFAULT_MAX_BYTES = WriterConfig().max_line_bytes

# The scrubber and cap setup() resolved last, so span() hides what the sinks hide.
_span_scrubber: _Scrubber | None = None
_span_max_bytes = _DEFAULT_MAX_BYTES


_LOG_SPANS: ContextVar[tuple[tuple[str, dict[str, Any]], ...]] = ContextVar("scalo_log_spans", default=())


@contextlib.contextmanager
def span(name: str, **fields: Any) -> Generator[None]:
    """Run the block inside a named span, as scalo-rs's tracing spans do.

    A JSON line logged inside it carries ``span`` (the innermost span's fields
    and name) and ``spans`` (every open span, outermost first), scrubbed as
    record fields are. With the ``metrics`` or ``opentelemetry`` extra it also opens an
    OpenTelemetry span of that name, the fields as attributes, both scrubbed
    the same way. An exception leaving the block sets the span's status and
    is recorded on it, its message and traceback scrubbed.

    Args:
        name: The span's name.
        **fields: Fields every line inside the span carries.
    """
    token = _LOG_SPANS.set((*_LOG_SPANS.get(), (name, dict(fields))))
    try:
        with _otel_span(name, fields):
            yield
    finally:
        _LOG_SPANS.reset(token)


def _otel_span(name: str, fields: Mapping[str, Any]) -> contextlib.AbstractContextManager[Any]:
    """Return the OpenTelemetry span for :func:`span`, or a no-op without the OpenTelemetry packages."""
    try:
        from opentelemetry import trace
    except ImportError:
        return contextlib.nullcontext()
    attributes: dict[str, Any]
    try:
        scrubber = _current_scrubber()
        scrub, probe = _cut_scrubs(scrubber)
        capped = cap_record(_span_max_bytes, scrub, probe=probe, message="", fields=fields)
        _count_elided(scrubber, capped)
        scrubbed = _scrubbed_fields(scrubber, capped.fields, names_only=False)
        attributes = {
            key: value if isinstance(value, str | bool | int | float) else json.dumps(value, default=str)
            for key, value in (scrubbed if isinstance(scrubbed, dict) else {}).items()
        }
        truncated = capped.truncated
    except Exception as exc:
        attributes = {"fields": f"<not recorded: {type(exc).__name__} while scrubbing them>"}
        truncated = False
    name, name_cut = _scrubbed_for_span(lambda: [name])
    if truncated or name_cut:
        attributes["truncated"] = True
    return _scrubbed_otel_span(trace.get_tracer("scalo"), name, attributes)


def _scrubs_as_layered(scrubber: _Scrubber) -> TypeGuard[LayeredScrubber]:
    """Return whether ``scrubber`` is a :class:`LayeredScrubber` with nothing overriding its ``scrub``."""
    return isinstance(scrubber, LayeredScrubber) and getattr(scrubber.scrub, "__func__", None) is LayeredScrubber.scrub


def _cut_scrubs(scrubber: _Scrubber) -> tuple[Callable[[str], str], Callable[[str], str]]:
    """Return the scrubs for the text before a cut and past it, which count no match that isn't logged or counts again."""
    if _scrubs_as_layered(scrubber):
        return scrubber._scrub_before_cut, scrubber._scrub_uncounted
    # A scrub() of the caller's own can mask more.
    return scrubber.scrub, scrubber.scrub


def _count_elided(scrubber: _Scrubber, capped: CappedRecord) -> None:
    """Count the containers the cap elided, which the scrubber counts when it elides them itself."""
    if capped.containers_elided and isinstance(scrubber, LayeredScrubber):
        scrubber._metrics.inc_dropped("max_strings", capped.containers_elided)


def _current_scrubber() -> _Scrubber:
    """Return the scrubber ``setup()`` resolved last, or the default one before any setup."""
    global _span_scrubber
    if _span_scrubber is None:
        _span_scrubber = resolve_scrubber()
    return _span_scrubber


def scrub_as_logged(text: str) -> str:
    """Return ``text`` as the scrubber ``setup()`` resolved leaves it, or unchanged before any setup."""
    return text if _span_scrubber is None else _span_scrubber.scrub(text)


def _scrubbed_fields(scrubber: _Scrubber, fields: Mapping[Any, Any], *, names_only: bool) -> Any:
    """Return ``fields`` as scrubbed JSON-native data, a credential name's value masked even with ``names_only``."""
    if isinstance(scrubber, ValueScrubber):
        return scrubber.scrub_value(
            fields, names_only=names_only, max_depth=MAX_FIELD_DEPTH, max_strings=MAX_FIELD_STRINGS
        )
    names = credential_scrubber(credential_terms(), ("field",))
    masked, _report = names.scrub_value(fields, default=str, max_depth=MAX_FIELD_DEPTH, max_strings=MAX_FIELD_STRINGS)
    return masked if names_only else scrub_strings(masked, scrubber.scrub)


@contextlib.contextmanager
def _scrubbed_otel_span(tracer: Any, name: str, attributes: Mapping[str, Any]) -> Generator[None]:
    """Run the block in an OpenTelemetry span that records an escaping exception scrubbed."""
    from opentelemetry.trace import Status, StatusCode

    # OpenTelemetry's own recording writes the exception's text and traceback as they are.
    with tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield
        except Exception as exc:
            if current.is_recording():
                # ruff reports exc as undefined in a lambda, though both run before the except block unbinds it.
                message, message_cut = _scrubbed_for_span(lambda: [str(exc)])  # noqa: F821
                stacktrace, stacktrace_cut = _scrubbed_for_span(
                    lambda: _exception_parts(type(exc), exc, exc.__traceback__)  # noqa: F821
                )
                recorded = {"exception.message": message, "exception.stacktrace": stacktrace}
                if message_cut or stacktrace_cut:
                    recorded["truncated"] = True
                current.record_exception(exc, attributes=recorded)
                current.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}: {message}"))
            raise


def _scrubbed_for_span(render: Callable[[], list[str]]) -> tuple[str, bool]:
    """Return the text ``render()`` gives in parts, capped and scrubbed as the logger does it, and whether it was cut.

    The text is a placeholder on a failure.
    """
    try:
        scrubber = _current_scrubber()
        scrub, probe = _cut_scrubs(scrubber)
        capped = cap_record(_span_max_bytes, scrub, probe=probe, message="", exception=render(), fields={})
        return escape_surrogates(scrubber.scrub(capped.exception)), capped.truncated
    except Exception as exc:
        return f"<not recorded: {type(exc).__name__} while scrubbing it>", False


def _fixed_format(template: str) -> Callable[[Mapping[str, object]], str]:
    """Return a loguru format callable for ``template``.

    loguru appends its own ``{exception}``, rendered from the live exception and
    never scrubbed, to a format given as a string, and appends nothing to a
    callable, so every scalo sink formats through one.
    """

    def format_record(_record: Mapping[str, object]) -> str:
        return template

    return format_record


def _json_writer(stream, root: Mapping[str, str], config: WriterConfig, **kwargs: Any) -> LogWriter:
    """Return a :class:`LogWriter` for scalo-rs's JSON lines.

    The filter has already formatted and scrubbed the traceback onto the
    record's fields, so the handler's own format text is empty and unused.
    """
    root = dict(root)

    def report(dropped: Mapping[str, int]) -> str:
        entry = {
            "timestamp": _utc_rfc3339(datetime.now(UTC)),
            "level": "WARN",
            "fields": {"message": _DROPPED_MESSAGE, "dropped": dict(dropped)},
            "target": "scalo.logger",
        }
        entry.update(root)
        return json.dumps(entry, separators=(",", ":")) + "\n"

    return LogWriter(
        stream,
        config,
        render=lambda message, limit: _json_line(message.record, root, limit),
        report=report,
        **kwargs,
    )


def _writer_counters(metrics) -> dict[str, Any]:
    """Return the writer's ``log_lines_dropped_total`` and ``log_write_errors_total`` handles, or None each."""
    if metrics is None:
        return {"dropped_counter": None, "write_error_counter": None}
    try:
        return {
            "dropped_counter": metrics.counter(
                "log_lines_dropped_total", "Log lines dropped on a full log queue", labels=["level"]
            ),
            "write_error_counter": metrics.counter("log_write_errors_total", "Log writes the stream failed"),
        }
    except Exception:  # A metrics backend fault never stops logging.
        return {"dropped_counter": None, "write_error_counter": None}


def _cut_text_line(message, limit: int) -> str:
    """Return a formatted text line in at most ``limit`` bytes, its message cut first so the traceback stays."""
    line, text = escape_surrogates(str(message)), escape_surrogates(message.record["message"])
    over = utf8_length(line) - limit
    if over > 0:
        room = max(utf8_length(text) - over, _MIN_CUT_BYTES)
        line = line.replace(text, cut_line(text, room + 1).removesuffix("\n"), 1)
    return cut_line(line, limit)


def _text_writer(stream, config: WriterConfig, **kwargs: Any) -> LogWriter:
    """Return a :class:`LogWriter` for the loguru-formatted text lines."""

    def report(dropped: Mapping[str, int]) -> str:
        counts = ", ".join(f"{level}={count}" for level, count in dropped.items())
        now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        return f"{now} | WARNING  | scalo.logger - {_DROPPED_MESSAGE}: {counts}\n"

    return LogWriter(
        stream,
        config,
        render=_cut_text_line,
        report=report,
        **kwargs,
    )


def _add_emoji_to_record(
    use_emojis: bool,
    convert_to_text: bool = False,
    mask_sensitive: bool = True,
    masking_level: str = "simple",
    rate_limit_filter: ThrottleFilter | None = None,
    scrubber: _Scrubber | None = None,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    reserved: int = 0,
    indent: int = 0,
):
    """Create a filter function that adds emojis or converts them to text.

    Args:
        use_emojis: Whether to add emojis to log records
        convert_to_text: Convert emojis to ASCII text (for machine-readable logs)
        mask_sensitive: With no ``scrubber``, False builds one that scrubs no text.
        masking_level: With no ``scrubber``, the legacy selector ``setup()`` maps
            to a :class:`ScrubConfig`: ``"simple"`` leaves PII out.
        rate_limit_filter: The log throttle, shared by every sink, or None for none.
        scrubber: The :class:`Scrubber` to run. Its ``config.log_levels``, when it
            has one, says which levels have their text scrubbed.
        max_bytes: The most text of one record to keep. See :mod:`scalo.logger.record_cap`.
        reserved: The part of ``max_bytes`` the line's own keys, values and colour codes take.
        indent: The bytes the line puts before each line of the traceback.

    Returns:
        Filter function for loguru
    """
    if scrubber is None:
        scrubber = resolve_scrubber(mask_sensitive=mask_sensitive, masking_level=masking_level)
    log_levels = getattr(getattr(scrubber, "config", None), "log_levels", None)
    before_cut, past_cut = _cut_scrubs(scrubber)
    # Either method of a caller's own can mask more or less, and except_fields leaves some fields as they are.
    scans_all_text = (
        _scrubs_as_layered(scrubber)
        and getattr(scrubber.scrub_value, "__func__", None) is LayeredScrubber.scrub_value
        and not scrubber.config.except_fields
    )

    def _gated(level_name: str) -> bool:
        """Return True when text at this level is scrubbed."""
        return log_levels is None or _scrub_level_enabled(level_name, log_levels)

    def _scrub_str(text: str, level_name: str) -> str:
        """Scrub one string, or return it as it is at a level the gate leaves off."""
        return scrubber.scrub(text) if _gated(level_name) else text

    def _scrub_fields(extra: Mapping[Any, Any], level_name: str) -> Any:
        """Return the record's fields as scrubbed JSON-native data, a credential name's value masked at every level."""
        return _scrubbed_fields(scrubber, extra, names_only=not _gated(level_name))

    def _scrub_together(message: str, extra: Mapping[Any, Any], level_name: str) -> tuple[str, dict[Any, Any]] | None:
        """Scrub the message among the fields, so a ``type`` that says card masks its number.

        None leaves the message and the fields to be scrubbed separately.
        """
        # Under observe_only the fields' scan leaves text uncounted.
        observed = getattr(getattr(scrubber, "config", None), "observe_only", False)
        if not isinstance(scrubber, ValueScrubber) or not _gated(level_name) or observed:
            return None
        # No credential name or type matches a blank key.
        key = " "
        while key in extra:
            key += " "
        try:
            text = message if scans_all_text else before_cut(message)
            scrubbed = _scrub_fields({key: escape_surrogates(text), **extra}, level_name)
            # Fields with names that mask alike are withheld whole, the message with them.
            text = scrubbed.pop(key)
        except Exception:
            return None
        return (text, scrubbed) if isinstance(text, str) else None

    def _scrub_exception_chain(exc: BaseException | None, level_name: str) -> bool:
        """Scrub the string args of ``exc``, its causes, contexts and group members, in place.

        Together they keep ``max_bytes`` of text, as the record does. Returns True when one was cut.
        """
        room = max_bytes
        cutter = Cutter(before_cut, past_cut)
        cut = False

        def scrub_arg(arg: Any) -> Any:
            nonlocal room, cut
            if not isinstance(arg, str) or not _gated(level_name):
                return arg
            if room <= 0:
                cut = True
                return ELIDED
            size = written_size(arg, room)
            if size > room:
                # Half, which leaves the error that caused this one some of its text.
                size = room // 2
                arg = cutter.cut(arg, size)
                cut = True
            # A quoted argument and its comma.
            room -= size + 4
            return scrubber.scrub(arg)

        seen: set[int] = set()
        pending = [exc]
        while pending:
            current = pending.pop()
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            # A type with read-only args keeps them; the rendered traceback is scrubbed regardless.
            with contextlib.suppress(AttributeError, TypeError):
                current.args = tuple(scrub_arg(arg) for arg in current.args)
            pending.extend((current.__cause__, current.__context__))
            if isinstance(current, BaseExceptionGroup):
                pending.extend(current.exceptions)
        return cut

    def _traceback_parts(exception, level_name: str) -> tuple[list[str], bool]:
        """Return the record's traceback a part at a time, or a placeholder if that fails, and whether text was cut."""
        if exception is None:
            return [], False
        try:
            cut = _scrub_exception_chain(exception.value, level_name)
            return _exception_parts(*exception), cut
        except Exception as exc:
            return [f"<traceback not logged: {type(exc).__name__} while rendering it>"], False

    def _capped(record, level_name: str) -> CappedRecord:
        """Return the record's text cut to ``max_bytes``, or whole at a level the gate leaves off."""
        parts, cut = _traceback_parts(record["exception"], level_name)
        extra, spans = record["extra"], _LOG_SPANS.get()
        if not _gated(level_name):
            return CappedRecord(record["message"], "".join(parts), extra, spans, truncated=False)
        try:
            source = written_length(record["name"] or "") + written_length(record["file"].path) if reserved else 0
            capped = cap_record(
                max_bytes,
                before_cut,
                probe=past_cut,
                message=record["message"],
                exception=parts,
                fields=extra,
                spans=spans,
                reserved=reserved + source,
                indent=indent,
            )
            _count_elided(scrubber, capped)
            return replace(capped, truncated=capped.truncated or cut)
        except Exception as exc:
            error = type(exc).__name__
            return CappedRecord(
                message=record["message"] if written_size(record["message"], max_bytes) <= max_bytes else ELIDED,
                exception=f"<traceback not logged: {error} while rendering it>" if parts else "",
                fields={"<fields not logged>": error},
                spans=(("<spans not logged>", {"error": error}),) if spans else (),
                truncated=True,
            )

    # Every sink setup() adds shares one scrubber, so the first sink's filter does the work for all.
    scrubbed_by = id(scrubber)

    def _scrub_record(record) -> None:
        """Scrub the message, traceback and fields, swapping ``extra`` for a :class:`_Fields`.

        Key-based redaction runs whatever the backend and log-level gate; value
        scrubbing follows the gate. A part that cannot be scrubbed is replaced
        by a placeholder, because a filter that raises makes loguru print the
        raw record to stderr.
        """
        extra = record["extra"]
        if isinstance(extra, _Fields) and getattr(extra, "scrubbed_by", 0) == scrubbed_by:
            return

        level_name = record["level"].name
        capped = _capped(record, level_name)
        together = _scrub_together(capped.message, capped.fields, level_name)
        try:
            record["message"] = _scrub_str(capped.message, level_name) if together is None else together[0]
        except Exception as exc:
            record["message"] = f"<message not logged: {type(exc).__name__} while scrubbing it>"

        fields = _Fields()
        fields.message = record["message"]
        fields.audit = "audit" in extra
        record["message"] = record["message"].translate(_TEXT_ESCAPES)
        try:
            fields.exception_text = _scrub_str(capped.exception, level_name)
        except Exception as exc:
            fields.exception_text = f"<traceback not logged: {type(exc).__name__} while rendering it>"
        try:
            fields.update(_scrub_fields(capped.fields, level_name) if together is None else together[1])
        except Exception as exc:
            fields.clear()
            fields["<fields not logged>"] = type(exc).__name__
        # The span stack is the caller's context, gone by the time an enqueued sink writes.
        try:
            fields.spans = tuple(
                (_scrub_str(name, level_name), _scrub_fields(span_fields, level_name))
                for name, span_fields in capped.spans
            )
        except Exception as exc:
            fields.spans = (("<spans not logged>", {"error": type(exc).__name__}),)
        if capped.truncated:
            fields["truncated"] = True
        fields.scrubbed_by = scrubbed_by
        record["extra"] = fields

    def filter_func(record):
        """Scrub the record, then add emoji to it or convert emojis to text."""
        # Throttling keys on the message and fields as the caller wrote them.
        if rate_limit_filter is not None and not rate_limit_filter(record):
            return False

        _scrub_record(record)

        # Then handle emojis
        if use_emojis:
            emoji = LOG_LEVEL_EMOJIS.get(record["level"].name, "")
            if emoji:
                record["message"] = f"{emoji} {record['message']}"
        elif convert_to_text:
            # Convert any emojis in message to ASCII text
            record["message"] = emojis_to_text(record["message"])
        return True

    return filter_func


def _github_actions_sink(message):
    """Sink that outputs GitHub Actions workflow commands for log messages.

    Maps log levels to GitHub Actions commands:
    - DEBUG -> ::debug::
    - INFO/SUCCESS -> plain output
    - WARNING -> ::warning::
    - ERROR/CRITICAL -> ::error::

    A command's data and properties are percent-encoded, so a traceback stays
    one command. Plain output the runner would read as a command, ``::name::`` at
    the start of a line or ``##[name]`` anywhere, is wrapped in ``::stop-commands::``.

    See: https://docs.github.com/en/actions/writing-workflows/choosing-what-your-workflow-does/workflow-commands-for-github-actions
    """
    record = message.record
    level = record["level"].name
    text = str(message).strip()
    data = _command_value(text)

    if level == "DEBUG":
        print(f"::debug::{data}", file=sys.stderr)
    elif level == "WARNING":
        print(f"::warning::{data}", file=sys.stderr)
    elif level in ("ERROR", "CRITICAL"):
        properties = ""
        if record.get("file"):
            properties = f" file={_command_value(record['file'].path, property_value=True)}"
            if record.get("line"):
                properties += f",line={record['line']}"
        print(f"::error{properties}::{data}", file=sys.stderr)
    elif "##[" in text or any(line.strip().startswith("::") for line in text.splitlines()):
        token = secrets.token_hex(16)
        print(f"::stop-commands::{token}\n{text}\n::{token}::", file=sys.stderr)
    else:
        print(text, file=sys.stderr)


def _command_value(text: str, *, property_value: bool = False) -> str:
    """Percent-encode ``text`` as GitHub Actions encodes a workflow command's data, or a property value."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if property_value:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


def _get_log_format(
    is_file: bool, color_scheme: str = "solarized", ci_mode: bool = False
) -> Callable[[Mapping[str, object]], str]:
    """Get the loguru format for a text sink.

    Every format ends with the record's keyword fields as `` key=value`` pairs,
    then its scrubbed traceback on the following lines. The record must have
    passed :func:`_add_emoji_to_record`, which supplies both through the
    ``{extra:fields}`` and ``{extra:exception}`` format specs.

    Args:
        is_file: True for a log file (no colour, no emojis), False for the console
        color_scheme: Color scheme to use ("solarized" or "loguru")
        ci_mode: True to use CI-compatible format (no colors, simple prefix)

    Returns:
        Format callable for loguru
    """
    tail = "{extra:fields}{extra:exception}\n"

    # A log file takes no colour codes.
    if is_file:
        return _fixed_format(
            "{time:YYYY-MM-DDTHH:mm:ss.SSS[Z]!UTC} [{level: <8}] {name}:{function}:{line} - {message}" + tail
        )

    # CI mode: Simple format without ANSI colors for GitHub Actions/GitLab CI
    # Uses prefix format that integrates with CI log parsing
    if ci_mode:
        return _fixed_format("[{level: <8}] {name}:{function}:{line} - {message}" + tail)

    # Console logging with colors
    if color_scheme == "solarized":
        return _fixed_format(
            f"<fg {SOLARIZED['green']}>{{time:YYYY-MM-DDTHH:mm:ss.SSS[Z]!UTC}}</fg {SOLARIZED['green']}> | "
            f"<level>{{level: <8}}</level> | "
            f"<fg {SOLARIZED['cyan']}>{{name}}</fg {SOLARIZED['cyan']}>:"
            f"<fg {SOLARIZED['cyan']}>{{function}}</fg {SOLARIZED['cyan']}>:"
            f"<fg {SOLARIZED['cyan']}>{{line}}</fg {SOLARIZED['cyan']}> - "
            f"<level>{{message}}</level>" + tail
        )
    return _fixed_format(
        "<green>{time:YYYY-MM-DDTHH:mm:ss.SSS[Z]!UTC}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
        "<level>{message}</level>" + tail
    )


# AWS SDK and HTTP client loggers. At DEBUG botocore writes request params and
# response bodies, a Secrets Manager SecretString included; at INFO httpx writes
# every request URL whole, so a presigned URL's signature goes out with it.
_CAPPED_LIBRARY_LOGGERS = ("boto3", "botocore", "s3transfer", "urllib3", "httpx", "httpcore", "httpx2", "httpcore2")


def _cap_library_loggers() -> None:
    """Raise each capped library logger to WARNING; never lower one."""
    for name in _CAPPED_LIBRARY_LOGGERS:
        library_logger = logging.getLogger(name)
        if library_logger.level < logging.WARNING:
            library_logger.setLevel(logging.WARNING)


# Loggers that attach a handler of their own, which writes each record unscrubbed; uvicorn's also stop propagating.
_SELF_HANDLING_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

# Attributes every LogRecord carries; anything else on a record came from the caller's ``extra=``.
_STANDARD_RECORD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}

# uvicorn's ``color_message`` repeats the message with ANSI escapes and its ``%`` arguments unformatted.
_DROPPED_RECORD_ATTRS = _STANDARD_RECORD_ATTRS | {"color_message"}


class _InterceptHandler(logging.Handler):
    """Stdlib logging handler that re-emits each record through loguru.

    The record keeps its level, call site, traceback and ``extra=`` fields, so
    it reaches the same sinks, format and scrubbing as a direct loguru call.
    """

    def emit(self, record: logging.LogRecord) -> None:
        """Re-emit ``record`` through loguru."""
        try:
            try:
                level = logger.level(record.levelname).name
            except ValueError:
                level = record.levelno

            # Step out of the logging package so the reported call site is the caller's.
            frame, depth = inspect.currentframe(), 0
            while frame is not None:
                filename = frame.f_code.co_filename
                is_frozen_import = "importlib" in filename and "_bootstrap" in filename
                if depth > 0 and filename != logging.__file__ and not is_frozen_import:
                    break
                frame = frame.f_back
                depth += 1

            origin = logger
            if frame is None or frame.f_code.co_filename != record.pathname:
                # Handled after the call that logged it returned, so its own call site isn't on the stack.
                origin = logger.patch(lambda out: _restore_call_site(out, record))

            message = record.getMessage()
            if record.stack_info:
                message = f"{message}\n{record.stack_info}"
            has_exception = bool(record.exc_info) and record.exc_info[0] is not None
            fields = {key: value for key, value in record.__dict__.items() if key not in _DROPPED_RECORD_ATTRS}
            origin.bind(**fields).opt(depth=depth, exception=record.exc_info if has_exception else None).log(
                level, message
            )
        except Exception:
            self.handleError(record)


def _restore_call_site(out, record: logging.LogRecord) -> None:
    """Give the loguru record ``out`` the logger name and call site of the stdlib ``record``."""
    file = type(out["file"])(record.filename, record.pathname)
    out.update(name=record.name, function=record.funcName, line=record.lineno, module=record.module, file=file)


def _route_stdlib_logging(enabled: bool, level) -> None:
    """Make the root logger's only handler an :class:`_InterceptHandler`, or remove it.

    Replacing the root handlers, and emptying the self-handling loggers, keeps
    each record from being written twice: once by a stdlib handler, once by loguru.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        if enabled or isinstance(handler, _InterceptHandler):
            root.removeHandler(handler)
    if not enabled:
        return

    root.addHandler(_InterceptHandler())
    if isinstance(level, int):
        root.setLevel(level)
    else:
        try:
            root.setLevel(logger.level(str(level).upper()).no)
        except ValueError:
            root.setLevel(logging.NOTSET)
    for name in _SELF_HANDLING_LOGGERS:
        library_logger = logging.getLogger(name)
        library_logger.handlers.clear()
        library_logger.propagate = True


# LOG_FORMAT values: ``pretty`` and ``human`` match scalo-rs's parser, ``console`` is scalo-py only.
_LOG_FORMATS = {
    "": "auto",
    "auto": "auto",
    "json": "json",
    "text": "text",
    "console": "text",
    "pretty": "text",
    "human": "text",
}


def _stream_is_tty(stream) -> bool:
    """Return True if ``stream`` reports itself as a terminal."""
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except ValueError:
        # A closed stream raises rather than answering.
        return False


def _format_candidates(log_format, config) -> tuple:
    """Return the format selectors in precedence order: caller, ``LOG_FORMAT``, config."""
    return (log_format, os.environ.get("LOG_FORMAT"), config.get("format"))


def _resolve_console_format(log_format, config, *, is_tty: bool, ci_mode: bool) -> str:
    """Resolve the console sink format to ``"json"`` or ``"text"``.

    The first concrete selector wins: caller, then ``LOG_FORMAT``, then config.
    ``auto``, blank and unrecognised selectors defer to the next one. With none
    concrete, a set ``OTEL_EXPORTER_OTLP_ENDPOINT`` gives json, a CI run gives
    text, and otherwise a TTY gets text and anything else json.

    Args:
        log_format: Caller-resolved selector, or None.
        config: Logging config dict; its ``format`` key is read.
        is_tty: Whether the console stream is a terminal.
        ci_mode: Whether CI output mode is active.

    Returns:
        ``"json"`` or ``"text"``.
    """
    for candidate in _format_candidates(log_format, config):
        resolved = _LOG_FORMATS.get(str(candidate or "").strip().lower())
        if resolved in ("json", "text"):
            return resolved
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return "json"
    if ci_mode:
        return "text"
    return "text" if is_tty else "json"


def _unrecognised_format(log_format, config) -> str | None:
    """Return the first unrecognised format selector consulted before a concrete one won, if any."""
    for candidate in _format_candidates(log_format, config):
        resolved = _LOG_FORMATS.get(str(candidate or "").strip().lower())
        if resolved is None:
            return candidate
        if resolved != "auto":
            return None
    return None


def _resolve_throttle(throttle: ThrottleConfig | None, rate_limit_sec: float | None) -> ThrottleConfig:
    """Return ``throttle``, else the token bucket nearest ``rate_limit_sec``'s window, else ``LOG_THROTTLE_*``."""
    if throttle is not None:
        return throttle
    if rate_limit_sec is not None:
        if rate_limit_sec > 0:
            return ThrottleConfig(enabled=True, burst=1.0, rate=1.0 / rate_limit_sec)
        return ThrottleConfig()
    return ThrottleConfig.from_env()


_rate_limit_sec_warned = False


def _warn_rate_limit_sec() -> None:
    """Log, once a process, that ``setup(rate_limit_sec=)`` is deprecated."""
    global _rate_limit_sec_warned
    if _rate_limit_sec_warned:
        return
    _rate_limit_sec_warned = True
    logger.warning(
        "setup(rate_limit_sec=) is deprecated and goes in the next release: "
        "pass throttle=ThrottleConfig(...) or set LOG_THROTTLE_ENABLED, LOG_THROTTLE_BURST and LOG_THROTTLE_RATE"
    )


def setup(
    settings=None,
    color_scheme="solarized",
    use_emojis=None,
    allow_all_emojis=False,  # noqa: V107 -- a caller that still passes it keeps working
    mask_sensitive=None,
    masking_level=None,
    rate_limit_sec=None,
    rate_limit_similar=False,
    ci_mode=None,
    scrubber=None,
    scrub_config=None,
    metrics=None,
    level=None,
    log_format=None,
    otel_tracing=True,
    service_name=None,
    intercept_stdlib=None,
    throttle=None,
    service_version=None,
    plugins=None,
):
    """Set up standard logging with RFC 3339 compliance and CHARS-POLICY.md enforcement.

    Args:
        settings: Optional settings dict (deprecated, use config instead)
        color_scheme: Color scheme to use - "solarized" (default) or "loguru"
        use_emojis: Emoji policy:
            - None (default): Auto-detect terminal Unicode support, use CHARS-POLICY approved emojis
            - True: Force permitted emojis on (CHARS-POLICY.md approved only)
            - False: Add no emojis
        allow_all_emojis: Does nothing.
        mask_sensitive: Mask sensitive data in logs (default: True)
            - None (default): masking on; ``logging.mask_sensitive_data`` does not reach ``setup()``
            - True: Enable masking of passwords, tokens, API keys, etc.
            - False: Disable masking (NOT recommended for production)
        masking_level: legacy selector mapped to a ``ScrubConfig``
            - None (default): the scrub defaults, every layer on. ``logging.masking_level`` does not reach ``setup()``
            - "simple": secrets and credential names, no PII
            - "advanced": every layer, as the defaults
            - "advanced-ner": deprecated, warns and acts as ``"advanced"``
        rate_limit_sec: Deprecated, use ``throttle``. Logs one warning a
            process and goes in the next release.
            - None (default): ``throttle``, then ``LOG_THROTTLE_*``, decide
            - 0: no throttle
            - N: ``ThrottleConfig(enabled=True, burst=1, rate=1 / N)``, one
              line a signature every N seconds
        rate_limit_similar: Match throttle signatures on the message with its
            numbers, UUIDs, timestamps and IPs as placeholders
            - False (default): the message as written
            - True: "Failed order 1234" and "Failed order 5678" share a bucket
        ci_mode: CI mode for GitHub Actions / GitLab CI compatible output
            - None (default): Auto-detect from environment (GITHUB_ACTIONS, CI, etc.)
            - True: Force CI mode - use workflow commands (::error::, ::warning::, etc.)
            - False: Force normal mode - standard console output
        scrubber: A ready-built :class:`Scrubber`; outranks every other scrub
            argument and config key.
        scrub_config: A :class:`ScrubConfig` to build the scrubber from;
            outranks ``mask_sensitive``, ``masking_level`` and config.
        metrics: Optional ``MetricsManager`` for the scrub layers.
            - None (default): scrub metrics stay no-op
            - A manager: the scrub layers emit the metrics named in the
              parity manifest (matches, redactions, errors, skipped,
              duration, pattern version)

            The scrub config carries ``metrics_enabled`` and
            ``metrics_type_cardinality_cap``, which apply to a manager given here::

                from scalo.metrics import create_metrics
                metrics = create_metrics("my-app")
                logger.setup(metrics=metrics)
        level: Explicit log level, already resolved by the caller.
            ``get_logging_config()`` reads the module-level ``settings``, which
            knows nothing of ``--log-level`` or ``--verbose``. ``ServiceApp``
            passes the level it resolved from those flags and the config here.
        log_format: Format selector resolved by the caller: "json", "text"
            (aliases "console", "pretty", "human") or "auto". Same reasoning
            as ``level``. "auto" or None defers to ``LOG_FORMAT``, then to
            ``logging.format``; with none concrete, the console logs JSON
            when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, text in CI, text on
            a TTY and JSON otherwise. An unrecognised value is treated as
            "auto" and reported with a warning once the sinks are up.
        otel_tracing: Compose OTLP span export in (default True), so the
            spans the app opens are exported, as scalo-rs does at its logger
            setup. Set False for a context that must not start an exporter
            thread. Switching it off in config
            (``otel_tracing.enabled: false`` or a blank endpoint) is the normal
            way to opt out; this argument is for callers that cannot reach it.
        service_name: ``service.name`` for the span resource, and ``service`` on
            each JSON line. Without it a JSON line has no ``service``, and the
            spans take ``OTEL_SERVICE_NAME`` or ``otel_tracing.service_name``.
        service_version: ``version`` on each JSON line, unset when None.
        intercept_stdlib: Route stdlib ``logging`` records through these sinks.
            - None (default): Read from config (``logging.intercept_stdlib``,
              default True)
            - True: The root logger's handlers are replaced by one that
              re-emits through loguru, the root level follows ``level``, and
              the ``uvicorn`` loggers lose their own handlers and propagate.
              Each stdlib record then gets the same format, ``extra=`` fields
              and scrubbing as a loguru call.
            - False: stdlib logging is left alone, and a handler a previous
              call installed is removed.
        throttle: A :class:`ThrottleConfig` for the console and file sinks.
            - None (default): ``rate_limit_sec`` when given, else
              ``LOG_THROTTLE_ENABLED``, ``LOG_THROTTLE_BURST`` and
              ``LOG_THROTTLE_RATE``, off unless ``LOG_THROTTLE_ENABLED`` is
              ``1`` or ``true``

        plugins: The app's own scrubbers, from :class:`scalo.plugins.Plugins`,
            one of which ``logger.scrub.type`` may name.

    The stdlib ``boto3``, ``botocore``, ``s3transfer``, ``urllib3``, ``httpx``,
    ``httpx2``, ``httpcore`` and ``httpcore2`` loggers are raised to WARNING whatever ``level`` is,
    because botocore writes secret values to DEBUG and httpx writes every
    request URL, signed query string included, to INFO. An app that needs
    their output sets the level itself after this call.

    Raises:
        RuntimeError: The console sink is on and ``sys.stderr`` is None.
        ValueError: ``logger.scrub.type`` names no scrubber in ``plugins``.
    """
    # Get logging config (lazy import to avoid circular dependency)
    config = _get_logging_config()

    # Resolved before any sink is removed, so a scrub section that is rejected
    # leaves the sinks a previous call installed in place. Order: `scrubber=`,
    # `scrub_config=`, the `mask_sensitive` / `masking_level` args,
    # `logging.scrub` from get_logging_config(), then defaults. See
    # logger/scrub_resolver.py.
    resolved_scrubber = resolve_scrubber(
        scrubber=scrubber,
        scrub_config=scrub_config,
        mask_sensitive=mask_sensitive,
        masking_level=masking_level,
        config_dict=config,
        metrics=metrics,
        plugins=plugins,
    )
    global _span_scrubber
    _span_scrubber = resolved_scrubber

    _cap_library_loggers()

    if config.get("console", True) and sys.stderr is None:
        raise RuntimeError(
            "The console log sink needs sys.stderr, which is None in this process; "
            "set logging.console: false or give the process a stderr"
        )

    # A caller-resolved level outranks the config it was resolved from: it has
    # already folded in --verbose/--quiet and the CLI flag.
    if isinstance(level, int):
        resolved_level = level
    else:
        from_config = config.get("level")
        resolved_level = parse_level(level) or parse_level(None if from_config is None else str(from_config)) or "INFO"

    # Fire-and-forget mode by default -- sinks run on a background thread, so
    # logger.info() returns in ~us even with slow disk/network sinks. Override
    # with <PREFIX>_LOG_ENQUEUE=0 for sync semantics (audit logging, unit tests
    # that assert on captured output, etc.).
    enqueue = control_var("LOG_ENQUEUE", default="1") != "0"
    # The console sinks queue on their LogWriter, which bounds what loguru's queue would not.
    writer_config = WriterConfig.from_mapping(config)
    writer_options = {"threaded": enqueue, **_writer_counters(metrics)}

    global _span_max_bytes
    _span_max_bytes = writer_config.max_line_bytes

    # Parameter, then auto-detect: get_logging_config() does not pass ci_mode.
    if ci_mode is None:
        ci_mode = config.get("ci_mode")  # Check config first
    if ci_mode is None:
        ci_mode = _is_ci_environment()  # Auto-detect from environment

    console_is_tty = _stream_is_tty(sys.stderr)
    resolved_format = _resolve_console_format(log_format, config, is_tty=console_is_tty, ci_mode=bool(ci_mode))
    unrecognised_format = _unrecognised_format(log_format, config)

    # get_logging_config() resolves LOG_COLOR, NO_COLOR and logging.color, defaulting to the TTY check.
    use_color = bool(config.get("color", console_is_tty))

    # Use GitHub Actions workflow commands if in GitHub Actions
    use_github_actions_commands = ci_mode and _is_github_actions()

    # Auto-detect terminal type if not specified
    # Default: permitted emojis ONLY for interactive terminals
    if use_emojis is None:
        use_emojis = not ci_mode and _is_interactive_console()

    # Sensitive data masking (default: enabled). Retained for backwards
    # compatibility -- _add_emoji_to_record will prefer `resolved_scrubber`
    # but we keep these flags wired to honour the legacy call signature.
    if mask_sensitive is None:
        mask_sensitive = config.get("mask_sensitive_data", True)
    if masking_level is None:
        masking_level = config.get("masking_level", "advanced-ner")

    throttle_config = _resolve_throttle(throttle, rate_limit_sec)
    rate_limit_filter = None
    if throttle_config.enabled:
        rate_limit_filter = ThrottleFilter(throttle_config, normalise_numbers=rate_limit_similar)

    # Configure color scheme (skip if CI mode - no colors)
    if not ci_mode and color_scheme == "solarized":
        # Solarized color scheme for log levels
        logger.level("TRACE", color=f"<fg {SOLARIZED['base01']}>")  # base01 - gray
        logger.level("DEBUG", color=f"<fg {SOLARIZED['base01']}>")  # base01 - gray
        logger.level("INFO", color=f"<fg {SOLARIZED['blue']}>")  # blue - primary accent
        logger.level("SUCCESS", color=f"<fg {SOLARIZED['green']}>")  # green - success
        logger.level("WARNING", color=f"<fg {SOLARIZED['yellow']}>")  # yellow - attention
        logger.level("ERROR", color=f"<fg {SOLARIZED['orange']}>")  # orange - error
        logger.level("CRITICAL", color=f"<fg {SOLARIZED['red']}>")  # red - critical

    # Removed once every setting is read, so a warning about one still has a sink on a second call.
    logger.remove()
    loguru_queued = False
    # Add console handler
    if config.get("console", True):
        if resolved_format == "json":
            # One JSON object per line, scalo-rs's layout.
            root = {"service": service_name, "version": service_version}
            root = {key: value for key, value in root.items() if value is not None} | _pod_fields()
            logger.add(
                _json_writer(sys.stderr, root, writer_config, **writer_options),
                level=resolved_level,
                format=_fixed_format(""),
                colorize=False,
                # loguru renders its own traceback, which no scalo sink writes.
                # diagnose would add a repr of every local to that work.
                diagnose=False,
                enqueue=False,
                filter=_add_emoji_to_record(
                    False,
                    convert_to_text=True,
                    mask_sensitive=mask_sensitive,
                    masking_level=masking_level,
                    rate_limit_filter=rate_limit_filter,
                    scrubber=resolved_scrubber,
                    max_bytes=writer_config.max_line_bytes,
                    reserved=_reserved_bytes(root),
                ),
            )
        elif use_github_actions_commands:
            # GitHub Actions: Use custom sink for workflow commands (::error::, ::warning::, etc.)
            console_format = _get_log_format(is_file=False, ci_mode=True)
            loguru_queued = enqueue
            logger.add(
                _github_actions_sink,
                level=resolved_level,
                format=console_format,
                colorize=False,
                diagnose=False,
                enqueue=enqueue,
                filter=_add_emoji_to_record(
                    False,  # No emojis in CI
                    convert_to_text=True,
                    mask_sensitive=mask_sensitive,
                    masking_level=masking_level,
                    rate_limit_filter=rate_limit_filter,
                    scrubber=resolved_scrubber,
                    max_bytes=writer_config.max_line_bytes,
                ),
            )
        elif ci_mode:
            # Other CI (GitLab, Jenkins, etc.): Simple format without colors
            console_format = _get_log_format(is_file=False, ci_mode=True)
            logger.add(
                _text_writer(sys.stderr, writer_config, **writer_options),
                level=resolved_level,
                format=console_format,
                colorize=False,
                diagnose=False,
                enqueue=False,
                filter=_add_emoji_to_record(
                    False,  # No emojis in CI
                    convert_to_text=True,
                    mask_sensitive=mask_sensitive,
                    masking_level=masking_level,
                    rate_limit_filter=rate_limit_filter,
                    scrubber=resolved_scrubber,
                    max_bytes=writer_config.max_line_bytes,
                    reserved=_TEXT_RESERVED_BYTES,
                    indent=_TRACEBACK_INDENT,
                ),
            )
        else:
            # Human-readable console: colour per use_color, optional emojis.
            console_format = _get_log_format(is_file=False, color_scheme=color_scheme)
            logger.add(
                _text_writer(sys.stderr, writer_config, **writer_options),
                level=resolved_level,
                format=console_format,
                colorize=use_color,
                diagnose=False,
                enqueue=False,
                filter=_add_emoji_to_record(
                    use_emojis,
                    mask_sensitive=mask_sensitive,
                    masking_level=masking_level,
                    rate_limit_filter=rate_limit_filter,
                    scrubber=resolved_scrubber,
                    max_bytes=writer_config.max_line_bytes,
                    reserved=_TEXT_RESERVED_BYTES,
                    indent=_TRACEBACK_INDENT,
                ),
            )

    # A log file never takes emojis. Other text stays as it was logged.
    log_file = config.get("file")
    if log_file:
        loguru_queued = enqueue
        file_format = _get_log_format(is_file=True, color_scheme=color_scheme)
        logger.add(
            log_file,
            level=resolved_level,
            format=file_format,
            rotation="10 MB",
            retention="7 days",
            encoding="utf-8",
            # A lone surrogate is written as `\udc80`, where strict encoding dropped the record.
            errors="backslashreplace",
            diagnose=False,
            enqueue=enqueue,
            filter=_add_emoji_to_record(
                False,
                convert_to_text=True,
                mask_sensitive=mask_sensitive,
                masking_level=masking_level,
                rate_limit_filter=rate_limit_filter,
                scrubber=resolved_scrubber,
                max_bytes=writer_config.max_line_bytes,
            ),  # Convert emojis to text for machine-readable logs
        )

    set_loguru_queued(loguru_queued)

    if intercept_stdlib is None:
        intercept_stdlib = config.get("intercept_stdlib", True)
    _route_stdlib_logging(bool(intercept_stdlib), resolved_level)

    if unrecognised_format is not None:
        note_ignored("logger.format")
        logger.warning(
            "Unrecognised log format, using auto",
            log_format=unrecognised_format,
            accepted="json, text, console, pretty, human, auto",
        )

    if rate_limit_sec is not None:
        _warn_rate_limit_sec()

    # Span export last, so whatever it reports goes through the sinks just built.
    # Telemetry failures degrade telemetry and never stop a service starting, so
    # this cannot raise past here.
    if otel_tracing:
        try:
            from ..otel_tracing import setup_tracing

            setup_tracing(service_name=service_name)
        except Exception as exc:
            logger.warning(f"OTLP span export unavailable, continuing without it: {exc}")

    return logger


# ============================================================================
# Setup on import
# ============================================================================
# Off unless <PREFIX>_AUTO_LOGGER_CONFIG=1, and <PREFIX>_NO_LOGGER_CONFIG overrides that.
# With no env prefix both names are bare.

if control_flag("AUTO_LOGGER_CONFIG") and not control_flag("NO_LOGGER_CONFIG"):
    # Smart defaults (auto-detects terminal, RFC 3339, emojis), but no span
    # export: this runs on `import scalo.logger`, and importing a library must
    # not start an exporter thread. A service gets tracing from its own
    # setup() call, which is where scalo-rs composes it too.
    try:
        setup(otel_tracing=False)
    except UnregisteredScrubberError:
        # The app registers its scrubber later, and until its own setup() a line logged is withheld.
        setup(otel_tracing=False, scrubber=Withheld())


# Standard logging functions for convenience. depth=1 records the caller's
# file, line and module, not this one.
def info(msg, **kwargs):
    """Log ``msg`` at INFO, with ``kwargs`` as structured fields."""
    logger.opt(depth=1).info(msg, **kwargs)


def warning(msg, **kwargs):
    """Log ``msg`` at WARNING, with ``kwargs`` as structured fields."""
    logger.opt(depth=1).warning(msg, **kwargs)


def error(msg, **kwargs):
    """Log ``msg`` at ERROR, with ``kwargs`` as structured fields."""
    logger.opt(depth=1).error(msg, **kwargs)


def success(msg, **kwargs):
    """Log ``msg`` at SUCCESS, with ``kwargs`` as structured fields."""
    logger.opt(depth=1).success(msg, **kwargs)


def debug(msg, **kwargs):
    """Log ``msg`` at DEBUG, with ``kwargs`` as structured fields."""
    logger.opt(depth=1).debug(msg, **kwargs)


def log(msg: str, color: str | None = None, level: str = "INFO"):
    """Log ``msg`` at ``level``, coloured by a SOLARIZED name or a hex value when ``color`` is set."""
    level = level.upper()
    if color:
        hex_color = SOLARIZED.get(color, color)
        # As an argument, `<...>` in msg is not parsed as a colour tag.
        logger.opt(depth=1, colors=True).log(level, f"<fg {hex_color}>{{}}</fg {hex_color}>", msg)
    else:
        logger.opt(depth=1).log(level, msg)


# Export for direct usage
__all__ = [
    "EMOJI_TO_TEXT",
    "LOG_LEVEL_EMOJIS",
    "RateLimitFilter",
    "ThrottleConfig",
    "debug",
    "emojis_to_text",
    "error",
    "flush",
    "info",
    "log",
    "logger",
    "parse_level",
    "setup",
    "strip_emojis",
    "success",
    "warning",
]
