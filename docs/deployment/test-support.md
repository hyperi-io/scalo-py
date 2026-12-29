# Test support

`scalo.deployment.test_support` -- reusable helpers for the deployment-contract e2e suite. Beyond the standard library it imports `pytest`, and the Kafka fixtures import `confluent-kafka`. Consumers import these into their `tests/e2e/` modules, and the template lives at `tests/e2e/test_contract_artefacts.py`.

```python
from scalo.deployment.test_support import (
    SKIP_PREFIX,
    docker_available, docker_unreachable_reason, buildx_available, helm_available,
    kubeconform_available, kind_available, kubectl_available,
    docker_build_cmd, docker_env,
    tier_b_enabled,
    skip,
    docker_empty_creds_json,
    wait_until,
    KindClusterGuard, ensure_kind_cluster,
)
```

scalo-rs's `scalo::deployment::test_support` writes the same `HYPERCI-SKIP[contract-e2e][<tier>]:` skip line.

## Shared test services

One ClickHouse, Kafka and OpenBao per pytest run, shared by every xdist worker, the way scalo-rs's `deployment::test_support::shared_service` does it for nextest. Load the plugin from the root `conftest.py` and name the repo for container names and labels:

```python
# conftest.py
pytest_plugins = ["scalo.deployment.test_support.pytest_plugin"]
```

```toml
# pyproject.toml
[tool.pytest.ini_options]
shared_service_repo = "my-app"
```

| Fixture | Scope |
| --- | --- |
| `shared_clickhouse` | session |
| `clickhouse_database` | test |
| `shared_kafka` | session |
| `kafka_topics` | test |
| `kafka_group` | test |
| `shared_openbao` | session |

What each fixture gives:

- `shared_clickhouse` gives `ClickHouseService`: host, ports, user, password, cluster, and `execute(sql, params)` over HTTP.
- `clickhouse_database` gives a `Replicated` database for the test alone, made `ON CLUSTER` and dropped after.
- `shared_kafka` gives `KafkaService`: bootstrap and the librdkafka `client_config`.
- `kafka_topics` gives `make(label, partitions=3)` creating run-prefixed topics, deleted after.
- `kafka_group` gives `kafka_group(label)` naming a run-prefixed consumer group, under the grant a pet broker enforces.
- `shared_openbao` gives `OpenBaoService`: address and root token.

- The controller names the run, the first worker to ask starts each container under a lock in `<rootdir>/.tmp/shared-services/<run>/`, and the rest join it. The controller removes them at the end, and a watcher removes each one if the controller dies first.
- Ports bind 127.0.0.1 on the daemon host, and a start whose port another process took first is tried again, on a new port unless the spec pins one. An `ssh://` daemon gets an `ssh -L` tunnel per port, and a remote `tcp://` daemon needs `HYPERI_TEST_DOCKER_BIND`.
- The ClickHouse password and the OpenBao token are generated per run and never logged.
- Containers have `io.hyperi.test.*` owner labels, and each create removes the suite's containers whose owner has gone.
- ClickHouse and Kafka use the always-present pet named by `HYPERI_TEST_*` settings (the environment, then `.env`, then the file `HYPERI_TEST_ENV_FILE` names) when a quick probe answers, never in CI or under the full tier. A Kafka pet's groups take `HYPERI_TEST_KAFKA_GROUP_PREFIX`, else its topic prefix.
- Without Docker a test skips on a developer's machine, and fails in CI or under `HYPERCI_TEST_TIER=full`. `unavailable(reason)` applies the same rule to a test's prerequisites.
- Shared services need POSIX, because process identity reads `/proc` or `ps` and locking uses `fcntl`.

A service the plugin does not cover takes a `ServiceSpec` (image, ports, env, `secret_env`, files, readiness by HTTP, log line or command) to `shared_service.acquire(suite_for(config), spec)`. A test that stops or reconfigures its server holds one alone with `start_alone(suite, spec, container_name(suite, test, service))`. The pinned images and their specs are `scalo.deployment.test_support.services`.

## Tool probes

The six probes are cached with `functools.cache`, so each tool shells out at most once per process. They return `True` when the binary is on `$PATH` AND its trivial `info`/`version` invocation returns zero within 10s.

| Probe | Checks |
| --- | --- |
| `docker_available()` | `which docker` + `docker version` |
| `buildx_available()` | `which docker` + `docker buildx version` |
| `helm_available()` | `which helm` + `helm version` |
| `kubeconform_available()` | `which kubeconform` only (no execution) |
| `kind_available()` | `which kind` + `kind version` |
| `kubectl_available()` | `which kubectl` + `kubectl version --client` |

`docker_available()` runs `docker version --format '{{.Server.Version}}'`, which needs a reachable daemon. It retries in CI and the full tier. `kubectl_available()` needs no server.

Probes never raise. A timeout, `FileNotFoundError` or other `OSError` returns `False`.

The first calls of a job can stall on a hosted runner's daemon. Under `CI` or `HYPERCI_TEST_TIER=full`, `docker_available()` asks again every 2 s until 30 s have passed, allowing 20 s a call. Elsewhere it asks once, allowing 10 s, so a stopped Docker Desktop does not stall every collection.

`docker_unreachable_reason()` returns why it said no (the exit status and last stderr line, or the timeout) and None when the daemon answers, so a skip reason can carry it. Call both inside the test body, because a module-level `skipif` runs during collection on every xdist worker.

`docker_build_cmd(tag, *, dockerfile="Dockerfile", context=".", no_cache=False)` returns the build argv: `docker buildx build --load` when buildx answers, else `docker build`. Use it rather than a hand-written `["docker", "build", ...]`, because the legacy builder ignores the active `docker context`.

## Tier B env gate

Tier B (the cluster-creating tests) opts in through `E2E_CLUSTER`: `tier_b_enabled()` is true when it is `1`, `true`, `yes` or `on`, in any case. Once an env prefix is set, the variable read is `<PREFIX>_E2E_CLUSTER`. The default is off, so a local `pytest` run doesn't spin up kind clusters by accident, and nothing in scalo-py's CI sets it.

## `skip(tier, test_name, reason)`

Canonical skip helper. Writes the line:

```text
HYPERCI-SKIP[contract-e2e][<tier>]: <test_name>: <reason>
```

to `sys.stderr` AND appends it to a side-channel log, then calls
`pytest.skip(reason)` (which raises -- callers don't need a trailing
`return`).

`tier` must be `"tier-a"` or `"tier-b"`, and any other value raises `ValueError`. The greppable prefix is exposed as `SKIP_PREFIX = "HYPERCI-SKIP[contract-e2e]"`. A log write that fails with `OSError` is dropped, and the skip still happens.

### Side-channel log path

The log path by platform:

| Platform | Path |
| --- | --- |
| Linux / macOS / WSL / Git Bash | `~/.cache/scalo/contract-e2e-skips.log` |
| Native Windows | `%LOCALAPPDATA%\scalo\Cache\contract-e2e-skips.log` |

Never `/tmp`, which is world-readable and cleaned unpredictably. The parent dir is mkdir-p'd on
first write. File mode is append, UTF-8, LF newlines.

## `docker_empty_creds_json()`

Returns a Docker `config.json` with empty `auths`, so public base images pull anonymously whatever credential helper the host has. It has `cliPluginsExtraDirs` for every CLI plugin directory that exists, so `docker buildx` still resolves under the new config directory.

`docker_env(config_dir)` returns the environment to build with: `DOCKER_CONFIG` set to `config_dir`, and `DOCKER_HOST` set to the active context's endpoint, which a new config directory would otherwise lose. The template's Tier A build uses both:

```python
with tempfile.TemporaryDirectory() as cfg_dir:
    (Path(cfg_dir) / "config.json").write_text(docker_empty_creds_json(), encoding="utf-8")
    env = docker_env(cfg_dir)
    subprocess.run(docker_build_cmd(tag), cwd=build_dir, env=env, check=True)
```

## `wait_until(deadline_seconds, interval_seconds, predicate)`

Generic poll helper. Calls `predicate()` until it returns `True` or `deadline_seconds` elapses, sleeping `interval_seconds` between calls. Returns `predicate()`'s final value: it re-evaluates once at the deadline, so a transition that lands on the boundary isn't missed. Uses `time.monotonic()`, so a clock change does not move the deadline.

The kind cluster helpers, the e2e template, the markers and the consumer recipe are in [test-support-e2e.md](test-support-e2e.md).
