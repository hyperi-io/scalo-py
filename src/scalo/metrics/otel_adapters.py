#  Project:   scalo
#  File:      src/scalo/metrics/otel_adapters.py
#  Purpose:   prometheus-client's metric API over OpenTelemetry instruments
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""prometheus-client's metric API over OpenTelemetry instruments.

The same metric code runs on either backend: ``counter.labels(method="GET").inc()``
becomes ``counter.add(1, attributes={"method": "GET"})``. OpenTelemetry can't
drop a counter or histogram series, so ``remove`` and ``clear`` on those log one
warning and leave it exported.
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


class _BoundCounter:
    """OTel counter with pre-bound attribute set."""

    def __init__(self, counter: Any, attributes: dict[str, Any] | None = None) -> None:
        self._counter = counter
        self._attributes = attributes

    def inc(self, amount: float = 1) -> None:
        """Add ``amount``."""
        self._counter.add(amount, attributes=self._attributes)

    def count_exceptions(self, exception: type[BaseException] | tuple[type[BaseException], ...] = Exception) -> Any:
        """Return a context manager and decorator that adds 1 when ``exception`` is raised."""
        counter: Any = self
        return ExceptionCounter(counter, exception)


class _BoundGauge:
    """One series of a gauge. Once the gauge drops it, what is written here is never exported."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # None until the first write, and not exported until then.
        self._value: float | Callable[[], float] | None = None
        # Its function failed last time, which is warned about once until it works again.
        self._failing = False

    def set(self, value: float) -> None:
        """Set the gauge to ``value``."""
        with self._lock:
            self._value = float(value)

    def inc(self, amount: float = 1) -> None:
        """Raise the gauge by ``amount``."""
        with self._lock:
            # A gauge read through a function ignores inc and dec, as prometheus-client's does.
            if not callable(self._value):
                self._value = (self._value or 0.0) + amount

    def dec(self, amount: float = 1) -> None:
        """Lower the gauge by ``amount``."""
        self.inc(-amount)

    def set_function(self, f: Callable[[], float]) -> None:
        """Read the gauge from ``f`` at each collection."""
        with self._lock:
            self._value = f

    def set_to_current_time(self) -> None:
        """Set the gauge to the current Unix time in seconds."""
        self.set(time.time())

    def track_inprogress(self) -> Any:
        """Return a context manager and decorator that raises the gauge by 1 while it runs."""
        return InprogressTracker(self)

    def time(self) -> Any:
        """Return a context manager and decorator that sets the gauge to the seconds it took."""
        return Timer(self, "set")


class _BoundHistogram:
    """OTel histogram with pre-bound attribute set."""

    def __init__(self, histogram: Any, attributes: dict[str, Any] | None = None) -> None:
        self._histogram = histogram
        self._attributes = attributes

    def observe(self, value: float) -> None:
        """Record ``value``."""
        self._histogram.record(value, attributes=self._attributes)

    def time(self) -> Any:
        """Return a context manager and decorator that observes the seconds it took."""
        return Timer(self, "observe")


class _Adapter:
    """What every adapter has: label names, their conversion to attributes, and dropping a series."""

    def __init__(self, label_converter: _LabelConverter, name: str, labels: Sequence[str]) -> None:
        self._label_converter = label_converter
        self._name = name
        self._label_names = tuple(labels)
        self._warned = False

    def _series(self, values: tuple[Any, ...], named: dict[str, Any]) -> dict[str, Any]:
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


class OtelCounterAdapter(_Adapter, _BoundCounter):
    """Wraps an OTel Counter with prometheus-client-compatible API.

    Translates ``.labels(k=v).inc()`` into ``counter.add(1, attributes={...})``.
    """

    def __init__(
        self, counter: Any, label_converter: _LabelConverter, name: str = "", labels: Sequence[str] = ()
    ) -> None:
        _Adapter.__init__(self, label_converter, name, labels)
        _BoundCounter.__init__(self, counter)

    def labels(self, *args: Any, **kwargs: Any) -> _BoundCounter:
        """Return the counter bound to label values, by position in the declared order or by name."""
        return _BoundCounter(self._counter, self._series(args, kwargs))

    def add(self, amount: float, attributes: dict[str, Any] | None = None) -> None:
        """Native OTel API passthrough (for tests/advanced use)."""
        self._counter.add(amount, attributes=attributes)


class OtelGaugeAdapter(_Adapter, _BoundGauge):
    """Backs an OTel observable gauge with a prometheus-client-compatible API.

    Holds the current value of every labelset and reports all of them on each
    collection. A synchronous OTel Gauge exports a value only in the collection
    after it was set, so a value set once (a service's info or start time) would
    vanish from every later export. A labelset is reported until :meth:`remove`,
    :meth:`remove_by_labels` or :meth:`clear` drops it.
    """

    def __init__(self, label_converter: _LabelConverter, name: str = "", labels: Sequence[str] = ()) -> None:
        _Adapter.__init__(self, label_converter, name, labels)
        _BoundGauge.__init__(self)
        # The gauge itself is the series with no labels.
        self._current: dict[_SeriesKey, _BoundGauge] = {(): self}
        self._series_lock = threading.Lock()

    def _key(self, attributes: dict[str, Any]) -> _SeriesKey:
        return tuple(sorted(attributes.items()))

    def observe(self, options: Any) -> list[Any]:
        """Report every labelset's current value. The SDK calls this on each collection."""
        with self._series_lock:
            current = list(self._current.items())
        readings = []
        for key, series in current:
            value = series._value
            if value is None:
                continue
            try:
                reading: Any = value() if callable(value) else value
                reading = float(reading)
            except Exception as exc:  # Raising would lose every other labelset of the gauge.
                if not series._failing:
                    series._failing = True
                    logger.warning(
                        "A gauge's function failed, so its series is left out", metric=self._name, error=str(exc)
                    )
                continue
            series._failing = False
            readings.append(Observation(attributes=dict(key) or None, value=reading))
        return readings

    def labels(self, *args: Any, **kwargs: Any) -> _BoundGauge:
        """Return the gauge bound to label values, by position in the declared order or by name."""
        key = self._key(self._series(args, kwargs))
        with self._series_lock:
            return self._current.setdefault(key, _BoundGauge())

    def remove(self, *labelvalues: Any) -> None:
        """Stop reporting the labelset with these values, in the declared order.

        Raises:
            ValueError: The gauge has no labels, or the number of values isn't the number it declares.
        """
        if not labelvalues or not self._label_names:
            raise ValueError(f"{self._name}: {len(labelvalues)} values for the labels {list(self._label_names)}")
        key = self._key(self._series(labelvalues, {}))
        with self._series_lock:
            self._current.pop(key, None)

    def remove_by_labels(self, labels: dict[str, Any]) -> None:
        """Stop reporting every labelset that has all of ``labels``, or none when ``labels`` is empty.

        Raises:
            ValueError: A name the gauge doesn't declare.
        """
        unknown = [name for name in labels if name not in self._label_names]
        if unknown:
            raise ValueError(f"{self._name}: {unknown} not in the labels {list(self._label_names)}")
        if not labels:
            return
        wanted = set(self._label_converter(labels).items())
        with self._series_lock:
            self._current = {key: value for key, value in self._current.items() if not wanted <= set(key)}

    def clear(self) -> None:
        """Stop reporting every labelset. A gauge with no labels keeps its value."""
        if not self._label_names:
            return
        with self._series_lock:
            self._current = {(): self}
        with self._lock:
            self._value = None


class OtelHistogramAdapter(_Adapter, _BoundHistogram):
    """Wraps an OTel Histogram with prometheus-client-compatible API.

    Translates ``.labels(k=v).observe(v)`` into ``histogram.record(v, attributes={...})``.
    """

    def __init__(
        self, histogram: Any, label_converter: _LabelConverter, name: str = "", labels: Sequence[str] = ()
    ) -> None:
        _Adapter.__init__(self, label_converter, name, labels)
        _BoundHistogram.__init__(self, histogram)

    def labels(self, *args: Any, **kwargs: Any) -> _BoundHistogram:
        """Return the histogram bound to label values, by position in the declared order or by name."""
        return _BoundHistogram(self._histogram, self._series(args, kwargs))

    def record(self, value: float, attributes: dict[str, Any] | None = None) -> None:
        """Native OTel API passthrough (for tests/advanced use)."""
        self._histogram.record(value, attributes=attributes)
