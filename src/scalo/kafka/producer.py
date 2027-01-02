# Project:   scalo
# File:      src/scalo/kafka/producer.py
# Purpose:   Kafka producer with corporate defaults
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Kafka producer with corporate defaults.

Provides a high-level producer that wraps confluent-kafka
with sensible defaults for enterprise use.
"""

import contextlib
import json
import logging
import math
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from confluent_kafka import KafkaError, KafkaException, Producer

from scalo.kafka.openssl_floor import build_client

from .config import PRODUCER_DEFAULTS, merge_config

if TYPE_CHECKING:
    from scalo.metrics.manager import MetricsManager

logger = logging.getLogger(__name__)

# A confluent-kafka call over 0.2 s runs delivery callbacks with a fatal error pending, and they raise SystemError.
_SLICE_SECS = 0.1

# The waits between rebuilds and the quiet time that ends them are scalo-rs's.
_REBUILD_WAIT_SECS = 5.0
_REBUILD_WAIT_MAX_SECS = 60.0
_REBUILD_QUIET_SECS = 300.0

# Longer than any topic name may be, so a produce to it fails and never queues, with the fatal error first.
_NO_TOPIC = "x" * 600

_clock = time.monotonic


def _is_native(error: Exception) -> bool:
    """Return True when confluent-kafka raised ``error`` itself, to the function that asks."""
    # An error a callback raised has the frame of its wrapper below this one, and may be another client's.
    return error.__traceback__ is None or error.__traceback__.tb_next is None


def _is_fatal(error: KafkaException) -> bool:
    """Return True when confluent-kafka raised ``error`` and it says the client has ended for good."""
    cause = error.args[0] if error.args else None
    return _is_native(error) and isinstance(cause, KafkaError) and (cause.fatal() or cause.code() == KafkaError._FATAL)


def _what_ended(client: Producer) -> KafkaException | None:
    """Return the fatal error that ended ``client``, or None where none has."""
    try:
        client.produce(_NO_TOPIC)
    except KafkaException as e:
        return e if _is_fatal(e) else None
    return None


def _marked(thread: threading.local, callback: Callable[..., Any]) -> Callable[..., Any]:
    """Return ``callback``, noting in ``thread`` whose callback it is while it runs.

    librdkafka holds this until the record is reported, so a reference to the producer would keep both for good.
    """

    def run(*args: Any) -> Any:
        outer = getattr(thread, "inside", None)
        thread.inside = getattr(thread, "client", None)
        try:
            return callback(*args)
        finally:
            thread.inside = outer

    return run


class RebuiltProducer:
    """A confluent-kafka ``Producer`` that is replaced after a fatal error ends it.

    The call that meets the error raises it, and the next ``produce`` goes out on a new client. ``poll`` and
    ``flush`` run the delivery callbacks of the records the old client held. A client that ends within
    5 minutes of the last one is replaced no sooner than 5 s after it was built, doubling to 60 s.
    ``produce`` raises until the new client is there.

    Args:
        config: The merged librdkafka config every client is built from.
        metrics: A manager to count rebuilds in, as ``transport_producer_rebuilds_total``.
    """

    def __init__(self, config: dict[str, Any], metrics: MetricsManager | None = None) -> None:
        self._thread = threading.local()
        # A copy keeps the TLS floor a merged config has beside its settings.
        self._config = config.copy()
        for name, value in config.items():
            if callable(value) and (name.endswith("_cb") or name == "on_delivery"):
                self._config[name] = _marked(self._thread, value)
        self._rebuilds: Any = None
        if metrics is not None:
            self._rebuilds = metrics.counter(
                "transport_producer_rebuilds_total",
                "Kafka producers rebuilt after a fatal error ended them, by transport",
                labels=["transport"],
            ).labels(transport="kafka")
        # Never held while a callback, a log handler or a build runs. Reentrant for a signal handler that sends.
        self._lock = threading.RLock()
        self._client = build_client(Producer, self._config)
        self._has_ended = False
        self._is_building = False
        # Replaced clients with delivery callbacks left to run.
        self._retired: list[Producer] = []
        self._ended_at = self._built_at = -math.inf
        self._wait = 0.0

    def __len__(self) -> int:
        while True:
            client = self._client
            # A callback may send a replaced client's record again, so the client it goes to is counted last.
            left = sum([len(retired) for retired in list(self._retired)]) + len(client)
            if client is self._client:
                return left

    def produce(self, **record: Any) -> None:
        """Queue one record, on a new client where the last one has ended."""
        if callable(on_delivery := record.get("on_delivery")):
            record["on_delivery"] = _marked(self._thread, on_delivery)
        try:
            self._queue(record)
        except Exception:
            # An app whose every send fails makes no other call to run the callbacks a replaced client left.
            if self._inside() is None:
                try:
                    self._serve_retired()
                except Exception:
                    logger.warning("kafka: a delivery callback raised while a send failed", exc_info=True)
            raise

    def _queue(self, record: dict[str, Any]) -> None:
        while True:
            client = self._live()
            try:
                client.produce(**record)
                return
            except KafkaException as e:
                # Where another call has raised the error, the record goes out on the client that comes next.
                if not _is_fatal(e) or self._end(client, e) or self._live() is client:
                    raise

    def serve(self) -> None:
        """Run the delivery callbacks that are ready, unless this is inside one.

        A callback that sends would otherwise run another client's inside itself, and get what that one raises.
        """
        if self._inside() is None:
            self.poll(0)

    def poll(self, timeout: float) -> int:
        """Run delivery callbacks, waiting up to ``timeout`` seconds for the first, and return how many events ran."""
        return self._sliced(self._poll_clients, timeout, lambda served: served > 0)

    def flush(self, timeout: float | None = None) -> int:
        """Wait up to ``timeout`` seconds for every record's delivery report, and return how many are left."""
        return self._sliced(self._flush_clients, -1 if timeout is None else timeout, lambda left: left == 0)

    def finish(self) -> None:
        """Flush, and again after each fatal error that ends it, for the callbacks it leaves."""
        # Another thread may rebuild before this one looks, so the client's own state can't say.
        self._thread.met_fatal = False
        try:
            self.flush()
        except KafkaException:
            if self._thread.met_fatal:
                self.finish()
            raise

    def _sliced(self, call: Callable[[float], int], timeout: float, is_done: Callable[[int], bool]) -> int:
        """Repeat ``call`` until its answer ``is_done`` or ``timeout`` seconds end. Below 0 is no limit."""
        timeout = float(timeout)
        left = math.inf if timeout < 0 else timeout
        deadline = time.monotonic() + left
        while True:
            answer = call(min(left, _SLICE_SECS))
            left = deadline - time.monotonic()
            if is_done(answer) or left <= 0:
                return answer

    def _poll_clients(self, wait: float) -> int:
        inside = self._inside()
        # Inside a callback this would run the next one a level deeper.
        served = self._serve_retired() if inside is None else 0
        client = self._client
        if client is inside:
            return self._rest(wait)
        return served + self._serve(client, client.poll, wait)

    def _flush_clients(self, wait: float) -> int:
        inside = self._inside()
        client = self._client
        if inside is not None:
            # A replaced client has the report of the callback this is inside left until it returns.
            self._rest(wait) if client is inside else self._serve(client, client.flush, wait)
            # A callback that ran may have replaced this client too.
            return len(self._client)
        self._serve_retired()
        client = self._client
        if self._retired and not len(client):
            # Another thread is running the callbacks left, and a flush of nothing returns at once.
            self._serve(client, client.poll, min(wait, 0.01))
        else:
            self._serve(client, client.flush, wait)
        left = len(self)
        if self._retired and not left:
            # Another thread's callback may have been the last of a replaced client.
            self._serve_retired()
            left = len(self)
        return left

    def _rest(self, wait: float) -> int:
        """Wait in place of a call on the client whose callback this is inside, which could abort the process.

        A nested call takes the outer one's thread state with it, and confluent-kafka asserts on the next callback.
        """
        time.sleep(wait)
        return 0

    def _serve_retired(self) -> int:
        """Run the callbacks replaced clients have ready, and let go of each client that has none left."""
        served = 0
        for client in list(self._retired):
            served += self._serve(client, client.poll, 0)
            # This counts a record until its callback returns, on any thread.
            if not len(client):
                # Another thread may have let go of it.
                with contextlib.suppress(ValueError):
                    self._retired.remove(client)
        return served

    def _inside(self) -> Producer | None:
        """Return the client whose callback this is inside."""
        return getattr(self._thread, "inside", None)

    def _serve(self, client: Producer, call: Callable[[float], int], wait: float) -> int:
        """Run ``client``'s ``call``, raising a fatal error only where it is news."""
        outer = getattr(self._thread, "client", None)
        while True:
            dropped = None
            self._thread.client = client
            try:
                return call(wait)
            except KafkaException as e:
                if not _is_fatal(e) or self._end(client, e):
                    raise
            except SystemError as e:
                if not _is_native(e):
                    raise
                dropped = e
            finally:
                self._thread.client = outer
            if dropped is not None:
                # Python's garbage collector can run as confluent-kafka returns, and drop the fatal error it raises.
                fatal = _what_ended(client)
                if fatal is None:
                    raise dropped
                if self._end(client, fatal):
                    raise fatal
                return 0

    def _end(self, client: Producer, error: KafkaException) -> bool:
        """Mark ``client`` as ended by ``error`` and fail the records it holds. Return False where that was known."""
        now = _clock()
        with self._lock:
            # No call between the test and the marks, where a signal handler could send.
            if client is not self._client or self._has_ended:
                return False
            self._has_ended = True
            wait = 0.0 if now - self._ended_at >= _REBUILD_QUIET_SECS else self._wait * 2 or _REBUILD_WAIT_SECS
            self._wait = wait if wait < _REBUILD_WAIT_MAX_SECS else _REBUILD_WAIT_MAX_SECS
            self._ended_at = now
            # A record in flight would otherwise hold its report until the broker answers.
            client.purge(blocking=False)
            self._thread.met_fatal = True
        logger.warning("kafka: a fatal error ended the producer: %s", error)
        return True

    def _live(self) -> Producer:
        """Return the client to send on, a new one where the last has ended and its wait is over."""
        now = _clock()
        with self._lock:
            # No call between the test and the mark, where a signal handler could send.
            if not self._has_ended or self._is_building or now < self._built_at + self._wait:
                return self._client
            self._is_building = True
        try:
            fresh = build_client(Producer, self._config)
            with self._lock:
                self._built_at = _clock()
                self._retired.append(self._client)
                self._client = fresh
                self._has_ended = False
        finally:
            self._is_building = False
        logger.info("kafka: rebuilt the producer after a fatal error")
        if self._rebuilds is not None:
            try:
                self._rebuilds.inc()
            except Exception:
                logger.warning("kafka: the producer rebuild was not counted", exc_info=True)
        return fresh


class KafkaProducer:
    """Kafka producer with corporate defaults.

    Wraps confluent-kafka Producer with sensible defaults
    and a simplified API.

    Args:
        config: Either bootstrap.servers string or full config dict
        metrics: A manager to count rebuilds in, as ``transport_producer_rebuilds_total``

    A fatal librdkafka error, such as a broker that lost count of an idempotent producer's batches, is
    raised once by ``send``, ``poll`` or ``flush``. The next ``send`` builds a new client and goes out on it.

    Example:
        with KafkaProducer("localhost:9092") as producer:
            producer.send("my-topic", {"event": "user_created", "user_id": 123})
            producer.send("my-topic", "plain text message", key="user-123")
    """

    def __init__(
        self,
        config: str | dict[str, Any],
        *,
        metrics: MetricsManager | None = None,
    ):
        # Normalize config to dict
        if isinstance(config, str):
            config = {"bootstrap.servers": config}

        # Merge with defaults
        self._config = merge_config(config, PRODUCER_DEFAULTS)

        self._producer = RebuiltProducer(self._config, metrics)

    def __repr__(self) -> str:
        from .config import mask_credentials

        return f"KafkaProducer(config={mask_credentials(self._config)!r})"

    def __enter__(self) -> KafkaProducer:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._producer.finish()

    # =========================================================================
    # Send Messages
    # =========================================================================

    def send(
        self,
        topic: str,
        value: str | bytes | dict | list,
        key: str | bytes | None = None,
        partition: int | None = None,
        headers: dict[str, str] | None = None,
        on_delivery: Any = None,
    ) -> None:
        """Send a message to Kafka.

        Args:
            topic: Target topic name
            value: Message value (str, bytes, or JSON-serializable dict/list)
            key: Optional message key
            partition: Optional target partition
            headers: Optional headers dict
            on_delivery: Optional callback(err, msg) for delivery report
        """
        # Serialize value
        if isinstance(value, (dict, list)):
            value_bytes = json.dumps(value).encode("utf-8")
        elif isinstance(value, str):
            value_bytes = value.encode("utf-8")
        else:
            value_bytes = value

        # Serialize key
        key_bytes = None
        if key is not None:
            if isinstance(key, str):
                key_bytes = key.encode("utf-8")
            else:
                key_bytes = key

        # Convert headers
        headers_list = None
        if headers:
            headers_list = [(k, v.encode("utf-8") if isinstance(v, str) else v) for k, v in headers.items()]

        # Build produce kwargs
        kwargs: dict[str, Any] = {
            "topic": topic,
            "value": value_bytes,
        }
        if key_bytes is not None:
            kwargs["key"] = key_bytes
        if partition is not None:
            kwargs["partition"] = partition
        if headers_list is not None:
            kwargs["headers"] = headers_list
        if on_delivery is not None:
            kwargs["on_delivery"] = on_delivery

        # Send
        self._producer.produce(**kwargs)
        self._producer.serve()

    # =========================================================================
    # Flush and Poll
    # =========================================================================

    def flush(self, timeout: float | None = None) -> int:
        """Wait for all messages to be delivered.

        Args:
            timeout: Maximum wait time in seconds (None = infinite)

        Returns:
            Number of messages still in queue (0 if all delivered)
        """
        return self._producer.flush(timeout)

    def poll(self, timeout: float = 0) -> int:
        """Poll for delivery callbacks.

        Args:
            timeout: Maximum wait time in seconds

        Returns:
            Number of events processed
        """
        return self._producer.poll(timeout)
