# Project:   scalo
# File:      cli/app.py
# Purpose:   ServiceApp application framework and lifecycle runner
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""service application framework.

Provides the standard CLI lifecycle for Python services, mirroring
scalo-rs's cli::app module. Apps subclass ``ServiceApp`` and get standard
subcommands (``run``, ``version``, ``config-check``) and common flags
(``--config``, ``--log-level``, ``--verbose``, ``--quiet``) for free.

**No ``top`` subcommand** -- Python services are never on the hot path;
performance-critical data plane work is handled by Rust services. A TUI
metrics dashboard adds no value for Python control-plane services.

Example::

    from scalo.cli import ServiceApp, VersionInfo

    class MyService(ServiceApp):
        name = "control-plane"
        env_prefix = "MYAPP"

        def version_info(self) -> VersionInfo:
            return VersionInfo(self.name, "1.0.0")

        def run_service(self, config) -> None:
            print("running")

    if __name__ == "__main__":
        MyService().cli()
"""

import asyncio
import functools
import os
import sys
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scalo._ignored import forget_ignored, ignored_settings, warn_ignored
from scalo.cli._held_log import hold_log

from .error import CliError, ConfigError, LoggerError, ServiceError
from .output import print_error, print_info, print_success
from .version_info import VersionInfo

if TYPE_CHECKING:
    from scalo.config.managed import ManagedSource
    from scalo.metrics import MetricsManager
    from scalo.plugins import Plugins

DEFAULT_METRICS_ADDR = "0.0.0.0:9090"

__all__ = [
    "DEFAULT_METRICS_ADDR",
    "CommonArgs",
    "ServiceApp",
    "run_app",
]


@dataclass
class CommonArgs:
    """Standard CLI arguments for services.

    Mirrors scalo-rs's ``CommonArgs`` struct. Populated from Typer callback
    parameters and provides integration methods for logger and config setup.
    """

    config: str | None = None
    """Path to configuration file."""

    log_level: str | None = None
    """Log level (debug, info, warning, error, critical).

    ``None`` means neither ``--log-level`` nor ``LOG_LEVEL`` was given, which is
    what lets the config cascade have a say; a hard-coded default here would be
    indistinguishable from an explicit flag. Mirrors scalo-rs, which dropped the
    equivalent clap defaults for the same reason.
    """

    log_format: str | None = None
    """Log output format (json, text, auto; console, pretty and human mean text). ``None`` = not specified."""

    metrics_addr: str | None = None
    """Metrics server bind address from ``--metrics-addr`` or ``METRICS_ADDR``. ``None`` defers to config."""

    verbose: bool = False
    """Enable verbose output (sets log level to debug)."""

    quiet: bool = False
    """Suppress all output except errors."""

    def effective_log_level(self, config: Any | None = None) -> str:
        """Resolve the effective log level across the whole cascade.

        Precedence, highest first: ``--verbose`` / ``--quiet``, then
        ``--log-level`` (which Typer also fills from ``LOG_LEVEL``, the
        cross-language convention scalo-rs honours through ``EnvFilter``), then
        the config cascade's ``logger.level``, then ``INFO``.

        Args:
            config: Loaded settings object, or None when config has not been
                loaded yet (``version``, or a failure before the cascade ran).
        """
        if self.verbose:
            return "DEBUG"
        if self.quiet:
            return "ERROR"
        from scalo.logger.logger import parse_level

        from_flag = parse_level(self.log_level)
        if from_flag:
            return from_flag
        from_config = _logger_section(config).get("level")
        if isinstance(from_config, str | int):
            return parse_level(str(from_config)) or "INFO"
        return "INFO"

    def effective_metrics_addr(self, config: Any | None = None) -> str:
        """Resolve the metrics bind address: the flag or ``METRICS_ADDR``, then ``metrics.address``, then the default."""
        if self.metrics_addr and self.metrics_addr.strip():
            return self.metrics_addr.strip()
        from_config = _config_section(config, "metrics").get("address")
        if isinstance(from_config, str) and from_config.strip():
            return from_config.strip()
        return DEFAULT_METRICS_ADDR

    def config_path(self, env_prefix: str) -> str | None:
        """Return the config file a service with ``env_prefix`` reads.

        ``--config``, else ``<PREFIX>_CONFIG``, else ``CLI_CONFIG``, each when set and not blank.
        A variable that ``.env`` set names no file, as scalo-rs reads ``.env`` only once it
        knows none is named.
        """
        if self.config:
            return self.config
        from scalo._env_compat import env_var
        from scalo.config.config import _set_by_dotenv

        names = [f"{env_prefix}_CONFIG"] if env_prefix else []
        for name in [*names, "CLI_CONFIG"]:
            value = (env_var(name) or "").strip()
            if value and not _set_by_dotenv(name):
                return value
        return None

    def effective_log_format(self, config: Any | None = None) -> str:
        """Resolve the effective log format, same precedence as the level.

        ``auto`` is the hard-coded floor, resolved by the logger: JSON when
        ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, text in CI, text when stderr
        is a TTY, JSON otherwise.
        """
        if self.log_format:
            return self.log_format
        from_config = _logger_section(config).get("format")
        if isinstance(from_config, str) and from_config:
            return from_config
        return "auto"

    def init_logger(
        self,
        config: Any | None = None,
        metrics: Any | None = None,
        service_name: str | None = None,
        otel_tracing: bool = True,
        service_version: str | None = None,
        plugins: Plugins | None = None,
    ) -> None:
        """Initialise the scalo logger with settings resolved from the cascade.

        Call this AFTER :meth:`load_config` so ``logging.*`` from the config
        cascade -- including a file named by ``--config`` -- can configure the
        logger. The level and format resolved here, ``--log-level`` and
        ``--verbose`` included, are passed to ``setup()`` explicitly.

        The resolved level and format are also exported as ``LOG_LEVEL`` /
        ``LOG_FORMAT`` because subprocesses and libraries that read those env
        vars directly should agree with what this process decided.

        Args:
            config: Loaded settings object, or None to resolve without one.
            metrics: Optional ``MetricsManager`` handed to the scrub layers
                so they emit the metrics the parity manifest publishes.
                Called a second time with this once metrics exist -- see
                :func:`_handle_run`.
            service_name: ``service.name`` for exported spans and ``service`` on
                JSON lines. The app's name, so the fleet does not report itself
                as one service.
            service_version: ``version`` on JSON lines.
            otel_tracing: Compose span export in. False for the one-shot
                subcommands, which have no business dialling a collector to
                print a config summary or a manifest.
            plugins: The app's own parts, whose scrubber ``logger.scrub.type``
                may name.

        Raises:
            LoggerError: If logger initialisation fails.
        """
        try:
            level = self.effective_log_level(config)
            log_format = self.effective_log_format(config)
            os.environ["LOG_LEVEL"] = level
            if log_format != "auto":
                os.environ["LOG_FORMAT"] = log_format

            from scalo.logger import setup
            from scalo.logger.scrub_resolver import parse_scrub_config

            # The scrub section comes from the loaded config, so a --config file
            # and the app's env prefix both reach it.
            scrub = _logger_section(config).get("scrub")
            scrub_config = parse_scrub_config(scrub) if scrub is not None else None

            setup(
                level=level,
                log_format=log_format,
                scrub_config=scrub_config,
                metrics=metrics,
                service_name=service_name,
                otel_tracing=otel_tracing,
                service_version=service_version,
                plugins=plugins,
            )
        except Exception as exc:
            raise LoggerError(str(exc)) from exc

    def load_config(self, env_prefix: str, managed: ManagedSource | None = None) -> Any:
        """Load configuration via the scalo config cascade.

        Uses ``get_config()`` with the app's env prefix, then adopts the result
        as the module-level ``scalo.config.settings`` so the code that reads
        that object sees the same prefix and file.

        A file named by :meth:`config_path` is the whole config: the standard
        locations, ``settings.{env}.yaml`` and ``.env`` are not read, and any
        variables an earlier load put in ``os.environ`` from ``.env`` leave it.
        Env vars and the managed store still apply.

        Args:
            env_prefix: Environment variable prefix (e.g. "MYAPP").
            managed: The app's Group Policy or MDM store, or None.

        Returns:
            Dynaconf settings object, the module-level ``settings``.

        Raises:
            ConfigError: If configuration cannot be loaded, or ``--config``
                names a file that is missing or unreadable.
        """
        self.config = self.config_path(env_prefix)
        named = _named_config_file(self.config) if self.config else None
        try:
            from scalo._env_compat import set_env_prefix

            set_env_prefix(env_prefix)

            from scalo.config import adopt_config, get_config

            if named is None:
                return adopt_config(get_config(env_prefix=env_prefix, managed=managed))

            from scalo.config.config import _turn_off_dotenv_layer

            _turn_off_dotenv_layer()
            return adopt_config(
                get_config(
                    additional_files=[named],
                    env_prefix=env_prefix,
                    load_dotenv=False,
                    merge_existing=False,
                    managed=managed,
                )
            )
        except Exception as exc:
            raise ConfigError(str(exc)) from exc


class ServiceApp(ABC):
    """Base class for service CLI applications.

    Subclass this to get the standard CLI lifecycle for free. The framework
    provides ``run``, ``version``, and ``config-check`` subcommands, plus
    common flags (``--config``, ``--log-level``, ``--verbose``, ``--quiet``).

    Apps provide the 20%: service name, env prefix, version info, and the
    ``run_service()`` implementation.

    Example::

        class MyService(ServiceApp):
            name = "my-loader"
            env_prefix = "MYAPP"

            def version_info(self) -> VersionInfo:
                return VersionInfo(self.name, "1.0.0")

            def run_service(self, config) -> None:
                # Sync service logic
                ...

        if __name__ == "__main__":
            MyService().cli()
    """

    name: str
    """Service name (e.g. 'control-plane')."""

    env_prefix: str
    """Environment variable prefix for config cascade (e.g. 'MYAPP')."""

    managed_source: ManagedSource | None = None
    """Group Policy or MDM store read above the config files, e.g.
    ``ManagedSource(windows_key="Example\\\\App", macos_domain="com.example.app")``.
    None reads nothing."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if not getattr(cls, "name", None) and cls is not ServiceApp:
            msg = f"{cls.__name__} must define 'name' class attribute"
            raise TypeError(msg)
        if not getattr(cls, "env_prefix", None) and cls is not ServiceApp:
            msg = f"{cls.__name__} must define 'env_prefix' class attribute"
            raise TypeError(msg)

    serve_observability: bool = True
    """Serve health probes + metrics on ``--metrics-addr`` during ``run``.

    Set False only for a service that genuinely has no business binding an
    observability port (a one-shot CLI, say). Leaving it on is what makes
    the advertised address real.
    """

    manual_readiness: bool = False
    """Leave ``/readyz`` at ``not_ready`` until the app calls ``health().set_ready()``.

    By default ``run`` marks the service ready as it hands control to
    ``run_service``, as scalo-rs does, and registered readiness checks still
    decide after that. Set True for a service that binds its listeners or
    loads state inside ``run_service`` and must not take traffic before.
    """

    def __init__(self) -> None:
        self._common_args = CommonArgs()
        self._metrics: Any = None
        """MetricsManager, set by _handle_run(). Use metrics() to reach it."""
        self._app_metrics: Any = None
        """AppMetrics instance, set automatically by _handle_run() if metrics extra is installed."""
        self._health: Any = None
        """HealthManager backing the observability port. Use health() to reach it."""
        self._observability: Any = None
        """ObservabilityServer bound to --metrics-addr, set by _handle_run()."""

    def health(self) -> Any:
        """The ``HealthManager`` served on the observability port.

        Created on first use so it is available to ``run_service`` /
        ``run_service_async`` overrides. Register checks and flip readiness
        on THIS instance -- a separate manager would leave ``/readyz``
        reporting something the service does not mean. With
        ``manual_readiness = True`` the app marks itself ready::

            def run_service(self, config):
                self.health().register_ready_check("db", db.is_connected)
                self.health().set_ready()
        """
        if self._health is None:
            from scalo.health import HealthManager

            self._health = HealthManager()
        return self._health

    def metrics(self) -> MetricsManager:
        """Return the ``MetricsManager`` served on the observability port, once ``run`` has made it.

        A second ``create_metrics()`` in the process has its OpenTelemetry settings ignored::

            def run_service(self, config):
                greetings = self.metrics().counter("greetings_total", "Greetings sent")

        Without ``scalo[metrics]``, or after metrics failed to start, its metrics record nothing.

        Raises:
            RuntimeError: ``run`` hasn't made it yet.
        """
        if self._metrics is None:
            raise RuntimeError("no metrics manager yet: the run command makes it before run_service")
        return self._metrics

    @abstractmethod
    def version_info(self) -> VersionInfo:
        """Return version information for this service."""
        ...

    @abstractmethod
    def run_service(self, config: Any) -> None:
        """Run the main service (sync).

        Override this for synchronous services. For async services,
        override ``run_service_async()`` instead.

        Args:
            config: Dynaconf settings object loaded via the config cascade.
        """
        ...

    async def run_service_async(self, config: Any) -> None:
        """Run the main service (async).

        Override this for asynchronous services (FastAPI, httpx2, etc.).
        The default implementation delegates to ``run_service()``.

        Args:
            config: Dynaconf settings object loaded via the config cascade.
        """
        self.run_service(config)

    def check_config(self, config: Any) -> None:  # noqa: B027
        """Validate settings only this service can judge.

        Called by ``config-check`` and by ``run`` once the cascade has loaded,
        so the command that exists to catch a bad setting sees the same
        verdict the service itself would reach. Raise to reject; the message
        is what the operator reads.

        Args:
            config: Dynaconf settings object loaded via the config cascade.

        Raises:
            Exception: Any exception rejects the configuration. A
                :class:`scalo.cli.error.ConfigError` carries its own message
                through unchanged; anything else is wrapped in one.

        Example::

            def check_config(self, config) -> None:
                load_settings()   # raises on a placeholder secret
        """

    def plugins(self) -> Plugins:
        """Return the parts this app adds to scalo. Overriding it adds the ``plugins check`` command.

        ``run`` uses a metrics backend and a log scrubber registered here. Pass a secrets provider on yourself::

            def plugins(self):
                plugins = Plugins()
                plugins.register_metrics("acme_push", AcmePush)
                plugins.register_secrets("acme_vault", AcmeVault.from_config)
                return plugins

            def run_service(self, config):
                secrets = SecretsManager.from_config(config.get("secrets"), plugins=self.plugins())
        """
        from scalo.plugins import Plugins

        return Plugins()

    def register_commands(self, app: Any) -> None:  # noqa: B027
        """Register additional app-specific subcommands.

        Override this to add custom subcommands beyond the standard
        ``run``, ``version``, and ``config-check``. Not abstract because
        custom subcommands are optional.

        Args:
            app: The Typer application instance.

        Example::

            def register_commands(self, app):
                @app.command()
                def migrate(target: str = "latest"):
                    '''Run database migrations.'''
                    ...
        """

    def deployment_contract(self) -> Any:
        """Return the app's ``DeploymentContract`` for ``generate-artefacts``.

        Override to return a ``scalo.deployment.DeploymentContract``
        instance; ``generate-artefacts`` will then emit
        deployment-contract.json, container-manifest.json,
        Dockerfile.runtime, .dockerignore and the contract's config
        artefacts into the output directory.

        Default returns ``None`` -- the subcommand then prints a warning and
        emits nothing. Apps that don't ship as containers can leave it as
        None.

        Mirrors scalo-rs's ``ServiceApp::deployment_contract()`` trait hook.
        """
        return None

    def cli(self, args: list[str] | None = None) -> None:
        """Build and run the Typer CLI application.

        This is the main entrypoint. Call from ``if __name__ == "__main__"``.

        Loads ./.env (and ~/.env under ``DOTENV_CASCADE``) before parsing, so
        the env-backed flags -- ``LOG_LEVEL``, ``LOG_FORMAT`` and ``METRICS_ADDR``
        -- read it the same way they read the environment. A config file named by
        ``--config``, or by ``<PREFIX>_CONFIG`` or ``CLI_CONFIG`` in the process
        environment, is the whole config, so ``.env`` is not loaded at all, as in
        scalo-rs.

        Args:
            args: CLI arguments (defaults to sys.argv). Pass explicitly for testing.
        """
        from scalo.config.config import _load_dotenv_layer, _turn_off_dotenv_layer

        argv = sys.argv[1:] if args is None else args
        if _config_flag(self, argv) or CommonArgs().config_path(self.env_prefix):
            _turn_off_dotenv_layer()
        else:
            _load_dotenv_layer()
        typer_app = _build_typer_app(self)
        typer_app(args, standalone_mode=True)


def run_app(app: ServiceApp, args: list[str] | None = None) -> None:
    """Drive the standard service lifecycle.

    Convenience function equivalent to ``app.cli(args)``.

    Args:
        app: ServiceApp instance.
        args: CLI arguments (defaults to sys.argv).
    """
    app.cli(args)


def _config_flag(service_app: ServiceApp, args: Sequence[str]) -> str | None:
    """Return the ``--config`` value ``args`` give a command that loads config, or None.

    The subcommand's own options parse ``args``, so every spelling Typer accepts
    counts. Resilient parsing reports no errors, which Typer reports when it parses
    for real. The app's own commands are not registered for this parse, because
    registering and parsing can run its code before ``.env`` is loaded.
    """
    import typer

    words = 2 if args[:1] == ["plugins"] else 1
    if list(args[:words]) not in (["run"], ["config-check"], ["plugins", "check"]):
        return None
    command: Any = typer.main.get_command(_build_typer_app(service_app, app_commands=False))
    for word in args[:words]:
        command = getattr(command, "commands", {}).get(word)
    if command is None:
        return None
    ctx = command.make_context(args[words - 1], list(args[words:]), resilient_parsing=True)
    value = ctx.params.get("config")
    return value if isinstance(value, str) and value.strip() else None


def _build_typer_app(service_app: ServiceApp, app_commands: bool = True) -> Any:
    """Construct the Typer app with standard subcommands and callback, and the app's own when ``app_commands``."""
    from typer import Argument, Exit, Option, Typer

    app = Typer(
        name=service_app.name,
        help=f"{service_app.name} -- service",
        add_completion=False,
        no_args_is_help=True,
    )

    # Standard subcommands
    @app.command()
    def run(
        config: str | None = Option(
            None, "--config", "-c", help="Path to configuration file [env: <PREFIX>_CONFIG, else CLI_CONFIG]"
        ),
        # No defaults here: Typer cannot tell a default apart from an explicit
        # flag, so one would outrank the config cascade permanently.
        log_level: str | None = Option(
            None,
            "--log-level",
            "-l",
            help="Log level (debug, info, warning, error) [default: config, else info]",
            envvar="LOG_LEVEL",
        ),
        log_format: str | None = Option(
            None,
            "--log-format",
            help="Log format: json, text, or auto (JSON unless stderr is a TTY) [default: config, else auto]",
            envvar="LOG_FORMAT",
        ),
        metrics_addr: str | None = Option(
            None,
            "--metrics-addr",
            help=f"Metrics server bind address [default: metrics.address, else {DEFAULT_METRICS_ADDR}]",
            envvar="METRICS_ADDR",
        ),
        verbose: bool = Option(False, "--verbose", "-v", help="Enable debug logging"),
        quiet: bool = Option(False, "--quiet", "-q", help="Suppress non-error output"),
    ) -> None:
        """Start the service (default)."""
        if verbose and quiet:
            print_error("--verbose and --quiet are mutually exclusive")
            raise Exit(1)

        args = CommonArgs(
            config=config,
            log_level=log_level,
            log_format=log_format,
            metrics_addr=metrics_addr,
            verbose=verbose,
            quiet=quiet,
        )
        service_app._common_args = args
        _handle_run(service_app, args)

    @app.command()
    def version() -> None:
        """Print version information and exit."""
        info = service_app.version_info()
        print(info)

    @app.command(name="config-check")
    def config_check(
        config: str | None = Option(
            None, "--config", "-c", help="Path to configuration file [env: <PREFIX>_CONFIG, else CLI_CONFIG]"
        ),
        log_level: str | None = Option(None, "--log-level", "-l", help="Log level", envvar="LOG_LEVEL"),
        # Same option as `run` carries, because this command REPORTS the address.
        # Without it the summary printed the dataclass default whatever the
        # operator had set.
        metrics_addr: str | None = Option(
            None,
            "--metrics-addr",
            help=f"Metrics server bind address [default: metrics.address, else {DEFAULT_METRICS_ADDR}]",
            envvar="METRICS_ADDR",
        ),
        verbose: bool = Option(False, "--verbose", "-v", help="Enable debug logging"),
        quiet: bool = Option(False, "--quiet", "-q", help="Suppress non-error output"),
    ) -> None:
        """Validate configuration and exit."""
        args = CommonArgs(
            config=config,
            log_level=log_level,
            metrics_addr=metrics_addr,
            verbose=verbose,
            quiet=quiet,
        )
        service_app._common_args = args
        _handle_config_check(service_app, args)

    @app.command(name="generate-artefacts")
    def generate_artefacts(
        output_dir: str = Option("docs", "--output-dir", "-o", help="Output directory for generated artefacts"),
        memory_profile: str | None = Option(
            None,
            "--memory-profile",
            help="A profile bench-memory wrote, put in the contract as its memory block. Without it the contract "
            "has none",
        ),
    ) -> None:
        """Generate deployment artefacts (contract JSON, container manifest, runtime Dockerfile, config schema)."""
        _handle_generate_artefacts(service_app, output_dir, memory_profile)

    @app.command(name="config-schema")
    def config_schema(
        directory: str = Option("docs", "--dir", help="Output directory for config-schema.* and capability-catalog.*"),
    ) -> None:
        """Emit the config schema and capability catalogue from the contract and exit."""
        _handle_config_schema(service_app, directory)

    if type(service_app).plugins is not ServiceApp.plugins:
        plugins = Typer(help="Work on the parts this app adds to scalo.", no_args_is_help=True)
        app.add_typer(plugins, name="plugins")

        # Without a callback, Typer folds a group of one command into the command itself.
        @plugins.callback()
        def _group() -> None:
            pass

        @plugins.command()
        def check(
            name: str | None = Argument(None, help="The plug-in to check [default: each one the config uses]"),
            config: str | None = Option(
                None, "--config", "-c", help="Path to configuration file [env: <PREFIX>_CONFIG, else CLI_CONFIG]"
            ),
            log_level: str | None = Option(
                None,
                "--log-level",
                "-l",
                help="Log level (debug, info, warning, error) [default: config, else info]",
                envvar="LOG_LEVEL",
            ),
        ) -> None:
            """Check a plug-in against the rules scalo's own parts keep, and exit 1 when it breaks one."""
            _handle_plugins_check(service_app, CommonArgs(config=config, log_level=log_level), name)

    # Let app register custom subcommands
    if app_commands:
        service_app.register_commands(app)

    return app


def _own_plugins(service_app: ServiceApp) -> Plugins | None:
    """Return what the app registers, or None when it has no ``plugins`` hook, so that nothing more is loaded.

    Raises:
        ConfigError: The app has a ``plugins`` that isn't the hook.
    """
    if type(service_app).plugins is ServiceApp.plugins:
        return None
    from scalo.plugins import Plugins

    hook: Any = service_app.plugins
    given = hook() if callable(hook) else hook
    if not isinstance(given, Plugins):
        raise ConfigError(
            f"{type(service_app).__name__}.plugins() must return a scalo.plugins.Plugins, not a {type(given).__name__}"
        )
    return given


def _handle_run(service_app: ServiceApp, args: CommonArgs) -> None:
    """Handle the 'run' subcommand lifecycle."""
    from typer import Exit

    logging_up = False
    stop_metrics: Callable[[], None] | None = None
    try:
        # Config first, then the logger, then the first log line. The logger's
        # level, format and span exporter all come from the cascade, so building
        # it first left them reachable only from a flag or an env var.
        #
        # The cascade's warnings are held until the sinks are up. Its debug lines
        # (config._debug_log) go through loguru's default handler, unscrubbed, to
        # a developer who asked for them.
        with hold_log():
            config = args.load_config(service_app.env_prefix, service_app.managed_source)

            info = service_app.version_info()
            service_version = os.environ.get("SERVICE_VERSION") or info.version
            plugins = _own_plugins(service_app)
            args.init_logger(
                config=config, service_name=service_app.name, service_version=service_version, plugins=plugins
            )

        from scalo.logger import logger

        logging_up = True
        # An app that set its own hook keeps it. Ours stays after the run, as the logger does, for a thread that outlives it.
        if threading.excepthook is threading.__excepthook__:
            threading.excepthook = _log_thread_error
        logger.info("starting service", service=service_app.name, version=info.version)
        logger.debug("configuration loaded", config=args.config or "(defaults)")

        # Before anything binds or connects, and the same call config-check
        # makes, so the two cannot disagree about whether the config is usable.
        _run_check_config(service_app, config)

        from scalo.metrics import NullMetricsManager, create_metrics
        from scalo.metrics.groups import AppMetrics, ResourceMetrics
        from scalo.metrics.manager import chosen_backend, running_backend

        served_metrics: MetricsManager | None = None
        own_backends = plugins.metrics if plugins else {}
        try:
            metrics_section = _metrics_section(config)
            # Backend knob, then the cascade, then opentelemetry. The OTel
            # backend is DUAL -- it pushes over OTLP and keeps serving /metrics
            # -- so defaulting to it costs a Prometheus-estate deployer nothing
            # and stops a service silently exporting nothing when the platform
            # has handed it a collector endpoint.
            chosen = chosen_backend(metrics_section)
            # A backend of the app's own reads its section as written, and may well push to that endpoint.
            if running_backend(chosen, own_backends) not in own_backends:
                otel_section = {str(k).lower(): v for k, v in (metrics_section.get("otel") or {}).items()}
                legacy = metrics_section.get("opentelemetry") or {}
                if not otel_section.get("service_version") and not legacy.get("service_version"):
                    otel_section["service_version"] = service_version
                metrics_section["otel"] = otel_section
                _warn_on_unreachable_otlp_endpoint(chosen or "opentelemetry")
            metrics_manager = create_metrics(
                service_app.name, backend=chosen, backend_config=metrics_section, plugins=plugins
            )
            if metrics_manager.backend_name in own_backends:
                stop_metrics = metrics_manager.stop_auto_update
            # A second setup() gives the scrub layers their log_scrub_* metrics, because
            # create_metrics() logs and its lines must already go through the scrubber.
            # setup() swaps the sinks, so a failure part-way leaves none: it is reported on
            # stderr and the logger is rebuilt without metrics.
            try:
                args.init_logger(
                    config=config,
                    metrics=metrics_manager,
                    service_name=service_app.name,
                    service_version=service_version,
                    plugins=plugins,
                )
            except Exception as exc:
                print_error(_scrubbed(f"scrub-metrics logger re-init failed: {exc}"))
                args.init_logger(
                    config=config, service_name=service_app.name, service_version=service_version, plugins=plugins
                )
            app_metrics = AppMetrics(metrics_manager, info.version, info.commit or "unknown")
            ResourceMetrics(mgr=metrics_manager)
            service_app._metrics = served_metrics = metrics_manager
            service_app._app_metrics = app_metrics
            logger.debug("metrics auto-initialised", service=service_app.name)
        except Exception as e:
            service_app._metrics = NullMetricsManager(service_app.name)
            service_app._app_metrics = None
            # stderr as well as the logger: this handler also covers the
            # window where logging itself may be the thing that broke.
            print_error(_scrubbed(f"metrics initialisation failed: {e}"))
            logger.warning("metrics initialisation failed", error=str(e))

        # Bind the observability port BEFORE the service starts, so a probe
        # arriving during startup gets an honest 503 rather than a refused
        # connection. A bind failure is fatal by design: the alternative is
        # a service that reports healthy on a port nobody is listening to.
        if service_app.serve_observability:
            from scalo.health import serve_observability as _serve_observability

            metrics_addr = args.effective_metrics_addr(config)

            try:
                service_app._observability = _serve_observability(
                    health=service_app.health(),
                    metrics=served_metrics,
                    addr=metrics_addr,
                )
            except OSError as exc:
                # Still fatal; only the message changes. The address and the knob
                # are both unguessable from a bare errno, and the knob is not
                # under the app's env prefix.
                reason = exc.strerror or str(exc)
                raise ServiceError(
                    f"cannot serve observability on {metrics_addr}: {reason}. "
                    f"Move it with --metrics-addr, METRICS_ADDR or metrics.address, or set "
                    f"serve_observability = False on the app."
                ) from exc
            bound = service_app._observability.bound_address
            logger.info(
                "observability listening",
                addr=f"{bound[0]}:{bound[1]}" if bound else metrics_addr,
                paths="/metrics /livez /readyz",
            )

        service_app.health().set_started()
        if not service_app.manual_readiness:
            service_app.health().set_ready()

        # Check if run_service_async is overridden (not the default delegation)
        uses_async = _is_async_overridden(service_app)

        if uses_async:
            asyncio.run(service_app.run_service_async(config))
        else:
            service_app.run_service(config)

    except CliError as exc:
        print_error(_scrubbed(str(exc)))
        raise Exit(1) from exc
    except KeyboardInterrupt:
        print_info("shutting down")
        raise Exit(0) from None
    except (Exception, asyncio.CancelledError, BaseExceptionGroup) as exc:
        if logging_up:
            from scalo.logger import flush, logger

            logger.opt(exception=exc).critical("the service stopped on an uncaught error")
            flush()
        print_error(_scrubbed(f"fatal: {str(exc) or type(exc).__name__}"))
        raise Exit(1) from exc
    finally:
        # Release the port on every exit path, or a restart in the same
        # process (tests, supervisors) hits "address already in use".
        if service_app._observability is not None:
            service_app._observability.stop()
            service_app._observability = None
        # Python waits for a backend's own threads before it runs any exit hook, so they are stopped here.
        if stop_metrics is not None:
            try:
                stop_metrics()
            except Exception as exc:
                print_error(_scrubbed(f"the metrics backend failed to stop: {exc}"))


def _log_thread_error(args: threading.ExceptHookArgs) -> None:
    """Log an error that ends a thread, because Python's own hook prints it past the scrubber."""
    if args.exc_value is None or isinstance(args.exc_value, SystemExit):
        return
    from scalo.logger import flush, logger

    name = args.thread.name if args.thread else "unknown"
    logger.opt(exception=args.exc_value).error("a thread ended on an uncaught error", thread_name=name)
    flush()
    # The log level or a console turned off can hide that line.
    print_error(_scrubbed(f"thread {name} ended: {str(args.exc_value) or args.exc_type.__name__}"))


def _run_check_config(service_app: ServiceApp, config: Any) -> None:
    """Run the app's own validation hook, normalising what it raises.

    Args:
        service_app: The app whose ``check_config`` runs.
        config: Loaded settings object handed to the hook.

    Raises:
        ConfigError: If the hook rejected the configuration. A ``CliError``
            from the hook is re-raised as itself so its type survives.
    """
    try:
        service_app.check_config(config)
    except CliError:
        raise
    except Exception as exc:
        raise ConfigError(str(exc)) from exc


def _check_scalo_settings(service_app: ServiceApp, args: CommonArgs, config: Any, plugins: Plugins | None) -> None:
    """Read the settings scalo reads under ``run``, connecting to nothing.

    Raises:
        ConfigError: ``run`` would ignore a value because it can't be read. The
            message names each setting and leaves out its value.
        ValueError: A setting holds a value ``run`` rejects.
    """
    from scalo.health import parse_addr
    from scalo.metrics.manager import BUILT_IN_BACKENDS, backend_section, chosen_backend, running_backend
    from scalo.otel_tls import check_section
    from scalo.otel_tracing import config_from_cascade, resolve
    from scalo.version_check import VersionCheckConfig

    tracing = resolve(config_from_cascade(config))
    if tracing.enabled and tracing.endpoint:
        check_section(tracing.endpoint, tracing.protocol, tracing.tls, "TRACES", "otel_tracing")
    VersionCheckConfig()
    if service_app.serve_observability:
        parse_addr(args.effective_metrics_addr(config))

    metrics_section = _metrics_section(config)
    backend = chosen_backend(metrics_section)
    registered = plugins.metrics if plugins else {}
    known = [*BUILT_IN_BACKENDS, *sorted(registered.keys() - BUILT_IN_BACKENDS)]
    if backend not in (None, *known):
        warn_ignored("metrics.backend", backend, " or ".join(known), "prometheus")
    runs_on = running_backend(backend, registered)
    if runs_on in registered:
        backend_section(runs_on, metrics_section)
    elif runs_on == "opentelemetry":
        from scalo.metrics.opentelemetry_backend import otel_section, resolve_otel_config

        push = resolve_otel_config(otel_section(metrics_section))
        if push.push_active:
            check_section(push.endpoint, push.protocol, push.tls, "METRICS", "metrics.otel")

    ignored = ignored_settings()
    if ignored:
        raise ConfigError(f"the value of {', '.join(ignored)} can't be read, so it is ignored")


def _handle_config_check(service_app: ServiceApp, args: CommonArgs) -> None:
    """Handle the 'config-check' subcommand."""
    from typer import Exit

    try:
        # Same order as `run`, and for a second reason: this subcommand PRINTS
        # the resolved log level, so building the logger first would report the
        # hard-coded default rather than what the cascade yields.
        with hold_log():
            config = args.load_config(service_app.env_prefix, service_app.managed_source)
            plugins = _own_plugins(service_app)
            args.init_logger(config=config, otel_tracing=False, plugins=plugins)
        _run_check_config(service_app, config)
        _check_scalo_settings(service_app, args, config, plugins)

        print_success("configuration is valid")

        if not args.quiet:
            from scalo.config.config import config_files

            config_path = args.config or ", ".join(config_files(config)) or "(defaults)"
            print()
            # Key-value summary to stderr (matching scalo-rs format)
            _print_kv("service", service_app.name)
            _print_kv("config", config_path)
            _print_kv("log_level", args.effective_log_level(config))
            _print_kv("log_format", args.effective_log_format(config))
            _print_kv("metrics_addr", args.effective_metrics_addr(config))

    except CliError as exc:
        print_error(_scrubbed(f"configuration invalid: {exc}"))
        raise Exit(1) from exc
    except Exception as exc:
        print_error(_scrubbed(f"configuration invalid: {exc}"))
        raise Exit(1) from exc
    finally:
        # Not before the check, which would lose what was noted while scalo was imported.
        forget_ignored()


def _handle_plugins_check(service_app: ServiceApp, args: CommonArgs, name: str | None) -> None:
    """Handle the 'plugins check' subcommand: one line a check, then the verdict."""
    from typer import Exit

    from scalo.logger.scrub_resolver import Withheld
    from scalo.plugins import Plugins, check

    try:
        with hold_log():
            config = args.load_config(service_app.env_prefix, service_app.managed_source)
            plugins = _own_plugins(service_app) or Plugins()
            try:
                args.init_logger(config=config, otel_tracing=False, plugins=plugins)
            except LoggerError:
                # A scrubber that can't be built is a failed check, and the others still run.
                stand_ins = Plugins()
                for scrubber in plugins.scrubber:
                    stand_ins.register_scrubber(scrubber, Withheld)
                args.init_logger(config=config, otel_tracing=False, plugins=stand_ins)
        results = check.run(plugins, config, name, app_name=service_app.name)
    except Exception as exc:
        print_error(_scrubbed(f"nothing checked: {exc}"))
        raise Exit(1) from exc
    for result in results:
        print(result)
    failed = sum(result.failed for result in results)
    if failed:
        print_error(f"{failed} of {len(results)} checks failed")
        raise Exit(1)
    skipped = sum(result.outcome is check.Outcome.SKIPPED for result in results)
    print_success(f"{len(results) - skipped} checks passed, {skipped} skipped")


def _with_memory_profile(contract: Any, profile_path: str | None) -> Any:
    """Return ``contract`` with its ``memory`` block read from the profile at ``profile_path``.

    The profile file is the only source of the block, so a contract that sets
    ``memory`` itself is rejected, as scalo-rs rejects it.

    Raises:
        typer.Exit: With code 1, after printing why, when the contract sets
            ``memory`` or the file cannot be read as a profile.
    """
    from pydantic import ValidationError
    from typer import Exit

    from scalo.deployment import MemoryProfile

    if contract.memory is not None:
        print_error(
            f"{contract.app_name}: the contract sets `memory` in code, so no artefacts were written -- the figures "
            "come only from a `bench-memory` profile passed as --memory-profile"
        )
        raise Exit(1)
    if profile_path is None:
        return contract
    try:
        text = Path(profile_path).read_text(encoding="utf-8")
    except OSError as exc:
        print_error(_scrubbed(f"--memory-profile {profile_path}: {exc}"))
        raise Exit(1) from exc
    try:
        profile = MemoryProfile.model_validate_json(text)
    except ValidationError as exc:
        print_error(_scrubbed(f"--memory-profile {profile_path}: not a bench-memory profile: {exc}"))
        raise Exit(1) from exc
    return contract.model_copy(update={"memory": profile})


def _handle_generate_artefacts(service_app: ServiceApp, output_dir: str, memory_profile: str | None = None) -> None:
    """Handle the 'generate-artefacts' subcommand.

    Mirrors scalo-rs's ``generate_artefacts`` CLI command: writes
    ``deployment-contract.json``, ``container-manifest.json``,
    ``Dockerfile.runtime``, ``.dockerignore`` and, when the contract carries
    them, ``config-schema.*`` and ``capability-catalog.*`` into ``output_dir``
    based on the app's ``deployment_contract()`` return value. The profile at
    ``memory_profile`` becomes the contract's ``memory`` block, and one with
    no contract to carry it is rejected before anything is written.
    scalo-rs's ``metrics-manifest.json`` has no scalo-py counterpart.
    """
    from typer import Exit

    contract = service_app.deployment_contract()
    if contract is None and memory_profile is not None:
        print_error(f"--memory-profile {memory_profile}: the app builds no deployment contract to carry it")
        raise Exit(1)
    out = Path(output_dir)

    if contract is None:
        out.mkdir(parents=True, exist_ok=True)
        print_error(
            f"[warn] {type(service_app).__name__}.deployment_contract() returned None for "
            f"`{service_app.name}` -- no deployment artefacts emitted. Override the method "
            f"to emit deployment-contract.json, container-manifest.json, "
            f"Dockerfile.runtime and .dockerignore."
        )
        return

    try:
        from scalo.deployment import (
            generate_container_manifest,
            generate_dockerignore,
            generate_runtime_stage,
        )
    except Exception as exc:
        print_error("deployment subsystem unavailable -- install with: pip install 'scalo[deployment]'")
        raise Exit(1) from exc

    contract = _with_memory_profile(contract, memory_profile)
    out.mkdir(parents=True, exist_ok=True)
    (out / "deployment-contract.json").write_text(contract.to_json(), encoding="utf-8", newline="\n")
    (out / "container-manifest.json").write_text(generate_container_manifest(contract), encoding="utf-8", newline="\n")
    (out / "Dockerfile.runtime").write_text(generate_runtime_stage(contract), encoding="utf-8", newline="\n")
    (out / ".dockerignore").write_text(generate_dockerignore(contract), encoding="utf-8", newline="\n")

    written = ["deployment-contract.json", "container-manifest.json", "Dockerfile.runtime", ".dockerignore"]
    written += [path.name for path in _emit_config_artifacts(contract, out)]

    print_success(f"deployment artefacts written to {out}/")
    if not service_app._common_args.quiet:
        for filename in written:
            print(f"  {filename}", file=sys.stderr)


def _emit_config_artifacts(contract: Any, directory: str | Path) -> list[Path]:
    """Write the contract's config artefacts, turning a write failure into the CLI's exit 1.

    Raises:
        typer.Exit: With code 1, after printing why, when an artefact cannot be written.
    """
    from typer import Exit

    from scalo.deployment.emit import emit_config_artifacts
    from scalo.deployment.errors import DeploymentError

    try:
        return emit_config_artifacts(contract, directory)
    except DeploymentError as exc:
        print_error(_scrubbed(f"config artefacts failed: {exc}"))
        raise Exit(1) from exc


def _handle_config_schema(service_app: ServiceApp, directory: str) -> None:
    """Handle the 'config-schema' subcommand: emit only the reflectable config artefacts.

    Mirrors scalo-rs's ``config-schema`` command, and writes the same
    ``config-schema.*`` and ``capability-catalog.*`` files ``generate-artefacts``
    does, so a committed copy drift-checks the same whichever wrote it.
    """
    contract = service_app.deployment_contract()
    if contract is None:
        print_error(
            f"[warn] {type(service_app).__name__}.deployment_contract() returned None for "
            f"`{service_app.name}` -- no config artefacts"
        )
        return

    written = _emit_config_artifacts(contract, directory)
    if not written:
        print_error(
            f"[warn] `{service_app.name}`'s contract carries no config_schema or capabilities -- no config artefacts"
        )
        return
    print_success(f"config artefacts written to {directory}/")
    if not service_app._common_args.quiet:
        for path in written:
            print(f"  {path.name}", file=sys.stderr)


def _is_async_overridden(service_app: ServiceApp) -> bool:
    """Check if run_service_async is overridden from the base ServiceApp default."""
    # If the method's defining class is not ServiceApp, it's been overridden
    method = type(service_app).run_service_async
    return method is not ServiceApp.run_service_async


def _warn_on_unreachable_otlp_endpoint(backend: str) -> None:
    """Warn when a collector endpoint is set but the backend cannot use it.

    ``OTEL_EXPORTER_OTLP_ENDPOINT`` with a non-OTel backend is always a
    misconfiguration: the platform has handed the service somewhere to push and
    the service exports nothing. Silent until now -- the only symptom was a
    backend name in a log line and knowing what it meant.
    """
    if backend == "opentelemetry":
        return
    endpoint = (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    if not endpoint:
        return

    from scalo.logger import logger

    logger.warning(
        f"OTEL_EXPORTER_OTLP_ENDPOINT={endpoint} is set but the metrics backend is {backend!r}, "
        f"so nothing is pushed to it -- use the 'opentelemetry' backend (it also serves /metrics) "
        f"or unset the endpoint"
    )


def _named_config_file(path: str) -> str:
    """Make ``--config`` absolute against the working directory and refuse a file that cannot be read.

    ``get_config`` skips a missing file and reads a relative one from the mount
    config directory, so without this a mistyped or unmounted ``--config`` starts
    the service on defaults. A symlink is kept, not resolved, so a reload reads
    what a ConfigMap's ``..data`` swap puts behind it.

    Raises:
        ConfigError: If the path is not a readable file.
    """
    resolved = Path(path).expanduser().absolute()
    if not resolved.is_file():
        raise ConfigError(f"config file not found: {resolved}")
    try:
        with resolved.open("rb"):
            pass
    except OSError as exc:
        raise ConfigError(f"config file not readable: {resolved}: {exc.strerror or exc}") from exc
    return str(resolved)


@functools.cache
def _stderr_scrubber() -> Callable[[str], str]:
    """The default log scrubber, for messages printed to stderr outside the logger."""
    from scalo.logger.scrub import build_scrubber

    return build_scrubber().scrub


def _scrubbed(message: str) -> str:
    """``message`` through the default scrubber then the app's own, or a placeholder when either fails."""
    try:
        from scalo.logger.logger import scrub_as_logged

        return scrub_as_logged(_stderr_scrubber()(message))
    except Exception as exc:
        return f"(message withheld: the scrubber failed with {type(exc).__name__})"


def _logger_section(config: Any | None) -> Any:
    """Return the ``logger`` section, with the ``logging`` section it replaces beneath it."""
    from scalo._aliases import renamed_section

    return renamed_section(_config_section(config, "logger"), _config_section(config, "logging"), "logger", "logging")


def _config_section(config: Any | None, name: str) -> dict[str, Any]:
    """Read one top-level section out of a loaded settings object.

    Returns an empty dict for every failure mode -- no config loaded yet, the
    section absent, or a settings object whose ``get`` raises. Callers are
    resolving a default, so a missing section and an unreadable one mean the
    same thing to them.
    """
    if config is None:
        return {}
    try:
        section = config.get(name, {})
    except Exception:
        return {}
    if isinstance(section, dict):
        return section
    # Dynaconf hands back a DynaBox for nested sections; it is dict-like but
    # not a dict subclass on every version, so convert rather than assume.
    try:
        return dict(section)
    except TypeError, ValueError:
        return {}


def _metrics_section(config: Any | None) -> dict[str, Any]:
    """Return the ``metrics`` section with its keys in lowercase.

    A plain dict loses Dynaconf's case-insensitive lookup, and an env-set key arrives upper-cased.
    """
    return {str(key).lower(): value for key, value in _config_section(config, "metrics").items()}


def _print_kv(key: str, value: str) -> None:
    """Print a key-value pair in scalo-rs format."""
    print(f"  {key:<16} {value}", file=sys.stderr)
