#  Project:      scalo
#  File:         test_logger_rate_limit_filter.py
#  Purpose:      Tests for setup()'s log throttle and RateLimitFilter
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for setup()'s log throttle and for RateLimitFilter.

The throttle is scalo-rs's: a token bucket per line signature, burst 50 and one
token a second by default, set by ``ThrottleConfig`` or ``LOG_THROTTLE_*``, with
``request_id``, ``trace_id`` and ``span_id`` left out of the signature.

RateLimitFilter is a fixed window for one call site, which scalo-rs does not
have. Identical (or normalised) messages within a window are suppressed, and
the next emission after the window appends a "(suppressed N similar)" summary.
"""

import importlib
import io
import json
import sys
import threading
import time
from datetime import UTC, datetime

import pytest
from common.log_capture import LOGGER_ENV_VARS, StreamDouble, preserved_stdlib_logging
from loguru import logger

from scalo.logger import ThrottleConfig, setup
from scalo.logger.filters import RateLimitFilter, ThrottleFilter

# The package's `logger` attribute is loguru's logger, which hides the module of that name.
logger_module = importlib.import_module("scalo.logger.logger")


@pytest.fixture
def clock(monkeypatch):
    """A fake ``time.time`` that a test moves by hand, so no assertion depends on how long the host takes to run a line.

    Returns the function that advances it by a number of seconds.
    """
    now = {"t": 1_000.0}
    monkeypatch.setattr(time, "time", lambda: now["t"])

    def advance(seconds: float) -> None:
        now["t"] += seconds

    return advance


def _make_record(message: str, level_no: int = 20, name: str = "test.logger") -> dict:
    """Build a minimal Loguru-style record dict."""

    class _Level:
        def __init__(self, no: int) -> None:
            self.no = no

    return {"message": message, "level": _Level(level_no), "name": name}


class TestDeduplicationWithinWindow:
    """Identical messages within the period are suppressed."""

    def test_first_emission_always_passes(self):
        """First occurrence of any message is never throttled."""
        f = RateLimitFilter(period_sec=30)
        assert f(_make_record("Connection refused")) is True

    def test_second_identical_message_suppressed(self):
        """Second identical message within the window is suppressed."""
        f = RateLimitFilter(period_sec=30)
        f(_make_record("Connection refused"))
        assert f(_make_record("Connection refused")) is False

    @pytest.mark.parametrize("count", [10, 1000])
    def test_many_identical_messages_all_suppressed(self, count):
        """All subsequent messages within the window are suppressed, not just the second."""
        f = RateLimitFilter(period_sec=30)
        results = [f(_make_record("DB timeout")) for _ in range(count)]
        assert results[0] is True
        assert results.count(True) == 1
        assert f.get_suppressed_count(name="test.logger", level=20, message="DB timeout") == count - 1

    def test_suppressed_count_increments_for_each_dropped(self):
        """Suppressed count tracks every dropped message."""
        f = RateLimitFilter(period_sec=30)
        msg = "Kafka lag exceeded threshold"
        for _ in range(6):
            f(_make_record(msg))
        # 1 passed, 5 suppressed
        assert f.get_suppressed_count(name="test.logger", level=20, message=msg) == 5


class TestSummaryAppend:
    """Suppressed count is appended to the next emission."""

    def test_summary_appended_after_window_expires(self, clock):
        """After window expiry, the resumed message includes suppression count."""
        f = RateLimitFilter(period_sec=0.1, summary_enabled=True)
        msg = "Retrying upstream call"

        # First emission
        f(_make_record(msg))

        # Suppress 3 within window
        for _ in range(3):
            f(_make_record(msg))

        # Expire window, next emission should carry summary
        clock(0.15)
        resume = _make_record(msg)
        assert f(resume) is True
        assert "(suppressed 3 similar)" in resume["message"]

    def test_summary_format(self, clock):
        """Summary text format: '<original> (suppressed N similar)'."""
        f = RateLimitFilter(period_sec=0.1, summary_enabled=True)
        msg = "Health check failed"

        f(_make_record(msg))
        for _ in range(7):
            f(_make_record(msg))

        clock(0.15)
        resume = _make_record(msg)
        f(resume)
        assert resume["message"] == f"{msg} (suppressed 7 similar)"

    def test_summary_count_resets_after_emission(self, clock):
        """Suppressed count resets to zero after a summary is emitted."""
        f = RateLimitFilter(period_sec=0.1, summary_enabled=True)
        msg = "Cache miss"

        # First window: 1 pass + 2 suppressed
        f(_make_record(msg))
        f(_make_record(msg))
        f(_make_record(msg))

        # Second window: resume, count resets
        clock(0.15)
        resume = _make_record(msg)
        f(resume)  # emits with "(suppressed 2 similar)"

        # Third window: no suppressions yet, count should be 0
        assert f.get_suppressed_count(name="test.logger", level=20, message=msg) == 0

    def test_summary_disabled_leaves_message_unchanged(self, clock):
        """When summary_enabled=False, resumed message is not modified."""
        f = RateLimitFilter(period_sec=0.1, summary_enabled=False)
        msg = "Worker stalled"

        f(_make_record(msg))
        for _ in range(4):
            f(_make_record(msg))

        clock(0.15)
        resume = _make_record(msg)
        f(resume)
        assert resume["message"] == msg
        assert "suppressed" not in resume["message"]

    def test_no_summary_when_nothing_suppressed(self, clock):
        """No summary appended when there were no suppressions in the previous window."""
        f = RateLimitFilter(period_sec=0.1, summary_enabled=True)
        msg = "Heartbeat OK"

        f(_make_record(msg))
        # No suppressions -- window expires cleanly
        clock(0.15)

        resume = _make_record(msg)
        f(resume)
        assert resume["message"] == msg


class TestPatternNormalisation:
    """Variable parts of messages are normalised when ``normalise_numbers`` is set."""

    def test_large_numbers_normalised(self):
        """Messages differing only in large numbers (4+ digits) are treated as identical."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=True)
        assert f(_make_record("Processed batch 10001")) is True
        assert f(_make_record("Processed batch 99999")) is False

    def test_uuids_normalised(self):
        """Messages differing only in UUIDs are treated as identical."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=True)
        r1 = "Request 550e8400-e29b-41d4-a716-446655440000 failed"
        r2 = "Request a1b2c3d4-e5f6-7890-abcd-ef1234567890 failed"
        assert f(_make_record(r1)) is True
        assert f(_make_record(r2)) is False

    def test_ip_addresses_normalised(self):
        """Messages differing only in IP addresses are treated as identical."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=True)
        assert f(_make_record("Blocked connection from 192.168.1.10")) is True
        assert f(_make_record("Blocked connection from 10.20.30.40")) is False

    def test_iso_timestamps_normalised(self):
        """Messages differing only in ISO timestamps are treated as identical."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=True)
        assert f(_make_record("Event occurred at 2024-01-15T10:30:00.000Z")) is True
        assert f(_make_record("Event occurred at 2025-06-20T23:59:59.999Z")) is False

    def test_hex_strings_normalised(self):
        """Messages differing only in hex strings (8+ chars) are treated as identical."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=True)
        assert f(_make_record("Checksum mismatch: deadbeef1234abcd")) is True
        assert f(_make_record("Checksum mismatch: cafebabe87654321")) is False

    def test_mixed_variable_parts_normalised(self):
        """Messages with multiple variable parts (ID + IP) are still grouped."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=True)
        assert f(_make_record("Order 12345 from 192.168.0.1 rejected")) is True
        assert f(_make_record("Order 99999 from 10.0.0.5 rejected")) is False

    def test_normalisation_disabled_treats_different_numbers_as_different(self):
        """Without normalise_numbers, each distinct message is a separate key."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=False)
        assert f(_make_record("Failed for order 12345")) is True
        assert f(_make_record("Failed for order 67890")) is True

    def test_normalisation_disabled_same_message_still_suppressed(self):
        """Without normalise_numbers, exact duplicates are still suppressed."""
        f = RateLimitFilter(period_sec=30, normalise_numbers=False)
        msg = "Exact duplicate message"
        assert f(_make_record(msg)) is True
        assert f(_make_record(msg)) is False


class TestDifferentMessagesPassThrough:
    """Unrelated messages are not throttled by each other -- independent tracking."""

    def test_distinct_messages_each_pass_independently(self):
        """Five distinct messages all pass through even with a tight window."""
        f = RateLimitFilter(period_sec=30)
        messages = [
            "Connection refused",
            "Timeout waiting for lock",
            "Schema validation failed",
            "Queue depth exceeded",
            "Certificate expiring soon",
        ]
        results = [f(_make_record(m)) for m in messages]
        assert all(r is True for r in results)

    def test_throttle_on_one_does_not_affect_another(self):
        """Suppression of one message does not suppress a different message."""
        f = RateLimitFilter(period_sec=30)
        msg_a = "Service A unhealthy"
        msg_b = "Service B unhealthy"

        f(_make_record(msg_a))  # msg_a: first pass
        f(_make_record(msg_a))  # msg_a: suppressed

        # msg_b is unrelated -- must still pass
        assert f(_make_record(msg_b)) is True

    def test_same_text_different_level_tracked_independently(self):
        """Same message text at different log levels are separate throttle keys."""
        f = RateLimitFilter(period_sec=30)
        msg = "Disk usage high"
        assert f(_make_record(msg, level_no=20)) is True  # INFO
        assert f(_make_record(msg, level_no=40)) is True  # ERROR

    def test_past_max_keys_the_least_recently_passed_is_forgotten(self):
        """Distinct messages cannot grow the filter past ``max_keys``."""
        f = RateLimitFilter(period_sec=30, max_keys=2)
        for message in ("first", "second", "third"):
            assert f(_make_record(message)) is True

        assert f(_make_record("second")) is False
        assert f(_make_record("third")) is False
        assert f(_make_record("first")) is True
        assert f.get_suppressed_count("test.logger", 20, "second") == 0

    def test_max_keys_below_one_is_refused(self):
        with pytest.raises(ValueError, match="max_keys"):
            RateLimitFilter(max_keys=0)

    def test_same_text_different_logger_tracked_independently(self):
        """Same message from different logger names are separate throttle keys."""
        f = RateLimitFilter(period_sec=30)
        msg = "Pool exhausted"
        assert f(_make_record(msg, name="module.alpha")) is True
        assert f(_make_record(msg, name="module.beta")) is True


class TestWindowExpiry:
    """After the period, the same message is allowed again -- window semantics."""

    def test_message_allowed_after_window_expires(self, clock):
        """Same message passes again once the period has elapsed."""
        f = RateLimitFilter(period_sec=0.1)
        msg = "Upstream timeout"

        assert f(_make_record(msg)) is True
        assert f(_make_record(msg)) is False  # suppressed within window

        clock(0.15)
        assert f(_make_record(msg)) is True  # window expired, passes again

    def test_suppression_resumes_after_resumed_emission(self, clock):
        """After resuming post-expiry, further messages within the new window are suppressed."""
        f = RateLimitFilter(period_sec=0.1)
        msg = "Write buffer full"

        f(_make_record(msg))  # first pass

        clock(0.15)
        f(_make_record(msg))  # resumed after expiry

        # Now within a new window -- must suppress again
        assert f(_make_record(msg)) is False

    def test_window_boundary_is_per_message(self, monkeypatch):
        """Each message key has its own independent expiry timer.

        Driven by a fake clock rather than real sleeps. With sleeps this
        needed msg_b to still be inside its window after 0.07s of a 0.1s
        period -- 0.03s of slack, which a loaded test run overshoots, so it
        failed intermittently on suite load rather than on any real defect.
        """
        clock = {"now": 1_000.0}
        monkeypatch.setattr(time, "time", lambda: clock["now"])

        f = RateLimitFilter(period_sec=0.1)
        msg_a = "Alpha event"
        msg_b = "Beta event"

        f(_make_record(msg_a))
        clock["now"] += 0.08  # not yet expired for msg_a
        f(_make_record(msg_b))  # msg_b starts its own timer

        clock["now"] += 0.07  # msg_a at 0.15s (expired), msg_b at 0.07s

        assert f(_make_record(msg_a)) is True  # msg_a window expired
        assert f(_make_record(msg_b)) is False  # msg_b window still active

    def test_multiple_expiry_cycles_work_correctly(self, clock):
        """Filter correctly handles multiple pass/suppress cycles over time."""
        f = RateLimitFilter(period_sec=0.1)
        msg = "Metric collection lag"
        passes = []

        for cycle in range(3):
            # Each cycle: one pass, then suppress, then expire
            r = _make_record(msg)
            passes.append(f(r))  # should pass

            suppress = _make_record(msg)
            f(suppress)  # should suppress

            if cycle < 2:
                clock(0.15)  # expire before next cycle

        assert all(p is True for p in passes)

    def test_reset_restores_first_emission_behaviour(self):
        """After reset(), the filter behaves as if newly created."""
        f = RateLimitFilter(period_sec=30)
        msg = "Index rebuild started"

        f(_make_record(msg))
        assert f(_make_record(msg)) is False  # suppressed

        f.reset()

        assert f.get_suppressed_count(name="test.logger", level=20, message=msg) == 0
        assert f(_make_record(msg)) is True


# ---------------------------------------------------------------------------
# setup()'s throttle
# ---------------------------------------------------------------------------


class _Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _line(message: str = "Connection refused", **overrides) -> dict:
    """A loguru-shaped record with its own time stamp, as loguru hands a filter."""
    record = {
        "message": message,
        "level": logger.level("WARNING"),
        "name": "svc.worker",
        "file": "svc/worker.py",
        "line": 10,
        "extra": {},
        "time": datetime.now(UTC),
    }
    record.update(overrides)
    return record


def _throttle(burst: float = 1.0, rate: float = 1.0, **kwargs) -> tuple[ThrottleFilter, _Clock]:
    clock = _Clock()
    config = ThrottleConfig(enabled=True, burst=burst, rate=rate, **kwargs)
    return ThrottleFilter(config, clock=clock), clock


def test_throttle_defaults_are_scalo_rs_defaults():
    assert ThrottleConfig() == ThrottleConfig(
        enabled=False,
        burst=50.0,
        rate=1.0,
        max_signatures=10_000,
        excluded_fields=("request_id", "trace_id", "span_id"),
    )


@pytest.mark.parametrize("max_signatures", [0, -1])
def test_a_signature_limit_below_one_is_refused(max_signatures):
    with pytest.raises(ValueError, match="max_signatures"):
        ThrottleConfig(max_signatures=max_signatures)


# Each step moves the clock, sends that many identical lines, and counts the ones let through.
@pytest.mark.parametrize(
    ("burst", "rate", "steps"),
    [
        pytest.param(3, 1.0, [(0, 4, 3), (1, 2, 1), (10, 5, 3)], id="burst-then-one-a-second-capped-at-burst"),
        pytest.param(50, 1.0, [(0, 60, 50), (0.5, 1, 0), (0.5, 1, 1)], id="default-burst-and-rate"),
        pytest.param(1, 0.25, [(0, 2, 1), (2, 1, 0), (2, 1, 1)], id="a-token-every-four-seconds"),
        pytest.param(1, 1.0, [(0, 1, 1), (-5, 1, 0), (1, 1, 1)], id="clock-back-adds-nothing"),
        pytest.param(0, 1.0, [(0, 60, 50)], id="zero-burst-falls-back-to-50-and-1"),
        pytest.param(5, -1.0, [(0, 60, 50), (1, 2, 1)], id="negative-rate-falls-back-to-50-and-1"),
        pytest.param(float("nan"), 1.0, [(0, 60, 50)], id="nan-burst-falls-back"),
    ],
)
def test_burst_then_refill(burst, rate, steps):
    throttle, clock = _throttle(burst, rate)
    for advance, sent, expected in steps:
        clock.now += advance
        allowed = [throttle(_line()) for _ in range(sent)]
        assert allowed.count(True) == expected, (advance, sent)


# With burst 1 the second line goes through only when it has a signature of its own.
@pytest.mark.parametrize(
    ("first", "second", "shared"),
    [
        pytest.param({"extra": {"request_id": "r1"}}, {"extra": {"request_id": "r2"}}, True, id="request_id"),
        pytest.param({"extra": {"trace_id": "t1"}}, {"extra": {"trace_id": "t2"}}, True, id="trace_id"),
        pytest.param({"extra": {"span_id": "s1"}}, {"extra": {"span_id": "s2"}}, True, id="span_id"),
        pytest.param(
            {"extra": {"request_id": "r1", "trace_id": "t1", "span_id": "s1"}},
            {"extra": {"request_id": "r2", "trace_id": "t2", "span_id": "s2"}},
            True,
            id="all-three-ids",
        ),
        pytest.param({}, {"extra": {"request_id": "r1"}}, True, id="an-id-added"),
        pytest.param({"extra": {"order_id": 1}}, {"extra": {"order_id": 2}}, False, id="another-field"),
        pytest.param({}, {"extra": {"order_id": 1}}, False, id="another-field-added"),
        pytest.param({}, {"level": logger.level("ERROR")}, False, id="level"),
        pytest.param({}, {"name": "svc.other"}, False, id="logger-name"),
        pytest.param({}, {"line": 11}, False, id="call-site-line"),
        pytest.param({}, {"file": "svc/other.py"}, False, id="call-site-file"),
        pytest.param({}, {"message": "Connection reset"}, False, id="message"),
    ],
)
def test_signature_leaves_out_only_the_three_ids(first, second, shared):
    throttle, _clock = _throttle()
    assert throttle(_line(**first)) is True
    assert throttle(_line(**second)) is (not shared)


def test_excluded_fields_are_configurable():
    throttle = ThrottleFilter(ThrottleConfig(enabled=True, burst=1, excluded_fields=("tenant",)))
    assert throttle(_line(extra={"tenant": "a"})) is True
    assert throttle(_line(extra={"tenant": "b"})) is False
    assert throttle(_line(extra={"request_id": "r1"})) is True


@pytest.mark.parametrize(("normalise", "second_allowed"), [(False, True), (True, False)])
def test_normalise_numbers_matches_messages_differing_in_ids(normalise, second_allowed):
    throttle = ThrottleFilter(ThrottleConfig(enabled=True, burst=1), normalise_numbers=normalise)
    assert throttle(_line("Failed order_id=1")) is True
    assert throttle(_line("Failed order_id=2")) is second_allowed


@pytest.mark.parametrize(
    ("max_signatures", "expected"),
    [
        # b is the least recently seen when c arrives, so it starts again with a full bucket.
        pytest.param(2, [True, True, False, True, True, True], id="evicts-least-recently-seen"),
        pytest.param(10, [True, True, False, True, False, False], id="room-for-all"),
    ],
)
def test_signatures_past_the_limit_are_forgotten_least_recent_first(max_signatures, expected):
    throttle, _clock = _throttle(max_signatures=max_signatures)
    sent = ["a", "b", "a", "c", "b", "a"]
    assert [throttle(_line(message)) for message in sent] == expected


def test_one_record_reaching_several_sinks_takes_one_token():
    throttle, _clock = _throttle(burst=2)
    record = _line()
    assert [throttle(record), throttle(record), throttle(record)] == [True, True, True]
    assert throttle(_line()) is True
    assert throttle(_line()) is False


def test_a_record_without_a_time_stamp_is_judged_each_call():
    throttle, _clock = _throttle()
    record = _line()
    del record["time"]
    assert [throttle(record), throttle(record)] == [True, False]


def test_a_field_that_cannot_be_read_lets_the_line_through():
    class Unprintable:
        def __str__(self) -> str:
            raise RuntimeError("no text")

    throttle, _clock = _throttle()
    assert [throttle(_line(extra={"value": Unprintable()})) for _ in range(3)] == [True, True, True]


def test_reset_gives_every_signature_a_full_bucket():
    throttle, _clock = _throttle()
    assert [throttle(_line()), throttle(_line())] == [True, False]
    throttle.reset()
    assert throttle(_line()) is True


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, ThrottleConfig(), id="unset"),
        pytest.param({"LOG_THROTTLE_ENABLED": "1"}, ThrottleConfig(enabled=True), id="1"),
        pytest.param({"LOG_THROTTLE_ENABLED": "true"}, ThrottleConfig(enabled=True), id="true"),
        pytest.param({"LOG_THROTTLE_ENABLED": "TRUE"}, ThrottleConfig(enabled=True), id="TRUE"),
        pytest.param({"LOG_THROTTLE_ENABLED": "yes"}, ThrottleConfig(), id="yes-is-off-as-in-scalo-rs"),
        pytest.param({"LOG_THROTTLE_ENABLED": "0"}, ThrottleConfig(), id="0"),
        pytest.param({"LOG_THROTTLE_ENABLED": ""}, ThrottleConfig(), id="blank"),
        pytest.param({"LOG_THROTTLE_ENABLED": " 1"}, ThrottleConfig(), id="padded"),
        pytest.param(
            {"LOG_THROTTLE_BURST": "5", "LOG_THROTTLE_RATE": "0.25"},
            ThrottleConfig(burst=5.0, rate=0.25),
            id="burst-and-rate",
        ),
        pytest.param({"LOG_THROTTLE_BURST": "many"}, ThrottleConfig(), id="unparsable-burst"),
        pytest.param({"LOG_THROTTLE_RATE": ""}, ThrottleConfig(), id="blank-rate"),
        pytest.param(
            {"LOG_THROTTLE_BURST": "5", "LOG_THROTTLE_RATE": "-2"}, ThrottleConfig(burst=5.0), id="negative-rate"
        ),
    ],
)
def test_env_knobs(monkeypatch, env, expected):
    for name in ("LOG_THROTTLE_ENABLED", "LOG_THROTTLE_BURST", "LOG_THROTTLE_RATE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert ThrottleConfig.from_env() == expected


@pytest.mark.parametrize(
    ("throttle", "rate_limit_sec", "expected"),
    [
        pytest.param(None, 30, ThrottleConfig(enabled=True, burst=1.0, rate=1 / 30), id="window-to-bucket"),
        pytest.param(None, 0.5, ThrottleConfig(enabled=True, burst=1.0, rate=2.0), id="sub-second-window"),
        pytest.param(None, 0, ThrottleConfig(), id="zero-is-off"),
        pytest.param(ThrottleConfig(burst=7), 30, ThrottleConfig(burst=7), id="throttle-wins"),
    ],
)
def test_rate_limit_sec_maps_to_the_nearest_bucket(monkeypatch, throttle, rate_limit_sec, expected):
    monkeypatch.setenv("LOG_THROTTLE_ENABLED", "1")
    assert logger_module._resolve_throttle(throttle, rate_limit_sec) == expected


# ---------------------------------------------------------------------------
# The throttle through setup() and real loguru records
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_logger(monkeypatch):
    for name in LOGGER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    monkeypatch.setattr(logger_module, "_rate_limit_sec_warned", False)
    with preserved_stdlib_logging():
        yield
        logger.remove()


def _setup(monkeypatch, **kwargs) -> StreamDouble:
    stream = StreamDouble(False)
    monkeypatch.setattr(sys, "stderr", stream)
    setup(otel_tracing=False, log_format="json", **kwargs)
    return stream


def _messages(stream: StreamDouble) -> list[str]:
    return [json.loads(line)["fields"]["message"] for line in stream.getvalue().splitlines()]


@pytest.mark.parametrize(
    ("env", "kwargs", "written"),
    [
        pytest.param({}, {}, 5, id="off-by-default"),
        pytest.param({"LOG_THROTTLE_ENABLED": "1", "LOG_THROTTLE_BURST": "2"}, {}, 2, id="env"),
        pytest.param(
            {"LOG_THROTTLE_ENABLED": "1", "LOG_THROTTLE_BURST": "2"},
            {"throttle": ThrottleConfig()},
            5,
            id="throttle-off-beats-env",
        ),
        pytest.param({}, {"throttle": ThrottleConfig(enabled=True, burst=3)}, 3, id="throttle-arg"),
    ],
)
def test_setup_throttles_the_console(isolated_logger, monkeypatch, env, kwargs, written):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    stream = _setup(monkeypatch, **kwargs)
    for n in range(5):
        logger.warning("disk full", request_id=f"r{n}")
    assert _messages(stream).count("disk full") == written


def test_setup_keeps_lines_whose_other_fields_differ(isolated_logger, monkeypatch):
    stream = _setup(monkeypatch, throttle=ThrottleConfig(enabled=True, burst=1))
    for n in range(5):
        logger.warning("disk full", volume=f"v{n}")
    assert _messages(stream).count("disk full") == 5


def test_rate_limit_sec_still_throttles_and_warns_once(isolated_logger, monkeypatch):
    first = _setup(monkeypatch, rate_limit_sec=30)
    for _ in range(5):
        logger.warning("disk full")
    second = _setup(monkeypatch, rate_limit_sec=30)

    assert _messages(first).count("disk full") == 1
    assert sum("rate_limit_sec" in message for message in _messages(first)) == 1
    assert not any("rate_limit_sec" in message for message in _messages(second))


def test_rate_limit_sec_zero_turns_the_env_throttle_off(isolated_logger, monkeypatch):
    monkeypatch.setenv("LOG_THROTTLE_ENABLED", "1")
    monkeypatch.setenv("LOG_THROTTLE_BURST", "1")
    stream = _setup(monkeypatch, rate_limit_sec=0)
    for _ in range(3):
        logger.warning("disk full")
    assert _messages(stream).count("disk full") == 3


def test_every_sink_gets_the_lines_the_throttle_lets_through(isolated_logger):
    throttle = ThrottleFilter(ThrottleConfig(enabled=True, burst=2))
    logger.remove()
    sinks = [io.StringIO(), io.StringIO()]
    for sink in sinks:
        logger.add(sink, filter=throttle, format="{message}")
    for _ in range(5):
        logger.warning("disk full")
    assert [sink.getvalue().splitlines() for sink in sinks] == [["disk full"] * 2] * 2


class _SlowCounts(dict):
    """Suppression counts whose read takes long enough for a second thread to read the same count."""

    def get(self, key, default=None):
        value = super().get(key, default)
        threading.Event().wait(0.05)
        return value


def test_two_threads_reporting_one_suppressed_message_do_not_raise(clock):
    limit = RateLimitFilter(period_sec=30)
    limit(_make_record("boom"))
    assert limit(_make_record("boom")) is False
    clock(31)
    limit._skip_counts = _SlowCounts(limit._skip_counts)
    allowed: list[bool] = []
    errors: list[BaseException] = []

    def call() -> None:
        try:
            allowed.append(limit(_make_record("boom")))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert sorted(allowed) == [False, True]
