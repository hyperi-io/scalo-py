# Logger

Loguru-backed structured logging with RFC 3339 timestamps, layered secret scrubbing, throttling, and CI-aware output formatting. Call `setup()` once, or let `ServiceApp` call it, and every message goes through the throttle (when it is on), the scrub pipeline, and finally a sink chosen by the detected runtime (TTY, container, or CI).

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

Three layers scrub every message, field and traceback before a sink writes it, run in one pass by grippo: L1 secrets from the gitleaks rule set, L2 credential field names, and L3 PII values. Every level is scrubbed by default, and `log_levels` turns a level off, though a field with a credential name is masked at every level. The layers, the rules each one applies and how to exclude a rule are in [scrubbing.md](scrubbing.md).

## Format selection

The console sink writes JSON or text. The first concrete selector wins: the `log_format` argument (`--log-format` on a `ServiceApp`), then `LOG_FORMAT`, then `logger.format`. `auto`, blank and unrecognised values defer to the next one.

Each selector and its output:

- `json` -- One flat JSON object per line, see [JSON records](#json-records)
- `text` -- A human-readable line with the fields as `key=value`. `console`, `pretty` and `human` are aliases
- `auto`, or nothing set -- JSON when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, text in CI, text when stderr is a TTY, JSON otherwise

So a service in a container logs JSON with no configuration, and the same code in a terminal logs text. A CLI that people read through a pipe gets JSON too, so it passes `log_format=os.environ.get("LOG_FORMAT") or "text"` to `setup()`. An unrecognised value is treated as `auto` and reported with a warning once the sinks are up. `json`, `text`, `pretty`, `human` and `auto` are the values scalo-rs accepts as well, and `console` is scalo-py's alone.

Importing `scalo.logger` installs nothing, so a library that imports scalo never replaces its host's logging. `AUTO_LOGGER_CONFIG=1` runs `setup()` on import instead, without span export, and `NO_LOGGER_CONFIG=1` vetoes that. Where config picks a [scrubber of your own](../api/plugins.md#write-a-log-scrubber), a line logged before your app registers it is withheld.

Until `setup()` runs, records go to loguru's default stderr sink. The first scalo module to load loguru (`scalo.logger`, `scalo.config`, the tracing modules) rebuilds that sink with `diagnose=False`, because loguru's default prints every local variable of a logged traceback, secrets included. A `LOGURU_DIAGNOSE` you set is left to decide, and an app that removed the sink before importing scalo gets none back. The rebuilt sink has a new id, so call `logger.remove()` with no id to clear it.

`import scalo` and `import scalo.logger.scrub` load no loguru, config, dynaconf or CLI module. `scalo` and `scalo.logger` load each name on first use, so `from scalo import create_metrics` loads the metrics module and what it imports, config included. A process that only scrubs text pays for the scrubber and grippo.

The first of these that is set decides whether text is coloured: `LOG_COLOR` (`true`/`false`), `NO_COLOR` (any value turns colour off), `logger.color`. With none set, text is coloured when stderr is a TTY. An empty variable counts as unset. JSON and CI output are never coloured.

## Fields

Keyword arguments and `logger.bind()` context are the record's fields, and every format renders them.

- Text appends them after the message as `key=value`. A value is quoted, JSON-style, when it is empty or holds a space, `=`, `"` or a control character. Non-string values render as JSON: `true`, `null`, `3`. A record with no fields gets nothing appended.
- JSON puts them under `fields`.

```text
2026-10-01T10:47:42.256Z | WARNING  | app.tls:load:7 - key rejected stderr="openssl: bad key" sigma_id=abc123
```

The scrub filter runs on the fields before either format sees them. A key naming a credential masks its value at any depth. A name is a credential by the rule in [Layer 2](scrubbing-layers.md#layer-2-field-name-regex). Keys and strings are scrubbed at any depth, any other object is rendered with `str()` and then scrubbed, NaN and the infinities become the strings `"NaN"`, `"Infinity"` and `"-Infinity"`, and an int past 64 bits becomes its decimal text.

Such a name heading a pair masks the value beside it. A pair is a two-item tuple such as `("authorization", "Basic ...")`, or a two-item list inside a list or tuple, as a JSON header list holds them. A two-item list under a key is a list, so `{"fields": ["email", "name"]}` is logged whole, but a tuple of two names, `("email", "name")`, has its second masked.

A `{"name": "DB_PASSWORD", "value": ...}` entry has its value masked too, in a field or in text that is one JSON object or array. With other text around the JSON the value is logged, so pass such data as a field. The message is scrubbed with the fields beside it, so `type="debit card"` masks a card number in its text.

The filter never fails the record. A value whose `str()` raises renders as `<unprintable TypeName>`, a reference cycle as `<cycle>`, and nesting past `MAX_FIELD_DEPTH` levels as `<depth limit>`. Scrubbing runs on the caller's thread, so a record scrubs at most `MAX_FIELD_STRINGS` keys and strings inside its fields' containers (both constants in `src/scalo/logger/record_cap.py`). A list the budget cuts partway becomes `["<elided: N more items>"]`, and a dict `{"<elided>": "N more entries"}`, so no value leaves without the keys beside it. Top-level fields are elided only when the record passes `max_line_bytes`, see [Long records](logging-output.md#long-records).

After the filter has run, `record["extra"]` holds the scrubbed fields as plain JSON data, which is what a sink you add yourself sees.

A text line escapes its message too: LF and CR as `\n` and `\r`, every other control but tab, DEL, U+2028, U+2029 and the characters that reorder text (U+202A to U+202E, U+2066 to U+2069) as `\uXXXX`. A traceback keeps its line breaks, each non-blank line indented by 4 spaces so an exception message can't pass for a log line, and has the rest escaped. JSON writes both as logged.

## JSON records

scalo-py prints scalo-rs's JSON line, key for key and in the same order. Both are tested against `tests/fixtures/json_log_line_parity.json`.

```json
{"timestamp":"2026-10-01T10:47:34.727003Z","level":"WARN","fields":{"message":"key rejected","stderr":"openssl: bad key"},"target":"app.tls","filename":"/app/tls.py","line_number":7,"span":{"batch_id":"b-7","name":"batch"},"spans":[{"batch_id":"b-7","name":"batch"}],"service":"tls-loader","version":"1.2.3","pod_name":"tls-loader-0"}
```

Each JSON key and what it holds:

- `timestamp` -- RFC 3339 in UTC, microseconds
- `level` -- tracing's names: `TRACE`, `DEBUG`, `INFO`, `WARN`, `ERROR`. `SUCCESS` prints as `INFO`, `CRITICAL` as `ERROR`
- `fields` -- The scrubbed message, then the record's fields, then `exception`: the traceback as the stdlib formats it, scrubbed, when one was logged. A field named `message` is written as `message_field`
- `target` -- Logger name: the calling module
- `filename`, `line_number` -- Call site
- `span`, `spans` -- Inside `span()`: the innermost span's fields and name, then every open span, outermost first. Absent outside one
- `service`, `version` -- `setup(service_name=, service_version=)`, absent when unset. `ServiceApp` sets both
- `pod_name`, `namespace`, `node_name` -- `POD_NAME` (`HOSTNAME` in a container), `POD_NAMESPACE` (the service account's namespace file), `NODE_NAME`, each absent when unset

`scalo.logger.span(name, **fields)` is scalo-py's tracing span. Every line logged inside the block has its fields, scrubbed as record fields are. With the `metrics` or `opentelemetry` extra installed it also opens an OpenTelemetry span of the same name with the fields as attributes, scrubbed the same way:

```python
from scalo.logger import logger, span

with span("batch", batch_id="b-7"):
    logger.warning("key rejected", stderr="openssl: bad key")
```

## Level and environment

```bash
LOG_LEVEL=DEBUG              # trace, debug, info, warn(ing), error, critical or fatal, or 1 (error) to 5 (trace), any case
LOG_FORMAT=json              # json, text, auto (console, pretty, human mean text)
LOG_COLOR=false              # true/false; NO_COLOR=1 also turns colour off
LOG_ENQUEUE=0                # Console lines written in the caller (default: queued, buffered)
LOG_THROTTLE_ENABLED=1       # 1 or true (any case) turns the throttle on, default off
LOG_THROTTLE_BURST=50        # Lines a signature logs at once (default 50, at least 1)
LOG_THROTTLE_RATE=1.0        # Tokens a signature gets back a second (default 1.0)
```

`logger.intercept_stdlib` (default `true`) is read from config, see [Library and stdlib loggers](#library-and-stdlib-loggers). `get_logging_config()` reads `LOG_TIMESTAMP_FORMAT`, `LOG_CALLER` and `LOG_STACKTRACE_LEVEL`, but `setup()` doesn't apply them: the console sink always writes to stderr, with RFC 3339 timestamps in UTC and the call site.

`AUTO_LOGGER_CONFIG`, `NO_LOGGER_CONFIG` and `LOG_ENQUEUE` are scalo control vars, so they take the env prefix: bare by default, `<PREFIX>_LOG_ENQUEUE` under a prefix. `AUTO_LOGGER_CONFIG` and `NO_LOGGER_CONFIG` are read at import, so `ENV_PREFIX` alone reaches them. There is no `HYPERI_` form -- scalo hard-codes no brand.

The `level`, `format` and `color` keys live under `logger:` in `settings.yaml` and follow the [config cascade](config.md#the-cascade). `logging:` is a deprecated alias that logs a warning.

On the `ServiceApp` path the level comes from these, highest first:

1. `--verbose` / `--quiet`
2. `--log-level` (Typer fills this from `LOG_LEVEL` as well)
3. `logger.level` in the config cascade
4. `INFO`

`--log-level` and `--log-format` have no default, deliberately: a default is indistinguishable from an explicit flag, so one would outrank the cascade permanently. scalo-rs's flags have none either.

`run` and `config-check` load config before they build the logger, so its level and format can come from the loaded config, a `--config` file included. Span export reads the module-level `settings`, which `ServiceApp` has by then made that loaded config, see [tracing.md](tracing.md#on-by-default-and-the-settings). A warning logged through stdlib `logging` while the config loads is held, then logged once the sinks are up, unless the app put a handler on the root logger. If the config fails to load, it goes to stderr as plain text. The cascade's debug lines go to loguru's default sink, unscrubbed.

## Library and stdlib loggers

`setup()` raises the stdlib `boto3`, `botocore`, `s3transfer`, `urllib3`, `httpx`, `httpcore`, `httpx2` and `httpcore2` loggers to WARNING, whatever `level` is. At DEBUG botocore writes request params and response bodies, and a Secrets Manager `SecretString` is one of them. At INFO httpx and httpx2 write every request URL whole, so a presigned S3 or SAS URL goes out with its signature. A level the app set higher before `setup()` is left alone. Need their DEBUG output? Set the logger's level yourself AFTER `setup()`, and never where something reads a secret.

Libraries that log through the stdlib `logging` module -- uvicorn, clickhouse_connect, botocore, and scalo's secrets and config reloader -- go through the same sinks. `setup()` replaces the root logger's handlers with one that re-emits each record through loguru, so it gets the same format, the same scrubbing, and its `extra=` dict as fields. The logged call site is the library's caller.

- The root logger's other handlers are removed, so nothing is written twice. The root level follows `level`.
- `uvicorn`, `uvicorn.error` and `uvicorn.access` lose their handlers and propagate.
- uvicorn reattaches its handlers whenever a `uvicorn.Config` is built, so build it with `log_config=None` after `setup()`.
- A handler a library attaches after `setup()` still writes unscrubbed, and `logging.basicConfig(force=True)` removes the bridge altogether.

It is on by default. Turn it off with `logger.intercept_stdlib: false` or `setup(intercept_stdlib=False)`, which removes a handler an earlier `setup()` installed as well. The `color`, `caller`, `console` and `intercept_stdlib` keys read as true/false, 1/0, yes/no or on/off. Any other value of `color`, `caller` or `console` raises `ValueError`. Any other value of `intercept_stdlib` warns and leaves it on, because it scrubs stdlib records.

CI and emoji output, the throttle, the record path and the buffered writes are in [logging-output.md](logging-output.md).
