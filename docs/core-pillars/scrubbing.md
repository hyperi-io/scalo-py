# Scrubbing

What the logger redacts and how. `setup()` builds one scrubber and every sink shares it: the message, each field and the traceback pass through it before anything is written, at each level `ScrubConfig.log_levels` leaves on. See [logging.md](logging.md) for the sinks and formats around it.

`LogLevelsConfig` scrubs every level by default, TRACE included, as scalo-rs does. A level set to false, as in `setup(scrub_config=ScrubConfig(log_levels=LogLevelsConfig(trace=False)))`, sends that level's message and traceback to the sinks unscrubbed, and a field with a credential name is the one thing still masked. `ScrubConfig(enabled=False)` and `ScrubConfig(observe_only=True)` leave messages and tracebacks as they are in the same way, and the second still counts what it finds. Both still mask credential-named record fields.

`setup()` reads the same settings from `logger.scrub.*` when no scrubber or `scrub_config` argument is given (see [Excluding one Layer 1 rule](#excluding-one-layer-1-rule)). `ServiceApp` reads that section from the config it loaded, a `--config` file and the app's env prefix included, and passes it as `scrub_config`.

## Scrub architecture

The scrubber is [grippo](https://github.com/hyperi-io/grippo-rs), a Rust library scalo-py calls through its Python binding. `build_scrubber()` turns a `ScrubConfig` into grippo's layers, and grippo runs them in one pass over each message, field and traceback:

- Layer 1 secrets -- switch `secrets`: AWS keys, GitHub tokens, JWTs, private keys, third-party API keys, by gitleaks' own rule set.
- Layer 2 credential pairs -- switch `fields`: `password=...`, `"token":"..."`, `CARGO_REGISTRY_TOKEN=...`, `token = "..."`, bearer tokens, URL passwords, signed URL parameters, refused header values.
- Layer 2 credential fields -- always on: the value under a credential name in a record's fields, a dict or a header pair.
- Layer 3 PII -- switch `pii`: card numbers (Luhn), IBANs (mod-97), emails (literal and percent-encoded), international phone numbers. `logger.scrub.pii.regions` adds grippo's checks for each region named, such as `[au]`.

There is no NLP or NER layer. Each finding becomes its rule's token: `[GITHUB_PAT_REDACTED]`, `[EMAIL_REDACTED]`, and `[CREDENTIAL_FIELD_REDACTED]` for a value masked by its name. With `hash_redaction` every redacted value, credential fields included, becomes `[<RULE>_<32 hex>]`, the first 16 bytes of HMAC-SHA384 over the value. The key is `LOG_SCRUB_HASH_KEY` (prefixed with `<PREFIX>_` under an env prefix, 16 bytes or more) or a random key per scrubber. A credential field keeps the plain `[CREDENTIAL_FIELD_REDACTED]` only where the scrub is names-only (`enabled=False`, `observe_only=True` or a level turned off).

Layer 1 runs the gitleaks configuration grippo ships, and reports what gitleaks would: each rule's entropy threshold, the global allowlist and the rule's own allowlists judge the secret, so `AKIA` followed by sixteen `X` is left alone. The secret is the rule's `secretGroup`, else its first non-empty capture group, else the whole match, so the key name and quoting around it survive. A rule that reads a file path has nothing to read in log text and is left out: grippo lists those in `log_scrub_skipped_rules_total`.

`build_scrubber()` checks every setting against grippo, so an unknown rule id or malformed field path stops startup. grippo compiles the rules on the first scrub, a custom `secrets.config_file` at once. The full scrub and the names-only one are both policies over that one compile, and `SensitiveDataFilter.add_sensitive_fields` builds new policies without compiling again. A failed scrub raises, and the logger writes `<message not logged: ...>`, `<traceback not logged: ...>` or `<fields not logged>` in its place.

`setup()` picks the scrubber through `src/scalo/logger/scrub_resolver.py`: an explicit `scrubber=`, then `scrub_config=`, then the legacy `mask_sensitive` / `masking_level` arguments, then `logger.scrub`, then the defaults. The resolver reads `logger.scrub.*` and the legacy `logger.mask_sensitive_data` from a config dict. `setup()` hands it `get_logging_config()`, which carries `logger.scrub` when set and not `logger.mask_sensitive_data`, so that legacy key does nothing through `setup()`.

```python
from scalo.logger import setup
from scalo.logger.scrub import ScrubConfig, build_scrubber

scrubber = build_scrubber(ScrubConfig(
    hash_redaction=True,    # [EMAIL_a3f5b2c4d6e8f0019c27e4b1d05a6f38] lets you correlate without leaking
))
setup(scrubber=scrubber)
```

## Your own scrubber

`logger.scrub.type` names a scrubber from your own project, which runs on the text these layers leave. See [api/plugins.md](../api/plugins.md#write-a-log-scrubber). In code, `build_scrubber(config, then=yours)` does the same.

`ServiceApp` prints an error that stops it on stderr, through the default scrubber and then through the one your config describes. An error raised before the logger is set up, such as a config file that can't be read, goes through the default one alone.

## Excluding one Layer 1 rule

Layer 1 applies gitleaks' entropy thresholds and allowlists, but a broad rule can still match ordinary log prose that clears them. `generic-api-key` is the likeliest. Drop the offending rule by id and keep the rest of the set running:

```yaml
logger:
  scrub:
    secrets:
      exclude_rules: [generic-api-key]   # a comma-separated string also works, for env vars
```

A `ServiceApp` reads that section from its loaded config. A direct `setup()` call reads it from the process-wide settings, or takes the same rule as an argument. A `logger.scrub` that is not a mapping stops startup, and a null one reads as unset:

```python
from scalo.logger import setup
from scalo.logger.scrub import ScrubConfig, SecretsConfig

setup(scrub_config=ScrubConfig(secrets=SecretsConfig(exclude_rules=frozenset({"generic-api-key"}))))
```

The specific rules still catch the credential formats, so a GitHub token is still `[GITHUB_PAT_REDACTED]` with `generic-api-key` excluded. Layer 2 still masks by key name, so `CARGO_REGISTRY_TOKEN=...` and `token = "..."` stay masked. Do not reach for `patterns: minimal` to silence a false positive: it keeps the rules in `MINIMAL_RULES` (`src/scalo/logger/scrub/chain.py`) and no others, and drops cloudflare, npm and pypi detection with it.

An id the rule set does not hold emits a `RuntimeWarning` at startup (when Layer 1 secrets are on) and excludes nothing. `exclude_rules` applies to `patterns: gitleaks` and `patterns: minimal`.

## grippo's options

These `logger.scrub` keys pass straight to grippo under grippo's names, and the `ScrubConfig` fields match. Rule ids are grippo's, such as `email` or `github-pat`, and `grippo.known_rules()` lists them. Each key is checked at startup. scalo-rs reads these keys with the same types and ignores the rest of `logger.scrub`, so one block serves both.

Each key and what it does:

- `allow` -- gitleaks allowlists (`regexes`, `stopwords`, `regexTarget`, `condition`) every check honours
- `allow_rules` -- the same per rule: `[{rules: [email], stopwords: [example]}]`
- `allow_marker` -- `honour` lets `gitleaks:allow` on a line keep its secrets. Default `ignore`
- `observe_rules` -- rule ids counted and left as written, as `observe_only` does for every rule
- `log_fp`, `skip_log_fp` -- grippo's LogFP members (log values a check would take for PII, such as `epoch_ms`): `log_fp` names those to check like any value, and `skip_log_fp` those to leave alone after it (such as `digit_columns`, checked by default). Either takes `all`
- `except_fields` -- record field paths left as written (`audit.*` for everything below `audit`). It wins over a credential name, and [your own scrubber](#your-own-scrubber) still gets them. grippo records those skips as `excepted_field`, which scalo's `log_scrub_matches_total` does not count
- `pii.regions` -- region codes from `grippo.PII_REGIONS`, each adding that region's national id checks
- `secrets.config_file` -- a gitleaks TOML whose rules replace grippo's bundled set

```yaml
logger:
  scrub:
    allow_rules:
      - rules: [email]
        regexes: ['@example\.com$']
    except_fields: [request.trace_id]
    pii:
      regions: [au]
```

The Layer 2 and Layer 3 detail, with the authorization header and signed URL rules, is in [scrubbing-layers.md](scrubbing-layers.md).

## Metrics

With a metrics manager passed to `setup(metrics=...)`, each scrub counts what it found. `log_scrub_matches_total` and `log_scrub_redactions_total` carry grippo's layer (`secret`, `field`, `text` or `pii`) and the rule's token stem as `type`, such as `EMAIL` or `CREDENTIAL_FIELD`. Under `observe_only`, messages and tracebacks count matches without redacting them, while record fields still redact credential-named values and skip the other layers. `log_scrub_duration_seconds` and `log_scrub_errors_total` time and count the whole pass under `layer="all"`, and `log_scrub_pattern_version` reports `source="grippo"` with grippo's version.

`log_scrub_dropped_total` counts the placeholders a scrub left in a record's fields by `kind`: `max_strings` or `max_nodes` past the field budget, `max_depth`, `cycle`, `unprintable` or `duplicate_keys`. scalo-rs has no field budget, so only scalo-py has it.
