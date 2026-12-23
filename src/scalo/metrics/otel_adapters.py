#  Project:   scalo
#  File:      src/scalo/metrics/otel_adapters.py
#  Purpose:   prometheus-client's metric API over OpenTelemetry instruments
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""prometheus-client's metric API over OpenTelemetry instruments.

The same metric code runs on either backend: ``counter.labels(method="GET").inc()``
becomes ``counter.add(1, attributes={"method": "GET"})``. The one difference is
that OpenTelemetry can't drop a counter or histogram series, so ``remove`` and
``clear`` on those log one warning and leave it exported.
"""

import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from scalo.logger import logger

try:
    from opentelemetry.metrics import Observation
    from prometheus_client.context_managers import ExceptionCounter, InprogressTracker, Timer
except ImportError:  # The backend disables itself without them, so no adapter is ever built.
    pass

type _LabelConverter = Callable[[dict[str, Any]], dict[str, Any]]
type _SeriesKey = tuple[tuple[str, Any], ...]


class _CounterMethods:
    """prometheus-client's counter helper, over ``inc``."""

    def count_exceptions(self, exception: type[BaseException] | tuple[type[BaseException], ...] = Exception) -> Any:
        """Return a context manager and decorator that adds 1 when ``exception`` is raised."""
        counter: Any = self
        return ExceptionCounter(counter, exception)


class _GaugeMethods:
    """prometheus-client's gauge helpers, over ``set``, ``inc`` and ``dec``."""

    def set(self, value: float) -> None:
        """Set the gauge to ``value``."""
        raise NotImplementedError

    def set_to_current_time(self) -> None:
        """Set the gauge to the current Unix time in seconds."""
        self.set(time.time())

    def track_inprogress(self) -> Any:
        """Return a context manager and decorator that raises the gauge by 1 while it runs."""
        return InprogressTracker(self)

    def time(self) -> Any:
        """Return a context manager and decorator that sets the gauge to the seconds it took."""
        return Timer(self, "set")


class _HistogramMethods:
    """prometheus-client's histogram helper, over ``observe``."""

    def time(self) -> Any:
        """Return a context manager and decorator that observes the seconds it took."""
        return Timer(self, "observe")


class _BoundCounter(_CounterMethods):
    """OTel counter with pre-bound attribute set."""

    def __init__(self, counter: Any, attributes: dict[str, Any]) -> None:
        self._counter = counter
        self._attributes = attributes

    def inc(self, amount: float = 1) -> None:
        self._counter.add(amount, attributes=self._attributes)


class _BoundGauge(_GaugeMethods):
    """OTel gauge with pre-bound attribute set."""

    def __init__(self, adapter: OtelGaugeAdapter, attributes: dict[str, Any]) -> None:
        self._adapter = adapter
        self._attributes = attributes

    def set(self, value: float) -> None:
        self._adapter._set(value, self._attributes)

    def inc(self, amount: float = 1) -> None:
        self._adapter._add(amount, self._attributes)

    def dec(self, amount: float = 1) -> None:
        self._adapter._add(-amount, self._attributes)

    def set_function(self, f: Callable[[], float]) -> None:
        self._adapter._set(f, self._attributes)


class _BoundHistogram(_HistogramMethods):
    """OTel histogram with pre-bound attribute set."""

    def __init__(self, histogram: Any, attributes: dict[str, Any]) -> None:
        self._histogram = histogram
        self._attributes = attributes

    def observe(self, value: float) -> None:
        self._histogram.record(value, attributes=self._attributes)


class _Adapter:
    """What every adapter has: label names, their conversion to attributes, and dropping a series."""

    def __init__(self, label_converter: _LabelConverter, name: str, labels: Sequence[str]) -> None:
        self._label_converter = label_converter
        self._name = name
        self._label_names = tuple(labels)
        self._warned = False

    def _attributes(self, values: tuple[Any, ...], named: dict[str, Any]) -> dict[str, Any]:
        """Return the attributes of a series given by label position or by label name.

        Raises:
            ValueError: Both are given, or the number of values isn't the number of labels declared.
        """
        if values and named:
            raise ValueError(f"{self._name}: give label values by position or by name, not both")
        if values:
            if len(values) != len(self._label_names):
                raise ValueError(f"{self._name}: {len(values)} values for the labels {list(self._label_names)}")
            named = dict(zip(self._label_names, values, strict=True))
        return self._label_converter(named)

    def _warn_series_stays(self) -> None:
        if not self._warned:
            self._warned = True
            logger.warning(
                "OpenTelemetry can't remove a counter or histogram series, so it stays exported", metric=self._name
            )

    def remove(self, *labelvalues: Any) -> None:
        """Log one warning and keep the series, which OpenTelemetry can't drop."""
        self._warn_series_stays()

    def remove_by_labels(self, labels: dict[str, Any]) -> None:
        """Log one warning and keep the series, which OpenTelemetry can't drop."""
        self._warn_series_stays()

    def clear(self) -> None:
        """Log one warning and keep the series, which OpenTelemetry can't drop."""
        self._warn_series_stays()


class OtelCounterAdapter(_Adapter, _CounterMethods):
    """Wraps an OTel Counter with prometheus-client-compatible API.

    Translates ``.labels(k=v).inc()`` into ``counter.add(1, attributes={...})``.
    """

    def __init__(
        self, counter: Any, label_converter: _LabelConverter, name: str = "", labels: Sequence[str] = ()
    ) -> None:
        super().__init__(label_converter, name, labels)
        self._counter = counter

    def labels(self, *args: Any, **kwargs: Any) -> _BoundCounter:
        """Return the counter bound to label values, by position in the declared order or by name."""
        return _BoundCounter(self._counter, self._attributes(args, kwargs))

    def inc(self, amount: float = 1) -> None:
        """Add ``amount`` with no attributes."""
        self._counter.add(amount)

    def add(self, amount: float, attributes: dict[str, Any] | None = None) -> None:
        """Native OTel API passthrough (for tests/advanced use)."""
        self._counter.add(amount, attributes=attributes)


class OtelGaugeAdapter(_Adapter, _GaugeMethods):
    """Backs an OTel observable gauge with a prometheus-client-compatible API.

    Holds the current value of every labelset and reports all of them on each
    collection. A synchronous OTel Gauge exports a value only in the collection
    after it was set, so a value set once (a service's info or start time) would
    vanish from every later export. A labelset is reported until :meth:`remove`,
    :meth:`remove_by_labels` or :meth:`clear` drops it.
    """

    def __init__(self, label_converter: _LabelConverter, name: str = "", labels: Sequence[str] = ()) -> None:
        super().__init__(label_converter, name, labels)
        self._current: dict[_SeriesKey, float | Callable[[], float]] = {}
        self._lock = threading.Lock()

    def _key(self, attributes: dict[str, Any]) -> _SeriesKey:
        return tuple(sorted(attributes.items()))

    def _set(self, value: float | Callable[[], float], attributes: dict[str, Any]) -> None:
        with self._lock:
            self._current[self._key(attributes)] = value if callable(value) else float(value)

    def _add(self, delta: float, attributes: dict[str, Any]) -> None:
        key = self._key(attributes)
        with self._lock:
            current = self._current.get(key, 0.0)
            # A gauge read through a function ignores inc and dec, as prometheus-client's does.
            if not callable(current):
                self._current[key] = current + delta

    def observe(self, options: Any) -> list[Any]:
        """Report every labelset's current value. The SDK calls this on each collection."""
        with self._lock:
            current = list(self._current.items())
        readings = []
        for key, value in current:
            try:
                reading: Any = value() if callable(value) else value
                reading = float(reading)
            except Exception as exc:  # Raising would lose every other labelset of the gauge.
                logger.warning(
                    "A gauge's function failed, so its series is left out", metric=self._name, error=str(exc)
                )
                continue
            readings.append(Observation(attributes=dict(key) or None, value=reading))
        return readings

    def labels(self, *args: Any, **kwargs: Any) -> _BoundGauge:
        """Return the gauge bound to label values, by position in the declared order or by name."""
        return _BoundGauge(self, self._attributes(args, kwargs))

    def set(self, value: float) -> None:
        """Set the unlabelled value to ``value``."""
        self._set(value, {})

    def inc(self, amount: float = 1) -> None:
        """Raise the unlabelled value by ``amount``."""
        self._add(amount, {})

    def dec(self, amount: float = 1) -> None:
        """Lower the unlabelled value by ``amount``."""
        self._add(-amount, {})

    def set_function(self, f: Callable[[], float]) -> None:
        """Read the unlabelled value from ``f`` at each collection."""
        self._set(f, {})

    def remove(self, *labelvalues: Any) -> None:
        """Stop reporting the labelset with these values, in the declared order."""
        key = self._key(self._attributes(labelvalues, {}))
        with self._lock:
            self._current.pop(key, None)

    def remove_by_labels(self, labels: dict[str, Any]) -> None:
        """Stop reporting every labelset that has all of ``labels``."""
        wanted = set(self._label_converter(labels).items())
        with self._lock:
            self._current = {key: value for key, value in self._current.items() if not wanted <= set(key)}

    def clear(self) -> None:
        """Stop reporting every labelset."""
        with self._lock:
            self._current.clear()


class OtelHistogramAdapter(_Adapter, _HistogramMethods):
    """Wraps an OTel Histogram with prometheus-client-compatible API.

    Translates ``.labels(k=v).observe(v)`` into ``histogram.record(v, attributes={...})``.
    """

    def __init__(
        self, histogram: Any, label_converter: _LabelConverter, name: str = "", labels: Sequence[str] = ()
    ) -> None:
        super().__init__(label_converter, name, labels)
        self._histogram = histogram

    def labels(self, *args: Any, **kwargs: Any) -> _BoundHistogram:
        """Return the histogram bound to label values, by position in the declared order or by name."""
        return _BoundHistogram(self._histogram, self._attributes(args, kwargs))

    def observe(self, value: float) -> None:
        """Record ``value`` with no attributes."""
        self._histogram.record(value)

    def record(self, value: float, attributes: dict[str, Any] | None = None) -> None:
        """Native OTel API passthrough (for tests/advanced use)."""
        self._histogram.record(value, attributes=attributes)
