#  Project:   scalo
#  File:      tests/unit/test_kafka_producer_rebuild.py
#  Purpose:   A producer a fatal error ended is replaced
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Fatal librdkafka errors, from its own mock broker."""

import asyncio
import ctypes
import functools
import gc
import logging
import math
import os
import subprocess
import sys
import threading
import time
import weakref

import pytest
from common.mock_kafka import (
    CLUSTER_AUTHORIZATION_FAILED,
    INIT_PRODUCER_ID,
    OUT_OF_ORDER_SEQUENCE_NUMBER,
    PRODUCE,
    mock_kafka,
)
from confluent_kafka import KafkaError, KafkaException

from scalo.kafka import AsyncKafkaProducer, KafkaProducer
from scalo.kafka import async_producer as async_module
from scalo.kafka import producer as producer_module
from scalo.metrics import create_metrics

LOST_COUNT = (PRODUCE, OUT_OF_ORDER_SEQUENCE_NUMBER)
COUNTER = "transport_producer_rebuilds_total"
REBUILDS = f'{COUNTER}{{transport="kafka"}}'


@pytest.fixture
def broker():
    with mock_kafka() as cluster:
        cluster.create_topic("events")
        yield cluster


@pytest.fixture
def metrics():
    return create_metrics("rebuild", backend="prometheus", enable_auto_update=False)


def _one_batch(broker, linger_ms: int = 60000) -> dict:
    """Return a config whose records leave in one request, at a flush or after ``linger_ms``."""
    return {"bootstrap.servers": broker.servers, "linger.ms": linger_ms}


def _a_request_each(broker) -> dict:
    return {
        "bootstrap.servers": broker.servers,
        "linger.ms": 0,
        "batch.num.messages": 1,
        "request.timeout.ms": 90000,
    }


def _queue(producer, name: str, on_delivery=None) -> None:
    """Queue a record without the poll ``send`` adds."""
    producer._producer.produce(topic="events", value=name.encode(), on_delivery=on_delivery)


def _end(producer) -> None:
    """Have the broker end the client, and meet the error in a flush."""
    _queue(producer, "ends-it")
    with pytest.raises(KafkaException):
        producer.flush(10)


def _wait_until_ended(producer) -> None:
    """Wait for librdkafka to end the client, leaving the error unserved."""
    client = producer._producer._client
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            client.produce("events", b"probe")
        except KafkaException as e:
            assert e.args[0].code() == KafkaError._FATAL
            return
        time.sleep(0.02)
    pytest.fail("the client never ended")


def _meet_in_send(producer: KafkaProducer) -> None:
    _wait_until_ended(producer)
    producer.send("events", "met")


@pytest.mark.parametrize(
    "meet",
    [
        pytest.param(lambda producer: producer.flush(), id="flush"),
        pytest.param(lambda producer: producer.flush(-0.5), id="flush-below-0"),
        pytest.param(lambda producer: producer.flush(math.inf), id="flush-for-ever"),
        pytest.param(lambda producer: producer.poll(10), id="poll"),
        pytest.param(lambda producer: producer.poll(-0.5), id="poll-below-0"),
        pytest.param(_meet_in_send, id="send"),
    ],
)
def test_the_call_that_meets_a_fatal_error_raises_it_and_the_next_send_is_delivered(broker, metrics, meet):
    """Each lost record is reported once, with an error its callback can read."""
    seen: list[tuple[str, bool]] = []

    def watch(name: str):
        return lambda err, _msg: seen.append((name, err is not None and err.code() != 0))

    # An error callback takes nothing from it.
    config = {**_one_batch(broker, 2000), "error_cb": lambda _error: None}
    producer = KafkaProducer(config, metrics=metrics)
    producer.send("events", "before", on_delivery=watch("before"))
    assert producer.flush(10) == 0
    first = producer._producer._client

    # Long enough for one native call over 0.2 s to go wrong.
    broker.answer_after(PRODUCE, (OUT_OF_ORDER_SEQUENCE_NUMBER, 400))
    for name in ("one", "two"):
        _queue(producer, name, watch(name))
    with pytest.raises(KafkaException) as raised:
        meet(producer)
    assert raised.value.args[0].code() in (OUT_OF_ORDER_SEQUENCE_NUMBER, KafkaError._FATAL)

    producer.send("events", "after", on_delivery=watch("after"))
    assert producer._producer._client is not first
    assert producer.flush(10) == 0
    assert sorted(seen) == [("after", False), ("before", False), ("one", True), ("two", True)]
    assert f"{REBUILDS} 1.0" in metrics.get_metrics_text()


def test_a_fatal_error_python_drops_is_raised_all_the_same(broker):
    """Its garbage collector can clear the error as confluent-kafka returns, which leaves a ``SystemError``."""
    # It raises with no Python frame of its own, as confluent-kafka does.
    drop = functools.partial(ctypes.pythonapi.PyErr_SetString, ctypes.py_object(SystemError), b"returned NULL")
    lost: list[bool] = []
    producer = KafkaProducer(_one_batch(broker, 500))
    rebuilt = producer._producer
    with pytest.raises(SystemError):
        rebuilt._serve(rebuilt._client, drop, 0)
    assert len(rebuilt) == 0
    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x", lambda err, _msg: lost.append(err is not None))
    _wait_until_ended(producer)
    with pytest.raises(KafkaException) as raised:
        rebuilt._serve(rebuilt._client, drop, 0)
    assert raised.value.args[0].code() == KafkaError._FATAL
    assert raised.value.__context__ is None
    assert rebuilt._serve(rebuilt._client, drop, 0) == 0
    producer.send("events", "after")
    assert producer.flush(10) == 0
    assert lost == [True]


def test_leaving_the_block_after_the_error_runs_the_callbacks(broker):
    """The error is raised once, so the exit is quiet."""
    lost: list[bool] = []
    with KafkaProducer(_one_batch(broker, 500)) as producer:
        broker.answer_with(*LOST_COUNT)
        _queue(producer, "x", lambda err, _msg: lost.append(err is not None))
        with pytest.raises(KafkaException):
            producer.poll(10)
    assert lost == [True]


@pytest.mark.parametrize(
    "serve",
    [
        pytest.param(lambda producer: producer.poll(0) > 0, id="poll"),
        pytest.param(lambda producer: producer.flush(0) == 0, id="flush"),
        pytest.param(lambda producer: producer.send("events", "after") is None, id="send"),
    ],
)
def test_one_call_runs_a_replaced_clients_callbacks(broker, serve):
    """A send met the error, so the old client still has to report it ahead of the records it lost."""
    lost: list[bool] = []
    producer = KafkaProducer(_one_batch(broker, 500))
    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x", lambda err, _msg: lost.append(err is not None))
    _wait_until_ended(producer)
    with pytest.raises(KafkaException):
        _queue(producer, "met")
    producer._producer._live()
    # One that waits, so every report is ready.
    producer._producer._retired[0].purge()
    assert len(producer._producer) >= 1
    assert serve(producer)
    assert lost == [True]


def test_statistics_do_not_keep_a_replaced_client(broker, monkeypatch):
    """Each client queues a statistics event every 10 ms, so its queue is never empty for long."""
    now = [0.0]
    monkeypatch.setattr(producer_module, "_clock", lambda: now[0])
    producer = KafkaProducer({**_one_batch(broker), "statistics.interval.ms": 10, "stats_cb": lambda _stats: None})
    for _ in range(3):
        now[0] += 1000
        broker.answer_with(*LOST_COUNT)
        _end(producer)
        producer.send("events", "x")
        deadline = time.monotonic() + 20
        while producer._producer._retired and time.monotonic() < deadline:
            time.sleep(0.01)
            producer.poll(0)
        assert producer._producer._retired == []


@pytest.mark.parametrize("errors", [1, 2])
def test_leaving_the_block_meets_the_error_and_still_runs_the_callbacks(broker, errors):
    """A record its callback sends again is delivered before the block ends, or lost with the next client."""
    delivered: list[bool] = []

    def resend(err, _msg) -> None:
        delivered.append(err is None)
        if len(delivered) == 1:
            _queue(producer, "again", resend)

    broker.answer_with(PRODUCE, *[OUT_OF_ORDER_SEQUENCE_NUMBER] * errors)
    with pytest.raises(KafkaException) as raised, KafkaProducer(_one_batch(broker)) as producer:
        _queue(producer, "x", resend)
    assert delivered == [False, errors == 1]
    assert isinstance(raised.value.__context__, KafkaException) == (errors == 2)


@pytest.mark.asyncio
async def test_leaving_the_async_block_runs_the_callbacks_too(broker):
    lost: list[bool] = []
    broker.answer_with(*LOST_COUNT)
    with pytest.raises(KafkaException):
        async with AsyncKafkaProducer(_one_batch(broker)) as producer:
            _queue(producer, "x", lambda err, _msg: lost.append(err is not None))
    assert lost == [True]


@pytest.mark.parametrize("has_ended", [False, True])
def test_leaving_the_block_on_a_callbacks_error_waits_for_nothing_more(broker, has_ended):
    """The record the callback queued has 40 s to wait for its answer, and a fatal error met earlier changes nothing."""
    error = KafkaException(KafkaError(KafkaError._TIMED_OUT))

    def fail(_err, _msg) -> None:
        broker.answer_after(PRODUCE, (0, 40000))
        _queue(producer, "slow")
        raise error

    with pytest.raises(KafkaException) as raised, KafkaProducer(_a_request_each(broker)) as producer:
        if has_ended:
            broker.answer_with(*LOST_COUNT)
        _queue(producer, "x", fail)
        if has_ended:
            _wait_until_ended(producer)
            with pytest.raises(KafkaException):
                _queue(producer, "met")
        started = time.monotonic()
    assert raised.value is error
    assert time.monotonic() - started < 25
    producer._producer._client.purge()


def test_leaving_the_block_runs_the_callbacks_when_another_send_rebuilds_first(broker, caplog):
    """A log handler sends on the warning, before the error reaches the block's end."""
    caplog.set_level(logging.WARNING, logger="scalo.kafka.producer")
    lost: list[bool] = []
    delivered: list[bool] = []

    class Sends(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            _finishes(lambda: _queue(producer, "from-the-handler", lambda err, _msg: delivered.append(err is None)))

    handler = Sends()
    producer_module.logger.addHandler(handler)
    try:
        broker.answer_with(*LOST_COUNT)
        with pytest.raises(KafkaException), KafkaProducer(_one_batch(broker)) as producer:
            _queue(producer, "x", lambda err, _msg: lost.append(err is not None))
    finally:
        producer_module.logger.removeHandler(handler)
    assert lost == [True]
    assert delivered == [True]


def test_a_callback_that_raises_as_the_block_ends_is_raised_over_the_fatal_error(broker):
    def fail(_err, _msg) -> None:
        raise ValueError("mine")

    broker.answer_with(*LOST_COUNT)
    with pytest.raises(ValueError, match="mine") as raised, KafkaProducer(_one_batch(broker)) as producer:
        _queue(producer, "x", fail)
    assert isinstance(raised.value.__context__, KafkaException)


def _finishes(target) -> None:
    """Run ``target`` on a thread, and raise what it raises or that it hangs."""
    raised: list[BaseException] = []

    def run() -> None:
        try:
            target()
        except BaseException as e:
            raised.append(e)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(30)
    assert not thread.is_alive()
    if raised:
        raise raised[0]


def test_a_callback_can_poll_for_room_in_a_full_queue(broker):
    """A client holds 100 records, and each lost one's callback sends two. None runs inside another."""
    producer = KafkaProducer({**_a_request_each(broker), "queue.buffering.max.messages": 100})
    producer.send("events", "before")
    assert producer.flush(10) == 0
    delivered: list[str] = []
    lost: list[str] = []
    refusals: list[str] = []
    depth, deepest = 0, 0

    def send(name: str) -> None:
        while True:
            try:
                return producer.send("events", name, on_delivery=report(name))
            except BufferError:
                refusals.append(name)
                producer.poll(0)
                time.sleep(0.001)

    def report(name: str):
        def run(err, _msg) -> None:
            nonlocal depth, deepest
            if not err:
                delivered.append(name)
                return
            lost.append(name)
            depth += 1
            deepest = max(deepest, depth)
            send(name)
            send(f"{name}-more")
            depth -= 1

        return run

    broker.answer_after(PRODUCE, (OUT_OF_ORDER_SEQUENCE_NUMBER, 4000))
    names = [str(n) for n in range(100)]
    for name in names:
        _queue(producer, name, report(name))
    with pytest.raises(KafkaException):
        producer.flush(20)
    _finishes(producer.flush)
    # The broker stored the few that were in flight behind the first.
    assert len(lost) > 90
    assert sorted(delivered) == sorted([*names, *(f"{name}-more" for name in lost)])
    assert refusals
    assert deepest == 1


_IN_A_CALLBACK = """
import sys, time
from scalo.kafka import KafkaProducer

ran, answers = [], []
class Report(list):
    # Empty, so a test of its truth says there is no callback.
    def __call__(self, *_):
        ran.append(len(ran))
        answers.append({"send": lambda: producer.send("t", "more"), "poll": lambda: producer.poll(0.01),
            "flush": lambda: producer.flush(0.01)}[sys.argv[1]]())
        assert ran[-1] == len(answers) - 1, "ran inside another"

report = Report()
config = {"bootstrap.servers": "127.0.0.1:1,127.0.0.1:2,127.0.0.1:3", "linger.ms": 60000, "log_level": 0,
    "statistics.interval.ms": 10 if sys.argv[2] == "stats_cb" else 0, "error_cb": lambda *_: None}
given = {} if sys.argv[2] == "record" else {sys.argv[2]: report}
producer = KafkaProducer({**config, **given})
for _ in range(20):
    producer._producer.produce(topic="t", value=b"x", **({} if given else {"on_delivery": report}))
producer._producer._client.purge()
deadline = time.monotonic() + 30
while len(ran) < 2 and time.monotonic() < deadline:
    time.sleep(0.5)
    producer.poll(0)
assert len(ran) == 20 if sys.argv[2] in ("record", "on_delivery") else len(ran) >= 2, ran
print(answers[0])
"""


@pytest.mark.parametrize(
    ("call", "given", "answer"),
    [
        ("send", "record", "None"),
        ("poll", "record", "0"),
        ("flush", "record", None),
        ("poll", "on_delivery", "0"),
        ("poll", "stats_cb", "0"),
        ("poll", "error_cb", "0"),
    ],
)
def test_a_call_in_a_callback_does_not_run_the_next_callback(call, given, answer):
    """confluent-kafka aborts the process there, so this has one of its own."""
    done = subprocess.run(
        [sys.executable, "-c", _IN_A_CALLBACK, call, given],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert done.returncode == 0, done.stderr
    if answer is None:
        # Statistics events count as well.
        assert int(done.stdout) >= 20
    else:
        assert done.stdout.strip() == answer


def test_a_send_in_a_callback_does_not_run_another_clients(broker):
    """The callback is a replaced client's, and the one it sends on has a report ready."""
    producer = KafkaProducer(_one_batch(broker))
    seen: list[str] = []

    def resend(_err, _msg) -> None:
        producer.send("events", "again")
        seen.append("x")

    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x", resend)
    with pytest.raises(KafkaException):
        producer.flush(10)
    _queue(producer, "y", lambda _err, _msg: seen.append("y"))
    producer._producer._retired[0].purge()
    producer._producer._client.purge()
    time.sleep(0.2)
    producer.poll(0)
    assert producer.flush(10) == 0
    assert seen == ["x", "y"]


@pytest.mark.parametrize("is_async", [False, True])
def test_a_send_that_raises_runs_the_callbacks_a_client_left(broker, caplog, is_async):
    """An app whose every send fails would otherwise keep each ended client. What one raises is logged."""
    lost: list[bool] = []
    producer = (AsyncKafkaProducer if is_async else KafkaProducer)(_one_batch(broker, 500))

    caplog.set_level(logging.WARNING, logger="scalo.kafka.producer")

    def fail(err, _msg) -> None:
        lost.append(err is not None)
        raise ValueError("mine")

    def send_and_fail(value: str | bytes) -> int:
        with pytest.raises(KafkaException) as raised:
            sent = producer.send("events", value)
            if sent is not None:
                asyncio.run(sent)
        return raised.value.args[0].code()

    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x", fail)
    _wait_until_ended(producer)
    assert send_and_fail("met") == KafkaError._FATAL
    assert lost == []
    deadline = time.monotonic() + 20
    while (not lost or producer._producer._retired) and time.monotonic() < deadline:
        assert send_and_fail(b"x" * 2_000_000) == KafkaError.MSG_SIZE_TOO_LARGE
    assert lost == [True]
    assert producer._producer._retired == []
    assert "ValueError: mine" in caplog.text


def test_a_dropped_producer_is_freed_with_a_record_unsent():
    """librdkafka holds the callback, and its threads last as long as the client does."""
    config = {"bootstrap.servers": "127.0.0.1:1", "log_level": 0, "error_cb": lambda *_: None}
    producer = KafkaProducer(config)
    producer.send("events", "x", on_delivery=lambda _err, _msg: None)
    freed = weakref.ref(producer._producer)
    del producer
    gc.collect()
    assert freed() is None


def test_a_log_handler_can_flush_after_the_error(broker, caplog):
    """It isn't inside a callback, so its flush covers the records the old client lost."""
    producer = KafkaProducer(_one_batch(broker))
    lost: list[bool] = []
    left: list[int] = []

    class Flushes(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno == logging.WARNING:
                producer.send("events", "from-the-handler")
                left.append(producer.flush(10))

    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x", lambda err, _msg: lost.append(err is not None))
    handler = Flushes()
    caplog.set_level(logging.WARNING, logger="scalo.kafka.producer")
    producer_module.logger.addHandler(handler)
    try:
        with pytest.raises(KafkaException):
            producer.flush(10)
    finally:
        producer_module.logger.removeHandler(handler)
    assert left == [0]
    assert lost == [True]


def test_a_poll_that_ran_a_callback_does_not_wait(broker):
    """The callback is a replaced client's, and the current one is idle."""
    producer = KafkaProducer(_one_batch(broker))
    lost: list[bool] = []
    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x", lambda err, _msg: lost.append(err is not None))
    with pytest.raises(KafkaException):
        producer.flush(10)
    producer._producer._live()
    producer._producer._retired[0].purge()
    started = time.monotonic()
    assert producer.poll(20) >= 1
    assert time.monotonic() - started < 10
    assert lost == [True]


def test_a_callback_can_flush_what_it_sends_again(broker):
    """It runs for a replaced client, which has this report and the next left."""
    producer = KafkaProducer(_one_batch(broker))
    delivered: list[str] = []

    def resend(name: str):
        def report(err, _msg) -> None:
            if not err:
                delivered.append(name)
                return
            producer.send("events", name, on_delivery=report)
            assert producer.flush() == 0
            assert name in delivered

        return report

    broker.answer_with(*LOST_COUNT)
    for name in ("one", "two"):
        _queue(producer, name, resend(name))
    with pytest.raises(KafkaException):
        producer.flush(10)
    producer._producer._live()
    _finishes(producer.flush)
    assert delivered == ["one", "two"]


def _hold_first(seen: list, is_inside: threading.Event, may_raise: threading.Event):
    """Return callbacks by name, of which the first to run waits for ``may_raise`` and then raises."""

    def report(name: str):
        def run(_err, _msg) -> None:
            seen.append(name)
            if len(seen) == 1:
                is_inside.set()
                assert may_raise.wait(30)
                raise ValueError("mine")

        return run

    return report


@pytest.mark.parametrize("replaced", ["before", "inside"])
def test_no_callback_is_lost_while_another_thread_is_inside_one(broker, replaced):
    """The client is replaced before the other thread's flush runs the first callback, or during it."""
    producer = KafkaProducer(_one_batch(broker))
    is_inside, may_raise = threading.Event(), threading.Event()
    seen: list[str] = []
    report = _hold_first(seen, is_inside, may_raise)

    broker.answer_with(*LOST_COUNT)
    for name in ("one", "two", "three"):
        _queue(producer, name, report(name))
    with pytest.raises(KafkaException):
        producer.flush(10)
    if replaced == "before":
        producer._producer._live()
    raised: list[Exception] = []

    def flush() -> None:
        try:
            producer.flush()
        except ValueError as e:
            raised.append(e)

    thread = threading.Thread(target=flush, daemon=True)
    thread.start()
    assert is_inside.wait(20)
    if replaced == "inside":
        producer._producer._live()
    for _ in range(2):
        producer.poll(0)
        assert producer.flush(0) > 0
    may_raise.set()
    thread.join(20)
    assert len(raised) == 1
    assert producer.flush(10) == 0
    assert seen == ["one", "two", "three"]


def test_a_flush_that_waits_for_another_threads_callback_rests(broker, monkeypatch):
    producer = KafkaProducer(_one_batch(broker))
    is_inside, may_raise = threading.Event(), threading.Event()
    seen: list[str] = []
    broker.answer_with(*LOST_COUNT)
    _queue(producer, "one", _hold_first(seen, is_inside, may_raise)("one"))
    with pytest.raises(KafkaException):
        producer.flush(10)
    producer._producer._live()

    raised: list[str] = []

    def flush() -> None:
        try:
            producer.flush()
        except ValueError as e:
            raised.append(str(e))

    thread = threading.Thread(target=flush, daemon=True)
    thread.start()
    assert is_inside.wait(20)
    flushes, flush_clients = [], producer._producer._flush_clients
    monkeypatch.setattr(producer._producer, "_flush_clients", lambda wait: flushes.append(wait) or flush_clients(wait))
    assert producer.flush(0.3) == 1
    # A native wait under 1 ms is none, so the last one loops.
    assert len([wait for wait in flushes if wait >= 0.001]) < 60
    threading.Timer(0.1, may_raise.set).start()
    assert producer.flush(20) == 0
    assert producer._producer._retired == []
    thread.join(20)
    assert raised == ["mine"]


def test_a_flush_waits_for_what_its_last_callback_sends(broker, monkeypatch):
    """A replaced client has an event left once its records are counted, and the event's callback sends."""
    producer = KafkaProducer(_one_batch(broker))
    delivered: list[bool] = []
    left = iter([1, 0])

    class Replaced:
        polls = 0

        def __len__(self) -> int:
            return next(left, 0)

        def poll(self, _timeout: float) -> int:
            self.polls += 1
            if self.polls == 2:
                _queue(producer, "late", lambda err, _msg: delivered.append(err is None))
            return self.polls - 1

    monkeypatch.setattr(producer._producer, "_retired", [Replaced()])
    assert producer.flush(20) == 0
    assert delivered == [True]


def test_a_flush_in_a_callback_follows_the_client_it_replaces(broker, monkeypatch):
    """The client it flushes has ended, and that client's own callback sends again on a third."""
    now = [0.0]
    monkeypatch.setattr(producer_module, "_clock", lambda: now[0])
    producer = KafkaProducer(_one_batch(broker))
    delivered: list[bool] = []
    outcomes: list[tuple[int, list[bool]]] = []

    def resend(_err, _msg) -> None:
        now[0] += 400
        _queue(producer, "again", lambda err, _msg: delivered.append(err is None))

    def flush_twice(_err, _msg) -> None:
        with pytest.raises(KafkaException):
            producer.flush(10)
        outcomes.append((producer.flush(10), list(delivered)))

    broker.answer_with(PRODUCE, *[OUT_OF_ORDER_SEQUENCE_NUMBER] * 2)
    _queue(producer, "first", flush_twice)
    with pytest.raises(KafkaException):
        producer.flush(10)
    _queue(producer, "second", resend)
    producer._producer._retired[0].purge()
    _finishes(producer.flush)
    assert outcomes == [(0, [True])]


@pytest.mark.parametrize("is_replaced", [False, True])
def test_the_count_includes_a_record_a_callback_is_sending_again(broker, monkeypatch, is_replaced):
    """Another thread runs the callback as the count reaches its client, and may replace the current client first."""
    now = [0.0]
    monkeypatch.setattr(producer_module, "_clock", lambda: now[0])
    producer = KafkaProducer(_one_batch(broker))
    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x", lambda _err, _msg: _queue(producer, "again"))
    with pytest.raises(KafkaException):
        producer.flush(10)
    rebuilt = producer._producer
    rebuilt._live()
    rebuilt._retired[0].purge()

    def send_again() -> None:
        if is_replaced:
            now[0] += 400
            rebuilt._end(rebuilt._client, KafkaException(KafkaError(KafkaError._FATAL)))
            rebuilt._live()
        producer.poll(0)

    class Counted:
        def __init__(self, client) -> None:
            self._client, self.poll = client, client.poll

        def __len__(self) -> int:
            if meanwhile:
                _finishes(meanwhile.pop())
            return len(self._client)

    meanwhile = [send_again]
    monkeypatch.setattr(rebuilt, "_retired", [Counted(rebuilt._retired[0])])
    assert len(rebuilt) == 1
    assert not meanwhile
    assert producer.flush(10) == 0


def test_every_replaced_client_runs_its_callbacks_when_some_raise(broker, monkeypatch):
    """Two clients were replaced with callbacks left, and the first of each raises."""
    now = [0.0]
    monkeypatch.setattr(producer_module, "_clock", lambda: now[0])
    producer = KafkaProducer(_one_batch(broker))
    seen: list[str] = []

    def report(name: str):
        def run(_err, _msg) -> None:
            seen.append(name)
            if name.endswith("one"):
                raise ValueError(name)

        return run

    with monkeypatch.context() as held:
        held.setattr(producer._producer, "_serve_retired", lambda: 0)
        for client in ("a", "b"):
            now[0] += 400
            broker.answer_with(*LOST_COUNT)
            for name in ("one", "two"):
                _queue(producer, f"{client}-{name}", report(f"{client}-{name}"))
            with pytest.raises(KafkaException):
                producer.flush(10)
            producer._producer._live()
    for client in producer._producer._retired:
        client.purge()
    raised: list[str] = []
    for _ in range(5):
        try:
            producer.poll(0)
        except ValueError as e:
            raised.append(str(e))
    assert sorted(raised) == ["a-one", "b-one"]
    assert sorted(seen) == ["a-one", "a-two", "b-one", "b-two"]
    assert producer._producer._retired == []


@pytest.mark.parametrize("at", range(4))
def test_a_signal_handler_can_send_at_any_moment(broker, metrics, monkeypatch, at):
    """Each read of the clock stands for the moment the signal arrives, the lock held or not."""
    producer = KafkaProducer(_one_batch(broker), metrics=metrics)
    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x")
    reads, outcomes, delivered = 0, [], []

    def handle() -> None:
        for _ in range(2):
            try:
                producer.send("events", "signal", on_delivery=lambda err, _msg: delivered.append(err is None))
                outcomes.append(True)
            except KafkaException:
                outcomes.append(False)

    def clock() -> float:
        nonlocal reads
        reads += 1
        if reads == at + 1:
            handle()
        return 1000.0

    monkeypatch.setattr(producer_module, "_clock", clock)

    def end_and_send() -> None:
        try:
            producer.flush(10)
        except KafkaException:
            pass
        else:
            # The handler's send met the error first.
            assert outcomes == [False, True]
        for _ in range(3):
            producer.send("events", "after", on_delivery=lambda err, _msg: delivered.append(err is None))
        assert producer.flush(10) == 0

    _finishes(end_and_send)
    assert len(outcomes) == 2
    assert delivered == [True] * (3 + sum(outcomes))
    assert not producer._producer._has_ended
    assert f"{REBUILDS} 1.0" in metrics.get_metrics_text()


def test_a_log_handler_may_send_while_the_client_is_built(broker, monkeypatch):
    """Building a TLS client can log, on this thread or behind a lock another holds. Neither send waits for it."""
    producer = KafkaProducer(broker.servers)
    broker.answer_with(*LOST_COUNT)
    _end(producer)
    build, outcomes = producer_module.build_client, []

    def handle() -> None:
        try:
            producer.send("events", "from-the-handler")
        except KafkaException as e:
            outcomes.append(e.args[0].code())

    def build_and_log(*args):
        handle()
        _finishes(handle)
        return build(*args)

    monkeypatch.setattr(producer_module, "build_client", build_and_log)
    delivered: list[bool] = []
    producer.send("events", "x", on_delivery=lambda err, _msg: delivered.append(err is None))
    assert outcomes == [KafkaError._FATAL] * 2
    assert producer.flush(10) == 0
    assert delivered == [True]


def test_the_thread_that_met_the_error_raises_it_after_another_has_rebuilt(broker, caplog):
    """It is held in its log call, where the other thread's send goes out."""
    producer = KafkaProducer(broker.servers)
    first = producer._producer._client
    broker.answer_with(*LOST_COUNT)
    _queue(producer, "x")
    _wait_until_ended(producer)
    is_logging, may_go = threading.Event(), threading.Event()
    was_let_go: list[bool] = []
    caplog.set_level(logging.WARNING, logger="scalo.kafka.producer")

    class Hold(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            is_logging.set()
            was_let_go.append(may_go.wait(20))

    outcomes: list[bool] = []

    def send() -> None:
        try:
            _queue(producer, "first")
            outcomes.append(True)
        except KafkaException:
            outcomes.append(False)

    handler = Hold()
    producer_module.logger.addHandler(handler)
    try:
        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        assert is_logging.wait(20)
        _queue(producer, "second")
        assert producer._producer._client is not first
        may_go.set()
        thread.join(20)
    finally:
        may_go.set()
        producer_module.logger.removeHandler(handler)
    assert was_let_go == [True]
    assert outcomes == [False]


def test_callbacks_can_send_every_lost_record_again(broker):
    """One flush then covers the resends, which keep their order."""
    producer = KafkaProducer(_one_batch(broker))
    names = [f"{n:03}" for n in range(300)]
    delivered: list[str] = []

    def resend(name: str):
        def report(err, msg) -> None:
            if err:
                producer.send("events", name, on_delivery=report)
            else:
                assert msg.value() == name.encode()
                delivered.append(name)

        return report

    broker.answer_with(*LOST_COUNT)
    for name in names:
        _queue(producer, name, resend(name))
    with pytest.raises(KafkaException):
        producer.flush(10)
    assert producer.flush(20) == 0
    assert delivered == names


def test_a_record_in_flight_is_lost_at_once(broker):
    """The broker takes 60 s to answer for the second record."""
    lost: list[bool] = []
    producer = KafkaProducer(_a_request_each(broker))
    producer.send("events", "before")
    assert producer.flush(10) == 0
    broker.answer_after(PRODUCE, (OUT_OF_ORDER_SEQUENCE_NUMBER, 3000), (0, 60000))
    for name in ("one", "two"):
        _queue(producer, name, lambda err, _msg: lost.append(err is not None))
    started = time.monotonic()
    with pytest.raises(KafkaException):
        producer.flush()
    assert producer.flush() == 0
    assert time.monotonic() - started < 50
    assert lost == [True, True]


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda: ValueError("mine"), id="any"),
        pytest.param(lambda: SystemError("mine"), id="system"),
        pytest.param(lambda: KafkaException(KafkaError(KafkaError._TIMED_OUT)), id="kafka"),
        pytest.param(lambda: KafkaException(KafkaError(KafkaError._FATAL)), id="another-clients-fatal"),
    ],
)
def test_what_a_callback_raises_reaches_the_caller(broker, error):
    """It says nothing about the client, healthy or ended, and every other callback still runs."""
    producer = KafkaProducer(_one_batch(broker))
    seen: list[str] = []

    def fail_first(name: str):
        def report(_err, _msg) -> None:
            seen.append(name)
            if len(seen) % 2:
                raise error()

        return report

    def flush_all() -> list[type]:
        raised = []
        deadline = time.monotonic() + 30
        while len(producer._producer) and time.monotonic() < deadline:
            try:
                producer.flush(10)
            except Exception as e:
                raised.append(type(e))
        return raised

    client = producer._producer._client
    for name in ("one", "two"):
        _queue(producer, name, fail_first(name))
    assert flush_all() == [type(error())]
    assert seen == ["one", "two"]
    assert producer._producer._client is client
    assert not producer._producer._has_ended

    broker.answer_with(*LOST_COUNT)
    for name in ("three", "four"):
        _queue(producer, name, fail_first(name))
    assert flush_all() == [KafkaException, type(error())]
    assert seen == ["one", "two", "three", "four"]
    producer.send("events", "after")
    assert producer.flush(10) == 0


def test_rebuilds_wait_longer_each_time_and_start_again_after_quiet(broker, monkeypatch):
    """A broker that denies every idempotent producer isn't given a client for every send."""
    now = [1000.0]
    monkeypatch.setattr(producer_module, "_clock", lambda: now[0])
    waits = [0, 5, 10, 20, 40, 60, 60]
    broker.answer_with(INIT_PRODUCER_ID, *[CLUSTER_AUTHORIZATION_FAILED] * (len(waits) + 4))
    producer = KafkaProducer(broker.servers)

    def end_and_rebuild_after(wait: float) -> None:
        _wait_until_ended(producer)
        ended = producer._producer._client
        with pytest.raises(KafkaException):
            producer.send("events", "x")
        if wait:
            now[0] += wait - 0.5
            with pytest.raises(KafkaException):
                producer.send("events", "x")
            assert producer._producer._client is ended
            now[0] += 0.5
        assert producer._producer._live() is not ended

    for wait in waits:
        end_and_rebuild_after(wait)
    # Each last error came 60 s before the last rebuild, so this is 299 s from one and the next is 300.
    now[0] += 239
    end_and_rebuild_after(0)
    end_and_rebuild_after(60)
    now[0] += 240
    end_and_rebuild_after(0)
    end_and_rebuild_after(5)
    assert producer.flush(10) == 0


@pytest.mark.parametrize(("backend", "label"), [("prometheus", "transport"), ("opentelemetry", "rpc_transport")])
def test_a_failed_rebuild_is_raised_and_the_next_send_tries_again(broker, backend, label):
    metrics = create_metrics("rebuild", backend=backend, enable_auto_update=False)

    def counts() -> list[str]:
        lines = metrics.get_metrics_text().splitlines()
        return [n.rsplit(" ", 1)[1] for n in lines if n.startswith(f"{COUNTER}{{") and f'{label}="kafka"' in n]

    producer = KafkaProducer(broker.servers, metrics=metrics)
    broker.answer_with(*LOST_COUNT)
    _end(producer)
    good = producer._producer._config
    producer._producer._config = {**good, "acks": "nonsense"}
    with pytest.raises(KafkaException) as raised:
        producer.send("events", "x")
    assert raised.value.args[0].code() == KafkaError._INVALID_ARG
    assert counts() in ([], ["0.0"])

    producer._producer._config = good
    delivered: list[bool] = []
    producer.send("events", "x", on_delivery=lambda err, _msg: delivered.append(err is None))
    assert producer.flush(10) == 0
    assert delivered == [True]
    assert counts() == ["1.0"]


def test_a_counter_that_fails_does_not_stop_the_send(broker):
    class Broken:
        def inc(self) -> None:
            raise RuntimeError("no metrics")

    producer = KafkaProducer(broker.servers)
    producer._producer._rebuilds = Broken()
    broker.answer_with(*LOST_COUNT)
    _end(producer)
    delivered: list[bool] = []
    producer.send("events", "x", on_delivery=lambda err, _msg: delivered.append(err is None))
    assert producer.flush(10) == 0
    assert delivered == [True]


def test_an_error_about_one_record_keeps_the_client(broker):
    producer = KafkaProducer({"bootstrap.servers": broker.servers, "message.max.bytes": 1000})
    client = producer._producer._client
    with pytest.raises(KafkaException):
        producer.send("events", b"x" * 5000)
    producer.send("events", "x")
    assert producer.flush(10) == 0
    assert producer._producer._client is client


def test_a_poll_with_no_limit_follows_the_rebuild(broker, monkeypatch):
    producer = KafkaProducer(broker.servers)
    broker.answer_with(*LOST_COUNT)
    _end(producer)
    assert producer.flush(10) == 0
    poll_clients, has_polled = producer._producer._poll_clients, threading.Event()

    def poll_and_say(wait: float) -> int:
        served = poll_clients(wait)
        has_polled.set()
        return served

    monkeypatch.setattr(producer._producer, "_poll_clients", poll_and_say)
    poller = threading.Thread(target=producer.poll, args=(-1,), daemon=True)
    poller.start()
    assert has_polled.wait(20)
    delivered: list[bool] = []
    _queue(producer, "after", lambda err, _msg: delivered.append(err is None))
    poller.join(10)
    assert not poller.is_alive()
    assert delivered == [True]


@pytest.mark.parametrize("is_replaced", [True, False])
def test_a_send_that_raced_the_error_goes_out_on_the_new_client(broker, metrics, monkeypatch, is_replaced):
    """The sender took the old client before it ended, and uses it after another call raised the error."""
    producer = KafkaProducer(broker.servers, metrics=metrics)
    broker.answer_with(*LOST_COUNT)
    stale = producer._producer._client
    _end(producer)
    live = producer._producer._live
    if is_replaced:
        live()
    answers = iter([stale])
    monkeypatch.setattr(producer._producer, "_live", lambda: next(answers, None) or live())
    delivered: list[bool] = []
    _queue(producer, "raced", lambda err, _msg: delivered.append(err is None))
    assert producer.flush(10) == 0
    assert delivered == [True]
    assert producer._producer._client is not stale
    assert not producer._producer._has_ended
    assert f"{REBUILDS} 1.0" in metrics.get_metrics_text()


def test_threads_that_send_through_a_rebuild_lose_nothing(broker, metrics):
    """Every record is delivered, through one rebuild, where its callback sends a lost one again."""
    producer = KafkaProducer(broker.servers, metrics=metrics)
    producer.send("events", "before")
    assert producer.flush(10) == 0
    names = {f"{thread}-{n}" for thread in range(4) for n in range(100)}
    delivered: list[str] = []
    start, is_over = threading.Barrier(6), threading.Event()

    def send(name: str) -> None:
        def report(err, _msg) -> None:
            if err:
                send(name)
            else:
                delivered.append(name)

        for _ in range(1000):
            try:
                _queue(producer, name, report)
                return
            except KafkaException:
                time.sleep(0.01)

    def send_hundred(thread: int) -> None:
        start.wait(10)
        for n in range(100):
            send(f"{thread}-{n}")
            time.sleep(0.002)

    def poll_for_a_while() -> None:
        start.wait(10)
        while not is_over.is_set():
            try:
                producer.poll(0.05)
            except KafkaException:
                continue

    broker.answer_with(*LOST_COUNT)
    threads = [threading.Thread(target=send_hundred, args=(n,), daemon=True) for n in range(4)]
    threads += [threading.Thread(target=poll_for_a_while, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 30
    while len(delivered) < len(names) and time.monotonic() < deadline:
        time.sleep(0.02)
    is_over.set()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()
    assert sorted(delivered) == sorted(names)
    assert f"{REBUILDS} 1.0" in metrics.get_metrics_text()


@pytest.mark.asyncio
async def test_every_awaited_send_learns_what_became_of_its_record(broker, metrics):
    """One waits on a record in flight for 60 s on a client another task replaces."""
    async with AsyncKafkaProducer(_a_request_each(broker), metrics=metrics) as producer:
        await producer.send_and_wait("events", "before", timeout=10)
        broker.answer_after(PRODUCE, (OUT_OF_ORDER_SEQUENCE_NUMBER, 5000), (0, 60000))

        async def send_until_delivered() -> int:
            for failures in range(1000):
                try:
                    await producer.send_and_wait("events", "after")
                    return failures
                except KafkaException, RuntimeError:
                    await asyncio.sleep(0.01)
            raise AssertionError("never delivered")

        lost = [asyncio.create_task(producer.send_and_wait("events", name)) for name in ("one", "two")]
        async with asyncio.timeout(45):
            while len(producer._producer) < 2 and not lost[0].done():
                await asyncio.sleep(0.01)
            rebuilds = asyncio.create_task(send_until_delivered())
            outcomes = await asyncio.gather(*lost, return_exceptions=True)
            await rebuilds
        for outcome in outcomes:
            assert type(outcome) in (KafkaException, RuntimeError), outcomes
            assert type(outcome) is KafkaException or "Kafka delivery failed" in str(outcome)
    assert f"{REBUILDS} 1.0" in metrics.get_metrics_text()


def test_a_report_for_an_abandoned_wait_does_not_reach_its_closed_loop(broker):
    """A later event loop's send runs the callback a cancelled one left behind."""
    producer = AsyncKafkaProducer(_a_request_each(broker))
    broker.answer_after(PRODUCE, (0, 5000))

    async def abandon() -> None:
        waiting = asyncio.create_task(producer.send_and_wait("events", "abandoned"))
        async with asyncio.timeout(20):
            while not len(producer._producer):
                await asyncio.sleep(0.01)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)

    asyncio.run(abandon())
    assert len(producer._producer) >= 1
    report = asyncio.run(producer.send_and_wait("events", "after", timeout=20))
    assert report.error is None


@pytest.mark.asyncio
async def test_a_report_that_races_the_timeout_is_dropped_quietly(broker, monkeypatch):
    """The poll that runs the callback ends after the deadline, before the loop has passed the report on."""
    producer = AsyncKafkaProducer(_one_batch(broker))
    errors: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: errors.append(context))
    served: list[int] = []

    async def run_late(call, *args):
        if call == producer._producer.poll:
            producer._producer._client.purge()
            time.sleep(0.6)
            served.append(call(0))
        else:
            call(*args)

    monkeypatch.setattr(async_module, "run_blocking", run_late)
    with pytest.raises(TimeoutError):
        await producer.send_and_wait("events", "x", timeout=0.5)
    await asyncio.sleep(0.01)
    assert served == [1]
    assert errors == []


@pytest.mark.parametrize("timeout", [0, 0.002, 0.1, 0.35])
def test_an_idle_call_lasts_its_timeout(broker, timeout):
    """One of twenty is on time, since a busy host only ever adds to it. None ends early."""
    producer = KafkaProducer(broker.servers)
    broker.answer_after(PRODUCE, (0, 60000))
    for call, answer in ((producer.poll, 0), (producer.flush, 1)):
        if answer:
            _queue(producer, "stuck")
        is_on_time = False
        for n in range(20):
            started = time.monotonic()
            assert call(timeout) == answer
            took = time.monotonic() - started
            assert took >= timeout * 0.9
            is_on_time = is_on_time or took < timeout + 0.09
            if is_on_time and n >= 2:
                break
        assert is_on_time
    producer._producer._client.purge()


def test_poll_takes_no_none():
    with pytest.raises(TypeError):
        KafkaProducer("127.0.0.1:1").poll(None)  # ty: ignore[invalid-argument-type]
