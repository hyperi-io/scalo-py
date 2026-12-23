#  Project:   scalo
#  File:      src/scalo/logger/buffer.py
#  Purpose:   The console log writer: buffered writes, bounded queue, level-aware drops
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The console log writer ``setup()`` gives every console sink.

A log call renders its line and queues it, and one writer thread takes
whatever is queued (up to ``buffer.max_records`` lines or ``buffer.max_bytes``
bytes) and writes it at once. Under load lines go out together, and a quiet
service adds no delay, because the writer never waits for more. The contract
is scalo-rs's: the same keys, defaults and drop rules.

- The queue holds at most ``queue_max_lines`` lines and ``queue_max_bytes``
  bytes. A line that would pass either bound is dropped, and with 20% or less
  of either left after it a DEBUG or INFO line is dropped so WARN and above
  still fit. An empty queue takes a WARN or above line of any size.
  On a full queue WARNING and above wait up to 10 ms for room. A line from the
  ``security`` target or bound with an ``audit`` field, whatever its value, is
  never dropped.
  ``log_lines_dropped_total{level}`` counts drops, and a WARN line written
  straight to the stream reports them at most every 10 s and at exit.
  ``log_write_errors_total`` counts writes the stream failed.
- A line longer than ``max_line_bytes`` is cut, because containerd and Docker
  split a longer line into partial lines.
- On a pipe, which every container's stderr is, each write stays within
  PIPE_BUF bytes and splits only between lines. POSIX keeps a write that size
  whole against other processes writing the pipe, so a line up to PIPE_BUF is
  never torn by another worker. A longer line is one write of its own and can
  still interleave.
- At ``logger.remove()``, interpreter exit or a forked multiprocessing child's
  exit the writer drains the queue, giving a stopped stderr 2 s.
  ``logger.complete()`` does not wait for it, and :func:`flush` does. The file
  and GitHub Actions sinks use loguru's queue, and :func:`flush` waits for both.

loguru's own ``enqueue`` queue has no bound and flushes after every record,
and the stdlib ``MemoryHandler`` has no writer thread, so this is written here.
"""

import _thread
import bisect
import contextlib
import io
import json
import multiprocessing.util
import os
import re
import select
import stat
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from json.encoder import encode_basestring
from typing import Any

from grippo.text import escape_line_breaks

from scalo._bools import FALSE_WORDS, TRUE_WORDS
from scalo._ignored import warn_ignored
from scalo._loguru import logger

_WARNING_LEVEL = 30
_HEADROOM = 0.2
_EXIT_WAIT_SECONDS = 2.0
_FULL_QUEUE_WAIT_SECONDS = 0.01
_REPORT_EVERY_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class WriterConfig:
    """The writer's keys, read from ``logging`` (``logger`` reads the same).

    Attributes:
        buffered: ``buffer.enabled``. Off, each line is its own write, and the
            queue and drop rules stay.
        max_records: ``buffer.max_records``, lines in one write.
        max_bytes: ``buffer.max_bytes``, bytes in one write.
        queue_max_lines: Lines the queue holds.
        queue_max_bytes: Bytes the queue holds.
        max_line_bytes: Longest line written. A longer one is cut.
    """

    buffered: bool = True
    max_records: int = 128
    max_bytes: int = 65_536
    queue_max_lines: int = 16_384
    queue_max_bytes: int = 8 * 1024 * 1024
    max_line_bytes: int = 16_000

    @classmethod
    def from_mapping(cls, section: Mapping[str, Any] | None) -> WriterConfig:
        """Build from the logging section, keeping the default for a missing value and, with a warning, an unusable one."""
        section = section or {}
        buffer = section.get("buffer") or {}
        default = cls()
        enabled = buffer.get("enabled", True)
        if isinstance(enabled, str):
            word = enabled.strip().lower()
            if word and word not in TRUE_WORDS and word not in FALSE_WORDS:
                warn_ignored("logger.buffer.enabled", enabled, "a boolean", True)
            enabled = word not in FALSE_WORDS
        return cls(
            buffered=bool(enabled),
            max_records=_positive("logger.buffer.max_records", buffer.get("max_records"), default.max_records),
            max_bytes=_positive("logger.buffer.max_bytes", buffer.get("max_bytes"), default.max_bytes),
            queue_max_lines=_positive(
                "logger.queue_max_lines", section.get("queue_max_lines"), default.queue_max_lines
            ),
            queue_max_bytes=_positive(
                "logger.queue_max_bytes", section.get("queue_max_bytes"), default.queue_max_bytes
            ),
            max_line_bytes=_positive("logger.max_line_bytes", section.get("max_line_bytes"), default.max_line_bytes),
        )


def _positive(setting: str, value: Any, default: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except TypeError, ValueError, OverflowError:
        number = 0
    if number > 0:
        return number
    warn_ignored(setting, value, "a whole number above 0", default)
    return default


def tracing_level(number: int) -> str:
    """Return tracing's level name for a loguru level number: SUCCESS reads INFO, CRITICAL reads ERROR."""
    for ceiling, name in ((10, "TRACE"), (20, "DEBUG"), (30, "INFO"), (40, "WARN")):
        if number < ceiling:
            return name
    return "ERROR"


_SURROGATE = re.compile("[\ud800-\udfff]")


def escape_surrogates(text: str, prefix: str = "\\u") -> str:
    r"""Return ``text`` with each surrogate, which UTF-8 can't write, spelt out as its ``\udXXX`` escape."""
    if text.isascii():
        return text
    return _SURROGATE.sub(lambda found: f"{prefix}{ord(found[0]):04x}", text)


def utf8_length(text: str) -> int:
    """Return the bytes ``text`` takes on the stream."""
    return len(text.encode("utf-8", "surrogateescape"))


def json_text(value: Any) -> str:
    """Return ``value`` as the JSON line writes it."""
    text = json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))
    # A doubled backslash: some JSON readers reject a lone \udXXX escape.
    text = escape_surrogates(text, "\\\\u")
    # JSON leaves C1 controls and U+2028/U+2029 raw under ensure_ascii=False, and line splitters break on them.
    return escape_line_breaks(text)


def written_length(text: str) -> int:
    """Return the bytes ``text`` takes inside its quotes in a JSON line."""
    # json.dumps with options builds an encoder on every call.
    quoted = encode_basestring(text)
    if quoted.isascii():
        return len(quoted) - 2
    return utf8_length(escape_line_breaks(escape_surrogates(quoted, "\\\\u"))) - 2


def cut_written(text: str, room: int) -> str:
    """Return the longest start of ``text`` that takes at most ``room`` bytes in a JSON line."""
    # Every character takes a byte or more, so the cut is within the first `room` of them.
    text = text[:room]
    if written_length(text) <= room:
        return text
    return text[: bisect.bisect_right(range(len(text)), room, key=lambda end: written_length(text[:end])) - 1]


def cut_line(line: str, limit: int) -> str:
    """Cut a rendered text line to ``limit`` bytes, keeping its newline."""
    line = escape_surrogates(line)
    body = line.removesuffix("\n").encode("utf-8")
    if len(body) < limit:
        return line
    return body[: limit - 1].decode("utf-8", "ignore") + "\n"


type Render = Callable[[Any, int], str]
type Report = Callable[[Mapping[str, int]], str]

_writers: weakref.WeakSet[LogWriter] = weakref.WeakSet()


class LogWriter:
    """loguru sink writing ``render(message, max_line_bytes)`` lines to ``stream``.

    ``threaded`` False writes each line in the caller, for ``LOG_ENQUEUE=0``.
    ``report`` renders the dropped-lines line from per-level counts. There is
    no ``flush`` method, because loguru calls one after every record.
    """

    def __init__(
        self,
        stream,
        config: WriterConfig,
        render: Render,
        report: Report,
        *,
        threaded: bool = True,
        dropped_counter: Any = None,
        write_error_counter: Any = None,
    ) -> None:
        self._stream = stream
        self._config = config
        self._render = render
        self._report = report
        self._threaded = threaded
        self._dropped_counter = dropped_counter
        self._write_error_counter = write_error_counter
        self._write_limit = _pipe_limit(stream)
        self._condition = threading.Condition()
        self._queue: deque[tuple[str, int, str]] = deque()
        self._queued_bytes = 0
        self._dropped: dict[str, int] = {}
        self._reported_at = 0.0
        self._stopping = False
        self._writing = False
        self._thread: threading.Thread | None = None
        if threaded:
            self._start()
            _writers.add(self)
            multiprocessing.util.register_after_fork(self, LogWriter._drain_at_child_exit)

    def write(self, message) -> None:
        """Queue the record's line, or write it here when the writer is not threaded."""
        record = message.record
        line = self._render(message, self._config.max_line_bytes)
        size = utf8_length(line)
        level = tracing_level(record["level"].no)
        if not self._threaded:
            self._stream.write(line)
            self._stream.flush()
            return
        extra = record["extra"]
        kept = record["name"] == "security" or "audit" in extra or getattr(extra, "audit", False)
        level_no = record["level"].no
        with self._condition:
            admitted = kept or self._admits(level_no, size)
            if not admitted and level_no >= _WARNING_LEVEL:
                self._condition.wait(_FULL_QUEUE_WAIT_SECONDS)
                admitted = self._admits(level_no, size)
            if admitted:
                self._queue.append((line, size, level))
                self._queued_bytes += size
                self._condition.notify_all()
            else:
                self._dropped[level] = self._dropped.get(level, 0) + 1
                _increment(self._dropped_counter, level=level)

    def stop(self) -> None:
        """Drain the queue, giving a stopped stream ``_EXIT_WAIT_SECONDS``, then end the thread."""
        if self._thread is None:
            return
        with self._condition:
            self._stopping = True
            self._condition.notify()
        self._thread.join(_EXIT_WAIT_SECONDS)

    def drain(self, timeout: float) -> bool:
        """Wait until every queued line is written. Return False if ``timeout`` seconds pass first."""
        if self._thread is None:
            return True
        with self._condition:
            return self._condition.wait_for(lambda: not self._queue and not self._writing, timeout)

    def _admits(self, level_no: int, size: int) -> bool:
        lines_after = self._config.queue_max_lines - len(self._queue) - 1
        bytes_after = self._config.queue_max_bytes - self._queued_bytes - size
        # An empty queue takes a WARN or above line bigger than the byte bound, alone.
        if (lines_after < 0 or bytes_after < 0) and self._queue:
            return False
        if level_no >= _WARNING_LEVEL:
            return True
        return (
            lines_after > self._config.queue_max_lines * _HEADROOM
            and bytes_after > self._config.queue_max_bytes * _HEADROOM
        )

    @staticmethod
    def _drain_at_child_exit(writer: LogWriter) -> None:
        # A multiprocessing child leaves through os._exit, skipping atexit, after its finalizers run.
        multiprocessing.util.Finalize(writer, writer.drain, args=(_EXIT_WAIT_SECONDS,), exitpriority=0)

    def _start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="scalo-log-writer", daemon=True)
        self._thread.start()

    def _restart_after_fork(self) -> None:
        # The parent's thread is gone in the child, and the parent writes what it queued.
        self._condition = threading.Condition()
        self._queue.clear()
        self._queued_bytes = 0
        self._dropped = {}
        self._stopping = False
        self._writing = False
        self._start()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue and not self._stopping:
                    self._condition.wait()
                last = not self._queue
                lines = self._take_buffer()
                lines.extend(self._take_report(final=last))
                self._writing = True
                self._condition.notify_all()
            # Sent with the lock free, or a stalled stream would hold drain() past its timeout.
            if lines:
                self._send(lines)
            with self._condition:
                self._writing = False
                self._condition.notify_all()
            if last:
                return

    def _take_buffer(self) -> list[tuple[str, int]]:
        limit = self._config.max_records if self._config.buffered else 1
        taken: list[tuple[str, int]] = []
        size = 0
        while self._queue and len(taken) < limit:
            line, length, _level = self._queue[0]
            if taken and size + length > self._config.max_bytes:
                break
            self._queue.popleft()
            self._queued_bytes -= length
            taken.append((line, length))
            size += length
        return taken

    def _take_report(self, *, final: bool) -> list[tuple[str, int]]:
        now = time.monotonic()
        if not self._dropped or (not final and now - self._reported_at < _REPORT_EVERY_SECONDS):
            return []
        line = self._report(dict(self._dropped))
        self._dropped.clear()
        self._reported_at = now
        return [(line, utf8_length(line))]

    def _send(self, lines: list[tuple[str, int]]) -> None:
        # A failed write loses its lines and is counted. Any exception would end this thread and every console line after it.
        try:
            for chunk in _chunks(lines, self._write_limit):
                self._stream.write(chunk)
                self._stream.flush()
        except Exception:
            _increment(self._write_error_counter)


def _increment(counter: Any, **labels: str) -> None:
    """Add 1 to ``counter``, which may be None. A metrics backend fault never stops logging."""
    if counter is None:
        return
    with contextlib.suppress(Exception):
        (counter.labels(**labels) if labels else counter).inc()


_loguru_queued = False
# The flush() calls waiting for loguru's queues, and the lock the one thread that empties them holds.
_awaiting: deque[threading.Event] = deque()
_completing = _thread.allocate_lock()


def set_loguru_queued(queued: bool) -> None:
    """Say whether ``setup()`` added a sink on loguru's own queue, which :func:`flush` then waits for."""
    global _loguru_queued
    _loguru_queued = queued


def flush(timeout: float = _EXIT_WAIT_SECONDS) -> bool:
    """Wait until every sink ``setup()`` added has written what it holds.

    Returns by ``timeout``, in a signal handler too, and False means lines were
    still held. A sink the app added with ``enqueue=True`` is waited for
    by ``logger.complete()``.
    """
    deadline = time.monotonic() + timeout
    completed = threading.Event()
    if _loguru_queued:
        _complete_on_a_thread(completed)
    else:
        completed.set()
    drained = all(writer.drain(max(deadline - time.monotonic(), 0)) for writer in list(_writers))
    if completed.wait(max(deadline - time.monotonic(), 0)):
        return drained
    # Taken already, or another flush() is changing the queue: it goes when that queue is next emptied.
    with contextlib.suppress(ValueError, IndexError):
        _awaiting.remove(completed)
    return False


def _complete_on_a_thread(completed: threading.Event) -> None:
    """Set ``completed`` once loguru's queues are written.

    ``logger.complete()`` has no time limit, and takes locks that the code a signal interrupted may hold.
    """

    def complete() -> None:
        more = True
        while more:
            events: list[threading.Event] = []
            # A flush() that times out takes its event back, so the queue can end early.
            with contextlib.suppress(IndexError):
                for _ in range(len(_awaiting)):
                    events.append(_awaiting.popleft())
            try:
                logger.complete()
            finally:
                _completing.release()
            for event in events:
                event.set()
            # A flush() that found the lock held left its event to this thread.
            more = bool(_awaiting) and _completing.acquire(blocking=False)

    _awaiting.append(completed)
    # One thread at a time, so flush() calls on a stalled queue don't pile up threads.
    if not _completing.acquire(blocking=False):
        return
    # A threading.Thread doesn't run until the handler returns, if its signal interrupted another start().
    # RuntimeError is the process's thread limit, and flush() then returns False.
    try:
        _thread.start_new_thread(complete, ())
    except RuntimeError:
        _completing.release()


def _pipe_limit(stream) -> int | None:
    """Return PIPE_BUF when ``stream`` is a pipe, else None."""
    try:
        mode = os.fstat(stream.fileno()).st_mode
    except AttributeError, OSError, ValueError, io.UnsupportedOperation:
        return None
    return getattr(select, "PIPE_BUF", 512) if stat.S_ISFIFO(mode) else None


def _chunks(lines: list[tuple[str, int]], limit: int | None) -> Iterator[str]:
    """Join ``lines`` into writes of at most ``limit`` bytes, splitting only between lines."""
    if limit is None:
        yield "".join(line for line, _length in lines)
        return
    chunk: list[str] = []
    size = 0
    for line, length in lines:
        if chunk and size + length > limit:
            yield "".join(chunk)
            chunk, size = [], 0
        chunk.append(line)
        size += length
    if chunk:
        yield "".join(chunk)


def _restart_writers() -> None:
    global _completing
    # The parent's completion thread is gone in the child, still holding the lock.
    _completing = _thread.allocate_lock()
    _awaiting.clear()
    for writer in list(_writers):
        writer._restart_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_restart_writers)
