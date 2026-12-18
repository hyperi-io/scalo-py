# Logger

Loguru-backed structured logging with RFC 3339 timestamps, layered secret scrubbing, throttling, and CI-aware output formatting. Call `setup()` once, or let `ServiceApp` call it, and every message goes through the throttle (when it is on), the scrub pipeline, and finally a sink chosen by the detected runtime (TTY, container, or CI). No `logging.basicConfig`, no `dictConfig`, no per-service boilerplate.

```python
from scalo.logger import error, info, logger, setup

setup()
info("service started", version="1.4.0")
logger.bind(component="kafka_consumer").info("subscribed", topic="events")

try:
    process()
except Exception:
    error("processing failed", retries=3)
```

Three layers scrub every message, field and traceback before a sink writes it, run in one pass by grippo: L1 secrets from the gitleaks rule set, L2 credential field names, and L3 PII values. Every level is scrubbed by default, and `log_levels` turns a level off, though a field with a credential name is masked at every level. [scrubbing.md](scrubbing.md) has the layers, the rules each one applies, and how to exclude a rule.

## Format selection

The console sink writes JSON or text. The first concrete selector wins: the `log_format` argument (`--log-format` on a `ServiceApp`), then `LOG_FORMAT`, then `logger.format`. `auto`, blank and unrecognised values defer to the next one.

| Selector | Output |
|----------|--------|
| `json` | One flat JSON object per line, see [JSON records](#json-records) |
| `text` | A human-readable line with the fields as `key=value`. `console`, `pretty` and `human` are aliases |
| `auto`, or nothing set | JSON when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, text in CI, text when stderr is a TTY, JSON otherwise |

So a service in a container logs JSON with no configuration, and the same code in a terminal logs text. An unrecognised value is treated as `auto` and reported with a warning once the sinks are up. `json`, `text`, `pretty`, `human` and `auto` are the values scalo-rs accepts as well, and `console` is scalo-py's alone.

Importing `scalo.logger` installs nothing, so a library that imports scalo never replaces its host's logging. `AUTO_LOGGER_CONFIG=1` runs `setup()` on import instead, without span export, and `NO_LOGGER_CONFIG=1` vetoes that.

Until `setup()` runs, records go to loguru's default stderr sink. The first scalo module to load loguru (`scalo.logger`, `scalo.config`, the tracing modules) rebuilds that sink with `diagnose=False`, because loguru's default prints every local variable of a logged traceback, secrets included. A `LOGURU_DIAGNOSE` you set is left to decide, and an app that removed the sink before importing scalo gets none back. The rebuilt sink has a new id, so remove it with `logger.remove()`, not `logger.remove(0)`.

`import scalo` and `import scalo.logger.scrub` load no loguru, config, dynaconf or CLI module. `scalo` and `scalo.logger` load each name on first use, so `from scalo import create_metrics` loads the metrics module and what it imports, config included. A process that only scrubs text pays for the scrubber and grippo.

## Fields

Keyword arguments and `logger.bind()` context are the record's fields, and every format renders them.

- Text appends them after the message as `key=value`. A value is quoted, JSON-style, when it is empty or holds a space, `=`, `"` or a control character. Non-string values render as JSON: `true`, `null`, `3`. A record with no fields gets nothing appended.
- JSON puts them under `fields`.

```text
2026-10-01T20:47:42.256+1000 | WARNING  | app.tls:load:7 - key rejected stderr="openssl: bad key" sigma_id=abc123
```

The scrub filter runs on the fields before either format sees them. A key naming a credential masks its value at any depth. A name is a credential by the rule in [Layer 2](scrubbing-layers.md#layer-2-field-name-regex). Keys and strings are scrubbed at any depth, any other object is rendered with `str()` and then scrubbed, NaN and the infinities become the strings `"NaN"`, `"Infinity"` and `"-Infinity"`, and an int past 64 bits becomes its decimal text.

Such a name heading a pair masks the value beside it. A pair is a two-item tuple such as `("authorization", "Basic ...")`, or a two-item list inside a list or tuple, as a JSON header list holds them. A two-item list under a key is a list, so `{"fields": ["email", "name"]}` is logged whole, but a tuple of two names, `("email", "name")`, has its second masked.

The filter never fails the record. A value whose `str()` raises renders as `<unprintable TypeName>`, a reference cycle as `<cycle>`, and nesting past `_MAX_FIELD_DEPTH` levels as `<depth limit>`. Scrubbing runs on the caller's thread, so a record scrubs at most `_FIELD_SCRUB_BUDGET` keys and strings inside its fields' containers (both constants in `src/scalo/logger/logger.py`). A list the budget cuts partway becomes `["<elided: N more items>"]`, and a dict `{"<elided>": "N more entries"}`, so no value leaves without the keys beside it. Top-level fields are never elided.

After the filter has run, `record["extra"]` holds the scrubbed fields as plain JSON data, which is what a sink you add yourself sees.

A text line escapes its message too: LF and CR as `\n` and `\r`, every other control but tab, DEL, U+2028 and U+2029 as `\uXXXX`. JSON writes it as logged.

## JSON records

scalo-py prints scalo-rs's JSON line, key for key and in the same order. Both are tested against `tests/fixtures/json_log_line_parity.json`.

```json
{"timestamp":"2026-10-01T10:47:34.727003Z","level":"WARN","fields":{"message":"key rejected","stderr":"openssl: bad key"},"target":"app.tls","filename":"/app/tls.py","line_number":7,"span":{"batch_id":"b-7","name":"batch"},"spans":[{"batch_id":"b-7","name":"batch"}],"service":"tls-loader","version":"1.2.3","pod_name":"tls-loader-0"}
```

| Key | Content |
|-----|---------|
| `timestamp` | RFC 3339 in UTC, microseconds |
| `level` | tracing's names: `TRACE`, `DEBUG`, `INFO`, `WARN`, `ERROR`. `SUCCESS` prints as `INFO`, `CRITICAL` as `ERROR` |
| `fields` | The scrubbed message, then the record's fields, then `exception`: the traceback as the stdlib formats it, scrubbed, when one was logged |
| `target` | Logger name: the calling module |
| `filename`, `line_number` | Call site |
| `span`, `spans` | Inside `span()`: the innermost span's fields and name, then every open span, outermost first. Absent outside one |
| `service`, `version` | `setup(service_name=, service_version=)`, absent when unset. `ServiceApp` sets both |
| `pod_name`, `namespace`, `node_name` | `POD_NAME` (`HOSTNAME` in a container), `POD_NAMESPACE` (the service account's namespace file), `NODE_NAME`, each absent when unset |

`scalo.logger.span(name, **fields)` is scalo-py's tracing span. Every line logged inside the block has its fields, scrubbed as record fields are, and with the tracing extra installed it opens an OpenTelemetry span of the same name with the fields as attributes, credential names masked:

```python
from scalo.logger import logger, span

with span("batch", batch_id="b-7"):
    logger.warning("key rejected", stderr="openssl: bad key")
```

Text is coloured when stderr is a TTY and not otherwise. `LOG_COLOR` (`true`/`false`) wins, then `NO_COLOR` (set to anything turns colour off), then `logger.color`, then the TTY check. JSON and CI output are never coloured.

## Level and environment

```bash
LOG_LEVEL=DEBUG              # trace, debug, info, warn(ing), error, critical or fatal, or 1 (error) to 5 (trace), any case
LOG_FORMAT=json              # json, text, auto (console, pretty, human mean text)
LOG_COLOR=false              # true/false; NO_COLOR=1 also turns colour off
LOG_ENQUEUE=0                # Console lines written in the caller (default: queued, buffered)
LOG_THROTTLE_ENABLED=1       # 1 or true (any case) turns the throttle on, default off
LOG_THROTTLE_BURST=50        # Lines a signature logs at once (default 50)
LOG_THROTTLE_RATE=1.0        # Tokens a signature gets back a second (default 1.0)
```

`logger.intercept_stdlib` (default `true`) is read from config, see [Library and stdlib loggers](#library-and-stdlib-loggers). `get_logging_config()` reads `LOG_OUTPUT`, `LOG_TIMESTAMP_FORMAT`, `LOG_CALLER` and `LOG_STACKTRACE_LEVEL`, but `setup()` does not apply them: the console sink always writes to stderr, with RFC 3339 timestamps in UTC and the call site.

`AUTO_LOGGER_CONFIG`, `NO_LOGGER_CONFIG` and `LOG_ENQUEUE` are scalo control vars, so they take the env prefix: bare by default, `<PREFIX>_LOG_ENQUEUE` under a prefix. `AUTO_LOGGER_CONFIG` and `NO_LOGGER_CONFIG` are read at import, so `ENV_PREFIX` alone reaches them. There is no `HYPERI_` form -- scalo hard-codes no brand.

The level, format and colour live under `logging:` as well, in `settings.yaml` (`level`, `format`, `color`) and follow the [config cascade](config.md#the-cascade).

On the `ServiceApp` path the level comes from these, highest first:

1. `--verbose` / `--quiet`
2. `--log-level` (Typer fills this from `LOG_LEVEL` as well)
3. `logger.level` in the config cascade
4. `INFO`

`--log-level` and `--log-format` have no default, deliberately: a default is indistinguishable from an explicit flag, so one would outrank the cascade permanently. scalo-rs's flags have none either.

`run` and `config-check` load config before they build the logger, so its level and format can come from the loaded config, a `--config` file included. Span export reads the module-level `settings`, which `ServiceApp` has by then made that loaded config, see [tracing.md](tracing.md#on-by-default-and-the-settings). Anything the cascade logs on the way up goes to loguru's default sink, unscrubbed. Those lines are DEBUG-gated, and the resolved config path is logged once the sinks are up.

## Library and stdlib loggers

`setup()` raises the stdlib `boto3`, `botocore`, `s3transfer`, `urllib3`, `httpx` and `httpcore` loggers to WARNING, whatever `level` is. At DEBUG botocore writes request params and response bodies, and a Secrets Manager `SecretString` is one of them. At INFO httpx writes every request URL whole, so a presigned S3 or SAS URL goes out with its signature. A level the app set higher before `setup()` is left alone. Need their DEBUG output? Set the logger's level yourself AFTER `setup()`, and never where something reads a secret.

Libraries that log through the stdlib `logging` module -- uvicorn, clickhouse_connect, botocore, and scalo's secrets and config reloader -- go through the same sinks. `setup()` replaces the root logger's handlers with one that re-emits each record through loguru, so it gets the same format, the same scrubbing, and its `extra=` dict as fields. The call site reported is the library's, not the handler's.

- The root logger's other handlers are removed, so nothing is written twice. The root level follows `level`.
- `uvicorn`, `uvicorn.error` and `uvicorn.access` lose their handlers and propagate.
- uvicorn reattaches its handlers whenever a `uvicorn.Config` is built, so build it with `log_config=None` after `setup()`.
- A handler a library attaches after `setup()` still writes unscrubbed, and `logging.basicConfig(force=True)` removes the bridge altogether.

It is on by default. Turn it off with `logger.intercept_stdlib: false` or `setup(intercept_stdlib=False)`, which removes a handler an earlier `setup()` installed as well.

## CI and emoji output

`setup()` switches to ASCII-only output and disables colours when any of these are set: `CI=true`, `GITHUB_ACTIONS=true`, `GITLAB_CI=true`, `JENKINS_URL`, `CIRCLECI=true`, `TRAVIS=true`. GitHub Actions gets a custom sink that emits workflow commands -- `::error::`, `::warning::`, `::debug::` -- so log messages annotate the run UI. A command's text is percent-encoded, so a traceback stays one annotation, and plain output holding a `::` line goes between `::stop-commands::` markers.

CI mode implies `use_emojis=False`. Override via `setup(ci_mode=False)` if you really need colours in CI. CI turns `auto` into text, and an explicit `json` still writes JSON.

A `logger.ci_mode` config key does nothing: `setup()` honours the `ci_mode` keyword argument or its environment auto-detect and nothing else, so set it there instead.

Level emojis (✅ ❌ ⚠️ 💥) are added to text console output on an interactive terminal: stderr a TTY, `TERM` set and not `dumb`, a UTF-8 locale, and not CI. For file sinks and CI mode, emojis are converted to ASCII tokens. JSON writes them as logged, as scalo-rs does:

| Emoji | ASCII |
|-------|-------|
| 💥 | `[FATAL]` |
| ❌ | `[ERROR]` |
| ⚠️ | `[WARN]` |
| ✅ | `[SUCCESS]` |
| 🟢 | `[PASS]` |
| 🔴 | `[FAIL]` |
| 🔁 | `[RETRY]` |

The conversion table is `EMOJI_TO_TEXT` in `scalo.logger.logger`. Use `emojis_to_text()` or `strip_emojis()` from `scalo.logger` directly when needed.

## Throttling and the record path

The throttle is scalo-rs's: a token bucket per line signature, off by default. Turn it on with `LOG_THROTTLE_ENABLED=1`, or pass a `ThrottleConfig`, which outranks the environment:

```python
from scalo.logger import ThrottleConfig, logger, setup

setup(throttle=ThrottleConfig(enabled=True, burst=50, rate=1.0))

for n in range(1000):
    logger.error("upstream refused", request_id=f"r{n}")
# The first 50 go out, then one a second.
```

A signature is the level, the call site, the logger name, the message and every field but `request_id`, `trace_id` and `span_id`. Lines that differ only in those three share a bucket, and a line with any other field different gets its own. Each signature starts with `burst` tokens and gets `rate` back a second. A line with no token is dropped and nothing reports it, so count what matters in a metric. A burst or rate of 0 or less falls back to 50 and 1. Up to `max_signatures` (10,000) signatures are tracked, and the least recently seen goes first.

`rate_limit_similar=True` matches the message with UUIDs, ISO timestamps, hex strings of 8 or more characters, IPv4 addresses, numbers of 4 or more digits, and a number straight after `=` or `#` replaced by placeholders. `order 42` and `order 43` stay distinct, but `order_id=42` and `order_id=43` share a bucket. scalo-rs has no equivalent.

`setup(rate_limit_sec=N)` is deprecated: it logs one warning and maps to `ThrottleConfig(enabled=True, burst=1, rate=1 / N)`, one line a signature every N seconds. See [migrations.md](../migrations.md).

`RateLimitFilter` in `scalo.logger.filters` is a fixed window for one call site, which code puts in front of one event itself. It holds back a repeat inside `period_sec` and ends the next line out with `(suppressed N similar)`.

A record passes the throttle once, whatever number of sinks it reaches, then the scrubber, then the emoji conversion and the formatter. A dropped record never reaches the scrubber.

```mermaid
flowchart LR
    accTitle: L4 Detail -- Log record path
    accDescr: A logger call goes to the throttle. A record with no token is dropped. An allowed record is scrubbed by layers L1, L2 and L3, gets its emoji conversion and format, and is written by the sink.

    logcall(["logger.info()"])
    rate{"Throttle has<br/>a token?"}
    scrub["Scrub<br/>L1, L2, L3"]
    drop(["Dropped"])
    emoji["Emoji and<br/>format"]
    sink(["Sink"])

    logcall --> rate
    rate -->|yes| scrub
    rate -.->|no| drop
    scrub --> emoji
    emoji --> sink

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef decision fill:#FCF1D6,stroke:#9A6700,stroke-width:1px,color:#3D2A00
    class rate decision
```

*Figure 1. L4 Detail -- Log record path. The no arrow is a dropped record.* Up: [scalo docs](../README.md).

The sink is stderr, a file, or the GitHub Actions sink in a workflow.

## Buffered log writes

A console log call renders its line and queues it, and one writer thread writes whatever is queued in one go. Under load the lines go out together. A quiet service adds no delay, because the writer never waits for more. scalo-rs has the same keys, defaults and drop rules.

| Key (`logging.` or `logger.`) | Default | What it bounds |
| --- | --- | --- |
| `buffer.enabled` | `true` | `false` writes each line on its own, and the queue and drop rules stay |
| `buffer.max_records` | `128` | Lines in one write |
| `buffer.max_bytes` | `65536` | Bytes in one write |
| `queue_max_lines` | `16384` | Lines the queue holds |
| `queue_max_bytes` | `8388608` | Bytes the queue holds (8 MiB) |
| `max_line_bytes` | `16000` | Longest line. containerd and Docker split a longer one, so the message (then the traceback) is cut and JSON gets `fields.truncated: true` |

- A line that would pass either queue bound is dropped, but an empty queue takes a WARN or above line of any size. DEBUG and INFO drop first, once 20% or less of either bound would be left after the line, so WARN and above still fit. WARN and above wait up to 10 ms for room on a full queue.
- A line from the `security` target or bound with an `audit` field (`logger.bind(audit=True)`), whatever its value, is never dropped.
- `log_lines_dropped_total{level}` counts drops by scalo-rs's level names (`TRACE` to `ERROR`, so WARNING reads `WARN`), and `log_write_errors_total` counts failed writes, when `setup(metrics=...)` is given. A WARN line, "log lines dropped because the log writer fell behind", written straight to the stream, reports drops at most every 10 s and at exit.
- On a pipe, which every container's stderr is, each write stays within PIPE_BUF (4096 bytes on Linux) and splits only between lines, so a line up to 4096 bytes is never torn by another worker sharing stderr. A longer line is a write of its own and can still interleave.
- `logger.remove()`, interpreter exit and a forked multiprocessing child's exit drain the queue, giving a stalled stderr 2 s. `logger.complete()` does not wait for it: call `scalo.logger.flush()` before any exit that skips those, such as `os._exit`.

`LOG_ENQUEUE=0` writes each console line in the calling thread instead, which audit logs and pytest fixtures asserting on captured output need. The file sink and the GitHub Actions sink keep loguru's own `enqueue`.
