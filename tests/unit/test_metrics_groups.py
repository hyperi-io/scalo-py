#  Project:      scalo
#  File:         test_metrics_groups.py
#  Purpose:      Tests for metric groups matching the scalo-rs standard
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for metric groups -- composable metric structs for services."""

import time

import pytest

from scalo.metrics import MetricsManager, NoOpMetric, NullMetricsManager, create_metrics
from scalo.metrics.groups import (
    AppMetrics,
    BackpressureMetrics,
    BufferMetrics,
    CircuitBreakerMetrics,
    ConsumerMetrics,
    SinkMetrics,
)


@pytest.fixture
def mgr() -> MetricsManager:
    """Create a fresh MetricsManager with Prometheus backend for testing."""
    return create_metrics(f"loader_{int(time.monotonic_ns())}", backend="prometheus", enable_auto_update=False)


class TestMetricNamespace:
    """The metric namespace is bare by default and prefixes all metrics when set."""

    def test_bare_by_default(self):
        """With no namespace, built-in group metrics are unprefixed."""
        m = create_metrics(f"loader_{int(time.monotonic_ns())}", backend="prometheus", enable_auto_update=False)
        AppMetrics(m, version="1.0.0", commit="abc")
        m.counter("custom_total", "A custom app metric").inc()
        output = m.metrics_text
        assert "records_received_total" in output
        assert "custom_total" in output
        # No library brand prefix leaks into names.
        assert "scalo_records_received_total" not in output
        assert "dfe_records_received_total" not in output

    def test_namespace_prefixes_group_and_custom_metrics(self):
        """A set namespace prefixes BOTH built-in group metrics and the app's own."""
        m = create_metrics(
            f"loader_{int(time.monotonic_ns())}",
            backend="prometheus",
            enable_auto_update=False,
            metric_prefix="myapp",
        )
        AppMetrics(m, version="1.0.0", commit="abc")
        m.counter("custom_total", "A custom app metric").inc()
        output = m.metrics_text
        assert "myapp_records_received_total" in output
        assert "myapp_custom_total" in output


class TestGroupPrefix:
    """A group's prefix= goes after the manager's namespace, so two groups share one manager."""

    @pytest.mark.parametrize(
        ("namespace", "prefix", "name"),
        [("dfe", "hunt", "dfe_hunt_info"), ("", "hunt", "hunt_info"), ("dfe", "", "dfe_info"), ("", "", "info")],
    )
    def test_prefix_joins_the_namespace(self, namespace, prefix, name):
        m = create_metrics(
            f"loader_{time.monotonic_ns()}", backend="prometheus", enable_auto_update=False, metric_prefix=namespace
        )
        AppMetrics(m, version="1.0.0", commit="abc", prefix=prefix)
        assert f"\n{name}{{" in "\n" + m.metrics_text

    def test_two_groups_of_one_kind_share_a_manager(self, mgr: MetricsManager):
        hunt = SinkMetrics(mgr, prefix="hunt")
        schema = SinkMetrics(mgr, prefix="schema")
        hunt.record_error("clickhouse")
        schema.record_error("clickhouse")
        output = mgr.metrics_text
        assert 'hunt_sink_errors_total{backend="clickhouse"} 1.0' in output
        assert 'schema_sink_errors_total{backend="clickhouse"} 1.0' in output

    @pytest.mark.parametrize("prefix", ["Hunt", "1hunt", "hunt_", "hunt-x", "_hunt", "hunt sink"])
    def test_an_invalid_prefix_is_refused(self, mgr: MetricsManager, prefix):
        with pytest.raises(ValueError, match="metric prefix"):
            AppMetrics(mgr, version="1.0.0", commit="abc", prefix=prefix)


class TestNullMetricsManager:
    """Every instrument of a NullMetricsManager is a NoOpMetric, so a group registers on it unchanged."""

    def test_groups_register_and_record_nothing(self):
        null = NullMetricsManager("off")
        app = AppMetrics(null, version="1.0.0", commit="abc", prefix="hunt")
        app.record_received(5)
        SinkMetrics(null).record_error("clickhouse")
        assert null.enabled is False
        assert b"_total" not in null.metrics

    @pytest.mark.parametrize("make", ["counter", "gauge", "histogram"])
    def test_each_instrument_is_a_no_op(self, make):
        metric = getattr(NullMetricsManager(), make)("x", "d", ["a"])
        assert isinstance(metric, NoOpMetric)
        metric.labels(a="1").inc()
        with metric.time():
            pass


def _app(manager: MetricsManager) -> AppMetrics:
    return AppMetrics(manager, version="1.0.0", commit="def456")


# What a call records: the group, the call, then each series and its value
_RECORDED = [
    (_app, lambda g: g.record_received(10), {"records_received_total": 10}),
    (_app, lambda g: g.record_processed(5), {"records_processed_total": 5}),
    (_app, lambda g: g.record_error(1), {"records_error_total": 1}),
    (_app, lambda g: g.record_bytes_received(1024), {"bytes_received_total": 1024}),
    (_app, lambda g: g.record_bytes_written(2048), {"bytes_written_total": 2048}),
    (_app, lambda g: g.set_memory(used=512, limit=1024), {"memory_used_bytes": 512, "memory_limit_bytes": 1024}),
    (_app, lambda g: g.record_config_reload("error"), {'config_reloads_total{result="error"}': 1}),
    (
        BufferMetrics,
        lambda g: g.set_buffer_state(bytes_val=4096, records=100),
        {"buffer_bytes": 4096, "buffer_records": 100},
    ),
    (
        BufferMetrics,
        lambda g: g.record_flush(duration_seconds=0.042, trigger="size"),
        {
            "buffer_flush_total": 1,
            "buffer_flush_duration_seconds_sum": 0.042,
            'buffer_flush_trigger_total{trigger="size"}': 1,
        },
    ),
    (ConsumerMetrics, lambda g: g.record_poll_duration(0.015), {"consumer_poll_duration_seconds_sum": 0.015}),
    (ConsumerMetrics, lambda g: g.record_offsets_committed(), {"offsets_committed_total": 1}),
    (
        SinkMetrics,
        lambda g: g.record_duration(backend="clickhouse", duration_seconds=0.015),
        {'sink_duration_seconds_sum{backend="clickhouse"}': 0.015},
    ),
    (SinkMetrics, lambda g: g.record_error(backend="clickhouse"), {'sink_errors_total{backend="clickhouse"}': 1}),
    (SinkMetrics, lambda g: g.record_bytes_sent(fmt="json", nbytes=2048), {'bytes_sent_total{format="json"}': 2048}),
    (SinkMetrics, lambda g: g.set_concurrent_inserts(3), {"concurrent_inserts": 3}),
    (
        CircuitBreakerMetrics,
        lambda g: [g.set_state(target=state, state=state) for state in ("closed", "open", "half_open")],
        {
            'circuit_breaker_state{target="closed"}': 0,
            'circuit_breaker_state{target="open"}': 1,
            'circuit_breaker_state{target="half_open"}': 2,
        },
    ),
    (
        CircuitBreakerMetrics,
        lambda g: g.record_transition(target="db", to_state="open"),
        {'circuit_breaker_transitions_total{target="db",to_state="open"}': 1},
    ),
    (BackpressureMetrics, lambda g: g.record_event(), {"backpressure_events_total": 1}),
    (BackpressureMetrics, lambda g: g.record_duration(0.5), {"backpressure_duration_seconds_total": 0.5}),
]


@pytest.mark.parametrize(("group", "record", "expected"), _RECORDED, ids=[next(iter(row[2])) for row in _RECORDED])
def test_a_group_records_the_value_it_is_given(mgr: MetricsManager, group, record, expected):
    record(group(mgr))
    series = dict(line.rsplit(" ", 1) for line in mgr.metrics_text.splitlines() if not line.startswith("#"))
    assert {name: float(series.get(name, "nan")) for name in expected} == expected


def test_start_time_is_when_the_group_was_made(mgr: MetricsManager):
    before = time.time()
    _app(mgr)
    series = dict(line.rsplit(" ", 1) for line in mgr.metrics_text.splitlines() if not line.startswith("#"))
    assert before <= float(series["start_time_seconds"]) <= time.time()


class TestAppMetrics:
    """Test AppMetrics group -- mandatory for all services."""

    def test_construction(self, mgr: MetricsManager):
        """AppMetrics registers all mandatory metrics on construction."""
        app = AppMetrics(mgr, version="1.2.3", commit="abc123")
        assert app is not None

    def test_info_gauge_set(self, mgr: MetricsManager):
        """Info gauge is 1 with scalo-rs's labels, version and commit, and no app label."""
        from prometheus_client.parser import text_string_to_metric_families

        AppMetrics(mgr, version="1.2.3", commit="abc123")
        families = {family.name: family for family in text_string_to_metric_families(mgr.metrics_text)}
        samples = [(sample.labels, sample.value) for sample in families["info"].samples]
        assert samples == [({"version": "1.2.3", "commit": "abc123"}, 1.0)]


class TestBufferMetrics:
    """Test BufferMetrics group -- for receiver, loader, archiver."""

    def test_construction(self, mgr: MetricsManager):
        """BufferMetrics registers all buffer metrics on construction."""
        buf = BufferMetrics(mgr)
        assert buf is not None

    def test_custom_buckets(self, mgr: MetricsManager):
        """BufferMetrics accepts custom histogram buckets."""
        custom_buckets = (0.001, 0.01, 0.1, 1.0, 10.0)
        buf = BufferMetrics(mgr, flush_duration_buckets=custom_buckets)
        buf.record_flush(duration_seconds=0.005, trigger="age")
        output = mgr.metrics_text
        assert "buffer_flush_duration_seconds" in output


class TestConsumerMetrics:
    """Test ConsumerMetrics group -- for Kafka consumer apps."""

    def test_construction(self, mgr: MetricsManager):
        """ConsumerMetrics registers all consumer metrics on construction."""
        consumer = ConsumerMetrics(mgr)
        assert consumer is not None

    @pytest.mark.parametrize(
        ("record", "family", "labels", "value"),
        [
            (
                lambda c: c.set_lag(topic="events", partition=0, lag=1500, group_id="loaders"),
                "consumer_lag",
                {"group_id": "loaders", "topic": "events", "partition": "0"},
                1500.0,
            ),
            (
                lambda c: c.set_lag(topic="events", partition=3, lag=7),
                "consumer_lag",
                {"group_id": "", "topic": "events", "partition": "3"},
                7.0,
            ),
            (
                lambda c: c.set_partitions_assigned(6, group_id="loaders"),
                "consumer_partitions_assigned",
                {"group_id": "loaders"},
                6.0,
            ),
            (lambda c: c.set_partitions_assigned(2), "consumer_partitions_assigned", {"group_id": ""}, 2.0),
            (lambda c: c.record_rebalance(group_id="loaders"), "consumer_rebalance", {"group_id": "loaders"}, 1.0),
            (lambda c: c.record_rebalance(), "consumer_rebalance", {"group_id": ""}, 1.0),
        ],
    )
    def test_group_series_carry_group_id(self, mgr: MetricsManager, record, family, labels, value):
        """Lag, assignment and rebalances carry scalo-rs's ``group_id`` label, empty when no group is named."""
        from prometheus_client.parser import text_string_to_metric_families

        record(ConsumerMetrics(mgr))
        families = {f.name: f for f in text_string_to_metric_families(mgr.metrics_text)}
        samples = [(s.labels, s.value) for s in families[family].samples if not s.name.endswith("_created")]
        assert samples == [(labels, value)]


class TestSecretsMetrics:
    """SecretsMetrics writes scalo-rs's three unlabelled secrets counters."""

    @pytest.mark.parametrize(
        ("record", "counted"),
        [
            (lambda s: s.record_cache_hit(), "secrets_cache_hits"),
            (lambda s: s.record_cache_miss(), "secrets_cache_misses"),
            (lambda s: s.record_fetch(), "secrets_fetch"),
        ],
    )
    def test_each_record_counts_its_own_series(self, mgr: MetricsManager, record, counted):
        from prometheus_client.parser import text_string_to_metric_families

        from scalo.metrics.groups import SecretsMetrics

        record(SecretsMetrics(mgr))
        families = {f.name: f for f in text_string_to_metric_families(mgr.metrics_text)}
        totals = {
            name: [s.value for s in families[name].samples if s.name.endswith("_total")]
            for name in ("secrets_cache_hits", "secrets_cache_misses", "secrets_fetch")
        }
        assert totals == {name: [1.0 if name == counted else 0.0] for name in totals}


class TestSinkMetrics:
    """Test SinkMetrics group -- for apps with a downstream."""

    def test_construction(self, mgr: MetricsManager):
        """SinkMetrics registers all sink metrics on construction."""
        sink = SinkMetrics(mgr)
        assert sink is not None


class TestCircuitBreakerMetrics:
    """Test CircuitBreakerMetrics group."""

    def test_construction(self, mgr: MetricsManager):
        """CircuitBreakerMetrics registers circuit breaker metrics on construction."""
        cb = CircuitBreakerMetrics(mgr)
        assert cb is not None


class TestBackpressureMetrics:
    """Test BackpressureMetrics group."""

    def test_construction(self, mgr: MetricsManager):
        """BackpressureMetrics registers backpressure metrics on construction."""
        bp = BackpressureMetrics(mgr)
        assert bp is not None


class TestGroupsReExports:
    """Test that groups module re-exports are accessible from metrics package."""

    def test_import_from_groups(self):
        """All metric group classes are importable from scalo.metrics.groups."""
        from scalo.metrics.groups import (
            AppMetrics,
            BackpressureMetrics,
            BufferMetrics,
            CircuitBreakerMetrics,
            ConsumerMetrics,
            SinkMetrics,
        )

        assert AppMetrics is not None
        assert BufferMetrics is not None
        assert ConsumerMetrics is not None
        assert SinkMetrics is not None
        assert CircuitBreakerMetrics is not None
        assert BackpressureMetrics is not None

    @pytest.mark.parametrize(
        "name",
        [
            "AppMetrics",
            "BackpressureMetrics",
            "BufferMetrics",
            "CircuitBreakerMetrics",
            "ConsumerMetrics",
            "SinkMetrics",
        ],
    )
    def test_import_from_metrics_package(self, name):
        """The package and its groups module give the same class."""
        from scalo import metrics
        from scalo.metrics import groups

        assert getattr(metrics, name) is getattr(groups, name)


class TestMultipleGroupsIntegration:
    """Test composing multiple metric groups on one MetricsManager."""

    def test_compose_all_groups(self, mgr: MetricsManager):
        """All metric groups can be composed on a single MetricsManager."""
        app = AppMetrics(mgr, version="2.0.0", commit="feed01")
        buf = BufferMetrics(mgr)
        consumer = ConsumerMetrics(mgr)
        sink = SinkMetrics(mgr)
        cb = CircuitBreakerMetrics(mgr)
        bp = BackpressureMetrics(mgr)

        # Exercise each group
        app.record_received(100)
        app.record_processed(95)
        app.record_error(5)
        buf.set_buffer_state(bytes_val=8192, records=50)
        buf.record_flush(duration_seconds=0.01, trigger="size")
        consumer.set_lag(topic="events", partition=0, lag=200)
        consumer.record_poll_duration(0.005)
        sink.record_duration(backend="clickhouse", duration_seconds=0.02)
        cb.set_state(target="db", state="closed")
        bp.record_event()

        output = mgr.metrics_text
        assert "records_received_total" in output
        assert "buffer_flush_total" in output
        assert "consumer_lag" in output
        assert "sink_duration_seconds" in output
        assert "circuit_breaker_state" in output
        assert "backpressure_events_total" in output
