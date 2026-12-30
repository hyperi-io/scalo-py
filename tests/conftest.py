"""Pytest configuration and fixtures for scalo tests."""

import importlib.util
import os
import socket
import sys
from pathlib import Path

import pytest

# The run's one ClickHouse, Kafka and OpenBao, shared by every xdist worker: tests/TESTING.md.
pytest_plugins = ["scalo.deployment.test_support.pytest_plugin"]


@pytest.fixture
def closed_port():
    """A loopback port that refuses connections, held so no other process can listen on it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        yield held.getsockname()[1]


@pytest.fixture(autouse=True)
def _reset_scalo_env_prefix():
    """Isolate the process-global env-var and metric prefixes between tests.

    The single scalo env prefix (set via ServiceApp/set_env_prefix or the bare
    ENV_PREFIX var) and the metric prefix (set_metric_prefix / METRIC_PREFIX)
    are process-global. A CLI/app test that sets either would otherwise leak
    into later tests, making bare control-var reads or bare metric names miss.
    """
    import scalo._env_compat as _ec

    _ec._prefix_override = None
    _ec._metric_prefix_override = None
    os.environ.pop("ENV_PREFIX", None)
    os.environ.pop("METRIC_PREFIX", None)
    yield
    _ec._prefix_override = None
    _ec._metric_prefix_override = None


@pytest.fixture(autouse=True)
def _forget_ignored_settings():
    """Start each test with no ignored setting noted and no warning about one given."""
    from scalo import _ignored

    _ignored.forget_ignored()
    _ignored._warned.clear()


_settings_changed = False


@pytest.fixture(autouse=True)
def _restore_module_settings():
    """Put the module-level settings back as a test found them.

    ServiceApp adopts the config it loads as ``scalo.config.settings``, so a
    test that runs an app would otherwise hand its prefix and files to the next.
    A .env load reloads the settings in place. Their content can't be rebuilt at
    teardown, because monkeypatch puts the environment back later, so the next
    test reloads them first.
    """
    global _settings_changed
    from dynaconf.base import Settings

    from scalo.config import settings

    wrapped = settings._wrapped
    assert isinstance(wrapped, Settings)
    if _settings_changed:
        wrapped.reload()
        _settings_changed = False
    before = wrapped.as_dict()
    yield
    settings._wrapped = wrapped
    _settings_changed = wrapped.as_dict() != before


@pytest.fixture(autouse=True)
def _fresh_dotenv_layer(monkeypatch):
    """Give each test a .env layer that is on and has loaded nothing.

    A ServiceApp that names its config file turns the layer off for the process,
    which would stop a later test's ``get_config()`` reading ``./.env``.
    """
    from scalo.config import config as config_module

    monkeypatch.setattr(config_module, "_DOTENV", config_module._DotenvLayer())


@pytest.fixture(autouse=True)
def _restore_otel_meter_provider():
    """Put OTel's global MeterProvider back as a test found it.

    A provider a test installs and shuts down would otherwise answer every later meter lookup,
    FastAPI's on each request included, with a warning.
    """
    try:
        from opentelemetry.metrics import _internal as otel_metrics
    except ImportError:
        yield
        return
    provider, done = otel_metrics._METER_PROVIDER, otel_metrics._METER_PROVIDER_SET_ONCE._done
    yield
    otel_metrics._METER_PROVIDER = provider
    otel_metrics._METER_PROVIDER_SET_ONCE._done = done


@pytest.fixture(autouse=True)
def _stop_metric_export(monkeypatch):
    """Stop the metric readers of every OpenTelemetry backend a test built.

    An OTLP reader's thread exports to localhost:4317 every interval, and the export
    error lands in whichever later test's stream the logger then writes to.
    """
    from scalo.metrics.opentelemetry_backend import OpenTelemetryBackend

    backends = []
    original_init = OpenTelemetryBackend.__init__

    def recording_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        backends.append(self)

    monkeypatch.setattr(OpenTelemetryBackend, "__init__", recording_init)
    yield
    for backend in backends:
        backend.stop_auto_update()


@pytest.fixture(autouse=True)
def _stop_span_export():
    """Stop the tracer provider a test built, by ``logger.setup()``'s default among others.

    Its exporter retries localhost:4317 on a thread, and the retry warning lands in
    whichever later test's stderr the logger then writes to. OTel's global provider is
    put back as the test found it, or the next ``setup_tracing()`` could not install one.
    """
    try:
        from opentelemetry import trace as otel_trace
    except ImportError:
        otel_trace = None
    if otel_trace is not None:
        provider, done = otel_trace._TRACER_PROVIDER, otel_trace._TRACER_PROVIDER_SET_ONCE._done
    yield
    otel_tracing = sys.modules.get("scalo.otel_tracing")
    if otel_tracing is not None and otel_tracing._PROVIDER is not None:
        otel_tracing.shutdown()
    if otel_trace is not None:
        otel_trace._TRACER_PROVIDER = provider
        otel_trace._TRACER_PROVIDER_SET_ONCE._done = done


@pytest.fixture
def own_logger(monkeypatch):
    """Let a test set the logger up, and leave the next one the environment, sinks and scrubber it would have had."""
    from common.log_capture import LOGGER_ENV_VARS, preserved_stdlib_logging

    from scalo.logger import logger

    for name in (*LOGGER_ENV_VARS, "LOG_LEVEL", "CLI_CONFIG", "METRICS_BACKEND"):
        # Set first, because monkeypatch puts back only what it changed.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    # Blank turns the push off, and unset dials localhost.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    monkeypatch.setattr(sys.modules["scalo.logger.logger"], "_span_scrubber", None)
    with preserved_stdlib_logging():
        yield
        logger.remove()


@pytest.fixture(scope="session", autouse=True)
def _drop_logger_sinks_at_session_end():
    """Remove every loguru sink once the session ends.

    A sink a test left on a since-closed stream would otherwise report each
    record logged at interpreter exit, OpenTelemetry's shutdown warnings
    among them, as a loguru handler error.
    """
    yield
    from loguru import logger

    logger.remove()


# Enable DEBUG logging for all tests
os.environ["LOG_LEVEL"] = "DEBUG"

# On a GitHub runner scalo's logger turns ERROR and WARNING records into ::error::
# and ::warning:: workflow commands, so a test that logs one on purpose shows up as a
# build annotation. Tests that exercise that mode set GITHUB_ACTIONS themselves.
os.environ.pop("GITHUB_ACTIONS", None)

# OTLP push is ON by default, so the suite has to switch it off explicitly or
# every backend built in a test dials a collector that is not there. A blank
# OTEL_EXPORTER_OTLP_ENDPOINT is the documented off switch, and it beats config
# -- which is the point: a test asserting that config CAN set the endpoint has to
# clear this first (see the config_endpoint_wins fixture in
# tests/unit/test_metrics_dual_export.py), or it asserts nothing.
os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", "")

# Load .env file for test credentials (Artifactory, database, etc.)
env_file = Path(__file__).parent.parent / ".env"
if env_file.exists():
    with open(env_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                # Strip quotes from value
                value = value.strip().strip('"').strip("'")
                os.environ[key] = value

# One signal's endpoint beats the blank one, wherever it came from.
for _signal in ("LOGS", "METRICS", "TRACES"):
    os.environ.pop(f"OTEL_EXPORTER_OTLP_{_signal}_ENDPOINT", None)

# A test that starts Python in another folder imports the scalo this process does.
_scalo = importlib.util.find_spec("scalo")
assert _scalo is not None
assert _scalo.origin is not None
_given = [Path(entry) for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry]
os.environ["PYTHONPATH"] = os.pathsep.join(str(path.resolve()) for path in (Path(_scalo.origin).parent.parent, *_given))

# A proxy in the environment would otherwise get the requests tests send to their own local servers. One list for both
# spellings, because a client that finds the lower-case one ignores the other.
_direct = [os.environ[name] for name in ("NO_PROXY", "no_proxy") if os.environ.get(name)]
# "*" turns every proxy off only as the whole value.
os.environ["NO_PROXY"] = os.environ["no_proxy"] = (
    "*" if "*" in _direct else ",".join([*_direct, "127.0.0.1", "localhost"])
)


@pytest.fixture(scope="session")
def kafka_config(shared_kafka) -> dict:
    """librdkafka settings for the run's Kafka, with scalo's admin defaults.

    The ``client.id`` anchors the group ids scalo derives for its own consumers,
    so it carries the group prefix a pet broker grants.
    """
    from scalo.kafka.config import ADMIN_DEFAULTS, merge_config

    config = {**shared_kafka.client_config, "client.id": shared_kafka.group_name("client")}
    return merge_config(config, ADMIN_DEFAULTS)


@pytest.fixture(scope="session")
def openbao_endpoint(shared_openbao) -> tuple[str, str]:
    """The run's OpenBao address and root token."""
    return shared_openbao.address, shared_openbao.token
