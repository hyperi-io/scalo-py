#  Project:   scalo
#  File:      tests/unit/test_scrub_metrics.py
#  Purpose:   Tests for ScrubMetrics emission
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the ScrubMetrics class and end-to-end metric emission."""

import warnings
from collections import defaultdict
from importlib.metadata import version

import pytest
from common.fake_pii import (
    email,
    visa_card,
)

from scalo.logger.scrub import (
    PiiConfig,
    ScrubConfig,
    ScrubMetrics,
    SecretsConfig,
    build_scrubber,
)

# ---------------------------------------------------------------------------
# Fake metrics backend -- records every call for assertion
# ---------------------------------------------------------------------------


class _FakeMetric:
    """Records labels()/inc()/set()/observe() calls for assertion."""

    def __init__(self, name: str, recorder: _FakeBackend) -> None:
        self.name = name
        self._recorder = recorder

    def labels(self, **kwargs: object) -> _FakeLabelled:
        # Return a labelled child; record the label set lazily on call.
        return _FakeLabelled(self.name, dict(kwargs), self._recorder)


class _FakeLabelled:
    def __init__(self, name: str, labels: dict, recorder: _FakeBackend) -> None:
        self.name = name
        self.labels_ = labels
        self._recorder = recorder

    def inc(self, n: int = 1) -> None:
        self._recorder.events.append(("inc", self.name, self.labels_, n))

    def set(self, value: float) -> None:
        self._recorder.events.append(("set", self.name, self.labels_, value))

    def observe(self, value: float) -> None:
        self._recorder.events.append(("observe", self.name, self.labels_, value))


class _FakeBackend:
    """Minimal MetricsManager-like backend that ScrubMetrics can drive."""

    def __init__(self) -> None:
        self.events: list = []
        self.built: dict[str, str] = {}

    def counter(self, name: str, description: str, labels: list[str] | None = None) -> _FakeMetric:
        self.built[name] = "counter"
        return _FakeMetric(name, self)

    def gauge(self, name: str, description: str, labels: list[str] | None = None) -> _FakeMetric:
        self.built[name] = "gauge"
        return _FakeMetric(name, self)

    def histogram(
        self, name: str, description: str, labels: list[str] | None = None, buckets: tuple | None = None
    ) -> _FakeMetric:
        self.built[name] = "histogram"
        return _FakeMetric(name, self)


# ---------------------------------------------------------------------------
# ScrubMetrics -- no-op contract
# ---------------------------------------------------------------------------


class TestScrubMetricsNoOp:
    def test_default_noop_construction(self):
        m = ScrubMetrics()
        # All emit methods are no-ops; no exceptions, no side effects
        m.inc_match("L1", "EMAIL")
        m.inc_redaction("L3", "EMAIL")
        m.inc_error("LayeredScrubber", "ValueError")
        m.set_skipped("L1", "rule_x")
        m.observe_duration("L2", 0.001)
        m.set_pattern_version("gitleaks", "1.0.0")

    def test_noop_factory(self):
        m = ScrubMetrics.noop()
        assert "noop" in repr(m)

    def test_from_manager_with_none_is_noop(self):
        m = ScrubMetrics(backend=None)
        assert "noop" in repr(m)


# ---------------------------------------------------------------------------
# ScrubMetrics -- wired to a fake backend
# ---------------------------------------------------------------------------


class TestScrubMetricsWiring:
    def test_register_six_handles_on_build(self):
        backend = _FakeBackend()
        ScrubMetrics(backend=backend)
        assert backend.built == {
            "log_scrub_matches_total": "counter",
            "log_scrub_redactions_total": "counter",
            "log_scrub_errors_total": "counter",
            "log_scrub_skipped_rules_total": "gauge",
            "log_scrub_duration_seconds": "histogram",
            "log_scrub_pattern_version": "gauge",
            "log_scrub_dropped_total": "counter",
        }

    def test_inc_match_records_event(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend)
        m.inc_match("L1", "GITHUB_TOKEN")
        assert ("inc", "log_scrub_matches_total", {"layer": "L1", "type": "GITHUB_TOKEN"}, 1) in backend.events

    def test_inc_redaction_records_event(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend)
        m.inc_redaction("L3", "EMAIL", n=2)
        assert ("inc", "log_scrub_redactions_total", {"layer": "L3", "type": "EMAIL"}, 2) in backend.events

    def test_inc_error_records_event(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend)
        m.inc_error("LayeredScrubber", "ValueError")
        assert (
            "inc",
            "log_scrub_errors_total",
            {"layer": "LayeredScrubber", "error_type": "ValueError"},
            1,
        ) in backend.events

    def test_observe_duration(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend)
        m.observe_duration("L2", 0.005)
        assert ("observe", "log_scrub_duration_seconds", {"layer": "L2"}, 0.005) in backend.events

    def test_set_pattern_version(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend)
        m.set_pattern_version("gitleaks", "1.5.0")
        assert ("set", "log_scrub_pattern_version", {"source": "gitleaks", "version": "1.5.0"}, 1) in backend.events

    def test_backend_exception_swallowed(self):
        """Broken backend must not propagate -- scrubber stays alive."""

        class _BrokenBackend:
            def counter(self, *a, **k):
                raise RuntimeError("kaboom")

            def gauge(self, *a, **k):
                raise RuntimeError("kaboom")

            def histogram(self, *a, **k):
                raise RuntimeError("kaboom")

        # Construction must not raise even though every handle fails.
        m = ScrubMetrics(backend=_BrokenBackend())
        # Every emit method is then a no-op.
        m.inc_match("L1", "EMAIL")
        m.observe_duration("L2", 0.001)


# ---------------------------------------------------------------------------
# End-to-end -- factory wires metrics into all layers
# ---------------------------------------------------------------------------


class TestFactoryEmitsMetrics:
    @pytest.fixture
    def backend(self) -> _FakeBackend:
        return _FakeBackend()

    @pytest.fixture
    def metrics(self, backend: _FakeBackend) -> ScrubMetrics:
        return ScrubMetrics.from_manager(backend)

    def _events_by_name(self, backend: _FakeBackend) -> dict[str, list]:
        out = defaultdict(list)
        for ev in backend.events:
            out[ev[1]].append(ev)
        return out

    @pytest.mark.parametrize(
        ("text", "labels"),
        [
            pytest.param(f"contact {email()} please", {"layer": "pii", "type": "EMAIL"}, id="email"),
            pytest.param(f"paid with {visa_card()}", {"layer": "pii", "type": "CREDIT_CARD"}, id="card"),
            pytest.param("password=hunter2", {"layer": "text", "type": "CREDENTIAL_FIELD"}, id="credential-pair"),
        ],
    )
    def test_a_redaction_counts_a_match_and_a_redaction_under_grippos_layer_and_rule(
        self, backend, metrics, text, labels
    ):
        build_scrubber(metrics=metrics).scrub(text)
        events = self._events_by_name(backend)
        assert [ev[2] for ev in events["log_scrub_matches_total"]] == [labels]
        assert [ev[2] for ev in events["log_scrub_redactions_total"]] == [labels]

    def test_a_secret_counts_under_the_secret_layer(self, backend, metrics):
        from common.fake_secrets import aws_access_key

        build_scrubber(metrics=metrics).scrub(f"AWS_ACCESS_KEY={aws_access_key()} leaked")
        events = self._events_by_name(backend)
        assert any(ev[2].get("layer") == "secret" for ev in events["log_scrub_redactions_total"])

    def test_one_duration_is_observed_per_scrub(self, backend, metrics):
        build_scrubber(metrics=metrics).scrub("password=hunter2")
        durations = self._events_by_name(backend)["log_scrub_duration_seconds"]
        assert [(ev[2], ev[3] >= 0) for ev in durations] == [({"layer": "all"}, True)]

    def test_a_failed_scrub_is_counted_and_raised(self, backend, metrics):
        s = build_scrubber(metrics=metrics)
        with pytest.raises(TypeError):
            s.scrub(b"payload")  # ty: ignore[invalid-argument-type]
        errors = self._events_by_name(backend)["log_scrub_errors_total"]
        assert [ev[2] for ev in errors] == [{"layer": "all", "error_type": "TypeError"}]

    @pytest.mark.parametrize(
        ("value", "max_strings", "dropped"),
        [
            pytest.param({"tags": [f"t{i}" for i in range(10)]}, 4, ["max_strings"], id="past-the-budget"),
            pytest.param({"tags": ["a", "b"]}, 4, [], id="within-the-budget"),
            pytest.param({}, 4, [], id="empty"),
        ],
    )
    def test_a_placeholder_in_the_fields_counts_as_dropped_by_kind(self, backend, metrics, value, max_strings, dropped):
        build_scrubber(metrics=metrics).scrub_value(value, max_depth=8, max_strings=max_strings)
        events = self._events_by_name(backend)["log_scrub_dropped_total"]
        assert [ev[2]["kind"] for ev in events] == dropped
        assert all(ev[3] >= 1 for ev in events)

    def test_the_build_reports_grippos_version_and_the_rules_it_left_out(self, backend, metrics):
        build_scrubber(metrics=metrics).scrub("x")
        events = self._events_by_name(backend)
        assert [ev[2] for ev in events["log_scrub_pattern_version"]] == [
            {"source": "grippo", "version": version("grippo")}
        ]
        skipped = {ev[2]["rule_id"] for ev in events["log_scrub_skipped_rules_total"]}
        assert "pkcs12-file" in skipped
        assert {ev[2]["layer"] for ev in events["log_scrub_skipped_rules_total"]} == {"secret"}


class TestMetricsEnabledKillSwitch:
    """ScrubConfig.metrics_enabled=False forces noop even if caller passes a backend."""

    def test_enabled_false_forces_noop(self):
        backend = _FakeBackend()
        metrics = ScrubMetrics.from_manager(backend)
        cfg = ScrubConfig(metrics_enabled=False)
        s = build_scrubber(cfg, metrics=metrics)
        s.scrub(f"{email()} password=hunter2")
        # No events recorded -- the kill-switch dropped the backend.
        assert backend.events == []

    def test_enabled_true_records_events(self):
        backend = _FakeBackend()
        metrics = ScrubMetrics.from_manager(backend)
        cfg = ScrubConfig(metrics_enabled=True)
        s = build_scrubber(cfg, metrics=metrics)
        s.scrub(email())
        assert len(backend.events) > 0


class TestCardinalityCap:
    """Soft cap on distinct `type` labels protects against label explosion."""

    def test_below_cap_passes_through(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend, type_cardinality_cap=5)
        for type_ in ("A", "B", "C"):
            m.inc_match("L1", type_)
        # All three recorded under their own type labels.
        recorded = [ev[2]["type"] for ev in backend.events if ev[1] == "log_scrub_matches_total"]
        assert sorted(recorded) == ["A", "B", "C"]

    def test_cap_collapses_to_over_cap(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend, type_cardinality_cap=2)

        m.inc_match("L1", "A")
        m.inc_match("L1", "B")
        # Third distinct type triggers the cap
        import warnings as _w

        with _w.catch_warnings(record=True) as warned:
            _w.simplefilter("always")
            m.inc_match("L1", "C")
        assert any(issubclass(w.category, RuntimeWarning) for w in warned)

        recorded = [ev[2]["type"] for ev in backend.events if ev[1] == "log_scrub_matches_total"]
        assert recorded.count("A") == 1
        assert recorded.count("B") == 1
        assert recorded.count("OVER_CAP") == 1
        assert "C" not in recorded

    def test_cap_warns_only_once(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend, type_cardinality_cap=1)

        import warnings as _w

        with _w.catch_warnings(record=True) as warned:
            _w.simplefilter("always")
            m.inc_match("L1", "A")  # accepted, under cap
            m.inc_match("L1", "B")  # over cap -- warn
            m.inc_match("L1", "C")  # over cap -- silent
            m.inc_match("L1", "D")  # over cap -- silent
        cap_warns = [w for w in warned if "OVER_CAP" in str(w.message) or "cardinality" in str(w.message)]
        assert len(cap_warns) == 1

    def test_zero_cap_disables_cap_entirely(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend, type_cardinality_cap=0)
        for type_ in ("A", "B", "C", "D", "E", "F", "G", "H"):
            m.inc_match("L1", type_)
        recorded = [ev[2]["type"] for ev in backend.events if ev[1] == "log_scrub_matches_total"]
        assert set(recorded) == {"A", "B", "C", "D", "E", "F", "G", "H"}

    def test_cap_is_shared_across_match_and_redaction(self):
        backend = _FakeBackend()
        m = ScrubMetrics(backend=backend, type_cardinality_cap=2)
        m.inc_match("L1", "A")
        m.inc_match("L1", "B")
        # match counter already saw A,B -- redaction with NEW type "C"
        # should now overflow.
        import warnings as _w

        with _w.catch_warnings(record=True):
            _w.simplefilter("always")
            m.inc_redaction("L1", "C")
        recorded = [ev[2]["type"] for ev in backend.events if ev[1] == "log_scrub_redactions_total"]
        assert recorded == ["OVER_CAP"]


class TestMetricsDoNotAffectOutput:
    """Metric emission must not change the scrubber's behaviour."""

    def test_with_metrics_yields_same_output_as_without(self):
        cfg = ScrubConfig()
        out_no_metrics = build_scrubber(cfg).scrub(email())
        out_with_metrics = build_scrubber(
            cfg,
            metrics=ScrubMetrics(backend=_FakeBackend()),
        ).scrub(email())
        assert out_no_metrics == out_with_metrics

    def test_observe_only_with_metrics_still_short_circuits(self):
        cfg = ScrubConfig(observe_only=True)
        backend = _FakeBackend()
        metrics = ScrubMetrics(backend=backend)
        s = build_scrubber(cfg, metrics=metrics)
        text = email()
        assert s.scrub(text) == text
        # But the match counter still increments (observe-mode visibility)
        events = [
            ev
            for ev in backend.events
            if ev[1] == "log_scrub_matches_total" and ev[2] == {"layer": "pii", "type": "EMAIL"}
        ]
        assert len(events) >= 1


# ---------------------------------------------------------------------------
# Wiring from setup()/resolve_scrubber -- the path that did not exist
# ---------------------------------------------------------------------------


class TestScrubMetricsReachTheScrubber:
    """Before this, ScrubMetrics.from_manager had zero call sites in src/.

    The parity manifest publishes six metric names and states both
    implementations must honour every key, while the runtime path forced
    ScrubMetrics.noop() unconditionally -- so metrics_enabled was a knob
    that could not do anything.
    """

    def test_resolver_threads_a_manager_through(self):
        from scalo.logger.scrub_resolver import resolve_scrubber

        backend = _FakeBackend()
        s = resolve_scrubber(scrub_config=ScrubConfig(), metrics=ScrubMetrics(backend=backend))
        s.scrub(email())
        assert any(ev[1] == "log_scrub_matches_total" for ev in backend.events)

    def test_resolver_defaults_path_also_threads_metrics(self):
        from scalo.logger.scrub_resolver import resolve_scrubber

        backend = _FakeBackend()
        s = resolve_scrubber(metrics=ScrubMetrics(backend=backend))
        s.scrub(email())
        assert any(ev[1] == "log_scrub_matches_total" for ev in backend.events)

    def test_no_metrics_stays_noop(self):
        from scalo.logger.scrub_resolver import resolve_scrubber

        # Must not raise and must still scrub.
        s = resolve_scrubber(scrub_config=ScrubConfig())
        assert email() not in s.scrub(email())

    def test_metrics_enabled_false_still_wins(self):
        from scalo.logger.scrub_resolver import resolve_scrubber

        backend = _FakeBackend()
        s = resolve_scrubber(
            scrub_config=ScrubConfig(metrics_enabled=False),
            metrics=ScrubMetrics(backend=backend),
        )
        s.scrub(email())
        assert backend.events == []

    def test_setup_accepts_metrics(self):
        import inspect

        from scalo.logger.logger import setup

        assert "metrics" in inspect.signature(setup).parameters


class TestCardinalityCapComesFromConfig:
    """ScrubMetrics kept its own default of 64 regardless of the config.

    Asserted through BEHAVIOUR -- over-cap type labels collapse to
    "OVER_CAP" -- rather than by reading ``_type_cap`` off an instance the
    factory may never have used. An earlier version of these tests checked a
    separately-constructed object and so passed even when ``build_scrubber``
    did nothing with the config.
    """

    def _types_seen(self, cfg: ScrubConfig) -> set[str]:
        backend = _FakeBackend()
        s = build_scrubber(cfg, metrics=ScrubMetrics(backend=backend))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # cap-reached notice
            s.scrub(f"mail {email()} card {visa_card()}")
        return {
            ev[2].get("type") for ev in backend.events if ev[1] == "log_scrub_matches_total" and isinstance(ev[2], dict)
        }

    def test_low_cap_collapses_extra_types(self):
        # cap=1: the first distinct type is recorded, the second is gated.
        types = self._types_seen(ScrubConfig(metrics_type_cardinality_cap=1))
        assert "OVER_CAP" in types, f"cap not applied; saw {types}"

    def test_generous_cap_keeps_real_type_labels(self):
        types = self._types_seen(ScrubConfig(metrics_type_cardinality_cap=50))
        assert "OVER_CAP" not in types
        assert len(types) >= 2, f"expected distinct types, saw {types}"


class TestUnimplementedKnobsWarn:
    """entropy_filter reads as a security control and does nothing."""

    def test_entropy_filter_warns(self):
        cfg = ScrubConfig(secrets=SecretsConfig(entropy_filter=True))
        with pytest.warns(UserWarning, match="entropy_filter"):
            build_scrubber(cfg)

    def test_token_efficiency_warns(self):
        cfg = ScrubConfig(pii=PiiConfig(token_efficiency=True))
        with pytest.warns(UserWarning, match="token_efficiency"):
            build_scrubber(cfg)

    def test_default_config_is_silent(self):
        import warnings as _w

        with _w.catch_warnings():
            _w.simplefilter("error", UserWarning)
            build_scrubber(ScrubConfig())
