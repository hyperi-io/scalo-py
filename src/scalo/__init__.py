"""scalo -- Opinionated, drop-in toolkit for production Python services.

Opinionated-for-scale integrated runtime of config, logging, secrets, cli and more
for control-plane services.

Opinionated, drop-in, working out of the box. The patterns from blog posts,
watercooler chats and beers with your Google mates as actual library -- not
a framework you assemble from twenty pip extras and 8 weeks of arguing about
asyncio.

Built as the foundation for HyperI's production Python services. Generic
enough that you don't need to be at HyperI to use it.

Quick Start
===========

    # Install
    pip install scalo[metrics]

    # Use components directly:
    from scalo import logger, get_runtime_paths, create_metrics
    from scalo.config import settings

    logger.setup()                                  # ServiceApp does this for you
    logger.info("Service starting")
    runtime = get_runtime_paths()                   # Auto-detects K8s/Docker/local
    metrics = create_metrics(namespace="myapp")     # Auto-collects process metrics

Core Features
=============

**1. Configuration (7-Layer Cascade)**

    from scalo.config import settings

    # Automatic cascade: ENV > .env > settings.yaml > defaults
    host = settings.database.host
    port = settings.api.port
    # No cascade implementation needed!

**2. Structured Logging (RFC 3339)**

    # Recommended: Import from submodule (gets logger object)
    from scalo.logger import logger, setup
    setup()  # Importing installs nothing: this installs scalo's sinks
    logger.info("User login", user_id=123, ip="192.168.1.1")
    logger.error("DB connection failed", database="prod", retry=3)

    # Also works: Convenience functions
    from scalo.logger import info, error, success
    info("User logged in")

    # Note: logger is Loguru's global singleton
    # All imports reference the SAME logger instance

**3. Runtime Paths (Container-Aware)**

    from scalo import get_runtime_paths

    runtime = get_runtime_paths()
    config = runtime.config_dir / "app.yaml"        # /config or ~/.config
    data = runtime.data_dir / "state.db"            # /data or ~/.local/share
    # Same code works in K8s, Docker, local!

**4. Prometheus Metrics**

    from scalo import create_metrics

    metrics = create_metrics(namespace="myapp")
    metrics.http_requests.inc()                     # Counter
    metrics.active_users.set(42)                    # Gauge
    metrics.request_duration.observe(0.123)         # Histogram
    # Auto-collects process/container metrics too!

**5. Kafka Client**

    from scalo.kafka import KafkaClient, KafkaConsumer, KafkaProducer

    # Full-featured Kafka support with admin, metrics, and health checks

Zero Configuration Philosophy
==============================

- **Auto-detects** everything (environment, paths, formats)
- **Sensible defaults** for all settings
- **ENV-based overrides** for deployment flexibility
- **Container-aware** (K8s, Docker, bare metal)
- **Production-ready** out of the box

Requires the Python version ``requires-python`` names in pyproject.toml.

---

NOTE: The Application framework (Application.api(), .cli(), .daemon(), etc.)
has been deprecated and moved to backlog. It was experimental and not used
in production. Use the core modules directly (logger, config, runtime, etc.)
for all production code. The Application framework may return in a future
version once the design is mature.
"""

import importlib
from typing import TYPE_CHECKING, Any

from ._env_compat import control_flag

# Loaded on first access (PEP 562), so importing one submodule such as
# scalo.logger.scrub does not pull in config, dynaconf or the CLI.
# Public name -> the submodule it is, or the submodule it is read from.
_SUBMODULES = {name: name for name in ("cli", "config", "health", "logger", "metrics", "runtime", "version_check")}
_SUBMODULES["prometheus"] = "metrics"
_ATTRIBUTES = {
    "create_metrics": "metrics",
    "get_environment": "config",
    "get_logging_config": "config",
    "get_mount_config": "config",
    "get_runtime_paths": "runtime",
}

# AUTO_LOGGER_CONFIG runs setup() when the logger loads, so importing any part of scalo still runs it.
if control_flag("AUTO_LOGGER_CONFIG") and not control_flag("NO_LOGGER_CONFIG"):
    importlib.import_module("scalo.logger.logger")

if TYPE_CHECKING:
    from . import cli, config, health, logger, metrics, runtime, version_check
    from . import metrics as prometheus
    from .config import get_environment, get_logging_config, get_mount_config
    from .metrics import create_metrics
    from .runtime import get_runtime_paths

    __version__: str


def __getattr__(name: str) -> Any:
    if name == "__version__":
        # Installed package metadata: CI stamps pyproject.toml at build time, so this matches the published tag.
        from importlib.metadata import version

        value: Any = version("scalo")
    else:
        if name in _SUBMODULES:
            module_name, attribute = _SUBMODULES[name], None
        elif name in _ATTRIBUTES:
            module_name, attribute = _ATTRIBUTES[name], name
        else:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        # The module name comes from the fixed tables above, never from the caller's input.
        # nosemgrep: python.lang.security.audit.non-literal-import.non-literal-import
        module = importlib.import_module(f".{module_name}", __name__)
        value = module if attribute is None else getattr(module, attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "__version__",
    # Core modules
    "cli",
    "config",
    "create_metrics",
    "get_environment",
    # Functions
    "get_logging_config",
    "get_mount_config",
    "get_runtime_paths",
    "health",
    "logger",
    "metrics",
    "prometheus",
    "runtime",
    "version_check",
]
