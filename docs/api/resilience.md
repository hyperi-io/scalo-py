# Resilience

Three primitives, all in the base package with no extra to install:

- `CircuitBreaker` -- trip-and-reject a one-shot outbound call. It runs the three-state machine (CLOSED / OPEN / HALF_OPEN) and the defaults of the breaker in scalo-rs's tiered sink, `crates/scalo/src/sub/tiered_sink/circuit.rs`. The API differs, and so do the behaviours listed under "Cross-language parity" below.
- `ReconnectingResilience` -- reconnect and retry a pooled connection through a transient outage, until it recovers or a budget runs out. It is for a dependency you hold a pool against (a ClickHouse client, or any other pooled backend) rather than a single request/response call. scalo-rs has no equivalent.
- `Backoff` (`scalo.backoff`) -- the wait between retries, doubling to a ceiling with +/-20% jitter, as `scalo::backoff` in scalo-rs. See "Backoff" below.

```python
from scalo.resilience import (
    CircuitBreaker, CircuitBreakerConfig, CircuitBreakerError, CircuitState,
    ReconnectingResilience, ResilienceConfig, ServiceUnavailable, OutageState,
)
```

```python
cb = CircuitBreaker("payments", CircuitBreakerConfig(failure_threshold=3))

with cb:
    response = call_downstream()  # raises CircuitBreakerError if OPEN
```

## State machine

A breaker opens after `failure_threshold` consecutive failures, and lets a probe through once `reset_timeout` has elapsed.

```mermaid
stateDiagram-v2
    direction LR
    accTitle: L4 Detail -- Circuit breaker states
    accDescr: A breaker starts closed. It opens when consecutive failures reach the threshold, goes half open once the reset timeout has elapsed, closes when the probe succeeds and opens again when the probe fails.
    state "Half open" as HalfOpen
    [*] --> Closed
    Closed --> Open: threshold reached
    Open --> HalfOpen: timeout elapsed
    HalfOpen --> Closed: probe succeeds
    HalfOpen --> Open: probe fails
```

*Figure 1. L4 Detail -- Circuit breaker states.* Up: [scalo docs](../README.md).

The states are `CircuitState.CLOSED`, `OPEN` and `HALF_OPEN` in code.

- `CLOSED` -- All calls permitted. Successes reset the failure counter, failures increment it. Hitting `failure_threshold` consecutive failures opens the circuit
- `OPEN` -- All calls rejected with `CircuitBreakerError`. After `reset_timeout` seconds elapses, the breaker auto-transitions to `HALF_OPEN` on the next state check
- `HALF_OPEN` -- A small number of probe calls (`half_open_max_calls`, default 1) are permitted. A success closes the breaker and a failure reopens it. Subsequent calls during the probe window are rejected. A probe slot with no outcome once `reset_timeout` has elapsed since the newest probe was admitted is lost, and the next caller probes again

The OPEN -> HALF_OPEN transition is **lazy**: it happens the next time the state is read. Reading `cb.state` or calling `cb.is_call_permitted()` triggers the check.

```python
from scalo.resilience import CircuitBreakerConfig

cfg = CircuitBreakerConfig(
    failure_threshold=5,    # consecutive failures before opening
    reset_timeout=30.0,     # seconds to wait in OPEN before probing
    half_open_max_calls=1,  # number of probe calls in HALF_OPEN
    failure_window=None,    # seconds a failure counts toward failure_threshold
    is_failure=None,        # which exceptions count as failures
)
```

Defaults match Rust: `failure_threshold=5`, `reset_timeout=30.0`,
`half_open_max_calls=1`. `failure_window` defaults to `None`, which counts every failure since the last success. A number counts a failure for that many seconds. `is_failure` takes the exception and returns whether the downstream failed, so a 404 it answered can count as a success. A cancel, or any other exception outside `Exception`, is always a failure.

## Using the breaker

```python
from scalo.resilience import CircuitBreaker, CircuitBreakerError

cb = CircuitBreaker("payments")

try:
    with cb:
        response = payment_gateway.charge(amount)
except CircuitBreakerError:
    # OPEN, or HALF_OPEN with every probe slot taken -- short-circuit the caller
    return {"status": "queued_for_later"}
```

The context manager records a success on clean exit and a failure on any exception, and the exception always propagates (`__exit__` never returns truthy).

```python
cb = CircuitBreaker("kafka-broker-1")

async with cb:
    await producer.send_and_wait(topic, value=value, key=key)
```

The async path delegates to the sync `__enter__` / `__exit__`, because taking the internal lock does no I/O. The breaker is safe for concurrent use from many tasks or threads via a `threading.Lock`.

```python
if cb.is_call_permitted():
    try:
        do_thing()
        cb.record_success()
    except Exception:
        cb.record_failure()
        raise
```

Use the explicit `record_success` / `record_failure` API when you can't wrap the call in a `with` block, for example inside someone else's retry harness. `is_call_permitted()` is advisory and reserves no slot, so in HALF_OPEN two callers can both see `True`. Use `with cb:` or `cb.probe()` for atomic admission.

```python
cb.reset()  # force CLOSED, clear counters (operational override)
```

Atomic admission (no TOCTOU) for code that cannot use `with cb:`:

```python
with cb.probe() as acquired:
    if not acquired:
        return {"status": "queued_for_later"}  # OPEN, or HALF_OPEN with no slot free
    response = payment_gateway.charge(amount)
```

`cb.probe()` wraps `cb.try_acquire_probe()` and always records
success/failure on exit, even if the body raises before the caller
could record manually. Any exception is a failure, `asyncio.CancelledError`
included, so a cancelled probe reopens the circuit, which probes again
after `reset_timeout`, and the cancel is re-raised. CLOSED always returns `True`,
with no slot accounting. In HALF_OPEN it reserves one of `half_open_max_calls`
slots and returns `False` once they are all taken, and OPEN always returns
`False`.

Call `try_acquire_probe()` directly when you need the
True/False result without the context-manager cleanup. On `True` you
must then call `record_success()` or `record_failure()` yourself. A slot
never recorded is lost once `reset_timeout` has elapsed since the newest
probe was admitted, so a caller cancelled before it records cannot hold
the breaker HALF_OPEN for good. A call guarded by `with cb:` that runs
longer than `reset_timeout` loses its slot the same way.

```python
state = cb.state           # CircuitState.CLOSED | OPEN | HALF_OPEN
permitted = cb.is_call_permitted()
name = cb.name             # the instance label
```

`cb.state` triggers the OPEN -> HALF_OPEN auto-transition if the reset timeout has elapsed, which lets a metric report "would this call go through?" without attempting the call.

## Composition and naming

A breaker around a downstream call layered with a `Bulkhead`:

```python
from scalo.concurrency import Bulkhead
from scalo.resilience import CircuitBreaker
from scalo.http import AsyncHttpClient

cb = CircuitBreaker("payments")
bulkhead = Bulkhead("payments", limit=16)
http = AsyncHttpClient(base_url="https://payments.example.com")

async def charge(amount: int):
    async with bulkhead:
        async with cb:
            return await http.post("/charge", json={"amount": amount})
```

Layer order: bulkhead **outside** the breaker, so a slow downstream that never trips the breaker still holds at most `limit` calls. When the breaker is OPEN it rejects inside the bulkhead at once, so a rejected call frees its slot straight away.

One `CircuitBreaker` per `(downstream service, endpoint)` pair. Name
follows the dotted path of what's being protected:

```python
payments_cb = CircuitBreaker("payments.charge")
inventory_cb = CircuitBreaker("inventory.reserve")
vault_cb = CircuitBreaker("vault.read")
```

The name appears in `CircuitBreakerError` messages. Pass the same string as the `target` label of `CircuitBreakerMetrics` to graph the breaker.

## Cross-language parity (CircuitBreaker)

The Rust breaker is `scalo::tiered_sink::CircuitBreaker`, in `crates/scalo/src/sub/tiered_sink/circuit.rs`.

The two implementations, behaviour by behaviour:

| Behaviour | scalo-py | scalo-rs |
| --- | --- | --- |
| States | `closed`, `open`, `half_open` strings | `Closed`, `Open`, `HalfOpen` enum |
| Default threshold | 5 consecutive failures | 5 (`circuit_failure_threshold`) |
| Default reset timeout | 30.0 seconds | 30 seconds (`circuit_reset_timeout_ms`) |
| OPEN -> HALF_OPEN | on any state read | on `allow_request()` alone |
| Probes in HALF_OPEN | `half_open_max_calls`, default 1 | 1 |
| `reset()` | force CLOSED, clear all counters | the same |
| Thread safety | `threading.Lock` | `std::sync::Mutex` |

In scalo-rs the threshold and reset timeout are the tiered sink's, and `state()` reports `HalfOpen` without moving.

A probe that never reports is lost once `reset_timeout` has elapsed. In scalo-py the clock runs from the newest probe admitted, the next caller probes, and `probe()` and `with cb:` count any exception as a failure, a cancel included. In scalo-rs the clock runs from when the probe went out, and the next caller probes.

`CircuitBreakerError` is raised on entry when:

- The circuit is `OPEN`, or
- The circuit is `HALF_OPEN` and `half_open_max_calls` probes are
  in flight.

The error message includes the breaker name. It is a plain `Exception` subclass, so catch it with `try/except CircuitBreakerError`.

## Backoff

```python
from scalo.backoff import Backoff, parse_retry_after

schedule = Backoff(0.1, 5.0)        # seconds: first wait, ceiling
wait = schedule.delay(3)            # 0.32 to 0.48
wait = schedule.next_delay(3, retry_after=parse_retry_after(response.headers["retry-after"]))
```

The caller keeps the failure count and resets it on success. A `retry_after` hint replaces the schedule, unjittered and capped at the ceiling. `Backoff.TRANSIENT` is 0.1 s doubling to 2 s. `delays()` yields the waits without end, so slice it to bound the retries. `hinted_delay(advertised, candidate, ceiling)` returns None once the retry budget is spent, whatever the hint. The HTTP client and the OTLP exporters wait on the same schedule.

## Reconnecting resilience

Where the breaker trip-and-rejects a one-shot outbound call, `ReconnectingResilience` reconnects and retries a **pooled** connection through a transient outage. A transient failure gives the caller a result or a `ServiceUnavailable`, and a non-transient error re-raises as it was. The caller injects the error classifiers and a name, so the same engine serves any pooled backend, a ClickHouse client among them.

```python
from scalo.resilience import ReconnectingResilience, ResilienceConfig, ServiceUnavailable
```

### Example

A call site that waits out a ClickHouse which is down or does not know its user yet:

```python
from scalo.resilience import ReconnectingResilience, ResilienceConfig

def is_transient(exc: Exception) -> bool:
    return isinstance(exc, (ConnectionError, RateLimited))  # worth retrying at all

def is_connection_outage(exc: Exception) -> bool:
    return isinstance(exc, ConnectionError)  # rebuild the pool; a rate-limit should not

retrying = ReconnectingResilience(
    ResilienceConfig(budget_seconds=60.0, waking_budget_seconds=300.0),
    name="ClickHouse",
    is_transient=is_transient,
    is_reconnectable=is_connection_outage,
    reconnect=lambda: client.close(),  # tear down; the next attempt rebuilds it
)

try:
    rows = retrying.run(lambda: client.query("SELECT 1"))
except ServiceUnavailable as exc:
    # exc.waking is True if a warm-up hook fired (extended cold-start budget)
    return {"status": 503, "detail": str(exc)}
```

`run()` returns `op()`'s result on the first success. A non-transient
error (a syntax error, an auth failure `is_transient` does not classify
as retryable) re-raises immediately, un-retried. A transient error backs
off exponentially (`wait_initial` -> `wait_max`, multiplied by
`wait_multiplier` each attempt) and retries until `budget_seconds` runs
out, then raises `unavailable_exc` (default `ServiceUnavailable`).

Each wait is spread by +/-20%, as `scalo.backoff` spreads it, so a fleet that lost the dependency together doesn't retry in step.

Every failure is classified, so a rate limit followed by a dropped connection reconnects.

### Callers sharing one instance

Threads that share one instance share its outages. The first connection failure opens an outage and asks `on_connect_failure` once. Every caller that joins it gets the longer budget when the hook returns `True`, counted from that caller's own first failure. One caller reconnects and the others retry on the new connection. A caller that fails on the new connection may reconnect again.

A caller waiting on another's reconnect still ends at its own budget. A caller whose plain budget runs out while `on_connect_failure` is still running waits for its answer, up to the waking budget. If the caller reconnecting raises, one of those waiting reconnects in its place. Neither hook runs under a lock the other callers need. The outage ends with the first success that started during it, or when its last caller gives up. When a caller gives up and others still wait, the next connection failure asks `on_connect_failure` again. A wake once confirmed stands, whatever the hook answers later.

Sharing is per instance: two instances over one pool each reconnect it.

A caller that wants to wait out an outage forever, with nothing else to do until the dependency comes back, sets `budget_seconds=math.inf` and `waking_budget_seconds=math.inf`. `run()` then never raises `ServiceUnavailable`, though a non-transient error still re-raises.

## Reconnecting resilience API

The configuration, constructor, outage states and errors of `ReconnectingResilience`:

### `ResilienceConfig`

Back-off and budget knobs, a dataclass the app fills from its config so an operator widens the budget for a slow cold start without a code change:

The fields, with the default of each:

- `enabled` -- default `True`. `False` runs `op()` once, un-retried -- a kill switch.
- `wait_initial` -- default `0.5`. First back-off, in seconds.
- `wait_max` -- default `10.0`. Back-off cap per attempt (the poll cadence once ramped)
- `wait_multiplier` -- default `2.0`. Exponential factor applied each retry.
- `budget_seconds` -- default `60.0`. Total time budget for a plain transient outage before raising.
- `waking_budget_seconds` -- default `300.0`. Extended budget once a warm-up hook reports `WAKING` (cold start)

### `ReconnectingResilience(config, *, name, is_transient, is_reconnectable, reconnect, on_connect_failure=None, unavailable_exc=ServiceUnavailable, sleep=time.sleep, now=time.monotonic)`

The constructor arguments, with the type of each:

- `config` -- `ResilienceConfig`. The back-off + budget knobs.
- `name` -- `str`. The dependency's name, for log lines (`"ClickHouse"`, ...)
- `is_transient` -- `Callable[[Exception], bool]`. `True` when an error is worth retrying at all (a connection outage OR a rate-limit). `False` for a query or logic error, which re-raises immediately un-retried.
- `is_reconnectable` -- `Callable[[Exception], bool]`. `True` when an error is a CONNECTION outage (rebuild the pool between attempts). `False` for a transient-but-connected error (e.g. a rate-limit), where reconnecting would be wrong.
- `reconnect` -- `Callable[[], None]`. Tears down the pooled client so the next attempt rebuilds a fresh one. Called when `is_reconnectable` was `True`, never otherwise, and once for all the callers that failed on the same connection.
- `on_connect_failure` -- `Callable[[], bool] | None`. Optional warm-up hook, called once when a CONNECTION outage begins, however many callers meet it. Returning `True` extends their budgets to `waking_budget_seconds` and flips the state to `WAKING`. A hook that raises is caught and logged, and the outage is then treated as plain `TRANSIENT`
- `unavailable_exc` -- `type[ServiceUnavailable]`. The exception type raised when the budget is exhausted. Subclass it so a backend keeps the typed exception its surface catches.
- `sleep` / `now` -- `Callable`. Injectable clock, so tests pass fakes that never sleep or race the clock.

Methods and properties:

- `run(op: Callable[[], T]) -> T` -- execute `op`, retrying a transient error with exponential back-off, see the example above.
- `state -> OutageState` -- the current outage state, for a health or readiness probe.
- `healthy -> bool` -- `state == OutageState.HEALTHY`.

## Outage states, errors and choice

The states a `ReconnectingResilience` reports, the errors it raises and when to use it instead of a breaker:

### Outage states

```python
from scalo.resilience import OutageState
```

The states of the health value:

- `HEALTHY` -- The last operation succeeded
- `TRANSIENT` -- Backing off after a failure that was not a connection outage (or no warm-up hook fired)
- `WAKING` -- Backing off after a connection outage whose warm-up hook returned `True`, a known cold start rather than a dead dependency
- `DEAD` -- The budget ran out. The next `run()` call that fails starts a fresh outage from `TRANSIENT`/`WAKING`

### Errors (ReconnectingResilience)

`ServiceUnavailable(message, *, waking=False)` is raised by `run()` when
the resilience budget is exhausted. A surface maps it to `503`
(retryable) rather than a `500` or a crash. `exc.waking` is `True` when the outage
was a known warm-up, so the surface can say "warming up" instead of
"down". Pass a subclass as `unavailable_exc` to raise a backend-specific
type instead.

The message counts the calls `run()` made, the first one included, so a `budget_seconds=0.0` outage reads `ClickHouse unreachable after 0s (1 attempt): <last error>`. The `<name> recovered` and `<name> unavailable after resilience budget exhausted` log lines have the same count in their `attempts` field.

### What an outage logs

Each instance logs these lines once an outage, and any repeat at debug:

- A warning when the first call fails, or `<name> warming up` at info when `on_connect_failure` returns True.
- An error when a budget first runs out, with the last error in its `error` field. A later one is an error too if its exception types, `__cause__` included, are new to this outage.
- A warning, `<name> warm-up hook failed`, when `on_connect_failure` raises.
- One info line, `<name> recovered`, for the first success that started after the outage was logged.

A caller that retries every 15 seconds for an hour adds nothing above debug after the first error while the error type stays the same. A call that gives up while others succeed logs its error, once until the next success, and opens no outage. Watch `state` or `healthy` to see that an outage goes on.

### When to reach for which

What to reach for, by what you have:

- A one-shot outbound call (HTTP request, RPC) that should fail fast once a downstream is known-bad -- `CircuitBreaker`
- A pooled connection (a DB client, a broker connection) that should reconnect and retry through a transient outage -- `ReconnectingResilience`
- Both -- a pooled client behind a breaker that protects callers who are not retrying as well -- Layer them: breaker around the pool's call sites, `ReconnectingResilience` inside the pool's reconnect logic
