# CLI

Typer-based CLI framework with two entry points:

- `ServiceApp`, the service framework. Subclass it and get `run`, `version`, `config-check`, `config-schema` and `generate-artefacts` subcommands, plus standard flags wired into the config cascade, logger setup and metrics auto-init.
- Raw Typer, for one-off tools and utilities. The `scalo.cli` module re-exports `Typer`, `Argument`, `Option` plus a library of pre-built standard options and output helpers.

Use `ServiceApp` for long-running services and raw Typer for everything else. Both ship in the base package, where Typer is a core dependency.

```python
from scalo.cli import (
    Typer, Argument, Option,
    ServiceApp, VersionInfo,
)
```

## Quick start

```python
from scalo.cli import ServiceApp, VersionInfo

class MyService(ServiceApp):
    name = "my-service"
    env_prefix = "MY_SVC"

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "1.0.0")

    def run_service(self, config) -> None:
        # config is the loaded Dynaconf settings object
        ...

if __name__ == "__main__":
    MyService().cli()
```

That gives you:

```bash
my-service run                  # start the service
my-service version              # print version
my-service config-check         # validate config and exit
my-service config-schema        # write the config schema and capability catalogue
my-service generate-artefacts   # write the contract JSON + runtime Dockerfile
my-service plugins check        # check your own secrets providers, once the app overrides plugins()
my-service --help               # also what my-service prints with no subcommand
```

A raw Typer tool:

```python
from pathlib import Path
from scalo.cli import Typer, Argument, Option

app = Typer(help="My tool")

@app.command()
def process(
    file: Path = Argument(..., help="Input file"),
    verbose: bool = Option(False, "--verbose", "-v"),
):
    """Process a file."""
    ...

if __name__ == "__main__":
    app()
```

## `ServiceApp`

`ServiceApp` is an abstract base class. Subclasses provide `name`, `env_prefix`, `version_info()`, and `run_service()`, overriding `run_service_async()` as well for an async service. On `run` the framework loads configuration through the 7-layer cascade with the app's `env_prefix`, initialises the logger from `--log-level`, `--log-format`, `--verbose` and the cascade, runs the `check_config()` hook, creates the metrics manager with `AppMetrics` and `ResourceMetrics` when `scalo[metrics]` is installed, binds the observability port on `--metrics-addr`, marks the health manager started and ready, and calls `run_service_async` if the subclass overrode it, else `run_service`. A service that must not take traffic until `run_service` has bound its listeners sets `manual_readiness = True` and calls `self.health().set_ready()` itself.

```python
class MyService(ServiceApp):
    name = "my-service"
    env_prefix = "MY_SVC"

    def version_info(self):
        return VersionInfo(self.name, "1.0.0", commit="abc123")

    def run_service(self, config):       # sync -- config is Dynaconf settings
        ...
    # async def run_service_async(self, config): ...   # async alternative
```

Each subcommand and what it does:

- `run` -- Load config, initialise the logger and metrics, then call `run_service` / `run_service_async`
- `version` -- Print the `VersionInfo` and exit
- `config-check` -- Load the cascade, run `check_config()`, read scalo's logger, tracing, metrics and version check settings, print a key-value summary to stderr, exit. A value scalo can't read, such as `otel_tracing.sample_ratio: lots`, exits 1 and names the setting. `run` logs a warning for a logger, tracing or metrics value and starts on the value the warning gives. The version check warns when the app calls it
- `generate-artefacts` -- Write `deployment-contract.json`, `container-manifest.json`, `Dockerfile.runtime` and `.dockerignore`, and `config-schema.*` and `capability-catalog.*` when the contract carries them, to `--output-dir` / `-o` (default `docs/`, as scalo-rs). Needs `ServiceApp.deployment_contract()` overridden. `--memory-profile <file>` puts a `bench-memory` profile in the contract as its `memory` block. scalo-rs's `metrics-manifest.json` has no scalo-py counterpart
- `config-schema` -- Write only `config-schema.{json,yaml}` and `capability-catalog.{json,yaml}`, the same bytes `generate-artefacts` writes, to `--dir` (default `docs/`)

Standard flags on `run`. `config-check` takes the same set without `--log-format`:

| Flag | Env var | Default |
| --- | --- | --- |
| `--config`, `-c` | `<PREFIX>_CONFIG`, else `CLI_CONFIG` | - |
| `--log-level`, `-l` | `LOG_LEVEL` | config, else `info` |
| `--log-format` | `LOG_FORMAT` | config, else `auto` |
| `--metrics-addr` | `METRICS_ADDR` | `metrics.address`, else `0.0.0.0:9090` |
| `--verbose`, `-v` | - | `False` |
| `--quiet`, `-q` | - | `False` |

What each flag does:

- `--config`, `-c` is the path to the config file, read as the whole config in place of the standard locations and `.env`. A relative path is read from the working directory, and a missing or unreadable file stops `run` and `config-check` with exit 1.
- `--log-level`, `-l` sets the log level.
- `--log-format` is `json`, `text` (aliases `console`, `pretty`, `human`) or `auto` (JSON when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, text in CI, text on a TTY, JSON otherwise). See [logging.md](../core-pillars/logging.md#format-selection).
- `--metrics-addr` is the bind address for `/metrics`, `/livez` and `/readyz`. An IPv6 literal goes in brackets, and `[::]:9090` answers IPv4 as well where the kernel allows dual-stack.
- `--verbose`, `-v` forces `DEBUG`.
- `--quiet`, `-q` suppresses non-error output.

An uncaught error in `run_service` or a thread is logged with its traceback, scrubbed. The first also exits with code 1. A `CliError` or `ServiceError` exits the same way and prints as its message alone.

On `run`, `--verbose` and `--quiet` are mutually exclusive, and passing both exits with code 1. `config-check` takes both, and `--verbose` wins.

## Extending `ServiceApp`

Override `register_commands` to add more:

```python
def register_commands(self, app):
    @app.command()
    def migrate(target: str = "latest"):
        """Run database migrations."""
        ...
```

Custom commands sit alongside `run`, `version`, etc. on the same Typer
app.

Override `deployment_contract()` to return a
`scalo.deployment.DeploymentContract`. `my-service
generate-artefacts` then writes `deployment-contract.json`,
`container-manifest.json`, `Dockerfile.runtime` and `.dockerignore`, and
the contract's config artefacts, into `docs/` (`-o` picks another).
Needs `scalo[deployment]`. The
default `None` return prints a warning and emits nothing -- services
that don't ship as containers can leave it unset.

A chart assembler turns `deployment-contract.json` into a thin chart on
the scalo-service library chart, which renders the Kubernetes objects.
See [../deployment/artefacts.md](../deployment/artefacts.md#kubernetes-objects).

## Raw Typer helpers

The `cli` package re-exports Typer plus a small library of utilities:

```python
from scalo.cli import Typer, Argument, Option
from scalo.cli.options import VERBOSE_OPTION, CONFIG_OPTION, DRY_RUN_OPTION
from scalo.cli.output import (
    print_success, print_error, print_warning, print_info,
    print_table, print_json,
)
from scalo.cli.version import version_option
```

Pre-configured `Option(...)` values for any command signature:

| Name | Flag | Type | Env var |
| --- | --- | --- | --- |
| `VERBOSE_OPTION` | `--verbose`, `-v` | `bool` | `CLI_VERBOSE` |
| `QUIET_OPTION` | `--quiet`, `-q` | `bool` | `CLI_QUIET` |
| `DEBUG_OPTION` | `--debug`, `-d` | `bool` | `CLI_DEBUG` |
| `LOG_LEVEL_OPTION` | `--log-level`, `-l` | `str \| None` | `LOG_LEVEL` |
| `LOG_FILE_OPTION` | `--log-file` | `str \| None` | `LOG_FILE` |
| `CONFIG_OPTION` | `--config`, `-c` | `str \| None` | `CLI_CONFIG` |
| `ENV_OPTION` | `--env`, `-e` | `str \| None` | `ENVIRONMENT` |
| `DRY_RUN_OPTION` | `--dry-run` | `bool` | `CLI_DRY_RUN` |
| `FORCE_OPTION` | `--force`, `-f` | `bool` | `CLI_FORCE` |
| `YES_OPTION` | `--yes`, `-y` | `bool` | `CLI_YES` |
| `OUTPUT_OPTION` | `--output`, `-o` | `str` (`"table"`) | `CLI_OUTPUT_FORMAT` |

`CONFIG_OPTION` is typed `str | None` (not `Path`), so convert it at the call site if you need a `Path`. `LOG_LEVEL_OPTION` and `ENV_OPTION` give `None` when neither the flag nor its variable is set. Read the value from config then.

```python
@app.command()
def deploy(verbose: bool = VERBOSE_OPTION,
           config: str | None = CONFIG_OPTION,
           dry_run: bool = DRY_RUN_OPTION):
    cfg_path = Path(config) if config else None
```

`path_option(...)` and `enum_option(...)` helpers build options with
per-call validation (e.g. `exists=True`, `dir_okay=False`, enum
choices).

```python
from scalo.cli.output import (
    print_success, print_error, print_warning, print_info,
    print_table, print_json,
)

print_success("Deployment complete")
print_error("DB unreachable")
print_warning("Skipping signed-image check (dev mode)")
print_info("Processing 100 records")

print_table([{"name": "a", "status": "ok"}, {"name": "b", "status": "fail"}],
            title="Workers")

print_json({"host": "localhost", "port": 5432})
```

Built on `rich` (a Typer dependency), with plain-text output when it is missing. Colour follows rich's terminal detection.

```python
from scalo.cli.version import version_option

@app.callback()
def main(
    version: bool = version_option("myapp", app_name="My Application"),
):
    """My App"""
    ...
```

Adds `--version` (and `-V`) to the root command, reading the installed package's version.

## Testing and installing

Typer ships `CliRunner` from Click:

```python
from typer.testing import CliRunner
from my_tool import app

result = CliRunner().invoke(app, ["process", "input.txt", "--verbose"])
assert result.exit_code == 0
```

For `ServiceApp`, invoke `MyService().cli(["version"])`, passing `args` in place of `sys.argv`. Typer's standalone mode ends the call with `SystemExit`, so wrap it in `pytest.raises(SystemExit)`.

```toml
[project.scripts]
my-service = "my_package.cli:main"   # ServiceApp: def main(): MyService().cli()
my-tool    = "my_package.cli:app"    # raw Typer
```

A console script is called with no arguments, so a `ServiceApp` needs a module-level function that builds the instance. `pip install` (or `uv tool install`) puts the command on the user's PATH. The CLI that `scalo.cli.openapi` generates from an OpenAPI spec is in [cli-openapi.md](cli-openapi.md).

## When to reach for which

Each thing you can build and when to use it:

- Long-running service (Kafka consumer, FastAPI, scheduled worker) -- `ServiceApp`
- Operator tool / data-pipeline runner / one-off CLI -- Raw Typer + standard options
- CLI for a service that publishes an OpenAPI spec -- `scalo.cli.openapi.SpecCli`
- Quick script bound to one function -- Raw `app.command()`
- Custom subcommands on top of `ServiceApp` defaults -- `register_commands`
