# Scrubbing

What the logger redacts and how. `setup()` builds one scrubber and every sink shares it: the message, each field and the traceback pass through it before anything is written, at each level `ScrubConfig.log_levels` leaves on. See [logging.md](logging.md) for the sinks and formats around it.

`LogLevelsConfig` scrubs every level by default, TRACE included, as scalo-rs does. A level set to false, as in `setup(scrub_config=ScrubConfig(log_levels=LogLevelsConfig(trace=False)))`, sends that level's message and traceback to the sinks unscrubbed, and a field with a credential name is the one thing still masked. `ScrubConfig(enabled=False)` and `ScrubConfig(observe_only=True)` leave text as it is in the same way, and the second still counts what it finds.

`setup()` reads the same settings from `logger.scrub.*` when no scrubber or `scrub_config` argument is given (see [Excluding one L1 rule](#excluding-one-l1-rule)). `ServiceApp` reads that section from the config it loaded, a `--config` file and the app's env prefix included, and passes it as `scrub_config`.

## Scrub architecture

The scrubber is [grippo](https://github.com/hyperi-io/grippo-rs), a Rust library scalo-py calls through its Python binding. `build_scrubber()` turns a `ScrubConfig` into grippo's layers, and grippo runs them in one pass over each message, field and traceback:

| Layer | `ScrubConfig` switch | Detects |
|-------|----------------------|---------|
| L1 secrets | `secrets` | AWS keys, GitHub tokens, JWTs, private keys, third-party API keys, by gitleaks' own rule set |
| L2 credential pairs | `fields` | `password=...`, `"token":"..."`, `CARGO_REGISTRY_TOKEN=...`, `token = "..."`, bearer tokens, URL passwords, signed URL parameters, refused header values |
| L2 credential fields | always on | the value under a credential name in a record's fields, a dict or a header pair |
| L3 PII | `pii` | card numbers (Luhn), IBANs (mod-97), emails (literal and percent-encoded), international phone numbers. `logger.scrub.pii.regions` adds grippo's checks for each region named, such as `[au]` |

There is no NLP or NER layer. Each finding becomes its rule's token: `[GITHUB_PAT_REDACTED]`, `[EMAIL_REDACTED]`, and `[CREDENTIAL_FIELD_REDACTED]` for a value masked by its name. With `hash_redaction` a secret or PII value becomes `[<RULE>_<32 hex>]`, the first 16 bytes of HMAC-SHA384 over the value, keyed by `LOG_SCRUB_HASH_KEY` (16 bytes or more) or a random key per scrubber. A value masked by its name keeps the plain token.

L1 runs the gitleaks configuration grippo ships, and reports what gitleaks would: each rule's entropy threshold, the global allowlist and the rule's own allowlists judge the secret, so `AKIA` followed by sixteen `X` is left alone. The secret is the rule's `secretGroup`, else its first non-empty capture group, else the whole match, so the key name and quoting around it survive. A rule that reads a file path has nothing to read in log text and is left out: grippo lists those in `log_scrub_skipped_rules_total`.

`build_scrubber()` checks every setting against grippo, so an unknown rule id or a malformed field path stops startup. grippo compiles the rules on the first scrub. The full scrub and the names-only one are both policies over that one compile, and `SensitiveDataFilter.add_sensitive_fields` builds new policies without compiling again. A scrub that fails raises, and the logger writes `<message not logged: ...>` in place of the text.

`setup()` picks the scrubber through `src/scalo/logger/scrub_resolver.py`: an explicit `scrubber=`, then `scrub_config=`, then the legacy `mask_sensitive` / `masking_level` arguments, then `logger.scrub`, then the defaults. The resolver reads `logger.scrub.*` and the legacy `logger.mask_sensitive_data` from a config dict. `setup()` hands it `get_logging_config()`, which carries `logger.scrub` when set and not `logger.mask_sensitive_data`, so that legacy key does nothing through `setup()`.

```python
from scalo.logger import setup
from scalo.logger.scrub import ScrubConfig, build_scrubber

scrubber = build_scrubber(ScrubConfig(
    hash_redaction=True,    # [EMAIL_a3f5b2c4d6e8f0019c27e4b1d05a6f38] lets you correlate without leaking
))
setup(scrubber=scrubber)
```

## Excluding one L1 rule

L1 applies gitleaks' entropy thresholds and allowlists, but a broad rule can still match ordinary log prose that clears them. `generic-api-key` is the likeliest. Drop the offending rule by id and keep the rest of the set running:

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

The specific rules still catch the credential formats, so a GitHub token is still `[GITHUB_PAT_REDACTED]` with `generic-api-key` excluded. L2 still masks by key name, so `CARGO_REGISTRY_TOKEN=...` and `token = "..."` stay masked. Do not reach for `patterns: minimal` to silence a false positive: it keeps the rules in `MINIMAL_RULES` (`src/scalo/logger/scrub/chain.py`) and no others, and drops cloudflare, npm and pypi detection with it.

An id the rule set does not hold raises a `RuntimeWarning` at startup and excludes nothing. `exclude_rules` applies to `patterns: gitleaks` and `patterns: minimal`.

## grippo's options

These `logger.scrub` keys pass straight to grippo under grippo's names, and the `ScrubConfig` fields match. Rule ids are grippo's, such as `email` or `github-pat`, and `grippo.known_rules()` lists them. Each key is checked at startup. scalo-rs reads these keys with the same shapes and ignores the rest of `logger.scrub`, so one block serves both.

| Key | Does |
|-----|------|
| `allow` | gitleaks allowlists (`regexes`, `stopwords`, `regexTarget`, `condition`) every check honours |
| `allow_rules` | the same per rule: `[{rules: [email], stopwords: [example]}]` |
| `allow_marker` | `honour` lets `gitleaks:allow` on a line keep its secrets. Default `ignore` |
| `observe_rules` | rule ids counted and left as written, as `observe_only` does for every rule |
| `log_fp`, `skip_log_fp` | which of grippo's LogFP members (log values a check would take for PII, such as `epoch_ms`) are checked like any value, or `all` |
| `except_fields` | record field paths left as written, `audit.*` for everything below `audit`. It wins over a credential name, and what it hides is still counted |
| `pii.regions` | region codes from `grippo.PII_REGIONS`, each adding that region's national id checks |
| `secrets.config_file` | a gitleaks TOML whose rules replace grippo's bundled set |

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

## Layer 2 field-name regex

A key is masked when its last words spell a field in `SENSITIVE_FIELDS`, case-insensitively, as grippo reads names. Separators and camelCase split the words, so `CARGO_REGISTRY_TOKEN=...`, `x-api-key: ...`, `secretAccessKey=...` and `PGPASSWORD=...` all mask, and `TokenElevationType`, `token_count`, `max_tokens`, `tokenizer`, `mapping`, `author` and `oauth` keep their values. A trailing `value`, `values`, `pem`, `hash`, `b64`, `base64`, `enc`, `encrypted`, `raw`, `data`, `primary` or `secondary` is read past (`api_token_value`). A trailing version or number word goes too (`api_key_v2`, `apiKey2`, `client_secret_01`), up to four trailing words in all. A field of six letters or more may end the last word part-way or take a plural `s` (`PGPASSWORD`, `passwords`). A shorter one such as `pass` or `token` may not end a word part-way, and its plural (`tokens`, `max_tokens`) masks any value but a number: `tokens=FAKE` masks and `max_tokens=4096` stays. A number is digits with one optional fraction, less spaces and a pair of double quotes. A name under which an object or array sits masks the whole of it. `auth` matches as a last word (`aws_auth`), and bare `session` and `private` are not fields.

One rule decides every case: grippo's, which `scalo.logger.filters.is_credential_name` calls with the fields `add_sensitive_fields` added. Record fields, dicts, message text and Kafka config reprs are all read by it. A bare `key`, `keys`, `value` or `values` is a credential when the name of the mapping or list holding it is one, and is otherwise read with that name in front of it, so `client_auth={"key": ...}` and `tls={"key": ...}` and `accepted_headers=[{"values": [...]}]` mask but `partitioner={"key": ...}` does not.

| Format | Input | Output |
|-------|-------|--------|
| env, form data | `JFROG_TOKEN=abc` | `JFROG_TOKEN=[CREDENTIAL_FIELD_REDACTED]` |
| TOML, INI | `token = "abc def"` | `token = [CREDENTIAL_FIELD_REDACTED]` |
| JSON | `{"CARGO_REGISTRY_TOKEN": "abc"}` | `{"CARGO_REGISTRY_TOKEN": "[CREDENTIAL_FIELD_REDACTED]"}` |
| Python repr | `{'password': 'abc'}` | `{'password': [CREDENTIAL_FIELD_REDACTED]}` |
| YAML, HTTP header | `x-auth-token: abc` | `x-auth-token: [CREDENTIAL_FIELD_REDACTED]` |
| header value httpx refused, any auth scheme, bytes or str form | `Illegal header value b'SSWS abc\nX: 1'` | `Illegal header value b'[CREDENTIAL_FIELD_REDACTED]'` |

## Values L2 masks whole

The password in `scheme://user:password@host` is masked up to the last `@` a host follows, so one holding `@`, `/`, `?` or `#` is masked whole. Nothing tells such a password from an `@` later in the path or query, so `https://u:p@host/x?to=ops@example.com` is masked through to `example.com`. `grippo.mask_url_userinfo(text, mask, keep_user=True)` applies the same rule to any string, and `keep_user=False` masks the whole `user:password`. `grippo.url_passwords(text)` returns every non-empty password that call masks, in order, read by the same scanner, so code that checks or rejects a URL password needs no pattern of its own. `scalo.grippo` re-exports every public grippo name, so an app imports them from scalo and needs no grippo pin of its own.

A quoted value after `=`, or a single-quoted one after `:`, is masked whole with its quotes. A double-quoted JSON value keeps its quotes so the line stays valid JSON. A quoted value runs to the first quote no backslash escapes, so `password="a\"b"` and `{"password": "a\"b"}` are masked whole. One with no such quote is masked to its next quote. One with no closing quote at all is masked to the end of its line, or, for a double-quoted value after `:`, which may cross lines, to the end of the text short of a line break that ends it. Whitespace around `=` never crosses a line, and `==` and `=>` are not read as assignments.

A `Name(...)` value, as a Rust `Debug` dump or a Python repr writes one, is masked whole up to its closing parenthesis, so `db_password: Some("a b")` and `token=Token(value='a b')` leave nothing of the value behind. The name is letters, digits and `_`. Parentheses nest, and a quoted string inside may hold `)` and span lines. It closes at its first quote no backslash escapes or, with none left in the text, at its next quote. A value that does not close within 4096 UTF-8 bytes is masked to the end of the text, short of a line break that ends it.

These rules are checked against scalo-rs's credential-masking corpus, copied as `tests/fixtures/patterns/credential_masking_parity.json`.

`SensitiveDataFilter` in `scalo.logger.filters` is a stdlib `logging.Filter` that masks a record's message and arguments the same way. Add custom fields for every masking path with `SensitiveDataFilter.add_sensitive_fields({"employee_id", "ssn"})`. Names lower-case by ASCII rules, as in scalo-rs. A name with no ASCII letter or digit raises `ValueError`, because grippo would match it to nothing.

## Layer 3 email addresses

L3 redacts an email address written literally or percent-encoded, the way a URL or an HTTP or IdP error writes it: `@` as `%40` or `%2540`, and `+` in the local part as `%2B` or `%252B`, hex in either case. The address alone is replaced, so an escape before it survives:

| Input | Output |
|-------|--------|
| `userKey=sentinel.user%40example.com` | `userKey=[EMAIL_REDACTED]` |
| `filter=login%20eq%20%22sentinel.user%40example.com%22` | `filter=login%20eq%20%22[EMAIL_REDACTED]%22` |
| `next=%253Fuser%253Dsentinel.user%2540example.com` | `next=%253Fuser%253D[EMAIL_REDACTED]` |
| `discount=50%40off` | unchanged, no dot in the domain |
| `pkg@1.2.3`, `lodash%404.17.21` | unchanged, no letter in the last domain label |
| `user@10.0.0.1` | unchanged, an IPv4 host is not an email domain |

Both forms need a local part, a separator and a dotted domain with a letter in its last label. Package version pins and npm or pip specs therefore pass through, and so does `user@10.0.0.1`.

L3 cannot detect an opaque provider user id such as Okta's `00u1sentinel2abc3`. Mask it by field name: `SensitiveDataFilter.add_sensitive_fields({"okta_user_id"})` masks a bound `okta_user_id` field and `okta_user_id=...` in message text.

## Authorization headers

L2 masks the scheme and credentials after a key holding `authorization`, such as `Proxy-Authorization` or `HTTP_AUTHORIZATION`, so `Authorization: SSWS abc` becomes `Authorization: [CREDENTIAL_FIELD_REDACTED]`. The credentials are comma-separated items, so a `Digest username="u", response="r"` list goes whole. An item runs to white space, `,`, `}` or `"`, takes a quoted string after `=` whole, and never crosses a line, so `Authorization: Basic abc status=401` keeps `status=401`. After `=` an item ends at `&` as well, which separates form fields there, so `Authorization: SharedAccessSignature sr=x&sig=y` masks whole, but `authorization=Basic abc&page=2` keeps `&page=2`. Prose with no `:` or `=` after the word is left alone, but `authorization_url=https://idp/authorize next=1` loses `next=1` as well.

After any other credential key, an unquoted value starting with an authentication scheme is read the same way, so `x-api-key: Token abc` and `header_value=Basic abc` mask whole. The schemes are the IANA registry's (`Basic`, `Bearer`, `Concealed`, `Digest`, `DPoP`, `GNAP`, `HOBA`, `Mutual`, `Negotiate`, `OAuth`, `PrivateToken`, `SCRAM-SHA-1`, `SCRAM-SHA-256`, `vapid`) and `ApiKey`, `AWS4-HMAC-SHA256`, `NTLM`, `SharedAccessSignature`, `SharedKey`, `SharedKeyLite`, `Splunk`, `SSWS` and `Token`, in any case. A value starting with any other word keeps the word after it, so `password: abc later` keeps `later`, but `auth=basic user=bob` loses `user=bob`.

## Double-colon keys and signed URLs

A key and its value may be joined by `::`, and L2 reads the value after both colons, so `password::abc` becomes `password::[CREDENTIAL_FIELD_REDACTED]`.

scalo-rs leaves a Hiera-style key such as `profile::db::password: x` in clear, an accepted divergence, because in its text logs a `module::path: value` line reads exactly like a log target and it cannot tell the two apart.

L2 masks the value of `sig`, `X-Amz-Signature`, `X-Amz-Security-Token` and `X-Goog-Signature`, written in any case right after `?` or `&` and followed by `=`, up to the next `&`, white space, quote or the end of the text. So an Azure SAS URL keeps everything but its `sig=`, and S3 and GCS presigned URLs lose their signatures. A longer name holding `sig`, such as `signal=`, `design=` or `?signature_type=`, is left alone.

## Metrics

With a metrics manager passed to `setup(metrics=...)`, each scrub counts what it found. `log_scrub_matches_total` and `log_scrub_redactions_total` carry grippo's layer (`secret`, `field`, `text` or `pii`) and the rule's token stem as `type`, such as `EMAIL` or `CREDENTIAL_FIELD`. `observe_only` counts matches and redacts nothing. `log_scrub_duration_seconds` and `log_scrub_errors_total` time and count the whole pass under `layer="all"`, and `log_scrub_pattern_version` reports `source="grippo"` with grippo's version.

`log_scrub_dropped_total` counts the placeholders a scrub left in a record's fields by `kind`: `max_strings` or `max_nodes` past the field budget, `max_depth`, `cycle`, `unprintable` or `duplicate_keys`. scalo-rs has no field budget, so only scalo-py has it.
