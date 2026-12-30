#  Project:   scalo
#  File:      tests/unit/test_plugins_metrics.py
#  Purpose:   An app's own metrics backend, registered, picked by config and checked
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A metrics plug-in from registration to the check, with a backend that keeps its numbers in memory."""

import os
import re
import subprocess
import sys
import threading
from collections import Counter
from contextlib import nullcontext

import pytest

from scalo.cli.app import ServiceApp
from scalo.cli.version_info import VersionInfo
from scalo.logger import logger
from scalo.metrics import MetricsBackend, NoOpMetric, create_metrics
from scalo.metrics.opentelemetry_backend import OTEL_AVAILABLE, OpenTelemetryBackend
from scalo.metrics.prometheus_backend import PrometheusBackend
from scalo.plugins import Plugins, check
from scalo.secrets import SecretProvider

EPHEMERAL_ADDR = "127.0.0.1:0"


class _Entry(NoOpMetric):
    def __init__(self, ledger, name, names=(), tags=""):
        self._ledger, self._name, self._names, self._tags = ledger, name, names, tags

    def labels(self, *values, **labels):
        labels |= dict(zip(self._names, values, strict=not labels))
        escaped = {key: re.sub(r'[\\"]', r"\\\g<0>", value).replace("\n", r"\n") for key, value in labels.items()}
        tags = "{" + ",".join(f'{key}="{escaped[key]}"' for key in labels) + "}"
        return _Entry(self._ledger, self._name, tags=tags)

    def inc(self, amount=1):
        self._ledger.add(self._name + self._tags, amount)

    def dec(self, amount=1):
        self._ledger.add(self._name + self._tags, -amount)

    def set(self, value):
        self._ledger.held[self._name + self._tags] = value

    def info(self, _value):
        self._ledger.held[self._name] = 1

    def observe(self, _value):
        self._ledger.add(f"{self._name}_count{self._tags}", 1)

    def time(self):
        self.observe(0)
        return nullcontext()


class Ledger(MetricsBackend):
    """The least a plug-in needs: three methods, and no page of its own."""

    def __init__(self, app_name, config=None):
        super().__init__(app_name, config)
        self.held = Counter()
        self._lock = threading.Lock()

    def add(self, name, amount):
        with self._lock:
            self.held[name] += amount

    def counter(self, name, description, labels=None):
        return _Entry(self, name, labels or ())

    def gauge(self, name, description, labels=None):
        return _Entry(self, name, labels or ())

    def histogram(self, name, description, labels=None, buckets=None):
        return _Entry(self, name, labels or ())


class WithAPage(Ledger):
    def get_metrics(self):
        return "".join(f"{name} {value}\n" for name, value in self.held.items()).encode()


class SplitsWithTabs(WithAPage):
    def get_metrics(self):
        return super().get_metrics().replace(b" 7\n", b"\t7\n")


class OpenMetricsPage(WithAPage):
    """Each value has an exemplar after it."""

    def get_metrics(self):
        lines = [f'{name} {value} # {{trace_id="abc"}} 1.0\n' for name, value in self.held.items() if "_total" in name]
        typed = "".join(f"# TYPE {line.split('_total')[0]} counter\n{line}" for line in lines if "{kind" not in line)
        kinds = "".join(line for line in lines if "{kind" in line)
        gauges = {name: value for name, value in self.held.items() if "_total" not in name}
        counts = "".join(f"{name} {value}\n" for name, value in gauges.items())
        return f"{typed}# TYPE scalo_check_kinds counter\n{kinds}{counts}# EOF\n".encode()

    def get_content_type(self):
        return "application/openmetrics-text; version=1.0.0"


class OutlivesOneRun(WithAPage):
    def __init__(self, app_name, config=None):
        super().__init__(app_name, config)
        for name in ("plain_total", "same_total", "threads_total", "page_total", "seconds_count"):
            self.held[f"scalo_check_{name}"] = 5


class ThrowsLabelsAway(WithAPage):
    def counter(self, name, description, labels=None):
        entry = super().counter(name, description, labels)
        entry.labels = lambda *_values, **_labels: entry
        return entry


class KeepsOneKind(WithAPage):
    def counter(self, name, description, labels=None):
        entry = super().counter(name, description, labels)
        keep = entry.labels
        entry.labels = lambda *values, **labels: (
            keep(*values, **labels) if "a" in (*values, *labels.values()) else NoOpMetric()
        )
        return entry


class LabelsByKeywordAlone(WithAPage):
    def counter(self, name, description, labels=None):
        entry = super().counter(name, description, labels)
        keep = entry.labels
        entry.labels = lambda **labels: keep(**labels)
        return entry


class DropsPairs(WithAPage):
    def gauge(self, name, description, labels=None):
        return NoOpMetric() if len(labels or ()) > 1 else super().gauge(name, description, labels)


class OneLabelAtMost(WithAPage):
    def gauge(self, name, description, labels=None):
        if len(labels or ()) > 1:
            raise ValueError("too many labels")
        return super().gauge(name, description, labels)


class ForgetsToEscape(WithAPage):
    def get_metrics(self):
        return super().get_metrics().replace(b"\\", b"")


class ServesANameTwice(WithAPage):
    def get_metrics(self):
        return super().get_metrics() * 2


class GaugeSetAdds(WithAPage):
    def gauge(self, name, description, labels=None):
        entry = super().gauge(name, description, labels)
        entry.set = entry.inc
        return entry


class GaugeWithNoTimer(WithAPage):
    def gauge(self, name, description, labels=None):
        entry = super().gauge(name, description, labels)
        entry.track_inprogress = None
        return entry


class JsonPage(WithAPage):
    """Its page is some other format, which the check can only search."""

    def get_metrics(self):
        return repr(dict(self.held)).encode()

    def get_content_type(self):
        return "application/json"


class StartsANameAgain(WithAPage):
    def counter(self, name, description, labels=None):
        if not labels:
            self.held[name] = 0
        return super().counter(name, description, labels)


class RefusesANameTwice(Ledger):
    def counter(self, name, description, labels=None):
        if name in self.held:
            raise ValueError(f"duplicate {name}")
        self.held[name] = 0
        return super().counter(name, description, labels)


class LosesUpdates(WithAPage):
    """Every thread reads the old number before any writes its own."""

    def __init__(self, app_name, config=None):
        super().__init__(app_name, config)
        self._all_read = threading.Barrier(check._AT_ONCE, timeout=60)

    def add(self, name, amount):
        before = self.held[name]
        if name == "scalo_check_threads_total":
            self._all_read.wait()
        self.held[name] = before + amount


class SkipsTheBaseInit(WithAPage):
    def __init__(self, _app_name, _config=None):
        self.held = Counter()
        self._lock = threading.Lock()


class PushesWithANotice(Ledger):
    def get_metrics(self):
        return b"# metrics are pushed\n"


class DropsOne(WithAPage):
    """One kind of metric goes nowhere, with labels or without."""

    kind, labelled = "", False

    def _entry(self, kind, name, labels):
        return NoOpMetric() if (kind, bool(labels)) == (self.kind, self.labelled) else _Entry(self, name, labels or ())

    def counter(self, name, description, labels=None):
        return self._entry("counter", name, labels)

    def gauge(self, name, description, labels=None):
        return self._entry("gauge", name, labels)

    def histogram(self, name, description, labels=None, buckets=None):
        return self._entry("histogram", name, labels)


def _drops(kind, *, labelled):
    backend = DropsOne("t")
    backend.kind, backend.labelled = kind, labelled
    return backend


class GaugeIgnoresSteps(WithAPage):
    def gauge(self, name, description, labels=None):
        entry = super().gauge(name, description, labels)
        entry.inc = entry.dec = lambda _amount=1: None
        return entry


class CountsATimerTwice(WithAPage):
    def histogram(self, name, description, labels=None, buckets=None):
        entry = super().histogram(name, description, labels, buckets)
        entry.time = lambda: (entry.observe(0), entry.observe(0), nullcontext())[-1]
        return entry


class NoExceptionCounter(Ledger):
    def counter(self, name, description, labels=None):
        class Bare:
            def inc(self, _amount=1):
                """Take the call."""

            def labels(self, *_values, **_labels):
                return self

        return Bare()


class NoLabels(Ledger):
    def counter(self, name, description, labels=None):
        return object() if labels else super().counter(name, description)


class GaugeOnlySets(Ledger):
    def gauge(self, name, description, labels=None):
        entry = super().gauge(name, description, labels)
        entry.dec = None
        return entry


class GaugeAddsUp(WithAPage):
    def gauge(self, name, description, labels=None):
        entry = super().gauge(name, description, labels)
        entry.dec = entry.inc
        return entry


class NoTimer(Ledger):
    def histogram(self, name, description, labels=None, buckets=None):
        entry = super().histogram(name, description, labels, buckets)
        entry.time = None
        return entry


class TextPage(Ledger):
    def get_metrics(self):
        return "metrics 1\n"


class NoContentType(WithAPage):
    def get_content_type(self):
        return None


class NoCounterOnItsJson(JsonPage):
    def get_metrics(self):
        return b'{"up": 1}'


class StopsOnce(Ledger):
    def stop_auto_update(self):
        if self.held.pop("stopped", None):
            raise RuntimeError("already stopped")
        self.held["stopped"] = 1


class RefusesALateCall(Ledger):
    def stop_auto_update(self):
        self._stopped = True

    def counter(self, name, description, labels=None):
        if getattr(self, "_stopped", False):
            raise RuntimeError("stopped")
        return super().counter(name, description, labels)


_needs_extra = pytest.mark.skipif(not OTEL_AVAILABLE, reason="needs the metrics extra")
# With no page there is no number to read back.
NO_PAGE = {"same_name", "concurrent", "page"}
_EVERY_VALUE = {"counter", "gauge", "histogram", *NO_PAGE}


@pytest.mark.parametrize(
    ("backend", "broken", "skipped"),
    [
        pytest.param(
            lambda: PrometheusBackend("t", enable_auto_update=False), set(), set(), id="prometheus", marks=_needs_extra
        ),
        pytest.param(
            lambda: OpenTelemetryBackend("t", {"otel": {"enabled": False}}), set(), set(), id="otel", marks=_needs_extra
        ),
        (lambda: Ledger("t"), set(), NO_PAGE),
        (lambda: PushesWithANotice("t"), set(), NO_PAGE),
        (lambda: SkipsTheBaseInit("t"), set(), set()),
        (lambda: _drops("counter", labelled=True), {"counter"}, set()),
        (lambda: _drops("counter", labelled=False), {"counter", "same_name", "concurrent", "page"}, set()),
        (lambda: _drops("gauge", labelled=True), {"gauge"}, set()),
        (lambda: _drops("gauge", labelled=False), {"gauge"}, set()),
        (lambda: _drops("histogram", labelled=True), {"histogram"}, set()),
        (lambda: _drops("histogram", labelled=False), {"histogram"}, set()),
        (lambda: GaugeIgnoresSteps("t"), {"gauge"}, set()),
        (lambda: CountsATimerTwice("t"), {"histogram"}, set()),
        (lambda: NoExceptionCounter("t"), {"counter"}, NO_PAGE),
        (lambda: TextPage("t"), {"page"}, {"same_name", "concurrent"}),
        (lambda: NoContentType("t"), {"page"}, {"same_name", "concurrent"}),
        (lambda: WithAPage("t"), set(), set()),
        (lambda: JsonPage("t"), set(), {"same_name", "concurrent"}),
        pytest.param(lambda: SplitsWithTabs("t"), set(), set(), marks=_needs_extra),
        pytest.param(lambda: OpenMetricsPage("t"), set(), set(), marks=_needs_extra),
        pytest.param(lambda: OutlivesOneRun("t"), set(), set(), marks=_needs_extra),
        pytest.param(lambda: ThrowsLabelsAway("t"), {"counter"}, set(), marks=_needs_extra),
        pytest.param(lambda: KeepsOneKind("t"), {"counter"}, set(), marks=_needs_extra),
        (lambda: LabelsByKeywordAlone("t"), {"counter"}, set()),
        (lambda: OneLabelAtMost("t"), {"gauge"}, set()),
        (lambda: DropsPairs("t"), {"gauge"}, set()),
        pytest.param(lambda: ForgetsToEscape("t"), _EVERY_VALUE, set(), marks=_needs_extra),
        pytest.param(lambda: ServesANameTwice("t"), _EVERY_VALUE, set(), marks=_needs_extra),
        pytest.param(lambda: GaugeSetAdds("t"), {"gauge"}, set(), marks=_needs_extra),
        pytest.param(lambda: GaugeWithNoTimer("t"), {"gauge"}, set(), marks=_needs_extra),
        (lambda: StartsANameAgain("t"), {"same_name", "concurrent"}, set()),
        (lambda: RefusesANameTwice("t"), {"same_name", "concurrent", "stop"}, {"page"}),
        (lambda: LosesUpdates("t"), {"concurrent"}, set()),
        (lambda: NoLabels("t"), {"counter"}, NO_PAGE),
        (lambda: GaugeOnlySets("t"), {"gauge"}, NO_PAGE),
        (lambda: GaugeAddsUp("t"), {"gauge"}, set()),
        (lambda: NoTimer("t"), {"histogram"}, NO_PAGE),
        (lambda: NoCounterOnItsJson("t"), {"page"}, {"same_name", "concurrent"}),
        (lambda: StopsOnce("t"), {"stop"}, NO_PAGE),
        (lambda: RefusesALateCall("t"), {"stop"}, NO_PAGE),
    ],
)
def test_the_check_names_the_rule_a_backend_breaks(backend, broken, skipped):
    results = check.metrics(backend(), name="mine")
    by_outcome = {outcome: {result.id for result in results if result.outcome is outcome} for outcome in check.Outcome}
    assert (by_outcome[check.Outcome.FAILED], by_outcome[check.Outcome.SKIPPED]) == (broken, skipped)
    assert {(result.name, result.part) for result in results} == {("mine", "metrics")}


def _never_built(_section) -> SecretProvider:
    raise AssertionError("no source names it, so nothing reads it")


@pytest.mark.parametrize(
    ("config", "name", "checked"),
    [
        pytest.param({}, None, {"opentelemetry"}, id="the-default-is-replaced"),
        pytest.param({"metrics": {"backend": "prometheus", "otel": {}}}, None, {"opentelemetry"}, id="otel-section"),
        pytest.param(
            {"metrics": {"backend": "prometheus", "opentelemetry": {"size": 1}}},
            "opentelemetry",
            {"opentelemetry"},
            id="old-section",
        ),
        pytest.param({"secrets": {"openboa": {}}}, "opentelemetry", {"opentelemetry"}, id="another-parts-mistake"),
        pytest.param(
            {"metrics": {"otel": {}}, "secrets": {"drawer": {}}},
            None,
            {"opentelemetry", "drawer"},
            id="beside-a-secrets-provider-no-source-names",
        ),
    ],
)
def test_every_part_config_names_is_checked(monkeypatch, config, name, checked):
    monkeypatch.delenv("METRICS_BACKEND", raising=False)
    plugins = Plugins()
    plugins.replace_metrics("opentelemetry", WithAPage)
    plugins.register_secrets("drawer", _never_built)
    results = check.run(plugins, config, name)
    assert {result.name for result in results} == checked
    assert not [result for result in results if result.failed]


_PLAIN_APP = """
from scalo.cli.app import ServiceApp
from scalo.cli.version_info import VersionInfo
class App(ServiceApp):
    name, env_prefix = "plain", "PLAIN"
    def version_info(self): return VersionInfo("plain", "1.0.0")
    def run_service(self, config): pass
try:
    App().cli(["{command}", "--metrics-addr", "127.0.0.1:0"])
except SystemExit as ended:
    assert not ended.code
"""
_PICKS_PROMETHEUS = (
    "from scalo.metrics import create_metrics; create_metrics(backend='prometheus', enable_auto_update=False)"
)


@pytest.mark.parametrize(
    ("script", "unwanted"),
    [
        pytest.param("import scalo.plugins", ["scalo.metrics"], id="the-registry"),
        pytest.param(_PICKS_PROMETHEUS, ["scalo.metrics.opentelemetry_backend"], id="prometheus-picked"),
        pytest.param(_PLAIN_APP.format(command="run"), ["scalo.plugins", "scalo.secrets"], id="run-without-plug-ins"),
        pytest.param(
            _PLAIN_APP.format(command="config-check"), ["scalo.plugins", "scalo.secrets"], id="check-without-plug-ins"
        ),
    ],
)
def test_what_an_app_does_not_use_is_never_loaded(tmp_path, script, unwanted):
    env = {name: value for name, value in os.environ.items() if not name.endswith("LOGGER_CONFIG")}
    env |= {"METRICS_BACKEND": "", "OTEL_EXPORTER_OTLP_ENDPOINT": "", "CLI_CONFIG": ""}
    done = subprocess.run(
        [sys.executable, "-c", f"{script}\nimport sys\nprint([m for m in {unwanted} if m in sys.modules])"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert done.stdout.splitlines()[-1:] == ["[]"], done.stderr


@pytest.mark.parametrize(
    ("method", "name", "refused"),
    [
        ("register_metrics", "acme_push", None),
        ("register_metrics", "acme__push", "lowercase letters"),
        ("register_metrics", "prometheus", "replace_metrics"),
        ("register_metrics", "namespace", "is a setting"),
        ("register_metrics", "otel", "is a setting"),
        ("register_metrics", "address", "is a setting"),
        ("register_metrics", "backend", "is a setting"),
        ("register_metrics", "ledger", "already registered"),
        ("replace_metrics", "opentelemetry", None),
        ("replace_metrics", "ledger", "no built-in"),
        ("replace_metrics", "prometheus", "already replaced"),
    ],
)
def test_a_name_is_well_formed_and_never_taken_by_accident(method, name, refused):
    plugins = Plugins()
    plugins.register_metrics("ledger", Ledger)
    plugins.replace_metrics("prometheus", Ledger)
    with pytest.raises(ValueError, match=refused) if refused else nullcontext():
        getattr(plugins, method)(name, Ledger)
    assert (name in plugins.metrics) is (refused is None or name in {"ledger", "prometheus"})
    assert plugins.secrets == {}, "one name can serve two parts"


@pytest.mark.parametrize(
    ("register", "config", "env", "section"),
    [
        pytest.param("ledger", {"BACKEND": "ledger", "LEDGER": {"SIZE": 3}}, None, {"size": 3}, id="config"),
        pytest.param("ledger", {"backend": "ledger"}, None, {}, id="no-section"),
        pytest.param("ledger", {"backend": "prometheus"}, "ledger", {}, id="env-var-wins"),
        pytest.param("opentelemetry", {"otel": {"endpoint": "x"}}, None, {"endpoint": "x"}, id="replaces-the-default"),
        pytest.param("opentelemetry", {"opentelemetry": {"endpoint": "x"}}, None, {"endpoint": "x"}, id="old-section"),
    ],
)
def test_config_picks_a_backend_and_gives_it_its_section(monkeypatch, register, config, env, section):
    monkeypatch.delenv("METRICS_BACKEND", raising=False)
    if env:
        monkeypatch.setenv("METRICS_BACKEND", env)
    plugins = Plugins()
    (plugins.replace_metrics if register == "opentelemetry" else plugins.register_metrics)(register, Ledger)
    manager = create_metrics("orders", backend_config=config, metric_prefix="shop", plugins=plugins)
    manager.counter("sold_total", "Sold").inc(2)
    assert isinstance(manager._backend, Ledger)
    assert (manager._backend.app_name, manager._backend.config) == ("orders", section)
    assert manager._backend.held == {"shop_sold_total": 2}
    assert (manager.backend_name, manager.get_metrics()) == (register, b"")


@pytest.mark.parametrize(
    ("backend", "config", "error", "says"),
    [
        pytest.param(lambda _app, _section: {}, {}, TypeError, "'ledger' returned a dict", id="not-a-backend"),
        pytest.param(Ledger, {"ledger": "x"}, ValueError, "metrics.ledger must be a section", id="not-a-section"),
        pytest.param(None, {"otel": "x"}, ValueError, "metrics.otel must be a section", id="replaced-not-a-section"),
    ],
)
def test_a_backend_that_cannot_be_built_is_an_error(backend, config, error, says):
    plugins = Plugins()
    if backend:
        plugins.register_metrics("ledger", backend)
    else:
        plugins.replace_metrics("opentelemetry", Ledger)
    with pytest.raises(error, match=says):
        create_metrics(
            "orders", backend="ledger" if backend else "opentelemetry", backend_config=config, plugins=plugins
        )


def test_the_backend_a_config_section_names_runs_without_plug_ins(monkeypatch):
    monkeypatch.delenv("METRICS_BACKEND", raising=False)
    manager = create_metrics("orders", backend_config={"BACKEND": "prometheus"}, enable_auto_update=False)
    assert (manager.backend_name, type(manager._backend)) == ("prometheus", PrometheusBackend)


@pytest.mark.parametrize(
    "asked",
    [
        pytest.param({"backend": ""}, id="blank"),
        pytest.param({"backend_config": {"backend": {"name": "ledger", "token": "made-up-token"}}}, id="a-section"),
    ],
)
def test_a_backend_that_is_no_name_is_prometheus_and_its_text_is_not_logged(monkeypatch, asked):
    monkeypatch.delenv("METRICS_BACKEND", raising=False)
    said = []
    sink = logger.add(said.append, level="WARNING", format="{message}")
    try:
        manager = create_metrics("orders", enable_auto_update=False, **asked)
    finally:
        logger.remove(sink)
    assert (manager.backend_name, type(manager._backend)) == ("prometheus", PrometheusBackend)
    assert "Unknown metrics backend" in "".join(said)
    assert "made-up" not in "".join(said)


@pytest.mark.parametrize("replaced", [False, True])
def test_a_misspelt_backend_falls_back_and_names_yours(replaced):
    said = []
    plugins = Plugins()
    plugins.register_metrics("ledger", Ledger)
    if replaced:
        plugins.replace_metrics("prometheus", Ledger)
    sink = logger.add(said.append, level="ERROR", format="{message}")
    try:
        manager = create_metrics("orders", backend="leger", enable_auto_update=False, plugins=plugins)
    finally:
        logger.remove(sink)
    assert manager.backend_name == "prometheus"
    assert isinstance(manager._backend, Ledger) is replaced
    assert "Supported: ledger, opentelemetry, prometheus" in "".join(said)


def test_a_backend_without_the_sdk_falls_back_to_your_prometheus(monkeypatch):
    monkeypatch.delenv("METRICS_BACKEND", raising=False)
    monkeypatch.setattr("scalo.metrics.opentelemetry_backend.OTEL_AVAILABLE", False)
    plugins = Plugins()
    plugins.replace_metrics("prometheus", SkipsTheBaseInit)
    manager = create_metrics("orders", metric_prefix="shop", plugins=plugins)
    manager.counter("sold_total", "Sold").inc()
    assert (manager.enabled, manager.backend_name) == (True, "prometheus")
    assert manager.get_metrics() == b"shop_sold_total 1\n"
    assert {result.name for result in check.run(plugins, {})} == {"prometheus"}


def test_a_replaced_default_that_config_does_not_use_is_named_by_its_section(monkeypatch):
    monkeypatch.delenv("METRICS_BACKEND", raising=False)
    plugins = Plugins()
    plugins.replace_metrics("opentelemetry", Ledger)
    with pytest.raises(ValueError, match="config has no metrics.otel"):
        check.run(plugins, {"metrics": {"backend": "prometheus"}}, "opentelemetry")


@pytest.mark.parametrize(
    ("then", "stop", "printed", "reported"),
    [
        pytest.param("", "print('sent')", "sent\n", "", id="left-running"),
        pytest.param("metrics.stop_auto_update()", "print('sent')", "sent\n", "", id="stopped"),
        pytest.param(
            "metrics.stop_auto_update(); metrics.start_auto_update()",
            "print('sent')",
            "sent\nsent\n",
            "",
            id="started-again",
        ),
        pytest.param("metrics.start_auto_update()", "print('sent')", "sent\n", "", id="started-twice"),
        pytest.param(
            "Holds.enabled = False; metrics.stop_auto_update()", "print('sent')", "sent\n", "", id="turned-itself-off"
        ),
        pytest.param("", "raise OSError('made-up-token')", "", "failed to stop: OSError\n", id="fails"),
    ],
)
def test_a_backend_is_stopped_once_when_the_process_ends(then, stop, printed, reported):
    """Only its stop sends what it still holds."""
    script = (
        "from scalo.metrics import MetricsBackend, NoOpMetric, create_metrics\n"
        "from scalo.plugins import Plugins\n"
        "class Holds(MetricsBackend):\n"
        "    def counter(self, *args): return NoOpMetric()\n"
        "    gauge = histogram = counter\n"
        f"    def stop_auto_update(self): {stop}\n"
        "plugins = Plugins()\n"
        "plugins.register_metrics('holds', Holds)\n"
        "metrics = create_metrics('orders', backend='holds', plugins=plugins)\n"
        f"{then}\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True
    )
    assert done.stdout == printed
    assert "made-up" not in done.stderr
    assert reported in done.stderr


class _App(ServiceApp):
    name = "ledger-app"
    env_prefix = "LEDGERAPP"
    backend = WithAPage

    def version_info(self):
        return VersionInfo(self.name, "1.0.0")

    def plugins(self):
        plugins = Plugins()
        plugins.register_metrics("ledger", self.backend)
        return plugins

    def run_service(self, config):
        self.metrics().counter("jobs_total", "Jobs").inc()
        self.ran_on = self.metrics()._backend
        self.page = self.metrics().get_metrics()


class _AppWithABrokenBackend(_App):
    backend = StartsANameAgain


class _AppThatReplacesTheDefault(_App):
    def plugins(self):
        plugins = Plugins()
        plugins.replace_metrics("opentelemetry", self.backend)
        return plugins


class _OnlyKnowsItsApp(WithAPage):
    def __init__(self, app_name, config):
        if (app_name, config) != ("ledger-app", {"size": 3}):
            raise ValueError("built from something else")
        super().__init__(app_name, config)


class _AppWithAStrictBackend(_AppThatReplacesTheDefault):
    backend = _OnlyKnowsItsApp


class _WorksOnAThread(WithAPage):
    """Its thread isn't a daemon, so Python waits for it before any exit hook."""

    def __init__(self, app_name, config=None):
        super().__init__(app_name, config)
        self._stopping = threading.Event()
        self.worker = threading.Thread(target=self._stopping.wait, name="ledger-worker")
        self.worker.start()

    def stop_auto_update(self):
        self._stopping.set()
        self.worker.join()


class _AppWithAWorker(_App):
    backend = _WorksOnAThread


class _FailsToStop(WithAPage):
    def stop_auto_update(self):
        raise RuntimeError("the agent is gone")


class _AppThatFailsToStop(_App):
    backend = _FailsToStop


@pytest.mark.parametrize("fails", [False, True])
def test_a_service_stops_its_own_backend(own_logger, tmp_path, monkeypatch, fails):
    def run_service(self, config):
        if fails:
            raise RuntimeError("the queue is gone")

    monkeypatch.setattr(_AppWithAWorker, "run_service", run_service)
    settings = tmp_path / "settings.yaml"
    settings.write_text("metrics:\n  backend: ledger\n  otel: not-a-section\n", encoding="utf-8")
    service = _AppWithAWorker()
    try:
        with pytest.raises(SystemExit) as ended:
            service.cli(["run", "--config", str(settings), "--metrics-addr", EPHEMERAL_ADDR])
        assert ended.value.code == int(fails)
        assert isinstance(service.metrics()._backend, _WorksOnAThread)
        assert not any(thread.name == "ledger-worker" for thread in threading.enumerate())
    finally:
        service.metrics().stop_auto_update()


@pytest.mark.parametrize(
    ("app", "command", "yaml", "code", "says"),
    [
        pytest.param(_App, ["run"], "backend: ledger", 0, "", id="run"),
        pytest.param(_AppThatReplacesTheDefault, ["run"], "namespace: ''", 0, "", id="run-replaced-default"),
        pytest.param(_AppWithAStrictBackend, ["run"], "otel: {size: 3}", 0, "", id="run-section-as-written"),
        pytest.param(
            _AppWithAStrictBackend,
            ["plugins", "check"],
            "otel: {size: 3}",
            0,
            "7 checks passed",
            id="check-section-as-written",
        ),
        pytest.param(
            _AppThatReplacesTheDefault, ["config-check"], "otel: x", 1, "metrics.otel must be", id="replaced-section"
        ),
        pytest.param(_AppThatFailsToStop, ["run"], "backend: ledger", 0, "failed to stop: the agent", id="stop-fails"),
        pytest.param(_App, ["config-check"], "backend: ledger", 0, "valid", id="config-check"),
        pytest.param(_App, ["config-check"], "backend: [ledger]", 1, "metrics.backend", id="not-a-name"),
        pytest.param(
            _App, ["config-check"], "backend: ledger\n  ledger: x", 1, "must be a section", id="not-a-section"
        ),
        pytest.param(_App, ["config-check"], "backend: leger", 1, "metrics.backend", id="misspelt"),
        pytest.param(_App, ["plugins", "check"], "backend: ledger", 0, "7 checks passed, 0 skipped", id="picked"),
        pytest.param(_App, ["plugins", "check", "ledger"], "ledger: {}", 0, "7 checks passed", id="has-a-section"),
        pytest.param(_App, ["plugins", "check", "ledger"], "backend: prometheus", 1, "no metrics.ledger", id="unused"),
        pytest.param(_App, ["plugins", "check"], "backend: prometheus", 1, "no section for any", id="none-used"),
        pytest.param(_AppWithABrokenBackend, ["plugins", "check"], "backend: ledger", 1, "2 of 7", id="broken"),
    ],
)
def test_a_service_runs_on_its_own_backend_and_checks_it(
    own_logger, tmp_path, monkeypatch, capsys, app, command, yaml, code, says
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.invalid:4317")
    monkeypatch.setenv("LEDGERAPP_LOG_ENQUEUE", "0")
    settings = tmp_path / "settings.yaml"
    settings.write_text(f"metrics:\n  {yaml}\n", encoding="utf-8")
    address = [] if command[0] == "plugins" else ["--metrics-addr", EPHEMERAL_ADDR]
    service = app()

    with pytest.raises(SystemExit) as ended:
        service.cli([*command, "--config", str(settings), *address])

    printed = capsys.readouterr()
    output = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", printed.out + printed.err).split())
    assert ended.value.code == code, output
    assert says in output
    if command == ["run"]:
        assert isinstance(service.ran_on, WithAPage)
        assert b"jobs_total 1\n" in service.page
        assert "nothing is pushed to it" not in output
        assert "metrics initialisation failed" not in output


@pytest.mark.parametrize("command", [["run"], ["config-check"], ["plugins", "check"]])
def test_env_vars_alone_configure_it(own_logger, monkeypatch, tmp_path, capsys, command):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LEDGERAPP_METRICS__BACKEND", "ledger")
    monkeypatch.setenv("LEDGERAPP_METRICS__LEDGER__SIZE", "3")
    address = [] if command[0] == "plugins" else ["--metrics-addr", EPHEMERAL_ADDR]
    monkeypatch.setattr(_App, "backend", _OnlyKnowsItsApp)
    service = _App()
    with pytest.raises(SystemExit) as ended:
        service.cli([*command, *address])
    printed = capsys.readouterr()
    assert ended.value.code == 0, printed
    if command == ["run"]:
        assert isinstance(service.ran_on, _OnlyKnowsItsApp)


def test_the_env_var_picks_what_is_checked(monkeypatch):
    monkeypatch.setenv("METRICS_BACKEND", "ledger")
    plugins = Plugins()
    plugins.register_metrics("ledger", WithAPage)
    plugins.replace_metrics("opentelemetry", WithAPage)
    assert {result.name for result in check.run(plugins, {"metrics": {"backend": "opentelemetry"}})} == {"ledger"}
