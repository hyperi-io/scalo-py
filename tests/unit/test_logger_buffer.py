#  Project:   scalo
#  File:      tests/unit/test_logger_buffer.py
#  Purpose:   The console log writer: buffered writes, bounded queue, level-aware drops
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""scalo.logger.buffer: the contract shared with scalo-rs's log writer."""

import _thread
import io
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from loguru import logger

from scalo.logger import buffer
from scalo.logger.buffer import LogWriter, WriterConfig, _chunks, cut_line, flush
from scalo.logger.logger import _json_writer, _text_writer

FIELDS_FIXTURE = Path(__file__).parents[1] / "fixtures" / "json_log_fields_parity.json"
LINE_LIMIT = json.loads(FIELDS_FIXTURE.read_text("utf-8"))["line_limit"]


class _Stream(io.StringIO):
    """A StringIO that records each write and can hold writes until released."""

    def __init__(self, *, held: bool = False, fail: bool = False) -> None:
        super().__init__()
        self.writes: list[str] = []
        self.release = threading.Event()
        self.writing = threading.Event()
        if not held:
            self.release.set()
        self._fail = fail

    def write(self, text: str) -> int:
        self.writing.set()
        self.release.wait(5)
        if self._fail:
            raise OSError("stream closed")
        self.writes.append(text)
        return super().write(text)


class _Counter:
    """The labels()/inc() surface of a metrics counter, holding counts by label set."""

    def __init__(self) -> None:
        self.counts: dict[tuple, int] = {}
        self._key: tuple = ()

    def labels(self, **labels: str) -> _Counter:
        child = _Counter()
        child.counts = self.counts
        child._key = tuple(sorted(labels.items()))
        return child

    def inc(self, amount: int = 1) -> None:
        self.counts[self._key] = self.counts.get(self._key, 0) + amount


def _report(dropped) -> str:
    return "dropped " + json.dumps(dict(dropped), sort_keys=True) + "\n"


@pytest.fixture
def add_writer():
    """Add a LogWriter as the only loguru sink, removing it afterwards."""
    handlers: list[int] = []

    def add(stream, config: WriterConfig = WriterConfig(), **kwargs) -> LogWriter:
        writer = LogWriter(
            stream, config, render=lambda message, limit: cut_line(str(message), limit), report=_report, **kwargs
        )
        logger.remove()
        handlers.append(logger.add(writer, format="{message}", level="TRACE", enqueue=False, colorize=False))
        return writer

    yield add
    logger.remove()


@pytest.mark.parametrize(
    ("buffered", "expect_fewer_writes"),
    [(True, True), (False, False)],
    ids=["buffered", "one-line-per-write"],
)
def test_buffer_groups_queued_lines_into_fewer_writes(add_writer, buffered, expect_fewer_writes):
    stream = _Stream(held=True)
    add_writer(stream, WriterConfig(buffered=buffered))
    logger.info("first")
    assert stream.writing.wait(5)
    for number in range(200):
        logger.info("line {}", number)
    stream.release.set()
    assert flush(5)

    lines = stream.getvalue().splitlines()
    assert lines == ["first", *(f"line {number}" for number in range(200))]
    assert (len(stream.writes) < 20) is expect_fewer_writes
    assert all(write.endswith("\n") for write in stream.writes)


def test_a_quiet_writer_adds_no_delay(add_writer):
    stream = _Stream()
    add_writer(stream)
    logger.info("alone")
    assert flush(1)
    assert stream.writes == ["alone\n"]


@pytest.mark.parametrize(
    ("lines", "limit", "expected"),
    [
        ([("a\n", 2), ("b\n", 2), ("c\n", 2)], None, ["a\nb\nc\n"]),
        ([("a\n", 2), ("b\n", 2), ("c\n", 2)], 4, ["a\nb\n", "c\n"]),
        ([("x" * 9 + "\n", 10), ("b\n", 2)], 4, ["x" * 9 + "\n", "b\n"]),
        ([], 4, []),
    ],
    ids=["no-limit-one-write", "split-between-lines", "long-line-alone", "empty"],
)
def test_pipe_writes_split_only_between_lines(lines, limit, expected):
    assert list(_chunks(lines, limit)) == expected


def test_a_pipe_caps_each_write_at_pipe_buf(add_writer):
    read_end, write_end = os.pipe()
    with (
        ThreadPoolExecutor(1) as pool,
        os.fdopen(read_end, encoding="utf-8") as reader,
        os.fdopen(write_end, "w", encoding="utf-8") as pipe,
    ):
        # Linux gives a user with many open pipes 8 KiB ones, which fill unless something reads.
        read = pool.submit(reader.read)
        writer = add_writer(pipe)
        assert writer._write_limit == select.PIPE_BUF
        line = "y" * 1000
        for _ in range(20):
            logger.info(line)
        assert flush(5)
        logger.remove()
        pipe.close()
        assert read.result(5).splitlines() == [line] * 20


def test_a_full_queue_drops_debug_and_info_first_and_never_audit(add_writer):
    stream = _Stream(held=True)
    dropped = _Counter()
    add_writer(stream, WriterConfig(queue_max_lines=10), dropped_counter=dropped)
    logger.info("in flight")
    assert stream.writing.wait(5)

    for number in range(10):
        logger.info("info {}", number)
    for number in range(4):
        logger.warning("warn {}", number)
    logger.bind(audit=True).info("audit kept")
    logger.bind(audit=False).info("audit false kept")
    stream.release.set()
    logger.remove()

    written = stream.getvalue().splitlines()
    assert written[: 1 + 7] == ["in flight", *(f"info {number}" for number in range(7))]
    assert [line for line in written if line.startswith("warn")] == ["warn 0", "warn 1", "warn 2"]
    assert "audit kept" in written
    assert "audit false kept" in written
    assert dropped.counts == {(("level", "INFO"),): 3, (("level", "WARN"),): 1}
    assert written[-1] == 'dropped {"INFO": 3, "WARN": 1}'


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows can't change its time zone in a process")
def test_the_text_line_for_dropped_lines_is_timed_in_utc_as_every_line_is():
    writer = _text_writer(_Stream(), WriterConfig(), threaded=False)

    before = datetime.now(UTC) - timedelta(milliseconds=1)
    try:
        with pytest.MonkeyPatch.context() as patched:
            patched.setenv("TZ", "AEST-10")
            time.tzset()
            written, line = writer._report({"INFO": 1}).split(" | ", 1)
    finally:
        time.tzset()

    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", written)
    assert before <= datetime.fromisoformat(written).astimezone(UTC) <= datetime.now(UTC)
    assert line.startswith("WARNING ")


def test_a_failed_write_is_counted(add_writer):
    errors = _Counter()
    add_writer(_Stream(fail=True), write_error_counter=errors)
    logger.info("lost")
    assert flush(5)
    assert errors.counts == {(): 1}


def test_exit_writes_what_the_queue_holds(add_writer):
    stream = _Stream(held=True)
    add_writer(stream)
    for number in range(50):
        logger.info("line {}", number)
    stream.release.set()
    logger.remove()
    assert len(stream.getvalue().splitlines()) == 50


@pytest.mark.parametrize(
    ("line", "limit", "expected"),
    [
        ("short\n", 100, "short\n"),
        ("x" * 50 + "\n", 10, "x" * 9 + "\n"),
        ("é" * 10 + "\n", 6, "é" * 2 + "\n"),
        ("a\ud800b\udc80\n", 100, "a\\ud800b\\udc80\n"),
    ],
    ids=["under", "cut-ascii", "cut-on-a-character", "surrogates"],
)
def test_text_lines_are_cut_to_max_line_bytes(line, limit, expected):
    assert cut_line(line, limit) == expected


@pytest.mark.parametrize("message", ["m" * 5000, "mmm\ud800" + "m" * 5000], ids=["ascii", "surrogate"])
def test_a_long_json_line_cuts_the_message_and_marks_it(add_writer, message):
    stream = _Stream()
    writer = _json_writer(stream, {"service": "svc"}, WriterConfig(max_line_bytes=600), threaded=False)
    logger.remove()
    logger.add(writer, format="", level="TRACE", enqueue=False)
    logger.info(message, kept="field")
    logger.remove()

    (line,) = stream.getvalue().splitlines()
    entry = json.loads(line)
    assert len(line.encode()) + 1 <= 600
    assert entry["fields"]["truncated"] is True
    assert entry["fields"]["kept"] == "field"
    assert entry["fields"]["message"].startswith("mmm")
    assert entry["service"] == "svc"


def _json_line_at(limit, message, **fields):
    """Log one JSON line through a writer with that limit, and return it."""
    stream = _Stream()
    writer = _json_writer(stream, {}, WriterConfig(max_line_bytes=limit), threaded=False)
    logger.remove()
    logger.add(writer, format="", level="TRACE", enqueue=False)
    logger.info(message, **fields)
    logger.remove()
    return stream.getvalue()


@pytest.mark.parametrize("row", LINE_LIMIT, ids=[row["name"] for row in LINE_LIMIT])
def test_a_long_json_line_is_cut_as_scalo_rs_cuts_it(add_writer, row):
    fields = dict(row["fields"])
    marked = len(_json_line_at(1_000_000, **fields).encode()) + len(',"truncated":true')

    line = _json_line_at(marked - row["over"], **fields)

    assert [[name, value] for name, value in json.loads(line)["fields"].items()] == row["want"]


@pytest.mark.parametrize(
    "body",
    ['"' * 900, "\u2028" * 900, "a\ud800" * 900],
    ids=["quote", "line-separator", "surrogate"],
)
def test_a_json_line_is_cut_by_its_length_as_escaped(add_writer, body):
    line = _json_line_at(900, "m" * 300, body=body)

    written = json.loads(line)["fields"]
    whole = json.loads(_json_line_at(1_000_000, "m" * 300, body=body))["fields"]
    assert 900 - 14 < len(line.encode()) <= 900
    assert written["message"] == "m" * 300
    assert whole["body"].startswith(written["body"])


def test_a_json_line_under_the_cap_is_not_marked():
    stream = _Stream()
    writer = _json_writer(stream, {}, WriterConfig(), threaded=False)
    logger.remove()
    logger.add(writer, format="", level="TRACE", enqueue=False)
    logger.info("short")
    logger.remove()
    assert "truncated" not in json.loads(stream.getvalue())["fields"]


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        (None, WriterConfig()),
        ({"buffer": {"enabled": "off"}}, WriterConfig(buffered=False)),
        ({"buffer": {"enabled": False, "max_records": "64"}}, WriterConfig(buffered=False, max_records=64)),
        ({"buffer": {"max_bytes": -1, "max_records": "many"}}, WriterConfig()),
        (
            {"queue_max_lines": 100, "queue_max_bytes": 0, "max_line_bytes": "2000"},
            WriterConfig(queue_max_lines=100, max_line_bytes=2000),
        ),
    ],
    ids=["defaults", "off-word", "typed-and-string", "bad-values-keep-defaults", "queue-and-line-keys"],
)
def test_writer_config_reads_the_shared_keys(section, expected):
    assert WriterConfig.from_mapping(section) == expected


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_forked_child_gets_its_own_writer_thread(add_writer):
    read_end, write_end = os.pipe()
    with os.fdopen(write_end, "w", encoding="utf-8") as pipe:
        add_writer(pipe)
        child = os.fork()
        if child == 0:
            logger.info("from the child")
            flush(5)
            os._exit(0)
        os.waitpid(child, 0)
        logger.remove()
    with os.fdopen(read_end, encoding="utf-8") as reader:
        assert reader.read().splitlines() == ["from the child"]


def test_one_large_info_line_cannot_take_the_warning_headroom(add_writer):
    stream = _Stream(held=True)
    add_writer(stream, WriterConfig(queue_max_bytes=1000))
    logger.info("in flight")
    assert stream.writing.wait(5)

    logger.info("i" * 850)
    logger.warning("w" * 300)
    stream.release.set()
    logger.remove()

    written = stream.getvalue().splitlines()
    assert "i" * 850 not in written
    assert "w" * 300 in written


def test_only_an_empty_queue_takes_a_line_past_the_byte_bound(add_writer):
    stream = _Stream(held=True)
    add_writer(stream, WriterConfig(queue_max_bytes=100))
    logger.info("in flight")
    assert stream.writing.wait(5)

    logger.info("i" * 300)
    logger.warning("a" * 300)
    logger.warning("b" * 300)
    stream.release.set()
    logger.remove()

    written = stream.getvalue().splitlines()
    assert "a" * 300 in written
    assert "i" * 300 not in written
    assert "b" * 300 not in written


def _child_logs() -> None:
    logger.info("from a multiprocessing child")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_multiprocessing_child_writes_its_queue_before_it_exits(add_writer):
    import multiprocessing

    read_end, write_end = os.pipe()
    with os.fdopen(write_end, "w", encoding="utf-8") as pipe:
        add_writer(pipe)
        child = multiprocessing.get_context("fork").Process(target=_child_logs)
        child.start()
        child.join(10)
        logger.remove()
    with os.fdopen(read_end, encoding="utf-8") as reader:
        assert reader.read().splitlines() == ["from a multiprocessing child"]


@pytest.mark.parametrize("sink", ["github-actions", "file"])
def test_flush_before_os_exit_keeps_the_last_line_of_a_loguru_queued_sink(tmp_path, sink):
    code = "import os; from scalo.logger import flush, logger, setup; setup(); logger.info('last line'); print(flush(10), flush=True); os._exit(0)"
    env = {key: value for key, value in os.environ.items() if key not in ("CI", "GITHUB_ACTIONS", "LOG_ENQUEUE")}
    log = tmp_path / "app.log"
    if sink == "github-actions":
        env |= {"CI": "true", "GITHUB_ACTIONS": "true"}
    else:
        (tmp_path / "settings.yaml").write_text(f"logging:\n  console: false\n  file: {log}\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-c", code], env=env, cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60
    )
    assert done.stdout.strip() == "True"
    assert "last line" in (log.read_text("utf-8") if sink == "file" else done.stderr)


def test_flush_gives_up_on_a_stalled_loguru_queue_at_its_timeout(add_writer, monkeypatch):
    monkeypatch.setattr(buffer, "_loguru_queued", True)
    add_writer(_Stream())
    stalled = _Stream(held=True)
    logger.add(stalled, format="{message}", enqueue=True)
    logger.info("held")
    assert stalled.writing.wait(5)
    assert not flush(0.2)
    stalled.release.set()
    assert flush(5)
    assert stalled.writes == ["held\n"]


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="needs SIGUSR1")
def test_flush_in_a_handler_that_interrupted_a_thread_start(add_writer, monkeypatch):
    """``threading.Thread.start()`` never returns there, because the interrupted code holds the registry's lock."""
    monkeypatch.setattr(buffer, "_loguru_queued", True)
    add_writer(_Stream())
    logger.add(_Stream(), format="{message}", enqueue=True)
    logger.info("line")
    flushed: list[bool] = []
    before = signal.signal(signal.SIGUSR1, lambda *_: flushed.append(flush(5)))
    try:
        with threading._active_limbo_lock:  # ty: ignore[missing-attribute]
            signal.raise_signal(signal.SIGUSR1)
    finally:
        signal.signal(signal.SIGUSR1, before)
    assert flushed == [True]


def test_a_flush_that_takes_its_event_back_leaves_the_next_one_working(monkeypatch):
    """The queue can shrink between the thread reading its length and emptying it."""

    class Shrinking(deque):
        shrunk = False

        def __len__(self) -> int:
            missing, self.shrunk = int(not self.shrunk), True
            return super().__len__() + missing

    monkeypatch.setattr(buffer, "_loguru_queued", True)
    monkeypatch.setattr(buffer, "_awaiting", Shrinking())

    assert flush(5)
    assert flush(5)


def test_flushes_on_a_stalled_queue_share_one_thread(add_writer, monkeypatch):
    monkeypatch.setattr(buffer, "_loguru_queued", True)
    add_writer(_Stream())
    stalled = _Stream(held=True)
    logger.add(stalled, format="{message}", enqueue=True)
    logger.info("held")
    assert stalled.writing.wait(5)
    started = []
    start = _thread.start_new_thread
    monkeypatch.setattr(_thread, "start_new_thread", lambda *args: started.append(start(*args)))
    assert [flush(0.01) for _ in range(5)] == [False] * 5
    assert len(started) == 1
    assert not buffer._awaiting
    stalled.release.set()
    assert flush(5)


def test_drain_keeps_its_timeout_while_the_last_report_is_stalled(add_writer):
    stream = _Stream(held=True)
    writer = add_writer(stream, WriterConfig(queue_max_bytes=100))
    logger.info("in flight")
    assert stream.writing.wait(5)
    logger.info("queued")
    logger.info("dropped" * 20)
    writer._reported_at = time.monotonic()  # Inside the report interval, so the count waits for the end.
    stream.release.set()
    assert writer.drain(5)

    stream.release.clear()
    stream.writing.clear()
    stopping = threading.Thread(target=writer.stop)
    stopping.start()
    assert stream.writing.wait(5)
    started = time.monotonic()
    assert not writer.drain(0.1)
    assert time.monotonic() - started < 2
    stream.release.set()
    stopping.join(5)
    assert stream.writes[-1] == _report({"INFO": 1})


def test_flush_returns_when_its_caller_interrupted_a_log_call(add_writer, monkeypatch):
    monkeypatch.setattr(buffer, "_loguru_queued", True)
    add_writer(_Stream())
    flushed: list[bool] = []
    # loguru holds a sink's lock while it writes, as it does when a signal lands in a log call.
    logger.add(lambda _message: flushed.append(flush(0.2)), format="{message}", enqueue=False)
    logger.info("interrupted")
    assert flushed == [False]
    assert flush(5)
