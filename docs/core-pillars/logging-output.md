# Logger output and delivery

Covers CI and emoji output, token-bucket throttling and buffered console writes. Setup, format selection, fields, JSON records, levels and library loggers are in [logging.md](logging.md).

## CI and emoji output

`setup()` adds no emojis and no colours when any of these are set: `CI=true`, `GITHUB_ACTIONS=true`, `GITLAB_CI=true`, `JENKINS_URL`, `CIRCLECI=true`, `TRAVIS=true`. GitHub Actions gets a custom sink that emits workflow commands -- `::error::`, `::warning::`, `::debug::` -- so log messages annotate the run UI. A command's text is percent-encoded, so a traceback stays one annotation, and plain output holding a `::` line goes between `::stop-commands::` markers.

CI mode implies `use_emojis=False`. Override via `setup(ci_mode=False)` if you really need colours in CI. CI turns `auto` into text, and an explicit `json` still writes JSON.

A `logger.ci_mode` config key does nothing: `setup()` honours the `ci_mode` keyword argument or its environment auto-detect and nothing else, so set it there instead.

Level emojis are added to text console output on an interactive terminal: stderr a TTY, `TERM` set and not `dumb`, a UTF-8 locale, and not CI. For file sinks and CI mode, emojis are converted to ASCII tokens. JSON writes them as logged, as scalo-rs does:

| Emoji | Code point | ASCII |
| --- | --- | --- |
| collision | U+1F4A5 | `[FATAL]` |
| cross mark | U+274C | `[ERROR]` |
| warning sign | U+26A0 U+FE0F | `[WARN]` |
| check mark | U+2705 | `[SUCCESS]` |
| green circle | U+1F7E2 | `[PASS]` |
| red circle | U+1F534 | `[FAIL]` |
| repeat arrows | U+1F501 | `[RETRY]` |

The conversion table is `EMOJI_TO_TEXT` in `scalo.logger.logger`. Use `emojis_to_text()` or `strip_emojis()` from `scalo.logger` directly when needed.

## Throttling and the record path

The throttle is scalo-rs's: a token bucket per line signature, off by default. Turn it on with `LOG_THROTTLE_ENABLED=1`, or pass a `ThrottleConfig`, which outranks the environment:

```python
from scalo.logger import ThrottleConfig, logger, setup

setup(throttle=ThrottleConfig(enabled=True, burst=50, rate=1.0))

for n in range(1000):
    logger.error("upstream refused", request_id=f"r{n}")
# The first 50 go out. The bucket then refills at one token a second, and calls past it are dropped.
```

A signature is the level, the call site, the logger name, the message and every field but `request_id`, `trace_id` and `span_id`. Lines that differ only in those three share a bucket, and a line with any other field different gets its own. Each signature starts with `burst` tokens and gets `rate` back a second. A line with no token is dropped and nothing reports it, so count what matters in a metric. `LOG_THROTTLE_BURST` below 1 falls back to 50 and `LOG_THROTTLE_RATE` of 0 or less to 1. In a `ThrottleConfig` built in code, either one resets both. Up to `max_signatures` (10,000) signatures are tracked, and the signature unseen longest goes first.

`rate_limit_similar=True` matches the message with UUIDs, ISO timestamps, hex strings of 8 or more characters, IPv4 addresses, numbers of 4 or more digits, and a number straight after `=` or `#` replaced by placeholders. `order 42` and `order 43` stay distinct, but `order_id=42` and `order_id=43` share a bucket. scalo-rs has no equivalent.

`setup(rate_limit_sec=N)` is deprecated: it logs one warning and maps to `ThrottleConfig(enabled=True, burst=1, rate=1 / N)`, one line a signature every N seconds. See [migrations.md](../migrations.md).

`RateLimitFilter` in `scalo.logger.filters` is a fixed window for one call site, which code puts in front of one event itself. It holds back a repeat inside `period_sec` and ends the next line out with `(suppressed N similar)`.

A record passes the throttle once, whatever number of sinks it reaches. It is then cut to `max_line_bytes` and scrubbed. Its emoji are converted last, before the formatter. A dropped record never reaches the scrubber.

```mermaid
flowchart LR
    accTitle: L4 Detail -- Log record path
    accDescr: A logger call goes to the throttle. A record with no token is dropped. An allowed record is cut to max_line_bytes, scrubbed by layers L1, L2 and L3, gets its emoji conversion and format, and is written by the sink.

    logcall(["logger.info()"])
    rate{"Throttle has<br/>a token?"}
    scrub["Cut if long,<br/>scrub L1, L2, L3"]
    drop["Dropped"]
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

*Figure 1. L4 Detail -- Log record path.* Up: [scalo docs](../README.md).

The sink is stderr, a file, or the GitHub Actions sink in a workflow.

## Buffered log writes

The keys sit under `logger.` (`logging.` is a deprecated alias). A console log call renders its line and queues it, and one writer thread writes whatever is queued in one go. Under load the lines go out together. A quiet service adds no delay, because the writer never waits for more. scalo-rs has the same keys, defaults and drop rules.

| Key | Default | What it bounds |
| --- | --- | --- |
| `buffer.enabled` | `true` | `false` writes each line on its own |
| `buffer.max_records` | `128` | Lines in one write |
| `buffer.max_bytes` | `65536` | Bytes in one write |
| `queue_max_lines` | `16384` | Lines the queue holds |
| `queue_max_bytes` | `8388608` | Bytes the queue holds (8 MiB) |
| `max_line_bytes` | `16000` | Text kept of one record, and where a console line is cut |

With `buffer.enabled` false, the queue and drop rules stay. containerd and Docker split a line longer than `max_line_bytes`, so a text line is cut there, its message first and then its end. A JSON line has the longest strings in `fields` cut first, the message and traceback among them, and gets `fields.truncated: true`. No string is cut below 64 bytes here. A JSON line can stay over the limit when its level has scrubbing off, or when masks make many short fields longer.

- A line that would pass either queue bound is dropped, but an empty queue takes a WARN or above line of any size. DEBUG and INFO drop first, once 20% or less of either bound would be left after the line, so WARN and above still fit. WARN and above wait up to 10 ms for room on a full queue.
- A line from the `security` target or bound with an `audit` field (`logger.bind(audit=True)`), whatever its value, is never dropped by the queue. The throttle can still drop it, so leave `LOG_THROTTLE_ENABLED` unset (it is off by default) or pass `ThrottleConfig(enabled=False)` where audit lines must all arrive. The log level applies to them too: at `LOG_LEVEL=WARNING` an audit line at INFO isn't written.
- `log_lines_dropped_total{level}` counts drops by scalo-rs's level names (`TRACE` to `ERROR`, so WARNING reads `WARN`), and `log_write_errors_total` counts failed writes, when `setup(metrics=...)` is given. A WARN line, "log lines dropped because the log writer fell behind", written straight to the stream, reports drops at most every 10 s and at exit.
- On a pipe (every container's stderr), each write stays within `PIPE_BUF` (4096 bytes on Linux) and splits only between lines. A line up to 4096 bytes is never torn by another worker sharing stderr. A longer line is a write of its own and can still interleave.
- `logger.remove()`, interpreter exit and a forked multiprocessing child's exit drain the queue, giving a stalled stderr 2 s. `logger.complete()` does not wait for it: call `scalo.logger.flush()` before any exit that skips those, such as `os._exit`.

`LOG_ENQUEUE=0` writes each console line in the calling thread instead, which audit logs and pytest fixtures asserting on captured output need. The file sink and the GitHub Actions sink keep loguru's own `enqueue`, and `scalo.logger.flush()` waits for them too.

## Long records

A record that would pass `max_line_bytes` as a JSON line, escapes and punctuation included, is cut before it is scrubbed. This bounds the scrub's work per log line at every sink. The record gets `truncated: true`, and so does a cut OpenTelemetry span or its exception event. `logger.info("upload failed", body="lorem ipsum " * 5000, status=413)` logs these fields, the `...` standing for more of the same:

```json
{"message": "upload failed", "body": "lorem ipsum ... lorem ipsum lorem", "status": 413, "truncated": true}
```

- The longest string is cut first, then the next longest. A cut string ends at a white space, before any secret the cut went through. One with no white space reads `<elided>`. So does a string to cut that holds a JSON object or array.
- Long span names are cut to share a quarter of the line. Each has room for at least 128 bytes.
- At most 16 strings of a record are cut. Any other that is too long reads `<elided>`.
- A list or dict past the scrubber's 64 keys and strings counts as the placeholder it becomes, which doesn't set `truncated`.
- A custom rule can miss a secret at the cut if it needs more than 4,096 characters after it to match.
- A traceback keeps its error and the frames nearest it. `<elided>` stands for the rest. Several long errors, such as an exception group's, share the room. In text format a nested field full of quotes can still push the traceback out.
- If that isn't enough, fields read `<elided>`, the largest first. One with a name over 128 bytes is left out instead. Fields are then left out, the innermost span's first and the record's own last. The message is never left out, but it can be cut or read `<elided>`.
- A log file or GitHub Actions line can be longer by its time, level and call site.

Some values go with the key that says what they are:

- When a key ending in `name`, `key`, `field`, `header`, `type` or `label` is cut or left out, a `value` beside it reads `<elided>`. A lost `cs1Label` hides `cs1` too.
- When the first item of a two-item list is cut, the second reads `<elided>`.
- When a `type`, or a key like it such as `kind`, `scheme` or `object`, is cut or left out, a run of 8 or more digits in the fields and message beside it reads `<elided>`, because it may be a card number. An IPv4 address stays. JSON text, a list, a dict or a number reads `<elided>` whole from 6 digits.

A level whose scrubbing is off isn't cut here. `SensitiveDataFilter` has no limit.
