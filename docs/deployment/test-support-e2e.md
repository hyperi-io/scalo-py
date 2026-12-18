# Test support for e2e suites

The kind cluster helpers of `scalo.deployment.test_support`, the e2e test template, the markers and tier mapping, and the recipe a consumer copies. The shared services, tool probes, skip helper and polling helper are in [test-support.md](test-support.md).

## `KindClusterGuard`

```python
@dataclass
class KindClusterGuard:
    test_name: str
    kubeconfig: Path | None = None
```

A context manager for the lifecycle of a uniquely-named kind cluster.

- Cluster name = `f"scalo-py-e2e-{sha256(test_name)[:12]}"` -- the 12-char
  digest keeps it under K8s 63-char name limits and gives tests with
  different names distinct clusters, so xdist workers running different
  tests don't collide. Two runs of the same `test_name` share one name.
- `__enter__` raises `RuntimeError` when a prereq is missing, else returns `self`. The cluster
  itself is brought up by the test body via `subprocess.run(["kind",
  "create", "cluster", "--name", guard.name, ...])` so individual
  tests can pass their `--image` / `--config` flags.
- `__exit__` runs `kind delete cluster --name <name>` with
  `check=False` and a 60s timeout -- a failing test doesn't suppress
  cleanup.

## `ensure_kind_cluster(test_name)`

The factory consumers actually call. Checks all three Tier B prereqs
(`kind_available`, `kubectl_available`, `tier_b_enabled`) and either
returns an entered `KindClusterGuard` or calls `skip(...)` with a
detailed reason listing the missing pieces:

```python
guard = ensure_kind_cluster("test_tier_b_service_starts_on_kind")
if guard is None:
    return  # unreachable -- ensure_kind_cluster raised pytest.skip
try:
    # bring cluster up via `kind create cluster --name guard.name ...`
    # exercise the assertion
    ...
finally:
    guard.__exit__(None, None, None)
```

## The e2e template

`tests/e2e/test_contract_artefacts.py` is dual-purpose: it self-tests scalo-py's deployment subsystem AND is the template Python consumers copy into their `tests/e2e/`. One test function:

| Test | Exercises | Tool required |
| --- | --- | --- |
| `test_tier_a_dockerfile_builds_and_image_runs` | identity `LABEL`s survive build and inspect | `docker` |

The identity `LABEL`s survive the `docker build` -> `docker inspect` round-trip.

It calls `skip("tier-a", test_name, reason)` when docker is missing --
never silently passes. The Kubernetes objects come from the
scalo-service library chart in scalo-rs, whose tests render and
validate them, so the template has no chart or cluster test. The
Tier B helpers above stay for a consumer that brings up its cluster.

## Markers + tier mapping

scalo-py's `pyproject.toml` declares the markers, among them `integration` (Docker required), `e2e` (a cluster required) and `full`. Its `addopts` passes `-m 'not full'`.

The template's test has `@pytest.mark.integration` and `@pytest.mark.full`, so it runs only in hyperi-ci's full tier. hyperi-ci's `core` tier keeps the project's `addopts -m`, and its `full` tier passes `-m <test.full.python.markers>` instead, every test by default. Under `full` a skip fails the run unless its reason matches `test.full.python.allow_skip`.

## Consumer copy-paste recipe

1. Copy `tests/e2e/test_contract_artefacts.py` into your repo at the
   same path.
2. Replace `_mock_binary_script()` with your entrypoint (e.g.
   `pip install -e .` in the build context + invoke your
   console-script via `--entrypoint`).
3. Replace the hand-built `Dockerfile` in the test body with your app's
   generated one (`generate_dockerfile(contract, identity=identity)`).
4. Keep `VALID_SHA` and `VALID_REF` as test placeholders.

Up: [Test support](test-support.md).
