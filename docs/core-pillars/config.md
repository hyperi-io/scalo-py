# Config

Seven-layer configuration cascade backed by Dynaconf. Import `settings` and read it like a dict: a value resolves through env vars, `.env`, per-environment YAML, base YAML, defaults YAML, and the fallback in your code, in that order. Your CLI flags sit above all of them, because the code that reads a flag decides it before it asks `settings`.

## The cascade

The seven layers, in order, with the source of each and when it wins:

| # | Layer | Source | When it wins |
| --- | --- | --- | --- |
| 1 | CLI args | Your flag, read before `settings` | One-shot runtime override |
| 2 | Env vars | `MYAPP_DATABASE__HOST=...` | Deployment-injected |
| 3 | `.env` file | `./.env` (or `~/.env` + `./.env` with `DOTENV_CASCADE=true`) | Local dev secrets, gitignored |
| 4 | `settings.{env}.yaml` | Per-environment overlay (e.g. `settings.production.yaml`) | Environment-specific |
| 5 | `settings.yaml` | Project base | Team defaults |
| 6 | `defaults.yaml` | Safe fallback | Local dev |
| 7 | Hard-coded | `settings.get("k", "default")` | Last resort |

Nothing maps a CLI flag into `settings`. `ServiceApp` applies three: `--log-level` and `--log-format` outrank `logger.level` and `logger.format`, and `--config` names the file that is the whole config (see [A named config file](#a-named-config-file)).

A key resolves from the first layer that sets it, and a reload re-reads every layer but `.env`.

An app that names a Group Policy or MDM store gets one more layer, between `.env` and `settings.{env}.yaml`. See [managed-config.md](managed-config.md).

```mermaid
flowchart TB
    accTitle: L4 Detail -- Config cascade
    accDescr: A key is looked up in your CLI flag, then env vars, then the .env file, then settings.env.yaml, settings.yaml and defaults.yaml, and last the fallback passed to get. The first layer that sets the key wins.

    subgraph s1["1 Process"]
        direction LR
        flag["1 CLI flag"] --> env["2 Env vars"] --> dotenv["3 .env file"]
    end
    subgraph s2["2 Files and code"]
        direction LR
        envyaml["4 settings.{env}.yaml"] --> baseyaml["5 settings.yaml"] --> defaults["6 defaults.yaml"] --> code["7 .get() fallback"]
    end
    s1 --> s2

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef group fill:none,stroke:#64748B,stroke-width:1px,stroke-dasharray:2 4
    class s1,s2 group
```

*Figure 1. L4 Detail -- Config cascade. Read each stage left to right, then down.* Up: [scalo docs](../README.md).

A reload does not re-read `.env`, whose values went into `os.environ` when it loaded.

### When `.env` loads

Importing scalo reads no `.env` and never writes `os.environ`. Layer 3 loads when the app asks: `get_config()` (default `load_dotenv=True`) or `ServiceApp.cli()`, which loads before parsing so `LOG_LEVEL`, `LOG_FORMAT` and `METRICS_ADDR` see it. A `ServiceApp` that names its config file does not load `.env`.

Loaded values go into `os.environ` beneath every variable exported before it, and `settings` reloads if something read it first. An app that reads `settings` alone calls `get_config()` once at startup. `get_config(load_dotenv=False)` skips the layer.

## Read it like a dict

```python
from scalo.config import settings

# Attribute access, dot-separated keys.
brokers = settings.kafka.brokers
batch_size = settings.processor.batch_size

# Dict-style with fallback (recommended for optional keys).
host = settings.get("database.host", "localhost")
timeout = settings.get("api.timeout", 30)
```

An env key names a nested path with a double underscore between levels. A single underscore stays part of the key, so with the prefix `MYAPP`, `MYAPP_DATABASE_HOST` sets the top-level key `database_host`, not `database.host`:

| Config path | Env key |
| --- | --- |
| `database.host` | `MYAPP_DATABASE__HOST` |
| `cache.disk.enabled` | `MYAPP_CACHE__DISK__ENABLED` |
| `kafka.brokers` | `MYAPP_KAFKA__BROKERS` |

An env value is typed as scalo-rs types it: `true` and `false`, whole numbers, numbers with a dot, `[a, b]` lists, `{a=b}` tables and `"quoted"` strings are typed, and `True`, `yes`, `1e3`, `0x1F`, `inf` and dates stay text. A value starting `@` is a Dynaconf token (`@int 5` reads as `5`), which scalo-py alone reads: scalo-rs keeps the text. [env_typing_parity.json](../../tests/fixtures/env_typing_parity.json) is the full table, and both libraries run it. [env_layer_parity.json](../../tests/fixtures/env_layer_parity.json) lists which vars reach the cascade. A flag scalo reads itself takes `true`/`false`, `1`/`0`, `yes`/`no` and `on`/`off` in any case, and refuses anything else.

The prefix is fixed when the settings object is built. The module-level `settings`, and `get_config()` called without `env_prefix`, take it from the `ENV_PREFIX` env var as it stood at import, else no prefix.

With no prefix no env var reaches the cascade, as in scalo-rs, and `get_config()` logs one warning unless an `env_map` names the vars to read. `get_config(env_prefix="MYAPP")` takes it per call.

`ServiceApp` does that with its `env_prefix` class attribute, then adopts the result as the module-level `settings` with `adopt_config()`. The `config` it hands `run_service` is therefore `settings`, prefixed and carrying the `--config` file, and so is everything that reads `settings` directly: the version check, span export, the expression profile and the Kafka health thresholds. Env keys exported bare, or under another prefix, stop reaching them. scalo hard-codes no brand.

A double underscore after the prefix reads the same, so `MYAPP__DATABASE__HOST` sets `database.host`, as scalo-rs reads it and as the contract's secret env vars are spelt. Four `get_config()` options cover an app whose env names were chosen before it moved onto the cascade:

- `env_map={"MYAPP_HUNTS_DIR": "hunts.hunt_dir"}` -- Reads each named var into its dotted key, whatever the prefix. The prefix rule skips a mapped name
- `env_raw=True` -- Keeps every env value as the text the env holds, so `2.2` stays `"2.2"` and `@int 5` stays `"@int 5"` for the app's model to convert. By default values are typed as the env-key section above says
- `env_empty_as_unset=False` -- Sets the key to `""` for a var set to `""`. By default the var is skipped and the layers beneath decide the key, as in scalo-rs
- `env_empty_as_set=["MYAPP_DATABASE__PASSWORD"]` -- Sets the key to `""` for the named vars alone, while every other empty var is skipped

The module-level `settings` has none of these until a `ServiceApp` or `adopt_config()` replaces its content with a `get_config()` result. The flat Kafka lookup `config_from_env()` reads an empty var by the adopted config's two `env_empty_*` options.

`load_typed(Model, **get_config_kwargs)` reads the same cascade into a pydantic model, as scalo-rs's `load_typed` does. The model's defaults sit beneath the cascade, and a value that doesn't fit the model raises `ValidationError`, which names the field and never the value, so `extra="forbid"` catches a misspelt key. An all-caps key, as an env var writes it, matches the lowercase field.

```python
from scalo.config import load_typed

settings = load_typed(Settings, env_prefix="MYAPP", additional_files=["/config/app.yaml"])
```

A var whose value isn't UTF-8 reads as unset, as in scalo-rs, with one warning naming it and never its value. The same holds for scalo's control vars, `<PREFIX>_CONFIG` and `CLI_CONFIG`, and an `env:` secret.

## Multi-file discovery

For each YAML layer (`defaults`, `settings`, `settings.{env}`), scalo-py searches these directories in order:

1. `./` -- current directory
2. `./config/` -- project config subdir
3. `/config/` -- container ConfigMap mount
4. `$XDG_CONFIG_HOME/{app_name}/`, else `~/.config/{app_name}/` on every OS -- user config, only when the app name is not the `"app"` fallback. A relative `XDG_CONFIG_HOME` is ignored
5. the `config_dir` that `get_mount_config()` resolves (see [Container-aware paths](#container-aware-paths)), when it is not in the list yet. Run from a source checkout it is `<repo>/src/config` instead

Both `.yaml` and `.yml` are read, `.yaml` first, so a `.yml` in the same directory wins a tie. Every file found is loaded, later overriding earlier, and a `<name>.local.<ext>` beside any of them is read after all of them, as Dynaconf reads its own settings files.

A `.toml` file reads as TOML and a `.json` file as JSON. Any other name reads as YAML, by YAML 1.2 rules: `yes` and `on` are text, a duplicate key or a second document fails the load. YAML values are read as written, except Dynaconf's `@` tokens (`@int 5` reads back as `5`). `${POSTGRES_HOST:-localhost}` arrives as that literal string, so override a file value from the environment with its env key (layer 2) instead.

App name resolves from the bare `APP_NAME` env var (the K8s/Docker convention), then the prefix-aware `<PREFIX>_APP_NAME`, then the program name, then `"app"`. The program name is the top-level package for `python -m pkg[.mod]`, else the stem of the script or console entry point, with underscores turned into hyphens. `python -c`, `python -`, an empty `argv[0]`, `__main__`, `pytest` and `python` give no name. Nothing is imported to guess one, so set `APP_NAME` wherever the name matters.

App environment resolves from `APP_ENV`, `ENVIRONMENT`, `ENV`, then the `app_env` key of the module-level `settings` (`<PREFIX>_APP_ENV` or `app_env:` in a settings file), then `"development"` with one warning that production-only refusals are off. Each candidate is trimmed, and a blank value is treated as unset. scalo-rs resolves it in the same order, with the app's own `ConfigOptions::app_env` default before `"development"`, which scalo-py has no setting for.

The three variables alone pick the `settings.{env}.yaml` files, where scalo-rs also reads the `app_env` key of the layers beneath. `get_config()` finds the files after it loads `.env`, so an `APP_ENV` set in `.env` picks its `settings.{env}.yaml`. The module-level `settings` found its files at import, before any `.env` loaded, and keeps them until a `ServiceApp` or `adopt_config()` replaces its content.

scalo-rs searches the first four locations, with its user directory from `dirs::config_dir()` (`~/Library/Application Support` on macOS, `%APPDATA%` on Windows) and its app name from `APP_NAME` alone. It reads only the `.yaml` where both exist, and no `.local.` sibling.

### A named config file

A file a `ServiceApp` names with `--config`, else `<PREFIX>_CONFIG`, else `CLI_CONFIG`, is the whole config, as in scalo-rs. None of the five locations is searched, no `settings.{env}.yaml` or `.local.` sibling is read, and `.env` is off. `cli()` decides whether a file is named from the command line and the process environment, before it would load `.env`, so a `<PREFIX>_CONFIG` or `CLI_CONFIG` in `.env` names nothing. No later `get_config()` in the process loads `.env` unless it passes `dotenv_files`. Env vars and the managed store still apply above the file. `get_config(additional_files=[path], merge_existing=False)` reads the file the same way, and leaves `.env` to its `load_dotenv`.

A `LOG_LEVEL`, `LOG_FORMAT` or `METRICS_ADDR` in `.env` does not count either. The `--log-level`, `--log-format` and `--metrics-addr` flags, and those variables in the process environment, still outrank the file.

## How layers merge

Every layer merges into the ones beneath it the same way, in `get_config()` and the module-level `settings` alike. A mapping merges into the mapping beneath it key by key, names matching in ASCII case only, as scalo-rs matches them. Any other value replaces the one beneath it, a list included, as scalo-rs merges. The env prefix in the table is `MYAPP`:

| Result | `defaults.yaml` | `settings.yaml` | Env |
| --- | --- | --- | --- |
| `["d"]` | `brokers: [a, b]` | `brokers: [c]` | `MYAPP_BROKERS='["d"]'` |
| `{host: h, port: 2}` | `db: {host: h, port: 1}` | `db: {port: 2}` | - |
| `{host: h, port: 3}` | `db: {host: h, port: 1}` | - | `MYAPP_DB='{port=3}'` |

An env value can still append with Dynaconf's `@merge` token, so `MYAPP_BROKERS='@merge ["d"]'` over the first row's files gives `["c", "d"]`. A file list appends with Dynaconf's mark as an entry: `brokers: [dynaconf_merge, c]` over `[a, b]` gives `[a, b, c]`, and `dynaconf_merge_unique` leaves out an entry the list already holds. A mapping with `dynaconf_merge: false` replaces the one beneath it. A name with a dot or a double underscore at the top of a file nests, so `db.port: 2` and `db__port: 2` both set `db.port`.

Dynaconf upper-cases every top-level name, and Python's upper-casing reaches past ASCII: a German sharp s becomes `SS`. So `STRASSE` and the same word spelled with a sharp s are one key in scalo-py, where scalo-rs keeps them apart. The later one wins, and the cascade logs one warning naming both.

## Hot-reload

`ConfigReloader` reloads when a watched config file changes and on SIGHUP (on by default), the triggers scalo-rs's `ConfigReloader` uses:

```python
from scalo.config import ConfigReloader, ReloaderConfig

def on_reload(settings):
    logger.info("config reloaded", brokers=settings.kafka.brokers)

reloader = ConfigReloader(
    ReloaderConfig(poll_interval=30.0, enable_sighup=True),
    on_reload=on_reload,
    validate_fn=lambda s: s.kafka.brokers,    # reject empty brokers
)
await reloader.start()
# ... app runs ...
await reloader.stop()
```

Each reload loads the cascade into a copy of the settings, and `validate_fn` checks the copy. Only a copy that loads and validates replaces the live `settings`, so a reload that fails to load, fails validation or raises in `validate_fn` leaves the last good config in place. `on_reload` then receives the live `settings`. An `on_reload` that raises counts as a failed reload, though the new config is live by then. The reloader reloads the module-level `settings` only, never an object `get_config()` returned. A `ServiceApp`'s `config` is that `settings`, so a reload reaches it.

`reload_count_success` and `reload_count_error` are counters you can feed into [AppMetrics.record_config_reload](metrics.md#built-in-metric-groups). The reloader does not do it for you -- it imports nothing from `metrics` or `health`, so read the properties and record them from your code.

Every `poll_interval` seconds (5 by default) it looks at each file in `config_paths`, by default the files the live `settings` were loaded from. A file that appeared, vanished, was replaced by another file, or had its mtime moved either way triggers one reload. A file is watched by the path it was found or named by, and a symlink there is followed on every look, so a Kubernetes ConfigMap's `..data` swap reloads the new files.

A poll that finds nothing changed reloads nothing, so `on_reload` and `reload_count_success` move only on a real reload. Reloads are at least `debounce` seconds apart (0.5 by default), and a trigger inside the window reloads once it ends. `periodic_interval` adds a reload on a timer whether or not anything changed, and is off by default.

A reload that fails, to parse or to validate, keeps the last good config and leaves the change pending. The poll retries it after twice `poll_interval`, doubling each time up to a minute, and at once when the files change again.

SIGHUP is registered whenever `enable_sighup` is set, independently of `poll_interval`, so "reload on SIGHUP, never poll" works. It is a no-op on Windows and off the main thread.

## Cross-cutting envs

These bypass the cascade and change scalo-py's behaviour. Most are read as `<PREFIX>_<NAME>` when a prefix is set and bare otherwise. The prefix a knob sees is the one active when it is read: `AUTO_DETECT` and the prefixed `APP_NAME` are read at import, so `ENV_PREFIX` alone reaches them, and the rest are read later and see `ServiceApp`'s prefix as well.

| Var | Effect | Default |
| --- | --- | --- |
| `APP_NAME` | Service name (used in paths) | program name, else `app` |
| `ENV_PREFIX` | Env var prefix for everything else. Always bare | bare (no prefix) |
| `DEBUG` | Verbose config-loading debug logs | unset |
| `DOTENV_CASCADE` | Add `~/.env` beneath `./.env` when the `.env` layer loads | `false` |
| `AUTO_DETECT` | Auto-detect container/runtime environment | `true` |
| `CONTAINER_BASE_PATH` | Base of the container paths | `/app` |
| `METRIC_PREFIX` | Prefix on scalo's built-in metrics | bare (no prefix) |
| `METRICS_BACKEND` | `opentelemetry`, `prometheus` or a registered [plug-in's](../api/plugins.md) name | `opentelemetry` |

`APP_NAME` is read bare first, then prefixed. `CONTAINER_BASE_PATH` is always bare, and the container paths are the ones `get_runtime_paths()` returns.

The CLI's flag envs are read bare whatever the prefix, the same names scalo-rs reads: `LOG_LEVEL` (`--log-level`), `LOG_FORMAT` (`--log-format`) and `METRICS_ADDR` (`--metrics-addr`). With `ENV_PREFIX=MYAPP`, `MYAPP_LOG_LEVEL` does nothing. Below the flag, the level comes from the cascade key `logger.level` and the address from `metrics.address`. The config file is `--config`, else `<PREFIX>_CONFIG` as scalo-rs reads it, else `CLI_CONFIG`.

## Container-aware paths

`get_mount_config()` returns a `MountConfig` dataclass with paths that follow the detected environment.

```python
from scalo.config import get_mount_config

mounts = get_mount_config()
config_file = mounts.config_dir / "app.yaml"
data_file = mounts.data_dir / "state.db"
```

The defaults below apply when nothing better exists. In a container, the first existing directory from the field's list in `detect_standard_mounts()` wins over the default, so an image with `/var/log` gets `logs_dir=/var/log` and the system temp dir always wins `temp_dir`.

| Mount | K8s, Helm | K8s, other | Docker / container | Local |
| --- | --- | --- | --- | --- |
| `config_dir` | `/config` | `/app/config` | `/app/config` | `~/.config/{app}` |
| `secrets_dir` | `/secrets` | `/app/secrets` | `/run/secrets` | `~/.{app}/secrets` |
| `data_dir` | `/data` | `/app/data` | `/app/data` | `~/.local/share/{app}` |
| `logs_dir` | `/logs` | `/app/logs` | `/app/logs` | `~/.local/share/{app}/logs` |
| `temp_dir` | `/tmp` | `/tmp` | `/tmp/{app}` | `/tmp/{app}` |
| `cache_dir` | detected, else none | detected, else none | `/app/cache` | `~/.cache/{app}` |
| `run_dir` | detected, else none | detected, else none | `/run/{app}` | `/run/user/{uid}/{app}` |

Helm means `HELM_RELEASE_NAME` is set, two of `/config`, `/secrets` and `/data` exist, or `/etc/podinfo/labels` has `app.kubernetes.io/managed-by=Helm`. The layout is computed once, at import, and no directory is created, so create the ones you write to.

The environment is a container only on container evidence: a K8s service-account directory, `KUBERNETES_SERVICE_HOST`, `/.dockerenv`, a container cgroup in `/proc/1/cgroup` or `/proc/self/cgroup`, an overlay root mount built by docker, containerd or kubelet, or the `container`, `DOCKER_CONTAINER` or `ECS_CONTAINER_METADATA_URI` env var. A host directory such as `/cache` or `/data`, and the container mounts a docker host lists in its mountinfo, do not make the host a container. `AUTO_DETECT=false` skips detection and uses a fixed layout: `/app/config`, `/app/secrets`, `/app/data`, `/app/logs` and the system temp dir. See [runtime/runtime-context.md](../runtime/runtime-context.md) for the checks in order.

## Sensitive masking

scalo has no `/config` endpoint, and `config-check` prints the service name, the config files it read, the log level and format, and the metrics address.

The config accessors return values as set, unmasked: `settings.database.password` is the password, and `get_container_config()` and `get_standard_env_vars()` include `POSTGRES_PASSWORD`, `MYSQL_PASSWORD`, `MONGO_PASSWORD` and `CLICKHOUSE_PASSWORD` when the environment sets them.

The logger masks a value by its key, at any depth: `logger.info("loaded", database=settings.database)` logs `database.password` as `[CREDENTIAL_FIELD_REDACTED]`, and `get_container_config()` logged the same way loses its passwords. Code that prints config or serves it checks each key with `scalo.logger.filters.is_credential_name(name, parent)`, the rule the logger uses, and masks a URL password in a value with `grippo.mask_url_userinfo`. See [scrubbing-layers.md](scrubbing-layers.md#layer-2-field-name-regex).
