<!-- doc-age: history -->

# Migrations

Behaviour and API changes that need a consumer adjustment, indexed by the scalo release where each first ships. Moving over from `hyperi-pylib` has its guide, [migrating-from-hyperi-pylib.md](migrating-from-hyperi-pylib.md).

## 2.32.68 -- A YAML value its tag can't read is a YAML error (BEHAVIOUR CHANGE)

A value such as `!!bool maybe`, `!!int ''` or `!!timestamp soon` raised `KeyError`, `IndexError` or `AttributeError`. One in any file of a `DirectoryConfigStore` stopped it from starting or refreshing. The store now treats that file as one that doesn't parse: it logs a warning and keeps the last good version, if it has one. In a settings file it is the `ValueError` that names the file.

The message gives the tag, line and column and leaves the value out, because a bad number or date was quoted in the log.

**Consumer adjustment** -- none, unless code matches the text of these errors.

## 2.32.68 -- A malformed table no longer outlives its branch (BEHAVIOUR CHANGE)

After a switch to another existing branch, `DirectoryConfigStore` went on serving the old branch's values for a table whose file didn't parse or couldn't be read. That table is gone now until its file parses, and its callbacks get an empty dict. The next refresh does the same after a `git checkout` outside the store. A refresh on the same branch still keeps the last good version.

**Consumer adjustment** -- none, where every table on a branch parses.

## 2.32.68 -- A Kafka producer works again after a fatal error (BEHAVIOUR CHANGE)

An error that ends a librdkafka client for good made every later `send` on a `KafkaProducer` or `AsyncKafkaProducer` fail until the process restarted. The error is still raised, and the next `send` now goes out on a new client. See [transport/kafka.md](transport/kafka.md#kafkaproducer).

A `flush` or `poll` of more than 0.2 s that met such an error raised `SystemError`, and the delivery callbacks it ran failed. It raises `KafkaException`, and the callbacks run with their errors.

A delivery callback that called `send`, `poll` or `flush` could abort the whole Python process, on an assertion in confluent-kafka, when its client had another report ready. `send` no longer runs callbacks there, and `poll` and `flush` only wait.

**Consumer adjustment** -- code that builds a new producer after a fatal error can drop that. A record sent again after one can arrive twice.

## 2.32.67 -- `batch_get` drops a secret the provider rejects (BEHAVIOUR CHANGE)

A secret a batch found gone or forbidden stayed in the cache, so a later outage served it. It is dropped now, as a single read drops it, and AWS's per-secret errors count. Changing a secret through the manager now drops it under every path that names it, such as OpenBao's `secret/db` and `secret/data/db`, a GCP secret's short and full names, or an Azure name in another letter case. When a batch or the refresh can't remove a dropped secret's cache file, it logs that, and the refresh goes on. That manager doesn't read the file again.

`close()` no longer waits for the rest of a refresh. It waits up to 10 seconds for the read under way, then cancels it and waits 10 more.

Disk cache files for an OpenBao path such as `secret/data/db`, a short GCP name and an Azure name with a capital have new names, so the first read of one after the upgrade goes to the server. An older scalo sharing the directory keeps reading its own.

**Consumer adjustment** -- a provider of your own where two paths name one secret overrides `canonical_path`.

## 2.32.66 -- A quoted number under `secrets` is read as a number (BEHAVIOUR CHANGE)

`cache.ttl_secs: "60"` raised `TypeError` at the second read of a secret. The cache ages, each provider's `timeout_secs`, `conflict_retries` and `recovery_window_days` now take a quoted number. Except for `recovery_window_days`, a value that isn't a number of 0 or more logs a warning and gives the default, and so does a `SECRETS_CACHE_TTL` that isn't, which raised `ValueError`. `null` gives the default as well, where a `null` timeout set no limit on AWS, GCP and Azure.

`timeout_secs: 0` sets no limit on Kubernetes as well, where every call timed out at once. `cache.refresh_interval_secs: 0` turns the background refresh off, where it left the jitter alone to space the reads.

A secret refused or deleted while another read of it fails is no longer served stale.

An `expression` flag takes the quoted words `true` and `false`.

**Consumer adjustment** -- write `timeout_secs: 0` for no limit.

## 2.32.66 -- A nested YAML merge gives the nearest value (BEHAVIOUR CHANGE)

PyYAML 6.0.4 and 6.0.5 each read one form of nested merge wrongly. On 6.0.4, a block that merged another with `<<`, overrode one of its keys and was then merged into a third gave the overridden value. scalo now merges blocks itself, for `DirectoryConfigStore`, rule files, Kafka config files, OpenAPI documents, `merge_files` and `get_target_config`. Settings files were never affected. Merges past 1,000,000 pairs in one document are an error.

PyYAML 6.0.5 is the minimum, which makes an integer with over 1,000 base-60 places an error (CVE-2026-142207).

**Consumer adjustment** -- a service that merges YAML two levels deep checks the values it gets. Code of its own that calls `yaml.safe_load` still gets PyYAML's.

## 2.32.66 -- `scalo[mcp]` needs mcp 2.4.1 (BEHAVIOUR CHANGE)

An MCP request with a lone surrogate, or JSON nested past the parser's limit, gets HTTP 400 and JSON-RPC error -32700. A lone surrogate was a tool error naming the argument.

**Consumer adjustment** -- a client that sends JSON nested past about 200 levels flattens it.

## 2.32.65 -- An unknown section under `secrets` is an error (BEHAVIOUR CHANGE)

`SecretsManager.from_config` ignored a section it had no provider for, so a misspelt `openboa` failed at the first read. It now raises `ValueError` naming the section and the providers there are. A section or source key is read in any case, as an env var sets it.

**Consumer adjustment** -- a service that passes `from_config` a dict with keys of its own takes them out first.

## 2.32.65 -- Your own `SecretProvider` subclass needs a `cache_identity` to be cached on disk (BEHAVIOUR CHANGE)

Two subclasses with none shared one disk cache entry, so one could read the other's secret. Such a provider is now cached in memory alone. One that has its own, a `FileProvider` subclass included, no longer shares entries with the built-in.

**Consumer adjustment** -- give a subclass a `cache_identity` to have its disk cache back. After the upgrade its first read goes to the backend.

## 2.32.65 -- Secrets providers from your own project (additive)

`Plugins.register_secrets` adds a provider under a name config picks, and `plugins check` tests it. See [api/plugins.md](api/plugins.md).

A `SecretProvider` subclass needs only `name` and `get_sync`. `SourceConfig.provider` may be a plug-in's name.

## 2.32.65 -- `ServiceApp.plugins` and `ProviderType` (BEHAVIOUR CHANGE)

`plugins` is now a hook of `ServiceApp`. A subclass that defines a `plugins` of its own, and returns something other than a `Plugins`, stops `run` and `config-check` with a `ConfigError`. One set on the instance is left alone.

`ProviderType` is a `StrEnum`, so `str(ProviderType.FILE)` is `file`, where it was `ProviderType.FILE`, and a member equals its text.

**Consumer adjustment** -- rename a `plugins` of your own. Code that prints a `ProviderType` or keys a dict by both forms checks what it gets.

## 2.32.65 -- A crash is logged with its traceback (BEHAVIOUR CHANGE)

An uncaught error in `run_service` or `run_service_async` left one plain line on stderr, `fatal: <message>`. A `ServiceApp` now logs it first at CRITICAL with its traceback, in the log's own format. An uncaught error in a thread is logged at ERROR and printed, scrubbed, on stderr, where Python printed it unscrubbed. A `CliError`, `ServiceError` included, still prints as its message alone.

The traceback is a log line, so `logger.scrub.enabled: false` or `log_levels.error: false` leaves it unmasked. The `fatal:` line is masked either way.

**Consumer adjustment** -- an app that turns scrubbing off keeps secrets out of its errors. An app that sets `threading.excepthook` before `run` keeps its own.

## 2.32.65 -- `KafkaAdmin` raises one error type (BEHAVIOUR CHANGE)

`list_topic_names()` and `committed_offsets()` let a `KafkaException` through when the broker didn't answer. Both now raise `KafkaAdminError`, as the other calls do. `committed_offsets()` also raises it for a topic that doesn't exist or can't be described, where it returned `{}`. It and `group_offsets()` raise it for a partition the broker refuses, where they left the partition out. An offset reset that gets no answer raises `KafkaTimeoutError`, now for its commit too.

**Consumer adjustment** -- a caller that catches `KafkaException` around either one catches `KafkaAdminError`.

## 2.32.65 -- `DirectoryConfigStore` reports a file that appears (BEHAVIOUR CHANGE)

An `on_change` callback never fired for a table whose file first appeared after the store started, or was removed and put back. It now does, as in scalo-rs. Removing a table that was empty no longer calls it, because nothing changed. A write during a callback can call it twice with the newest data, and its last call always has that. A write waits for a refresh that is reading the files.

**Consumer adjustment** -- a callback that relied on the first version of a new file being silent now gets it, and one called twice with the same data does no harm.

## 2.32.65 -- A reply that declares a body over the limit is refused unread (BEHAVIOUR CHANGE)

`HttpClient` read a body up to `max_response_bytes` before it raised `ResponseTooLargeError`. It now raises at once where `Content-Length` is over the limit, so a reply that declares more than it sends is refused too.

**Consumer adjustment** -- none.

## 2.32.65 -- A log scrubber from your own project (additive)

`Plugins.register_scrubber` adds a scrubber that `logger.scrub.type` picks by name, and `plugins check` tests it. It runs on the text scalo's own scrubber leaves. See [api/plugins.md](api/plugins.md).

A scrubber passed as `setup(scrubber=...)` with no `scrub_value` of its own now gets each number in a record's fields as text too. Two field names it masks alike are numbered, where the second replaced the first.

## 2.32.65 -- A Kafka provider from your own project (additive)

`Plugins.register_kafka` adds a `KafkaProvider` that `provider_config` and the tool configs find by name, given `plugins=`. `plugins check` tests it. See [api/plugins.md](api/plugins.md).

`provider_config` and `emit_librdkafka_properties` now include a provider's `transport_overrides()`. No built-in has any.

## 2.32.65 -- `kafka.providers.validate` refuses two more logins (BEHAVIOUR CHANGE)

`validate` reads the protocol and mechanism in any case, so `sasl_plaintext` with `plain` is refused as its upper-case form was. It also refuses `SASL_PLAINTEXT` without a mechanism, as it does `SASL_SSL`.

**Consumer adjustment** -- a caller of `validate` that passes either login gives it TLS or a mechanism.

## 2.32.65 -- A metrics backend from your own project (additive)

`Plugins.register_metrics` adds a backend that `metrics.backend` picks by name, and `plugins check` tests it. `MetricsBackend` is exported from `scalo.metrics`, and a subclass needs only `counter`, `gauge` and `histogram`. See [api/plugins.md](api/plugins.md).

## 2.32.65 -- `create_metrics` reads the backend from `backend_config` (BEHAVIOUR CHANGE)

A `backend` key in `backend_config` was ignored. It now picks the backend, after `backend=` and `METRICS_BACKEND` and before `settings.metrics.backend`, so a caller that passes its `metrics` section gets the backend the section names.

**Consumer adjustment** -- a caller whose `backend_config` says `prometheus` while it ran on OpenTelemetry stops pushing over OTLP. Take the key out to keep the push.

## 2.32.64 -- A systemd service's own limits are reported (BEHAVIOUR CHANGE)

`container_memory_limit_bytes`, `container_memory_usage_bytes` and the other `container_*` metrics now read `MemoryMax` and `CPUQuota` on a systemd service or a slice above it, as scalo-rs 2.15.1 does. They were read where a container has them, so a service had none. See [core-pillars/metrics.md](core-pillars/metrics.md).

**Consumer adjustment** -- on the Prometheus backend, a service with either limit that registers a `container_*` metric of its own under one of these names renames or drops it, or it fails at start with `ValueError`. A dashboard that takes `container_*` to mean a container needs another test for one.

## 2.32.64 -- Each certificate near its expiry has its own warning (BEHAVIOUR CHANGE)

A TLS listener warned once a day about the first certificate to expire and counted the others. Each one within 30 days of its expiry now has a warning a day, as in scalo-rs 2.15.1. A reload doesn't repeat it, though a new certificate near its expiry gets one at once.

**Consumer adjustment** -- none.

## 2.32.62 -- A TLS listener reports when its certificates expire (additive)

A context from `server_ssl_context` given `metrics=` sets `tls_certificate_expiry_timestamp_seconds{listener, certificate}`, the metric scalo-rs 2.14.90 added. With or without `metrics=`, it logs a warning a day from 30 days before the expiry. The `metrics` extra installs `cryptography` 50.0.0 or later to read the dates. See [api/crypto.md](api/crypto.md#certificate-expiry).

A certificate or client CA the app loads into the context while a reload runs is kept. The new context could go into service without it.

**Consumer adjustment** -- none. Alert on `tls_certificate_expiry_timestamp_seconds - time()`, and pass `connection=` to name the listener.

## 2.32.61 -- No scalo-rs feature adds an APT package (API CHANGE)

scalo-rs 2.14.91 compiles libgit2 into the binary. `libgit2_runtime_package` is gone, and `NativeDepsContract.for_scalo_features` returns no package for `directory-config-git`, or for any other feature. It no longer raises `ValueError` for a `distro_codename` it doesn't know.

**Consumer adjustment** -- run `generate-artefacts`. An app whose Rust core is on scalo-rs 2.14.90 or older, with `directory-config-git` linked to the distro's libgit2, adds that package itself: `deps.apt_packages.append("libgit2-1.9")` on resolute or trixie, `libgit2-1.5` on bookworm, `libgit2-1.7` on noble, `libgit2-1.1` on jammy or `libgit2-28` on focal.

## 2.32.61 -- An OTLP endpoint whose query ends in the signal path and a slash is sent as written (BEHAVIOUR CHANGE)

2.32.60 added the signal path to `https://gateway.example/forward?url=http://collector:4318/v1/traces/`, before the `?`. It now sends it as written, as it does without the last slash. An endpoint with the signal path before the `?` loses a slash after that path, whatever its query ends in.

**Consumer adjustment** -- none for a gateway that forwards. An endpoint whose query ends that way for another reason, such as `https://collector.example/otlp?tenant=/v1/traces/`, moves to `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, each with its full URL.

## 2.32.60 -- An APT repo's `keyring` must be an absolute path ending in `.gpg` (BEHAVIOUR CHANGE)

An empty `keyring`, a relative path, a directory or a path with a space passed validation and the image build failed. The contract now rejects each one, naming the field. It also rejects `.asc`, because the build writes the key in binary and APT reads that name as text. Each part of the path takes letters, digits, `.`, `_` and `-`, and can't start with a dot. A `keyring` in a directory the base image doesn't have also failed the build, which now makes the directory.

The container manifest lists a repo's `install_env` when it has one, and the contract's `distro_codename` for a repo with no `codename`. It left the first out and wrote the second as empty.

**Consumer adjustment** -- run `generate-artefacts`. Give each `keyring` an absolute path ending in `.gpg`, such as `/usr/share/keyrings/vendor.gpg`.

## 2.32.60 -- A pushed gauge loses `_ratio` from its name (BEHAVIOUR CHANGE)

Every counter and gauge was pushed over OTLP with the unit `1`, and so was a histogram not in seconds. On a gauge that marks a ratio, so Prometheus stored `process_open_fds` as `process_open_fds_ratio`. They are pushed with no unit now. The scraped `/metrics` names don't change.

**Consumer adjustment** -- take the added `_ratio` off the names of pushed gauges in dashboards and alerts.

## 2.32.60 -- An OTLP endpoint can have a query (BEHAVIOUR CHANGE)

Under HTTP the signal path went after the query, so `https://gateway.example/otlp?tenant=a` sent to `/otlp?tenant=a/v1/traces`. The path now goes before the `?`, for metrics and spans.

**Consumer adjustment** -- an endpoint that needs the path at the end of its query, such as `https://gateway.example/forward?url=http://collector:4318`, moves to `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, each with its full URL. Those are sent as written.

## 2.32.59 -- The HTTP client is httpx2, and it limits a response's size (API CHANGE)

`HttpClient`, `AsyncHttpClient` and `in_cluster_client()` return `httpx2` responses and raise `httpx2` errors. httpx through 0.29.0 unpacks a small compressed reply into any amount of memory ([GHSA-f8mw-528c-5fc8](https://github.com/advisories/GHSA-f8mw-528c-5fc8)) and has no fix. The `http`, `secrets-vault` and `secrets-kubernetes` extras install `httpx2` 2.18.0 or later and no longer install `httpx`, and nor does `dev`. The `mcp` extra needs 2.18.0 too, up from 2.13.1.

`HttpClient` and `AsyncHttpClient` raise `scalo.http.ResponseTooLargeError` for a response body over 100 MiB, unpacked. The OpenAPI CLI's `ScaloHttpTransport` has the same limit, and reports it as `reply_too_large`, not to be retried. A generated CLI also reports a write that may have reached the API and got no answer, or a 5xx other than 503, as not to be retried, and prints a report rather than a traceback for a request it can't send (`not_sent`, `origin_refused`) or a reply it can't use (`bad_reply`). `in_cluster_client()` and the secrets providers have no limit. The version check reads at most 64 KiB.

**Consumer adjustment** -- check each of these. The `__cause__`, version check and logger ones raise no error.

- Change `except httpx.X` around a scalo call to `except httpx2.X`, and pass scalo an `httpx2` transport, timeout, limits or `auth`. An `httpx` one doesn't work. `ServiceAccountAuth` goes on an `httpx2` client.
- Event hooks get `httpx2` requests and responses. A response hook runs once the body is read, so it uses `response.content`, and `iter_raw()` fails.
- A secrets error's `__cause__` is an `httpx2` error, so an `isinstance` check against `httpx` is False.
- The version check needs `httpx2`. An app that installed `httpx` for it installs `scalo[http]`, or the check is skipped.
- An app that set the `httpx` or `httpcore` logger to INFO or DEBUG to see scalo's requests sets `httpx2` or `httpcore2`.
- With `crypto_profile=None`, `httpx2` checks certificates against the operating system's CA store. `httpx` used certifi's.
- For a larger reply, set `max_response_bytes` on the client or `http_client.max_response_bytes` in the cascade.
- An app that imports `httpx` itself lists it in its own dependencies, and tests on `httpx_mock` need pytest-httpx 1.0.0.

## 2.32.59 -- Secrets providers list, update and fail more exactly (BEHAVIOUR CHANGE)

- AWS: a tag filter lists only secrets with that key and value on one tag. It listed a secret with the two on different tags, and `env=production` for `env=prod`.
- GCP: `prefix` matches the start of a name. It matched anywhere in it.
- GCP: rejected credentials raise `ProviderError` from every call, as `get` already did. The others raised its subclass `SecretPermissionError`.
- GCP: an `update()` that writes the value and can't read the secret back succeeds, with no tags in its metadata. It raised, and each retry added a version.
- GCP: an async call works on each event loop. Calls after a second `asyncio.run` failed.
- Azure: `update()` keeps the secret's tags.
- File: listing, updating or deleting under a directory this process may not reach raises `SecretPermissionError`. `list` raised `PermissionError` or returned nothing, and the other two raised `SecretNotFoundError`.
- OpenBao: a service account token file this process can't read raises `AuthenticationError`, where it raised `OSError`.
- Kubernetes: a write an admission webhook denies with 403 raises `ProviderError` naming the webhook, where it raised `SecretPermissionError` with a Role hint.
- Kubernetes: the error for an invalid write leaves out the API server's message, which can quote the Secret's data.
- Kubernetes: with no `namespace` or `api_server` set, a disk cache entry is keyed by the pod's own. Two pods sharing a cache directory could read each other's Secret. The first read after the upgrade goes to the API server, so it has to be reachable.
- A disk cache directory that cannot be created logs a warning and turns the disk cache off. It raised `OSError`.

**Consumer adjustment** -- code that catches `SecretNotFoundError` from a file delete or update catches `SecretPermissionError` too. Code that catches `SecretPermissionError` for rejected GCP credentials catches `ProviderError`.

## 2.32.59 -- `merge_files` no longer changes a second key that shares a YAML anchor (BEHAVIOUR CHANGE)

Merging into a nested list or mapping behind a YAML anchor also changed the other keys on that anchor. Only the key the source sets changes.

A JSON or YAML file with a list, text, number or boolean at its top level raises `ValueError` naming the file. YAML `[]`, `false`, `0` and `""` and JSON `[]` and `""` used to merge as empty. `merge_files` names the file a syntax error is in, where it always named the source. A list of sources merged into a file with no extension keeps every source, where it could keep only the last. scalo no longer depends on `mergedeep`.

**Consumer adjustment** -- a config file with nothing in it holds `{}`, or nothing at all for YAML. An app that imports `mergedeep` lists it in its own dependencies.

## 2.32.58 -- A Kafka consumer checks a full queue again after 50 ms (BEHAVIOUR CHANGE)

`CONSUMER_DEFAULTS` sets `fetch.queue.backoff.ms: 50`. librdkafka's default is 1000, so an app that emptied the queue sooner had nothing to read for up to a second.

**Consumer adjustment** -- none. An app that sets `fetch.queue.backoff.ms` keeps its value.

## 2.32.58 -- An APT repo's signing key is fetched in its own Dockerfile stage (BEHAVIOUR CHANGE)

A contract with an `AptRepoContract` gets an `apt-keys` stage. The key fetch adds no `curl` or `gnupg` to the runtime image. The runtime stage installed both and then ran `apt-get autoremove`, which kept a tool another package recommends and took packages of the base image that nothing needed.

**Consumer adjustment** -- run `generate-artefacts`. An app that calls `curl` or `gpg` lists it in `apt_packages`. A development image has `curl` and no longer has `gnupg`.

## 2.32.58 -- A pinned APT repo trusts only the key its `key_fingerprint` names (BEHAVIOUR CHANGE)

The keyring held every key in the downloaded file, so APT trusted a second key beside the pinned one.

**Consumer adjustment** -- run `generate-artefacts`. Where the repository signs with another key in the file, pin that key. A `key_fingerprint` that names a subkey fails the build. Give the primary key's.

## 2.32.58 -- Two APT repos can't share a keyring name, and a malformed `key_fingerprint` is refused (BEHAVIOUR CHANGE)

The file name without its extension names the repository's sources list, so one list overwrote the other. With one `keyring` path for both, the image build failed.

A `key_fingerprint` takes 40 or 64 uppercase hex digits with no spaces, or is empty. Any other value failed the image build.

**Consumer adjustment** -- give each `AptRepoContract` a `keyring` with a file name of its own, and write its `key_fingerprint` in uppercase with no spaces.

## 2.32.58 -- scalo needs grippo 0.5.12, which masks more credentials (BEHAVIOUR CHANGE)

These log values are masked:

- A credential in quotes after an auth scheme, under any key, as in `X-Upstream: Basic "dXNlcjpwYXNz"`.
- Every line of a PowerShell here-string that `ConvertTo-SecureString` takes as its argument. The lines showed.

**Consumer adjustment** -- raise a grippo pin below 0.5.12.

## 2.32.57 -- scalo installs no `curl`, `netcat` or `ping` in a production image (BEHAVIOUR CHANGE)

The runtime stage installs `ca-certificates` and the packages the contract lists. Its `HEALTHCHECK` and the compose fragment's use bash builtins. A development image keeps the tools.

`.dockerignore` excludes `.env`, `.env.*`, `*.pem` and `*.key` in every directory. It excluded them at the context root only, so one under `src/` went into the image. It keeps `.env.example` and `.env.sample`.

**Consumer adjustment** -- run `generate-artefacts` and copy its `.dockerignore` to the root of the build context. A `Dockerfile.dockerignore` needs the same lines. Rotate any secret that was under `src/`. Call `generate_compose_fragment` again for a Compose file. To keep `curl`, list it in `apt_packages`. For a certificate the app ships, add an exception as [generate_dockerignore](deployment/artefacts-image.md#generate_dockerignore) describes.

## 2.32.57 -- Compose passes `entrypoint_args` as written (BEHAVIOUR CHANGE)

The compose fragment writes `$` as `$$`. Compose replaced `$NAME` in an argument with the host's variable or with nothing. An argument with a quote or a backslash no longer breaks the fragment or the image's `CMD`. With no `config_mount_path` the fragment has no `volumes`.

**Consumer adjustment** -- call `generate_compose_fragment` again, and run `generate-artefacts` for the image's `CMD`. An app that relied on the host's variable sets `command` in its compose file.

## 2.32.57 -- An empty `LOG_COLOR`, `NO_COLOR` or `LOG_CALLER` counts as unset (BEHAVIOUR CHANGE)

An empty value leaves the choice to what comes next, such as the config. An empty `LOG_COLOR` or `NO_COLOR` turned colour off, and an empty `LOG_CALLER` set `caller` to false in `get_logging_config()`.

**Consumer adjustment** -- set `NO_COLOR=1` or `LOG_CALLER=false` where an empty value did that.

## 2.32.57 -- `get_logging_config()` has no `output` key (API CHANGE)

It held `LOG_OUTPUT`, which nothing applied: the console sink writes to stderr.

**Consumer adjustment** -- remove any read of `get_logging_config()["output"]`, which raises `KeyError`.

## 2.32.57 -- The text log's report of dropped lines ends its time in `Z` (BEHAVIOUR CHANGE)

The time has milliseconds and `Z`, as every other line's does. It had microseconds and `+00:00`.

**Consumer adjustment** -- none, unless a parser matches that line.

## 2.32.57 -- `batch_get` reads 20 secrets at a time (BEHAVIOUR CHANGE)

`SecretsManager.batch_get` asked a provider with no batch API for every secret at once. In a long list some waited for a connection past `timeout_secs` and were left out of the result. `secrets.batch_concurrency` sets the number. Once that many reads in a row (at least 3) get no answer, it stops and logs the paths left unread.

**Consumer adjustment** -- none, unless a provider needs fewer than 20 at once.

## 2.32.57 -- A local temp directory must belong to the user running the app (BEHAVIOUR CHANGE)

On Linux and macOS outside a container, `ensure_directories` makes a `temp_dir` directly in the system temp directory owner-only. It raises `RuntimeError` if the directory is a link or belongs to another user. It used whatever was there before.

**Consumer adjustment** -- don't share that directory with another user's process.

## 2.32.57 -- A log message is scrubbed with its fields (BEHAVIOUR CHANGE)

A field such as `type="debit card"` masks a card number in the message beside it. A message that is one JSON object or array has the value of a `{"name": "DB_PASSWORD", "value": ...}` entry masked, and past `max_line_bytes` it reads `<elided>`.

**Consumer adjustment** -- none, unless a test or parser matches such a message.

## 2.32.57 -- `LOG_LEVEL_OPTION` and `ENV_OPTION` have no default (BEHAVIOUR CHANGE)

They give `None` when neither the flag nor its variable (`LOG_LEVEL`, `ENVIRONMENT`) is set. The defaults were `INFO` and `dev`, which hid the config's value.

**Consumer adjustment** -- type the parameter `str | None` and read the config when it is `None`. `get_app_env()` gives `development`, not `dev`, when nothing is set.

## 2.32.56 -- `config-check` fails on a value scalo can't read (BEHAVIOUR CHANGE)

`config-check` exits 1 and names each logger, tracing, metrics or version check setting whose value can't be read, such as `otel_tracing.sample_ratio: lots`. It called that config valid. `run` logs a warning for each one it reads and starts on the values it did before, with these exceptions:

- An unreadable `metrics.otel.export_interval_millis` or `export_timeout_millis` uses its default. It used 0. The same key in `_secs` form turned all metrics off.
- A tracing number out of range uses its default: a `sample_ratio` outside 0 to 1, or a queue or batch size below 1. A batch larger than its queue uses 512 or the queue size, whichever is smaller. Each turned span export off.
- A `LOG_THROTTLE_BURST` below 1 uses 50, and a `LOG_THROTTLE_RATE` of 0 or less uses 1. The other keeps its value, where one bad value reset both. A burst between 0 and 1 dropped every line.

It also fails on an `otel_tracing.tls` or `metrics.otel.tls` section the exporter would reject, and on a metrics or health address with a port over 65535.

A warning from loading the config, such as a variable that isn't UTF-8, is logged through the scalo logger, unless the app had put a handler on the root logger. It went to stderr as plain text, so a JSON log had a line that wasn't JSON.

**Consumer adjustment** -- a CI step that runs `config-check` can fail on a value that was ignored before. Correct the setting it names.

## 2.32.56 -- `server_ssl_context` serves a renewed certificate without a restart (BEHAVIOUR CHANGE)

A server context reads its certificate, key and client CA files again when they change, at most once every 30 seconds. It read them once, so a server that outlived its certificate served an expired one. See [api/crypto.md](api/crypto.md#certificate-reload).

**Consumer adjustment** -- pass `metrics=` to count reloads. Pass `reload_interval_secs=0` if you delete the files after startup, or set anything on the returned context that [api/crypto.md](api/crypto.md#certificate-reload) doesn't list as kept.

## 2.32.56 -- OTLP over `protocol: http` runs https on scalo's TLS profile (BEHAVIOUR CHANGE)

Span and metric export to an `https://` endpoint over `protocol: http` runs on `cnsa2`. It ran on the OTel SDK's TLS, which took any public certificate. `otel_tracing.tls` and `metrics.otel.tls` set the CA, the client certificate and an exception. See [core-pillars/tracing.md](core-pillars/tracing.md#over-tls).

Export over gRPC keeps grpcio's TLS and logs a warning for an `https://` endpoint. A CA or client certificate file named by an `OTEL_EXPORTER_OTLP_*` variable that can't be read turns the export off. A plaintext endpoint, the default included, is unchanged.

**Consumer adjustment** -- for a collector on a public CA over `protocol: http`, set `exception: public-rest` in both `tls` sections. Export over gRPC takes no exception and needs no change. Name a private CA in `ca_paths` or `OTEL_EXPORTER_OTLP_CERTIFICATE`, not `REQUESTS_CA_BUNDLE`. One that signs with RSA or P-256 needs the exception as well.

## 2.32.56 -- scalo needs grippo 0.5.11, which masks some values and leaves others (BEHAVIOUR CHANGE)

These log values are masked:

- A header value rejected by requests, Python's `http.client` or Go, quoted in the error.
- A value after `%253Ftoken%253D` in an access log, a query encoded twice.
- A value in double quotes after `Bearer`, as in `Bearer "abc"`.
- The `value` beside a credential `name` in a JSON string held in a field.
- The headers under an `HTTPHeaders` field.
- A value in quotes nested inside other quotes, such as `sh -c 'password='\''abc'\'' run'`.
- The rest of the line, when a letter, digit, `$`, `_` or `@` follows a value's closing quote, as in `password="abc"x next=1`. The next pair stays if it starts right there, as in `password="abc"user="bob"`.

These are no longer masked:

- A name spelled with an escape or a backslash, such as `pa\x73sword=`, `%70assword=` and `api\_key=`. 2.32.45 and 2.32.47 masked them.
- A name with a Cyrillic, accented or full-width letter.
- `TerminalSessionId` and `MetadataHttpTokens`, which hold no secret.
- A list, or a value on the next line, that follows a stray quote or another credential in a JSON string held in a field. An example is `"password: [` with the value on the next line. Outside JSON these already showed.
- A PowerShell here-string after `ConvertTo-SecureString` in a JSON string held in a field. Outside JSON it already showed.

`Bearer` keeps its capital letter in a masked line.

`SensitiveDataFilter.add_sensitive_fields`, `SensitiveDataFilter(extra_fields=)` and `is_credential_name(extra=)` take a name in any script. Since 2.32.17 they raised for one with no ASCII letter or digit.

grippo warns on import when an x86_64 Linux CPU has no AVX2, because its wheel can crash there.

**Consumer adjustment** -- raise a grippo pin below 0.5.11. Add a credential name in another script with `add_sensitive_fields`. On a virtual machine, choose a CPU model with AVX2, such as `x86-64-v3`.

## 2.32.56 -- A text log indents its tracebacks (BEHAVIOUR CHANGE)

Each non-blank line of a traceback in a text log starts with 4 spaces, on the console and in a log file. A line break in an exception message started a line that could pass for a log record. JSON lines are unchanged.

A control character in a traceback, tab and line feed apart, is written as an escape. So is a bidirectional override or isolate anywhere in a text line. The same goes for text a generated CLI prints.

**Consumer adjustment** -- change a parser that looks for `Traceback` at the start of a line.

## 2.32.56 -- The container manifest writes text outside ASCII as itself (BEHAVIOUR CHANGE)

`container-manifest.json` writes a label such as `Kafé loader` as it is, as scalo-rs does. It was written with a `\u00e9` escape.

**Consumer adjustment** -- regenerate the artefacts if a label has text outside ASCII.

## 2.32.56 -- An OpenAPI spec that isn't UTF-8 is rejected (BEHAVIOUR CHANGE)

The spec CLI raises `SpecError` for one. A log level name with a letter outside ASCII is rejected as well.

**Consumer adjustment** -- save the spec as UTF-8.

## 2.32.56 -- A service without the metrics extra logs one warning (BEHAVIOUR CHANGE)

Startup logs `Metrics are off: prometheus_client is not installed` once. It logged an error, a warning and a line saying metrics were initialised. The `OpenTelemetry backend not available` error stays when `METRICS_BACKEND` or `metrics.backend` names that backend.

**Consumer adjustment** -- change an alert or log filter that matches the old lines.

## 2.32.56 -- HTTP metrics time an event stream to its headers, and count a client abort as 499 (BEHAVIOUR CHANGE)

`HttpServerMetricsMiddleware` recorded a `text/event-stream` response for as long as the client listened, which skewed the latency percentiles. A request whose client disconnected before the response was recorded as a 500, or as the 400 FastAPI answers a cut-off upload with.

**Consumer adjustment** -- check an alert that counts every 4xx, or one that watched stream length through this histogram.

## 2.32.56 -- `ReconnectingResilience` logs an outage once (BEHAVIOUR CHANGE)

An outage logs one warning when it starts (or one info line when `on_connect_failure` returns True), one error when a budget first runs out and one info line when it ends. Every call that gave up wrote a warning and an error before. Repeats are at debug, and a new cause is an error again. The error line has the last error in `error`. The `<name> connection healthy` line is gone, and `<name> recovered` is written for every outage that ends.

**Consumer adjustment** -- an alert that counts these lines sees one an outage. Alert on `healthy` for an outage that goes on.

## 2.32.56 -- A long log record is cut before it is scrubbed (BEHAVIOUR CHANGE)

A record that would pass `max_line_bytes` (16,000 by default) as a JSON line is cut before the scrub and marked `truncated: true`. Only the written console line was cut before. The log file, GitHub Actions output and `span()` attributes on a trace get shorter past that length.

The string arguments of a logged exception, its causes and its group members share `max_line_bytes`. One that doesn't fit is cut on the exception itself. Any after the room runs out read `<elided>`. See [Long records](core-pillars/logging-output.md#long-records).

**Consumer adjustment** -- raise `logger.max_line_bytes` if a log file must hold longer records. Don't read an exception's arguments back after logging it.

## 2.32.56 -- Kafka offset queries use no consumer group (BEHAVIOUR CHANGE)

`describe_topic`, `get_watermark_offsets`, `get_topic_message_count` and `get_offsets_for_times` built a consumer in the group `<group.id>-admin` and closed it. On a TLS or SASL broker that could log `FAIL [thrd:GroupCoordinator]` on a healthy connection. They ask through the admin client. `KafkaAdmin`'s offset resets read the offsets the same way.

`get_offsets_for_times` raises `KafkaException` for a partition the topic doesn't have. It returned the timestamp you passed as that partition's offset. A timeout in any of these raises `KafkaTimeoutError` with `list_topics` or `list_offsets` as its `operation`.

An offset reset the broker takes for only some partitions raises `KafkaAdminError` naming the rest. It returned as if every partition had moved. A Kafka error while a reset reads offsets is a `KafkaAdminError` too, a timeout apart, and `get_consumer_lag` is never below 0.

`Message.value_as_json` reads a value that starts with a UTF-8 byte-order mark. It returned `None`.

**Consumer adjustment** -- drop a broker grant for the `-admin` group, and any alert or log filter that hides these lines.

## 2.32.56 -- A generated CLI command loses a leading hyphen (BEHAVIOUR CHANGE)

A path segment that is a plural acronym, such as `CIDRs`, gives the command `cidrs`. It gave `-cidrs`, which ran only after `--`. `_cancel` gives `cancel`, unless the spec has a `cancel` in the same group, which keeps the name. A segment that is only a hyphen, as in `/-/healthy`, stays `-`.

An alias no longer takes a name another command in its group has.

**Consumer adjustment** -- drop the hyphen from a script that calls one.

## 2.32.56 -- The test services run a newer ClickHouse (BEHAVIOUR CHANGE)

`scalo.deployment.test_support` starts ClickHouse 26.8.66.20 and Kafka 4.3.2 by default. They were 26.3.77.6 and 4.3.1.

**Consumer adjustment** -- none, unless a test depends on the older server.

## 2.32.55 -- The default base image is pinned by digest (BEHAVIOUR CHANGE)

`DEFAULT_BASE_IMAGE` names `ubuntu:26.04` by tag and digest, as scalo-rs's does. An Ubuntu rebuild reaches a generated image with the next scalo release.

**Consumer adjustment** -- regenerate the artefacts. Set `base_image` to take a newer Ubuntu build sooner.

## 2.32.54 -- Kafka's `trust: native` keeps the system CAs beside `ca_paths` (BEHAVIOUR CHANGE)

A Kafka client with `tls.trust: native` and `ca_paths` trusts the system CAs and those files. Under uv's Python on Debian and Ubuntu it trusted the files alone, because that Python has the system CAs as a directory and scalo read a bundle.

**Consumer adjustment** -- set `trust: bundle` where only the files in `ca_paths` may be trusted.

## 2.32.54 -- Generated images are Ubuntu 26.04 with uv's Python (BEHAVIOUR CHANGE)

The builder and runtime stages default to `ubuntu:26.04`. They were Debian 13 images that came with Python. The builder installs `python_version` with uv in `/opt/python`, and the runtime stage copies that directory. The app still runs as uid 1000.

A contract that sets `base_image` keeps that image, and its Python comes from `/opt/python` too. Set `builder_image` to the same release or an older one if the project compiles anything. A `builder_image` you name needs uv and CA certificates in it.

`distro_codename` defaults to `resolute`, where it was `trixie`. `default_base_image()` and `default_builder_image()` are gone from `scalo.deployment`: use `DEFAULT_BASE_IMAGE` and `DEFAULT_BUILDER_IMAGE`. `DEFAULT_UV_IMAGE` is the image uv is copied from.

**Consumer adjustment** -- regenerate the artefacts. A service that writes its own builder stage installs uv's Python in it, before `uv sync`, or the build stops at `COPY --from=builder /opt/python`:

```dockerfile
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy
RUN uv python install --no-bin 3.15
```

Name `distro_codename` when `base_image` stays on Debian and the contract uses `for_scalo_features` or an `AptRepoContract` with no `codename`.

## 2.32.53 -- A `DYNACONF_*` list replaces the file's (BEHAVIOUR CHANGE)

A list set by a `DYNACONF_*` variable replaces the list in the settings file, as one under the app's prefix does. It was added to it before.

**Consumer adjustment** -- write `@merge` in front of a `DYNACONF_*` list that has to add to the file's, as in `DYNACONF_ITEMS='@merge ["x"]'`.

## 2.32.52 -- JSON log lines keep a `message` field and cut the longest string (BEHAVIOUR CHANGE)

A JSON line writes a field the caller named `message` as `message_field`, or `message_field_2` and so on when that name is taken. The field was dropped before.

A line over `max_line_bytes` has its longest string in `fields` cut first. The message was cut first before, then the traceback, and a long field made the line go over. No string is cut below 64 bytes.

**Consumer adjustment** -- none, unless a log query expects a long message cut before a longer field.

## 2.32.52 -- The secrets disk cache is keyed by who is asking (BEHAVIOUR CHANGE)

The disk cache key for the AWS provider holds `AWS_ROLE_ARN`, `AWS_PROFILE` (or `AWS_DEFAULT_PROFILE`) and a digest of an `AKIA` key id in `AWS_ACCESS_KEY_ID`. Two principals sharing a cache directory read each other's entries before. Keys set in the config still decide alone.

The OpenBao key leaves out the AppRole `secret_id`, so a renewed one keeps the cached copies that cover an outage. The role id still keeps roles apart.

**Consumer adjustment** -- none. Cached AWS and OpenBao secrets are fetched again once after the upgrade, so the backend has to be reachable at that first start.

## 2.32.51 -- Config errors leave out the values (BEHAVIOUR CHANGE)

A `load_typed` error names each field and what is wrong with it. It printed the rejected value, and for a missing field the whole section around it, a password included. `errors()` gives `input` as `None`, no `url`, and only the message in `ctx`.

A YAML error gives the line, the column and the repeated key. It printed both values of a repeated key, and an unquoted value starting with `!` or `*`.

`config_from_file` reads a `%` in a Kafka `.ini` file as written, where a password holding one failed to load. An `.ini` error gives the line number, where it printed the line.

**Consumer adjustment** -- check old startup logs for a config error, and rotate any password one printed. Code that reads `input` or `ctx` from a `load_typed` error reads the config file instead. Write `%` for a `%%` in a Kafka `.ini` file.

## 2.32.51 -- `.env` files, registry text, cluster DDL and CLI messages (BEHAVIOUR CHANGE)

With the `.env` cascade on, a `${NAME}` in `./.env` reads a value set in `~/.env`, where it expanded to empty. An exported variable still wins.

A `REG_SZ` policy value is typed as the same text is in an env var. `True` and `1979-05-27` stay text, and `010` is 10.

`EngineResolver.resolve()` raises the client's error when the cluster name can't be read. It wrote a replicated table with no `ON CLUSTER`, which ClickHouse creates on one node only. An engine named `Replicated...` keeps its name, where it became `ReplicatedReplicated...`.

`print_error`, `print_success`, `print_warning`, `print_info`, `print_dict` and `print_table` print `:id:` as written, where Rich made it an emoji.

**Consumer adjustment** -- catch the client's error around `EngineResolver.resolve()` if a ClickHouse outage must not stop the caller. Write an emoji as the character, not as its `:name:`.

## 2.32.50 -- `KafkaAdmin` changes topic config, and a timestamp reset moves every partition (BEHAVIOUR CHANGE)

`KafkaAdmin.alter_config()`, `set_retention()` and `set_cleanup_policy()` change the topic. They raised `ValueError` on every call.

`reset_offsets_to_timestamp()` and `reset_offsets_to_time()` move a partition whose messages are all older than the time to its end, as `kafka-consumer-groups` does. That partition kept its old offset and was missing from the returned dict. They still raise `KafkaAdminError` when every partition's messages are older.

`KafkaConsumerHealth` counts the partitions this consumer holds in `kafka_consumer_partitions_assigned` and in the imbalance check, where it counted every partition of the topic. An unknown lag no longer lowers `kafka_consumer_lag_total`.

**Consumer adjustment** -- none, unless code reads a missing partition in a reset's result as one left alone.

## 2.32.50 -- Database query metrics (BEHAVIOUR CHANGE)

`db_query`, `track_db_query` and `track_db_query_async` count a cancelled or interrupted query with `status="error"`, where it was `success`. Each `MetricsManager` counts its own queries, where one could be counted under an earlier manager that had been freed.

**Consumer adjustment** -- check any alert on the `error` status, which now includes cancelled queries.

## 2.32.50 -- Generated artefacts follow a port's protocol and condition (BEHAVIOUR CHANGE)

The Dockerfile, container manifest and Compose fragment write a UDP or SCTP port as `<port>/udp` or `<port>/sctp`, where they wrote it as TCP. A port with a `when` leaves `EXPOSE` and moves to the manifest's `conditional_ports`, and Compose publishes it only when `default_config` turns its listener on. See [`PortContract`](deployment/contract-models.md#portcontract).

The Compose `command` no longer repeats the binary, which the image's `ENTRYPOINT` already names. `<ENV>_CPU_LIMIT` and `<ENV>_MEM_LIMIT` override the Compose limits. The CPU and memory reservations are gone, because Docker refuses a container whose limit is below its reservation.

**Consumer adjustment** -- regenerate the artefacts if the contract has a UDP, SCTP or conditional port, or `entrypoint_args`. Uncomment a conditional port in the Compose file when your own config, not `default_config`, turns its listener on. A reader of the manifest's `expose_ports` takes a string for a UDP or SCTP port.

## 2.32.50 -- Secrets credentials, denied reads, timeouts and boolean config (BEHAVIOUR CHANGE)

A token, role id, secret id, AWS key or Azure credential is trimmed of surrounding white space, and one holding a control character raises `ValueError`. A newline on a token failed every call and printed the token in the error.

A GCP `PermissionDenied` and an Azure 403 on a read raise `SecretPermissionError`, and the manager drops the cached value where it served it stale.

`timeout_secs` on the AWS, GCP and Azure providers bounds the whole call, retries included. AWS async, GCP and Azure ignored it. A sync create, update or delete waits for the SDK's own timeouts instead, so it never fails and then takes effect.

`secrets.cache.allow_plaintext_disk_cache`, `secrets.kubernetes.allow_insecure_http` and `logging.color`, `caller` and `console` read `"False"` and `"off"` as off, and raise `ValueError` for a value that is no boolean.

`SecretsManager.get(source, key=...)` reads that key of a named source, where it returned the source's own. `create()` evicts the path from the cache.

**Consumer adjustment** -- fix a boolean key that holds something else. Raise `timeout_secs` if a call legitimately takes over 30 seconds. A caller passing `key=` for a named source now gets that key.

## 2.32.50 -- Secret versions, batch reads, AWS errors and unreadable files (BEHAVIOUR CHANGE)

`batch_get` on AWS reads more than 20 ids and keys each value by the id asked for, a name or an ARN, where an ARN came back under its name. Every AWS provider method raises `ProviderError` for a connection or credential failure, where a botocore exception escaped.

A secret file this process may not reach raises `SecretPermissionError`, and the manager drops the cached value. A file in an unsearchable directory raised `SecretNotFoundError`.

GCP metadata names the newest enabled version, which was always `None`. An AWS version's `updated_at` is its creation date, where it was the date it was last read. `resolve` closes a Vault provider whose connection has changed.

**Consumer adjustment** -- catch `ProviderError` where a botocore exception was caught, and look a batch result up by the id passed in.

## 2.32.50 -- `merge_files` and `DirectoryConfigStore` keep what they are not told to change (BEHAVIOUR CHANGE)

`merge_files` merges `.env`, `.env.<name>` and `.ini` / `.cfg` targets key by key, where the auto strategy replaced the whole file. `.properties` is still overwritten. A merge is written in the target's format, and the target is replaced by a rename where its directory allows it. A read-only target is rejected for a list of sources, as it was for one source.

A `DirectoryConfigStore` table with both a `.yaml` and a `.yml` file reads the `.yaml` one, and `delete_table` removes both. A refresh no longer overwrites a newer write, and concurrent writers in one process each get their commit. `set` fills an empty section.

`init_config_directory` creates `.env` readable by its owner alone.

**Consumer adjustment** -- pass `strategy="overwrite"` where `merge_files` was used to replace a `.env` or `.ini`.

## 2.32.50 -- `switch_branch` rejects uncommitted edits, and targets expand `${VAR}` (BEHAVIOUR CHANGE)

`DirectoryConfigStore.switch_branch`, and `git_branch` at construction, raise `ValueError` naming the files when the directory has uncommitted or untracked changes. A switch left the old branch's files in place and overwrote the edits.

`get_target_config` replaces each `${VAR}` in the chosen target from the environment and raises `ValueError` for an unset one. It returned the text as written.

A CA file that cannot be loaded raises `ProviderError` from the OpenBao provider, an unusable cache salt turns the disk tier off where it failed the read, an empty `aws:`, `cache:` or `sources:` section reads as absent, and a bare mount lists its keys. The OpenBao and Kubernetes providers hold one async client for each event loop.

**Consumer adjustment** -- commit or ignore stray files in a config repository before a branch switch, and set every variable a target names.

## 2.32.50 -- `SensitiveDataFilter` masks the line a record formats to (BEHAVIOUR CHANGE)

The arguments are masked, then the line they format to is checked. A clean line keeps `record.msg` and the masked `record.args`. A line that still needs masking, such as `password=%s`, becomes `record.msg` with `record.args` empty. The template was masked by itself before, which could remove a `%s`, and `logging` then printed the raw arguments on stderr. A record whose arguments don't fit its template logs a "message not logged" placeholder.

**Consumer adjustment** -- none, unless a formatter or handler reads `record.args` on a line that pairs a credential name in the template with its value in an argument. Those records arrive with `args` empty.

## 2.32.50 -- An unreadable scrub boolean stops startup (BEHAVIOUR CHANGE)

A `logger.scrub` boolean reads as true/false, 1/0, yes/no or on/off in any case, and blank as unset. Any other value raises `ValueError` naming the key, where it read as false and turned that part of the scrubbing off.

**Consumer adjustment** -- correct any `logger.scrub` boolean set to another word.

## 2.32.50 -- Exceptions on `span()` traces are scrubbed (BEHAVIOUR CHANGE)

An exception leaving `span()` is recorded on the OpenTelemetry span with its message and traceback passed through the logger's scrubber, the status description included, where both went out as raised. The span's name and attributes go through it too, where only a credential name's value was masked, so a URL password or an email address inside an attribute's text is hidden.

**Consumer adjustment** -- check any trace alert that matches on a value the scrubber masks.

## 2.32.50 -- OpenTelemetry label values are text (BEHAVIOUR CHANGE)

The OpenTelemetry backend turns every label value into text, as the Prometheus backend does, so `shard=1` and `shard="1"` are one series. OTLP attributes that were integers or booleans arrive as strings.

**Consumer adjustment** -- check any collector rule or query that treats a label as a number.

## 2.32.50 -- Generated CLI and `scalo.cli.output` (BEHAVIOUR CHANGE)

`ScaloHttpTransport(retries=n)` makes `n` attempts for a GET or HEAD, where it made `n + 1`, and sends a PUT or DELETE once, where it sent it twice.

A credential is stripped of surrounding white space, and one still holding a control character is refused before anything is sent. A path parameter of `.` or `..` is refused. `dry_run` in an input document skips a delete's confirmation only where the operation declares `dry_run`.

`--quiet` escapes control characters, so a value of several lines prints as one. The print helpers in `scalo.cli.output` print square brackets as text and no longer read Rich markup.

A profile value is read as written, so `%%` is two characters where it read as one.

**Consumer adjustment** -- take a multi-line value from `--output json` without `--quiet`. Style text with `console.print` where `print_info` and the others were given markup. Change `%%` to `%` in a profile written by hand.

## 2.32.50 -- Health probes: a kept event loop for each probe, and no second run of a hung check (BEHAVIOUR CHANGE)

The observability port keeps one event loop for liveness checks and one for readiness checks, where each request ran on a new one. A check that reuses a client's pooled connection passed and failed on alternate probes. Neither loop is the service's, so a client the service's loop also uses still fails there, as does one a liveness and a readiness check share. An `async def` check that blocks without awaiting stalls every other check of the same probe. A blocking readiness check leaves `/livez` answering.

A check still running after its timeout fails with `previous run still running after its timeout` and is not started again until it ends. An async check that ignores its cancel no longer holds the probe past the timeout.

**Consumer adjustment** -- give each probe's async checks a client of their own, and write a check that blocks as a plain function.

## 2.32.50 -- A cancelled `make_async` call waits for its thread (BEHAVIOUR CHANGE)

`make_async` handles a cancel as `run_blocking` does. A native `Task.cancel()` returned while the thread still ran. A cancelled AnyIO scope no longer spins a CPU core while `run_blocking` waits.

`gather_with_timeouts` reports a task that ends in a `CancelledError` of its own as a `RuntimeError` under its name, where the whole call raised.

scalo no longer depends on `asyncer`, and `sniffio`, which only `asyncer` brought, goes with it.

**Consumer adjustment** -- a project that imports `asyncer` or `sniffio` declares it itself. Code that relied on a cancelled `make_async` call returning at once passes `abandon_on_cancel=True`.

## 2.32.50 -- The outbound URL guard refuses more (BEHAVIOUR CHANGE)

`confine_outbound_url` and `refuse_blocked_host` refuse a host holding a percent sign or a null character, and the IPv6 metadata addresses `fd00:ec2::254` and `fd20:ce::254`. A URL that does not parse raises `BlockedUrlError` with `bad_url`, where it raised `ValueError`.

**Consumer adjustment** -- none, unless a configured URL has a percent-encoded host.

## 2.32.50 -- API, task and MCP answers (BEHAVIOUR CHANGE)

An `HTTPException` or `ProblemError` with a 1xx, 204, 205 or 304 status answers with no body. A pydantic model returned by a task reads back as its JSON form, by alias, where it read back as a string. `format_etag` raises `ValueError` on a value ending in a newline. The 413 for an oversized body names an env var only where an env prefix is set.

An MCP write preview sends the write's query and header arguments on its GET. A header argument outside ASCII is a tool error that names it.

A page token whose `bound` holds a set, issued before the upgrade, can answer 400 `invalid_page_token`.

**Consumer adjustment** -- a client that parsed a task's result string reads the object instead. A client paging a list bound to a set starts again from the first page on that 400.

## 2.32.50 -- Tracing takes `OTEL_SERVICE_NAME` first, and reports a setup it can't install (BEHAVIOUR CHANGE)

`OTEL_SERVICE_NAME` wins over the name `logger.setup()` or `ServiceApp` passes, as it does for metrics and in scalo-rs. `setup_tracing()` returns `False` with a warning where a tracer provider is already set, where it returned `True` and exported nothing through it.

`http_client.origins` given as one string is split on commas. An injected `traceparent` or `Idempotency-Key` replaces the caller's header whatever its case.

**Consumer adjustment** -- unset `OTEL_SERVICE_NAME` to keep the app's name on spans.

## 2.32.50 -- `ReconnectingResilience` shares one outage between its callers (BEHAVIOUR CHANGE)

Every error is classified, where the first one decided the whole call. A rate limit followed by a dropped connection now reconnects, and a rate limit after a dropped connection no longer reconnects again.

Threads that share an instance share its outages. `on_connect_failure` is asked once per outage, and a `True` gives every caller waiting it out the waking budget, where each call asked for itself. It is asked again when a caller gives up with others still waiting, or after the outage ends. `reconnect` runs once for the callers that failed on the same connection, where each of them ran it. A caller still ends at its own budget, and one whose plain budget runs out while the hook is running waits for its answer.

Two instances over one pool still reconnect it separately.

**Consumer adjustment** -- none, unless code counts on `reconnect` or `on_connect_failure` running once for every call that failed.

## 2.32.49 -- scalo needs grippo 0.5.10

scalo needs `grippo>=0.5.10,<0.6`. Log lines are masked as in 2.32.48, and CEL expressions give the same answers.

**Consumer adjustment** -- raise a grippo pin below 0.5.10.

## 2.32.48 -- scalo needs grippo 0.5.9, which masks more credentials (BEHAVIOUR CHANGE)

scalo needs `grippo>=0.5.9,<0.6`. A secret under a quoted key ending in punctuation (`{"password!":...}`, `'api_key;'=`) is masked.

**Consumer adjustment** -- none, unless a test expects one of those values in a log line.

## 2.32.47 -- scalo needs grippo 0.5.8, which masks more credentials (BEHAVIOUR CHANGE)

scalo needs `grippo>=0.5.8,<0.6`. A secret under a name spelled with a `\xHH` escape, `\_`, or a backslash before punctuation (`pa\x73sword=`, `api\_key=`) is masked. A child key under a percent-encoded or escaped credential name is masked too.

**Consumer adjustment** -- none, unless a test expects one of those values in a log line.

## 2.32.46 -- `DeploymentContract` has an `addons` field (API CHANGE)

`DeploymentContract` has an `addons: list[AddonBinary]` field, empty by default and left out of the JSON while empty, as in scalo-rs 2.14.84. An `AddonBinary` is a downloaded binary with a URL template and a SHA-256 per architecture. The generated Dockerfile fetches it with `ADD --checksum`, and construction refuses one with no pinned digest. See [deployment/addons.md](deployment/addons.md).

**Consumer adjustment** -- none. A contract with no add-ons renders the same JSON and Dockerfile as before, and one written by scalo-rs with add-ons now loads.

## 2.32.45 -- scalo needs grippo 0.5.7, which masks more credentials (BEHAVIOUR CHANGE)

scalo needs `grippo>=0.5.7,<0.6`. Every free-text `PWD=` value is masked, the sudo `PWD` 2.32.44 left visible included. A secret inside ANSI colour codes, after an escaped `\r\n`, or under a name spelled with `%XX` or a `\uXXXX` escape is masked.

**Consumer adjustment** -- none, unless a test expects one of those values in a log line.

## 2.32.44 -- scalo needs grippo 0.5.6, which masks more credentials (BEHAVIOUR CHANGE)

scalo needs `grippo>=0.5.6,<0.6`. A credential after a coloured auth scheme is masked, and so is a sudo `PWD` unless it's unquoted, absolute and before `USER=`. A colour reset after a masked value stays outside the mask.

**Consumer adjustment** -- none, unless a test expects one of those values in a log line.

## 2.32.43 -- scalo needs grippo 0.5.5, which leaves log prose unmasked (BEHAVIOUR CHANGE)

scalo needs `grippo>=0.5.5,<0.6`. A field name such as `pass`, `auth` or `token` after an English word no longer masks the value, so `Tests pass: 12` and `Did not pass: quality` log as written. `otp` and `pin` still mask after any word.

**Consumer adjustment** -- none, unless a test expects `pass: <n>` masked in a log line.

## 2.32.42 -- A secret's schema default is "" (BEHAVIOUR CHANGE)

`config_schema_json` writes `""` for a secret's `default`, on its own subschema and inside every ancestor's `default` object, as scalo-rs does. 2.32.41 wrote pydantic's mask `**********` for a `SecretStr`, and the value itself for a field marked with `x-scalo-secret`. A list of secrets becomes a list of `""`, a `null` default stays `null`, and `description` is left as written.

**Consumer adjustment** -- none, unless a UI showed the mask as a placeholder. A committed `config-schema.*` with a secret default fails `check_config_artifact_drift` until it is regenerated.

## 2.32.41 -- An empty flat Kafka env var is unset (BEHAVIOUR CHANGE)

`config_from_env()` skips a `KAFKA_*` var set to the empty string, as the cascade and scalo-rs do, where 2.32.40 set the librdkafka key to `""`. `KAFKA_SSL_ENDPOINT_IDENTIFICATION_ALGORITHM=""` no longer turns hostname verification off.

**Consumer adjustment** -- a var whose empty value is meant goes in `env_empty_as_set` of the config the app adopts.

## 2.32.40 -- run_blocking waits for its thread on any cancel (BEHAVIOUR CHANGE)

`run_blocking` with the default `abandon_on_cancel=False` waits for its worker thread when the task is cancelled, then re-raises the cancel. A native `task.cancel()`, `asyncio.timeout` or `wait_for` now waits as an anyio cancel always did, where 2.32.39 returned at once and left the thread running. A `Bulkhead` keeps its permit until the thread ends. Health checks and the Kafka consumer's close pass `abandon_on_cancel=True`, so their deadlines still hold.

**Consumer adjustment** -- a call whose timeout must bound it passes `abandon_on_cancel=True`.

## 2.32.40 -- `public-rest` is a built-in TLS exception name (BEHAVIOUR CHANGE)

`public-rest` is reserved in any case. A `TlsException` an app builds under that name raises `TlsExceptionError` unless its reason and axes match the built-in's, so one built at module level fails the import.

**Consumer adjustment** -- use `TlsException.built_in("public-rest")` in code, or `exception: public-rest` in config. `to_config()` writes it back as `public-rest`.

## 2.32.39 -- ReconnectingResilience spreads its retry waits (BEHAVIOUR CHANGE)

Each wait between retries is spread by +/-20%, where 2.32.38 waited exactly `wait_initial` and its multiples. A budget fits a different number of attempts from one outage to the next.

**Consumer adjustment** -- a test that counts the attempts a fixed budget makes, or asserts an exact wait, checks each wait within 20% of its base instead.

## 2.32.35 -- A table deleted on disk leaves the DirectoryConfigStore cache (BEHAVIOUR CHANGE)

A refresh drops a table whose file is gone, so `get()` returns the default for it, where 2.32.34 kept serving the last copy. The table's `on_change` callbacks get an empty dict.

**Consumer adjustment** -- code that popped `store._cache` after deleting a file calls `store.delete_table(name)` or `store.refresh()`.

## 2.32.35 -- HTTP client retries spread below the ceiling (BEHAVIOUR CHANGE)

A retry wait that reaches `max_wait` is spread up to 20% below it, as `scalo.backoff.Backoff` and scalo-rs do, where 2.32.34 waited exactly `max_wait`.

**Consumer adjustment** -- none, unless a test pins a wait of exactly `max_wait`.

## 2.32.34 -- YAML aliases are bounded (BEHAVIOUR CHANGE)

Every scalo YAML read rejects a recursive alias, and aliases that replay past 1,000,000 nodes, with `yaml.YAMLError`. A `DirectoryConfigStore` table like that is logged and skipped.

**Consumer adjustment** -- none for config written by hand. A generated document that leans on aliases that heavily writes the values out.

## 2.32.30 -- The config reads env vars as scalo-rs does (BEHAVIOUR CHANGE)

With no env prefix the cascade reads no env var, where 2.32.29 read every var in the process as a key. `get_config()` logs one warning then, unless an `env_map` names the vars to read, and only once a logging handler is set up. A var set to `""` is unset, so the layers beneath decide the key, where 2.32.29 set the key to `""`. scalo's own knobs such as `LOG_LEVEL` still read bare. See [core-pillars/config.md](core-pillars/config.md).

**Consumer adjustment** -- an app that set config keys through bare env vars sets `ENV_PREFIX` or `ServiceApp.env_prefix` and renames them `<PREFIX>_<KEY>`. An app that needs an empty var to clear a key passes `env_empty_as_unset=False`. A test suite that pins keys through bare env vars, such as `os.environ.setdefault` in a `conftest.py`, sets `ENV_PREFIX` before it imports scalo, because the module-level config reads `ENV_PREFIX` at import.

## 2.32.30 -- Dropped log lines count under scalo-rs's level names (BEHAVIOUR CHANGE)

`log_lines_dropped_total{level}` and the drop report's `dropped` keys read `WARN` where 2.32.29 wrote `WARNING`, and `ERROR` for `CRITICAL`. A DEBUG or INFO line that would leave exactly 20% of the queue free is dropped, where 2.32.29 kept it. An empty queue takes a WARN or above line bigger than `queue_max_bytes`. A line bound with any `audit` field is never dropped, where 2.32.29 kept only `audit=True`.

**Consumer adjustment** -- a dashboard or alert on `level="WARNING"` uses `level="WARN"`.

## 2.32.29 -- Console log lines go out in batches, and `logger.complete()` doesn't wait for them (BEHAVIOUR CHANGE)

A writer thread takes the console lines queued since its last write and writes them at once. The queue is bounded, so near full it drops DEBUG and INFO first and counts them in `log_lines_dropped_total{level}`. `buffer.enabled: false` under `logging` writes each line on its own. See [core-pillars/logging-output.md](core-pillars/logging-output.md#buffered-log-writes).

**Consumer adjustment** -- code or tests that call `logger.complete()` to wait for console output call `scalo.logger.flush()` instead. `logger.remove()`, interpreter exit and a multiprocessing child's exit still drain the queue.

## 2.32.29 -- grippo 0.5.0 scrubs logs, and AU national ids are a region (BEHAVIOUR CHANGE)

scalo needs `grippo>=0.5,<0.6`. grippo 0.5.0's bundled rules mask more: a private key cut off before its END line, GitHub App installation tokens, Slack rotated tokens, and the password after mysql's `-p` and sqlcmd's `-P`. AU ABN, ACN, Medicare and TFN checks are off until `logger.scrub.pii.regions: [au]` names them, and an unknown region stops startup. A rule that can't run stops startup too. `log_scrub_dropped_total{kind}` counts what the field budget left out. See [core-pillars/scrubbing.md](core-pillars/scrubbing.md).

**Consumer adjustment** -- a service that needs AU ids masked sets `pii.regions: [au]`. Tests that assert masked text get grippo 0.5.0's output.

## 2.32.25 -- An operator's `OPENSSL_CONF` must hold the Kafka TLS floor (BEHAVIOUR CHANGE)

A probe reads librdkafka's ClientHello once per process, under scalo's floor file and an operator's alike. A TLS 1.3 suite outside the profile, or no ClientHello, raises `ProfileUnavailableError` for every Kafka TLS client. TLS 1.2 on offer raises it for a client with no TLS 1.2 exception. An operator's file was taken on trust before. See [transport/kafka-security.md](transport/kafka-security.md#tls-floor).

**Consumer adjustment** -- an operator's OpenSSL config sets `MinProtocol` and `Ciphersuites` to the profile's, as scalo's floor file does, with `MinProtocol = TLSv1.2` where a client's exception enables TLS 1.2.

## 2.32.24 -- grippo 0.4.2 masks more of a credential flag and a JSON string (BEHAVIOUR CHANGE)

The lock moves from grippo 0.4.0 to 0.4.2. `grippo>=0.4,<0.5` already admits both, so any scalo 2.32.x install picks the new output up:

- A flag's whole shell argument is masked: `--password "abc""hunter2"`, `--password abc"hunter2"`, `--password 'abc'hunter2` and `--password abc\"hunter2` no longer leave `hunter2`.
- A custom mask inside a JSON string is escaped, and a JSON number after a quoted credential key takes a quoted mask.
- A bearer token ends at its string's closing quote, so `{"msg":"sent bearer abc"}` keeps its `"}`.
- Exceptions hold through any depth of renamed containers, and log exemptions are checked across the whole record.

**Consumer adjustment** -- update any test that asserts the 0.4.0 masked text for these inputs.

## 2.32.23 -- A TLS exception can't take a profile's name (BEHAVIOUR CHANGE)

A `TlsException` named `cnsa2`, `cnsa2-strict` or `public-web`, in any case, raises `TlsExceptionError`, as `none` does. A `public-web` client with no exception labels its handshakes `public-web`, so an exception of that name would share the series. See [api/crypto.md](api/crypto.md#exceptions).

**Consumer adjustment** -- rename any exception that uses a profile's name.

## 2.32.23 -- TLS exceptions take `extends`

`extends` adds a published configuration in one name: `mozilla-modern`, `mozilla-intermediate` or `iana-recommended`. Each adds the items the profile lacks and OpenSSL has. An unknown entry, or one that adds nothing, raises `TlsExceptionError`. A Kafka connection raises on it, because every entry adds a TLS 1.3 suite. See [api/crypto.md](api/crypto.md#exceptions).

**Consumer adjustment** -- none. An exception that names the same items by hand can switch to the entry.

## 2.32.22 -- A TLS exception reaches only the hosts it names (BEHAVIOUR CHANGE)

`HttpClient` and `AsyncHttpClient` with a `tls_exception` need `origins=` (or `http_client.origins`), the URLs they reach, and raise `ValueError` without them. A request or redirect to any other origin raises `scalo.http.OriginError` before it connects. A Kafka `versions: tls12` exception loads only under an operator's OpenSSL config at `OPENSSL_CONF`. With it unset the client raises `ProfileUnavailableError` in place of the warning. A file at `OPENSSL_CONF` that scalo can't read or write, that another user owns, or that group or others can write raises `ProfileUnavailableError` for every Kafka TLS client, where it was taken as the operator's. See [api/http-client.md](api/http-client.md#tls) and [transport/kafka-security.md](transport/kafka-security.md#tls-floor).

**Consumer adjustment** -- an HTTP client with an exception lists its hosts in `origins`, with any host a redirect reaches. A TLS 1.2 Kafka broker points `openssl_conf` or `extraEnv.OPENSSL_CONF` at an OpenSSL config of the app's own, owned by its user or root with mode 0600 or 0644.

## 2.32.21 -- Raised dependency floors

The install floors move to the versions scalo is tested on: loguru 0.8.0, typer 0.29.3, fastapi 0.165.2 (`[api]`), prometheus-client 0.26.0 and opentelemetry-exporter-prometheus 0.67b1 (`[metrics]`, `[opentelemetry]`). rich becomes a base dependency, since `scalo.cli` prints through it. starlette and pydantic-core join `[api]`, and botocore joins `[secrets-aws]` and `[secrets]`. Each came in through a dependency before, so an install that resolved before still resolves unless it pins one below its floor. typer 0.29 depends on pydantic, so the base install now carries pydantic. fastapi 0.165.2 adds its own OTLP exporters only with `auto_configure: True` or `FASTAPI_OTEL_AUTO_CONFIGURE=true`, so the default no longer doubles scalo's trace export.

**Consumer adjustment** -- a lock holding any of those below its new floor moves up on its next `uv lock`.

## 2.32.20 -- `cnsa2` is the default TLS profile, and a peer that can't do it gets a TLS exception (BEHAVIOUR and API CHANGE)

scalo has three TLS profiles, `cnsa2` (the default), `cnsa2-strict` and the client-only `public-web`, as scalo-rs has. `standard`, `strong`, `commercial`, `prod`, `devtest` and `highsec` raise `ValueError`:

```text
TLS profile `standard` is retired: name cnsa2, and give a peer that can't do cnsa2 a TLS exception on its connection
```

A client or listener that named no profile now runs `cnsa2`: TLS 1.3, AES-256-GCM, ML-KEM-1024 then SecP384r1MLKEM1024 then P-384, and ECDSA P-384 or ML-DSA-87 certificates. That covers `HttpClient`, `AsyncHttpClient`, the version check, the OpenBao and Kubernetes secrets providers, the OpenAPI CLI transport and Kafka. `tls.profiles.<name>.allow_tls12: true` raises too. TLS 1.2 is per connection, through `versions: tls12` in its exception. See [api/crypto.md](api/crypto.md#exceptions).

**Consumer adjustment** -- name `cnsa2` or no profile, then give each connection whose peer needs more an exception:

| Peer | Exception |
| --- | --- |
| any public site, from a client | `profile: public-web` in place of an exception |
| public CA chain on RSA or P-256 | `signatures: public_pki` |
| TLS 1.2 only (was `allow_tls12`, or `commercial`) | `versions: tls12` |
| X25519 or P-256 key exchange only | `groups: x25519` or `groups: secp256r1` |
| AES-128-GCM only | `ciphers: TLS_AES_128_GCM_SHA256` |

```yaml
version_check:
  tls:
    exception:
      name: releases
      reason: the releases endpoint has a public CA chain on P-256
      signatures: public_pki
```

In code, `ssl_context(exception=...)`, `server_ssl_context(exception=...)` and `HttpClient(tls_exception=...)` take a `TlsException`. `HttpClient.from_cascade()` reads `http_client.tls.profile` and `http_client.tls.exception`. `OpenBaoConfig` and `KubernetesConfig` take `tls_exception`, read from `tls.exception` in their `secrets` section. A Kubernetes API server on k3s's P-256 chain or a managed cluster's RSA one needs it. The Python API moves with it:

Each old name and what replaces it:

- `CryptoProfile.STANDARD`, `CryptoProfile.wider()`, `CryptoProfile.has_tls12()` -- now `CryptoProfile.DEFAULT`, `CryptoProfile.takes_exceptions()`
- `TlsProfiles`, `ProfileOptions`, `PqcMode` -- now none: an exception goes on the connection
- `CryptoProfile.openssl_lists(allow_tls12)`, `OpenSslLists.apply_groups_and_sigalgs` -- now `CryptoProfile.openssl_lists()`, which always sets groups and signatures
- `config_text(profile, allow_tls12)`, `Floor(profile, allow_tls12)` -- now `config_text(profile)`, `Floor(profile, tls12)`, `tls12` the exception's name or None
- the parity fixture, in the tests -- now `scalo/crypto/data/crypto_profiles_parity.json`, shipped beside IANA's three TLS registries

## 2.32.20 -- A Kafka connection takes a TLS exception, and owns its TLS lists (BEHAVIOUR CHANGE)

A Kafka `tls.exception` widens `ssl.curves.list`, `ssl.sigalgs.list` and the TLS 1.2 suites in `ssl.cipher.suites`. A TLS 1.3 suite in it raises, because librdkafka takes those only from the `OPENSSL_CONF` floor file. A config or a client's defaults that set `ssl.cipher.suites`, `ssl.curves.list` or `ssl.sigalgs.list` raise `ValueError` naming the exception axis to use. `versions: tls12` builds with `OPENSSL_CONF` unset or naming an operator's file, and raises under a floor file scalo writes. See [transport/kafka-security.md](transport/kafka-security.md#tls).

**Consumer adjustment** -- move a raw TLS list into `tls.exception`. A broker with TLS 1.2 alone moves to TLS 1.3, or takes `versions: tls12` with the floor off: `openssl_conf: ""` in the deployment contract.

## 2.32.19 -- grippo 0.4.0, a 16-byte hash key, and names are scrubbed (BEHAVIOUR CHANGE)

scalo requires grippo 0.4.0. With `hash_redaction`, a `LOG_SCRUB_HASH_KEY` under 16 bytes raises `ValueError` when the scrubber is built, where it was used as given. Unset, the key is still 32 random bytes per scrubber. Scrubbing masks PII and credential pairs held in JSON keys, field names and keyed XML attributes, and a record where two names would mask alike is masked whole as malformed. See [core-pillars/scrubbing.md](core-pillars/scrubbing.md).

The masked output changes in three places:

- A quoted value keeps its quotes: `password="secret"` becomes `password="[CREDENTIAL_FIELD_REDACTED]"`, where the quotes went with the value.
- Every value in a header name/value list is masked, `accept` included, where only a credential header's value was.
- `scrub_value` replaces a container that `max_strings` cuts partway with one marker, `["<elided: N more items>"]` for a list and `{"<elided>": "N more entries"}` for a dict. It kept the strings read before the cap.

**Consumer adjustment** -- set `LOG_SCRUB_HASH_KEY` to 16 bytes or more. A new key changes every hashed token, so a search or join on them spans the change only by the plain value. A log search on a key name that holds an email address or a secret matches the masked name. A test or parser that matched the old masked text, or read the first items of a capped list, takes the new form.

## 2.32.19 -- CEL runs on grippo, and common-expression-language is gone (BEHAVIOUR CHANGE)

`scalo.expression` and `scalo.rules` run on grippo, its own checks where they cover an expression and cel-rust 0.16.1 elsewhere, so both are in the base install and need no Rust toolchain on any platform. The `expression` extra is empty. `Program.execute` takes a mapping, which reaches CEL as JSON: a `datetime` is an RFC 3339 string in UTC for `timestamp()`, a `timedelta` is `<n>s` for `duration()`, and a `Decimal`, UUID or IP address is its string. `bytes` raise `TypeError`, and NaN or an infinity raises `ValueError`.

An evaluation error is a `ValueError` naming cel's error, such as `missing_root`, where it was a `RuntimeError` or `TypeError`. An ordering with NaN is `false`, and `has(name)` on a bare name evaluates. A syntax error is one diagnostic, cel's first parse error, where the CEL library reported each. Text cel's lexer can't read, a vertical tab for one, is refused whole, as scalo-rs refuses it. `scalo._grippo` is gone, and a grippo panic is `grippo.PanicError`, an `Exception`. See [api/expression.md](api/expression.md).

**Consumer adjustment** -- pass a mapping to `program.execute`, not a `cel.Context`, and compare a timestamp with `timestamp(field)`. Catch `ValueError` or `EVALUATION_ERRORS`, not `RuntimeError`. Pass bytes as a string. Drop `common-expression-language` from an image or lock that named it.

## 2.32.19 -- A memory profile sizes the compose fragment (BEHAVIOUR CHANGE)

A contract with a `memory` block limits the compose service to `MemoryProfile.limit_bytes()`, `max_bytes` plus 25 percent, and reserves `avg_bytes`, where it was 1G and 256M. A contract with none renders as before. `MemoryProfile` reads scalo-rs 2.14.70's optional `sustained_records_per_second` and `process_rss_bytes`, and an older profile still reads. See [deployment/contract.md](deployment/contract.md).

**Consumer adjustment** -- none. A profile read in a CI runner's cgroup counts the runner too, which `process_rss_bytes` shows.

## 2.32.18 -- Under an operator's `OPENSSL_CONF`, a later Kafka client only warns (BEHAVIOUR CHANGE)

Where `OPENSSL_CONF` names a file scalo didn't write, a later Kafka TLS client that needs a higher `MinProtocol` or other TLS 1.3 suites logs a warning and is built, as in scalo-rs, where it raised `ProfileUnavailableError`. Where scalo wrote the floor file it still raises. See [transport/kafka-security.md](transport/kafka-security.md#tls).

**Consumer adjustment** -- none.

## 2.32.18 -- A Kafka client on a profile with other groups shares the TLS floor (BEHAVIOUR CHANGE)

A later Kafka TLS client raises `ProfileUnavailableError` only when its floor would raise the first client's `MinProtocol` or change its TLS 1.3 `Ciphersuites`. A `cnsa2` or `cnsa2-strict` client after a `standard` one is built, with a warning, and offers its own groups and signature algorithms through `ssl.curves.list` and `ssl.sigalgs.list`. See [transport/kafka-security.md](transport/kafka-security.md#tls).

**Consumer adjustment** -- none. A client with TLS 1.2 off still raises after a first client with it on, so build the TLS 1.3-only client first.

## 2.32.17 -- Kafka has scalo-rs's `tls` section and TLS floor, and `verify_ssl` is gone (BEHAVIOUR CHANGE)

A Kafka config's `tls` section, or the cascade's `kafka.tls`, sets the profile, trust, CA files and client identity, as in scalo-rs. Over `ssl` or `sasl_ssl` every client sets `ssl.cipher.suites` to the profile's AES-256-GCM suites, the cnsa2 profiles set `ssl.curves.list` and `ssl.sigalgs.list`, and a client with no CA named trusts `SSL_CERT_FILE`, `SSL_CERT_DIR` or librdkafka's `probe`. The first TLS client sets the profile's version floor and TLS 1.3 suites through a scoped `OPENSSL_CONF` file, and a self-test fails it closed with `ProfileUnavailableError` when librdkafka ignores the floor. The `verify_ssl` argument is gone from every client, `merge_config`, `get_default_config`, `external_sasl_scram` and `provider_config`, and `metrics` is keyword-only on `KafkaConsumer` and `AsyncKafkaConsumer`. See [transport/kafka-security.md](transport/kafka-security.md#tls).

**Consumer adjustment** -- drop `verify_ssl`, and trust a private broker CA with `tls.ca_paths`. A broker with no ECDHE AES-256-GCM suite needs a raw `ssl.cipher.suites`. Pass `metrics=` by name. Build a process's first Kafka TLS client before any plaintext one, and on its strongest profile, or a later client raises.

## 2.32.17 -- The settings' `app_env` names the app environment (BEHAVIOUR CHANGE)

`get_app_env()` reads `APP_ENV`, `ENVIRONMENT` and `ENV`, then the `app_env` key of the module-level `settings`, as scalo-rs does, so `<PREFIX>_APP_ENV` or `app_env:` in a settings file names the environment. With none of them set it returns `development` and logs one warning that production-only refusals are off. `is_production()` follows it, so the secrets cache's plaintext refusal and OpenBao's `skip_verify` refusal apply to a deployment that sets `app_env: production` only in config. The `settings.{env}.yaml` files are still picked by the three variables alone. See [core-pillars/config.md](core-pillars/config.md).

**Consumer adjustment** -- an app that names its environment under its own key, such as `DFE_ENGINE_ENV`, sets `app_env` from it or exports `APP_ENV`. scalo-py has no app default setting like scalo-rs's `ConfigOptions::app_env`.

## 2.32.17 -- `server_ssl_context` for TLS listeners (additive)

`scalo.crypto.server_ssl_context(profile, *, cert_file, key_file, ca_files=(), client_auth="none")` mints a server context on a TLS profile, for uvicorn's `ssl_context_factory` or any other listener. See [api/crypto.md](api/crypto.md).

**Consumer adjustment** -- none.

## 2.32.17 -- A TLS context sets its profile's suites, groups and signatures (BEHAVIOUR CHANGE)

`ssl_context` sets TLS_AES_256_GCM_SHA384 as the one TLS 1.3 suite on every profile, where it took OpenSSL's three. Each context sets its profile's groups and signature algorithms on itself, so a `standard` client refuses a server with only X25519 or an Ed25519 certificate, and a `cnsa2` one a P-256 certificate too. Where OpenSSL refuses those lists, as one before 3.5 does, `cnsa2` and `cnsa2-strict` raise `ProfileUnavailableError`, and `standard` takes OpenSSL's lists with one warning. See [api/crypto.md](api/crypto.md).

**Consumer adjustment** -- a peer with neither AES-256-GCM nor a group the profile lists needs a TLS-terminating proxy. A `cnsa2` app runs on OpenSSL 3.5 or later.

## 2.32.17 -- Three TLS profiles: `standard`, `cnsa2`, `cnsa2-strict` (BEHAVIOUR CHANGE)

`CryptoProfile` is `STANDARD` (the default), `CNSA2` and `CNSA2_STRICT`, scalo-rs 2.14.67's profiles. `STRONG` and `COMMERCIAL` are gone. Every profile is TLS 1.3 only by default, and `standard` turns TLS 1.2 on with `tls.profiles.standard.allow_tls12: true`. `strong`, `commercial`, `prod` and `devtest` load as `standard`, and `highsec` as `cnsa2`, each with one warning per process. `tls.verify`, `tls.allow_weak`, `SCALO_TLS_VERIFY`, `SCALO_TLS_ALLOW_WEAK`, the `verify=` and `allow_weak=` arguments, `tls_verify_default()` and `tls_allow_weak()` are removed, and `HttpClient(verify=False)` raises `ValueError`. Certificate verification is always on. OpenBao's `skip_verify` stays, as scalo-rs's does, and `OpenBaoProvider` raises `ValueError` for it in production. See [api/crypto.md](api/crypto.md).

**Consumer adjustment** -- `CryptoProfile.STRONG` and `COMMERCIAL` become `STANDARD`, and `tls.profiles.strong` becomes `tls.profiles.standard`. A peer with no TLS 1.3 needs `tls.profiles.standard.allow_tls12: true`. A self-signed dev endpoint takes its CA through `cafile=`, in place of `tls.verify: false`. A production OpenBao with `skip_verify` sets `ca_cert` instead.

## 2.32.17 -- The secrets disk cache derives its key with HKDF-SHA384 (BEHAVIOUR CHANGE)

The disk cache writes envelope version 2, keyed through HKDF-SHA384 with a new salt, as scalo-rs 2.14.67 does. A version 1 entry reads as a miss: the file is dropped and the secret fetched from its source. See [api/secrets-operations.md](api/secrets-operations.md#caching).

**Consumer adjustment** -- none for one app. Apps that share a cache directory move to this release and scalo-rs 2.14.67 together, or each refetches what the other wrote.

## 2.32.17 -- Probe bodies are compact JSON ending in a newline (BEHAVIOUR CHANGE)

`/livez` and `/readyz`, on the observability port and in `create_health_router`, answer `{"status":"ready"}` and a newline, byte for byte what scalo-rs sends, where they answered `{"status": "ready"}` with no newline. The observability port's error bodies end in a newline too. See [core-pillars/health.md](core-pillars/health.md).

**Consumer adjustment** -- a check comparing a probe body as text compares the compact form with its newline. A JSON parse is unaffected.

## 2.32.17 -- grippo 0.3.0, and hashed tokens are 32 hex of HMAC-SHA384 (BEHAVIOUR CHANGE)

scalo requires grippo 0.3.0. With `hash_redaction`, a value becomes `[<RULE>_<32 hex>]`, the first 16 bytes of HMAC-SHA384, where it was 16 hex of HMAC-SHA256. A value logged before and after the upgrade no longer hashes to the same token. A `secrets.exclude_rules` id grippo doesn't know still warns and is left out, as before. See [core-pillars/scrubbing.md](core-pillars/scrubbing.md).

**Consumer adjustment** -- a search or join on hashed tokens matches the new 32-hex form, and spans the upgrade only by the plain value.

## 2.32.17 -- Config names match in ASCII case only (BEHAVIOUR CHANGE)

A nested config name merges with one beneath it when the two differ in ASCII case alone, as scalo-rs merges them. `str.lower()` used to match them, so a titlecase digraph met its capital form, and the Kelvin sign met `k`. Two top-level names that Dynaconf's upper-casing makes one now log a warning naming both. See [core-pillars/config.md](core-pillars/config.md#how-layers-merge).

**Consumer adjustment** -- rename a key the warning names.

## 2.32.17 -- `size()` of a string counts code points (BEHAVIOUR CHANGE)

`size()` of a string counts its code points, as the CEL spec and grippo do, where the in-process engine and a plain ClickHouse column counted UTF-8 bytes. `size('\u00e9t\u00e9')` is 3, where it was 5. `transpile_to_clickhouse` emits `lengthUTF8()` for a string on a plain column and a JSON path alike, and `JSONLength()` for an array or map. Bytes still count bytes. See [api/expression.md](api/expression.md#evaluating).

**Consumer adjustment** -- a filter on the length of non-ASCII text compares against its character count.

## 2.32.17 -- A `file:` credential drops a leading byte-order mark (BEHAVIOUR CHANGE)

`resolve("file:<path>")` drops a UTF-8 byte-order mark at the start of the file, as scalo-rs does. A token saved by a Windows editor used to carry it into the credential, so the server refused it.

**Consumer adjustment** -- none.

## 2.32.17 -- An env value that isn't UTF-8 reads as unset (BEHAVIOUR CHANGE)

The config cascade, scalo's control vars, `<PREFIX>_CONFIG` and `CLI_CONFIG`, and an `env:` secret skip a variable whose value isn't UTF-8, and log one warning naming it, as scalo-rs does. The value used to come through holding lone surrogates, which raised wherever it was encoded. See [core-pillars/config.md](core-pillars/config.md).

**Consumer adjustment** -- set the variable as UTF-8.

## 2.32.17 -- Two metric names exposed as one raise (BEHAVIOUR CHANGE)

The Prometheus backend raises `ValueError` when a new metric writes a series name an earlier metric writes, such as `queue.depth` after `queue_depth`, the gauge `queue_depth_total` after the counter `queue.depth`, or `http.requests`, which the built-in HTTP group holds. Both used to write one series. See [core-pillars/metrics.md](core-pillars/metrics.md#names-and-label-text).

**Consumer adjustment** -- rename one of the two metrics.

## 2.32.17 -- `DirectoryConfigStore` commits only to a repo at its own directory (BEHAVIOUR CHANGE)

The store opened the nearest git repo at or above its directory, so a config directory inside any checkout committed every write into that checkout. It opens the directory itself, as scalo-rs does, and a directory without its own `.git` is not git-tracked. See [api/directory-config.md](api/directory-config.md#git-awareness).

**Consumer adjustment** -- a store that relied on a parent repo gets its own: point it at the repo root, or `git init` the config directory.

## 2.32.17 -- A custom credential name with no ASCII letter or digit raises (BEHAVIOUR CHANGE)

`SensitiveDataFilter.add_sensitive_fields`, `SensitiveDataFilter(extra_fields=)` and `is_credential_name(extra=)` raise `ValueError` for a name with no ASCII letter or digit, and add none of the call's names. grippo matched such a name to nothing, so the value it named was logged whole. Names lower-case by ASCII rules, so a dotted capital I no longer becomes `i` plus U+0307, which grippo read as `id`. Both match scalo-rs. See [core-pillars/scrubbing.md](core-pillars/scrubbing.md).

**Consumer adjustment** -- give the field name an ASCII letter or digit, or mask the field another way until grippo matches Unicode names.

## 2.32.17 -- Text log lines escape control characters, and JSON keeps emoji (BEHAVIOUR CHANGE)

A text, CI or file line prints a newline in the message as `\n`, a CR as `\r`, and any other control but tab, U+2028 and U+2029 as `\uXXXX`, so one record is one line. The GitHub Actions sink percent-encodes a command's text, so a traceback is one annotation. The JSON line writes emoji as logged, where it wrote ASCII tokens such as `[WARN]`. See [core-pillars/logging.md](core-pillars/logging.md#fields).

**Consumer adjustment** -- a log reader that matched a multi-line text message, or an emoji token in JSON, matches the escaped text or the emoji.

## 2.32.17 -- Python 3.15 is the minimum (BEHAVIOUR CHANGE)

scalo requires Python 3.15, where it required 3.14. CPython 3.15's `ssl` sets TLS groups, TLS 1.3 suites and signature algorithms per context, which the CNSA 2.0 profiles need, and 3.14 has no way to. The generated Dockerfile's default images move to `python:3.15-slim` and `ghcr.io/astral-sh/uv:python3.15-trixie-slim`, both on Debian 13, as Astral publishes no bookworm image for 3.15. confluent-kafka 2.16.2, pydantic-core 2.50.5 and pyyaml 6.0.4 are the first releases with 3.15 wheels. lz4 has none yet and builds from C source.

**Consumer adjustment** -- set `requires-python = ">=3.15"`, move CI and images to 3.15, and regenerate a committed `Dockerfile`.

## 2.32.16 -- The config cascade merges and picks its files as scalo-rs does (BEHAVIOUR CHANGE)

A list in a later layer replaces the list beneath it, where it was appended. Across files and env vars, `defaults.yaml` `[1, 2]`, `settings.yaml` `[3]` and `MYAPP_LST='[9]'` give `[9]`, where they gave `[1, 2, 3, 9]`. The module-level `settings` merges a mapping key by key, as `get_config()` does, where a later file replaced the whole mapping. It also reads `<PREFIX>__A__B` as `a.b`. `env_raw=True` keeps an `@` token as text, so `@int 5` reads back as `"@int 5"`. See [core-pillars/config.md](core-pillars/config.md#how-layers-merge).

`get_config()` finds its settings files after it loads `.env`, so an `APP_ENV` set in `.env` picks `settings.{APP_ENV}.yaml` where it picked `settings.development.yaml`. The user config directory is `$XDG_CONFIG_HOME/<app>` when that variable holds an absolute path, where it was always `~/.config/<app>`. See [core-pillars/config.md](core-pillars/config.md#multi-file-discovery).

A file a `ServiceApp` names with `--config`, `<PREFIX>_CONFIG` or `CLI_CONFIG` is the whole config. Where it was laid over every discovered file, no `defaults.yaml`, `settings.yaml`, `settings.{env}.yaml` or `.local.` sibling is read, and `.env` is not loaded in the process. Only the command line and the process environment name the file, so `<PREFIX>_CONFIG` or `CLI_CONFIG` in `.env` names none. Env vars and the managed store still apply. `get_config(merge_existing=False)` no longer reads the `.local.` sibling of an `additional_files` entry. See [core-pillars/config.md](core-pillars/config.md#a-named-config-file).

**Consumer adjustment** -- a list built up across layers now needs its whole value in the top layer that sets it, or `@merge` in front of the env value to append. Move a user config file under `$XDG_CONFIG_HOME` where that is set. A service that passes `--config` beside a `settings.yaml` loses the `settings.yaml`, so fold it into the named file. Export as real env vars anything such a service took from `.env`, its `LOG_LEVEL`, `LOG_FORMAT`, `METRICS_ADDR` and config file name included.

## 2.32.16 -- Env values are typed as scalo-rs types them (BEHAVIOUR CHANGE)

An env value was parsed as TOML. It is typed by scalo-rs's rule, so `True`, `1e3`, `0x1F`, `1_000`, `inf`, `nan`, `2024-01-01` and `'abc'` (quotes included) stay text, `0123` reads as `123`, and `[a, b]` and `{a=b}` become a list and a table. `true`, `false`, `-5`, `1.50` and `"quoted"` read as before. `secrets.openbao.skip_verify`, `secrets.cache.enabled` and `metrics.otel.enabled` take `True` and `off` in any case and refuse other text. See [core-pillars/config.md](core-pillars/config.md#read-it-like-a-dict).

**Consumer adjustment** -- read a flag through a typed model field, or set it lower-case `true`/`false`. A plain `settings.get()` of `True` is now the string `"True"`, and of `False` the truthy string `"False"`.

## 2.32.16 -- Config names follow scalo-rs (RENAME)

Each old name and its new name:

- `logging.*` section, env `LOGGING__*` -- now `logger.*`, env `LOGGER__*`
- `metrics.opentelemetry.*` -- now `metrics.otel.*`
- `metrics.opentelemetry.export_interval_millis`, `export_timeout_millis` -- now `metrics.otel.export_interval_secs`, `export_timeout_secs`, in seconds
- `otel_tracing.batch_scheduled_delay_millis`, `export_timeout_millis` -- now `otel_tracing.batch_scheduled_delay_ms`, `export_timeout_ms`

The old names are read for this release beneath the new ones, so a key set under both takes the new name's value, and each old name logs one warning. **Consumer adjustment** -- rename the keys in config files, Helm values and env before the next release, which reads only the new names.

## 2.32.16 -- HTTP retries and Kafka defaults follow scalo-rs (BEHAVIOUR CHANGE)

`HttpClient` and `AsyncHttpClient` retry a 408, 429, 500, 502, 503 or 504, honour `Retry-After`, and wait 100 ms doubling to 30 s. A 501 or 505 is no longer retried, a 408 or 429 now is, and PURGE and any other method outside GET, HEAD, PUT, DELETE and OPTIONS is sent once unless it carries an idempotency key. `retries` counts the retries on top of the initial attempt, so the default 3 makes 4 attempts where it made 3. A 10 s connect timeout is new. See [api/http-client.md](api/http-client.md#retry-policy).

`PRODUCER_DEFAULTS` sets `enable.idempotence: true`, and `CONSUMER_DEFAULTS` sets `partition.assignment.strategy: cooperative-sticky`, as scalo-rs does. A user `message.timeout.ms` now replaces the default `delivery.timeout.ms`.

**Consumer adjustment** -- pass `retries=2` to keep 3 attempts. A running consumer group on the old default cannot take the new assignor one member at a time, because librdkafka refuses a group that mixes cooperative and eager assignors: stop every member of the group and start them on the new release, or set `partition.assignment.strategy` to the group's old value.

## 2.32.16 -- `generate-artefacts` writes into `docs/` and adds the config artefacts (BEHAVIOUR CHANGE)

`generate-artefacts` defaults to `docs/`, scalo-rs's default, where it defaulted to `ci/`, and writes `config-schema.*` and `capability-catalog.*` when the contract carries a schema or capabilities. A new `config-schema --dir <dir>` writes only those. See [api/cli.md](api/cli.md). **Consumer adjustment** -- a pipeline that relied on `ci/` passes `-o ci`.

## 2.32.16 -- The secrets disk cache moves to `<user cache dir>/scalo/secrets` (BEHAVIOUR CHANGE)

With no `directory` and no `SECRETS_CACHE_DIR`, the disk tier writes under `<user cache dir>/scalo/secrets`, scalo-rs's directory, where it wrote `$XDG_CACHE_HOME/hs-secrets` or `scalo/secrets-cache`. On macOS that is `~/Library/Caches`. For one release it also reads and deletes entries at the old default and takes its `.salt`, so a warm cache keeps serving. See [api/secrets-operations.md](api/secrets-operations.md#caching). **Consumer adjustment** -- a volume or cleanup job that names the old path names the new one, or sets `SECRETS_CACHE_DIR`.

## 2.32.16 -- `ConfigReloader` reloads only when a watched file changes (BEHAVIOUR CHANGE)

The poll reloaded every `poll_interval` whether or not anything changed, firing `on_reload` and counting a success each time. It now looks at `config_paths`, by default the files the live settings were loaded from, and reloads when one appeared, vanished, was replaced or had its mtime moved, at most once per `debounce` (0.5 s). A failed reload is retried with backoff until one succeeds. SIGHUP still reloads at once. Config files are kept by the path they were found or named by, not their symlink target. See [core-pillars/config.md](core-pillars/config.md#hot-reload). **Consumer adjustment** -- a service that relied on the unconditional reload sets `periodic_interval` to the old `poll_interval`.

## 2.32.16 -- A `ServiceApp` is ready once `run_service` has control (BEHAVIOUR CHANGE)

`run` calls `set_ready()` as it hands control to `run_service`, as scalo-rs's runtime does, so `/readyz` answers `ready` while every registered readiness check passes. It answered `not_ready` until the app called `set_ready()`. See [core-pillars/health.md](core-pillars/health.md#serving-the-probes). **Consumer adjustment** -- a service that binds listeners or loads state inside `run_service` before it can take traffic sets `manual_readiness = True` and keeps its own `set_ready()` call.

## 2.32.16 -- Probe bodies are `{"status": ...}` alone, and readiness reports `starting` (BEHAVIOUR CHANGE)

`/livez`, `/readyz` and the `HealthManager` response methods return `{"status": ...}`, the body scalo-rs sends, without `timestamp` or `checks`. `/readyz` answers `starting` until `set_started()` or `set_ready()` has run, where it answered `not_ready`. Both are 503. See [core-pillars/health.md](core-pillars/health.md). **Consumer adjustment** -- code that read `checks` or `timestamp` from a response reads `status`, and an alert on `not_ready` also matches `starting`.

## 2.32.16 -- `import scalo` loads each module on first use (BEHAVIOUR CHANGE)

`scalo` and `scalo.logger` load a name when it is first read, where `import scalo` loaded config, the CLI, health, logger, metrics, runtime and version_check. Every name still imports from both, and `AUTO_LOGGER_CONFIG=1` still runs `setup()` on any scalo import. See [core-pillars/logging.md](core-pillars/logging.md). **Consumer adjustment** -- code that found `scalo.config` or another submodule in `sys.modules` after a bare `import scalo` imports that submodule itself.

## 2.32.16 -- `ContractIdentity.detect` resolves the commit as scalo-rs does (BEHAVIOUR CHANGE)

`detect` trims and lowercases `GITHUB_SHA`, and a value that is still not a SHA falls through to `git rev-parse HEAD` rather than raising. `CI_COMMIT_SHA` is deprecated: scalo-rs does not read it, so it logs one warning and goes in the next release. An `image_ref` with edge whitespace is accepted as given. See [deployment/identity.md](deployment/identity.md). **Consumer adjustment** -- a GitLab pipeline sets `GITHUB_SHA` or runs where `git rev-parse HEAD` works.

## 2.32.16 -- The `info` gauge drops its `app` label (BEHAVIOUR CHANGE)

`AppMetrics` writes `info{version, commit}`, the labels scalo-rs writes, where it wrote `info{version, commit, app}`. See [core-pillars/metrics.md](core-pillars/metrics.md). **Consumer adjustment** -- a query that selects or groups `info` by `app` uses the scrape labels (`job`, `pod`) instead.

## 2.32.16 -- Consumer group series carry `group_id` (BEHAVIOUR CHANGE)

`consumer_lag` is labelled `group_id`, `topic` and `partition`, and `consumer_partitions_assigned` and `consumer_rebalance_total` gain `group_id`, as scalo-rs labels them. `set_lag`, `set_partitions_assigned` and `record_rebalance` take an optional `group_id`, and leave it empty when none is passed. `KafkaConsumer` and `AsyncKafkaConsumer` take an optional `metrics=` manager and then fill all three themselves, lag from librdkafka's statistics, which they turn on every second unless `statistics.interval.ms` is set. See [core-pillars/metrics.md](core-pillars/metrics.md). **Consumer adjustment** -- pass `metrics=` to a scalo consumer and drop the app's own writes of those three series, or pass the consumer group to the setters. A query that sums the series is unchanged.

## 2.32.16 -- The log throttle is scalo-rs's token bucket (BEHAVIOUR CHANGE)

`setup()` throttles with a token bucket per line signature, as scalo-rs does: burst 50 and one token a second by default, set by `LOG_THROTTLE_ENABLED`, `LOG_THROTTLE_BURST` and `LOG_THROTTLE_RATE` or by `setup(throttle=ThrottleConfig(...))`. A signature leaves out `request_id`, `trace_id` and `span_id` and keeps every other field and the call site. A dropped line is no longer counted into a `(suppressed N similar)` suffix on the next one. `setup(rate_limit_sec=N)` still works for this release with one warning, as `ThrottleConfig(enabled=True, burst=1, rate=1 / N)`. A record reaching both the console and a log file now passes the throttle once, where the file sink got none of the lines while `rate_limit_sec` was set. See [core-pillars/logging-output.md](core-pillars/logging-output.md#throttling-and-the-record-path).

**Consumer adjustment** -- replace `rate_limit_sec=N` with `throttle=ThrottleConfig(enabled=True, ...)` or the `LOG_THROTTLE_*` variables, and stop matching `(suppressed N similar)` in log searches. `RateLimitFilter` used on its own is unchanged.

## 2.32.16 -- The scaling memory gate defaults to 0.8 (BEHAVIOUR CHANGE)

`ScalingPressureConfig.memory_gate_threshold` defaults to `0.8`, scalo-rs's default, where it was `0.85`. Memory at 80% of its limit pegs the score at 100. See [api/scaling.md](api/scaling.md). **Consumer adjustment** -- a service that wants the old gate sets `memory_gate_threshold=0.85`.

## 2.32.16 -- The version check sends scalo-rs's `os` and `arch` (BEHAVIOUR CHANGE)

The payload's `os` is `linux`, `macos` or `windows` and its `arch` is `x86_64` or `aarch64`, the values scalo-rs sends, where it sent Python's `Linux`, `Darwin`, `AMD64` and `arm64`. See [api/version-check.md](api/version-check.md#payload). **Consumer adjustment** -- none in a service. A version-check server that grouped by the old values reads the new ones.

## 2.32.16 -- TLS profiles are scalo-rs's (BEHAVIOUR CHANGE)

`CryptoProfile` is `STRONG` (the default), `COMMERCIAL` and `CNSA2`, with scalo-rs's TLS 1.2 suites and groups. `strong` keeps TLS 1.2 on by default for this release, on its two AES-256-GCM suites, so a TLS 1.2-only peer on the old `PROD` default still connects. The release after makes `strong` TLS 1.3 only, as scalo-rs's is. TLS 1.2 is the cascade key `tls.profiles.<profile>.allow_tls12`, and the env valves are the cascade keys `tls.verify` and `tls.allow_weak`. `PROD`, `DEVTEST` and `HIGHSEC` map onto `strong`, `strong` and `cnsa2`, and `SCALO_TLS_VERIFY` and `SCALO_TLS_ALLOW_WEAK` still work, each for one release with a deprecation warning. See [api/crypto.md](api/crypto.md).

**Consumer adjustment** -- for a peer with no TLS 1.3, set `tls.profiles.strong.allow_tls12: true` now, or pass `CryptoProfile.COMMERCIAL`, so it keeps working when the default flips. `allow_tls12: false` opts into TLS 1.3 only today. Move the env valves to `tls.verify` and `tls.allow_weak`, and the old names to the new ones.

## 2.32.16 -- OpenBao reads Vault's env names, with a 60 s timeout (BEHAVIOUR CHANGE)

`timeout_secs` defaults to 60, the Vault CLI's, where it was 30, and `0` sets no limit. A key the `openbao` section leaves out is read from `VAULT_TOKEN_FILE` or `~/.vault-token`, `VAULT_CACERT`, `VAULT_SKIP_VERIFY`, `VAULT_K8S_ROLE` and `VAULT_CLIENT_TIMEOUT`, besides the `VAULT_*` names it read before. With no `auth.method`, AppRole or Kubernetes is taken when their env names are set and no token is found. The `vault` section, source `provider` and `provider=` name still work, each for one release with a deprecation warning. See [api/secrets-providers.md](api/secrets-providers.md#openbao-connection). **Consumer adjustment** -- rename `vault` to `openbao`. On a machine with a `~/.vault-token`, a section with no token now uses it.

## 2.32.16 -- The JSON log line is scalo-rs's (BEHAVIOUR CHANGE)

`level` uses tracing's names, so `WARNING` prints `WARN`, `SUCCESS` prints `INFO` and `CRITICAL` prints `ERROR`. `message` and `exception` move inside `fields`. `function` gives way to `filename`. The line ends with `service` and `version` when the service sets them, then the pod keys, and has `span` and `spans` inside `scalo.logger.span()`. The JSON is compact, with no space after `:` or `,`. See [core-pillars/logging.md](core-pillars/logging.md#json-records). **Consumer adjustment** -- a log query or parser reads `fields.message`, `fields.exception` and the tracing level names. A severity regex on `"level":"..."` keeps working. One that expects `": "` with a space doesn't.

## 2.32.16 -- An OpenBao 403 from a bad token serves the stale cache (BEHAVIOUR CHANGE)

Every OpenBao 403 raised `SecretPermissionError`, so an expired or revoked token dropped the cached secret and every read failed. On a 403 the provider now reads `auth/token/lookup-self`. A refused lookup raises `AuthenticationError`, which serves the stale copy within `stale_grace_secs`, and AppRole or Kubernetes logs in again on the next read. A policy denial stays `SecretPermissionError`. See [api/secrets-operations.md](api/secrets-operations.md#when-a-read-fails). **Consumer adjustment** -- code that caught `SecretPermissionError` to spot a bad token catches `AuthenticationError`. A token made with `no_default_policy` can't read its own lookup, so its 403s read as a bad token.

## 2.32.16 -- Managed policy refuses more secrets, and an unreadable store fails the load (BEHAVIOUR CHANGE)

The managed layer refuses `*_authorization`, `auth.key`, any value under `headers` and a URL with a user name or password, as scalo-rs does. A registry key or plist that exists and can't be read, doesn't parse or has no dict at its root raises `ValueError`, where it was skipped with a warning. See [core-pillars/managed-config.md](core-pillars/managed-config.md#secrets). **Consumer adjustment** -- move those values to a config file or the environment, and fix a store the load now reports.

## 2.32.16 -- Credential specs (additive)

`scalo.secrets.resolve` reads `vault:`, `bao:`, `openbao:`, `file:`, `aws:` and `env:` specs through the secrets providers, with scalo-rs's spec table and errors. See [api/secrets.md](api/secrets.md#credential-specs). **Consumer adjustment** -- none.

## 2.32.15 -- The log scrubber is grippo (BEHAVIOUR CHANGE)

Secrets, credential names and pairs, PII and the rules `regex` test run on grippo, and `regex`, `phonenumbers` and `python-stdnum` leave the base install. A value masked by its name logs as `[CREDENTIAL_FIELD_REDACTED]` where it logged `***REDACTED***`, in record fields, message text and `SensitiveDataFilter` alike. An int past 64 bits in a field logs as its decimal text.

`log_scrub_*` metrics carry grippo's layer names (`secret`, `field`, `text`, `pii`), and duration and errors carry `layer="all"`. The gitleaks rules that read a file path (`freemius-secret-key`, `hashicorp-tf-password`, `kubernetes-secret-yaml`, `nuget-config-password`, `pkcs12-file`) no longer run on log text. A scrub that fails raises, so the logger withholds the text.

`SensitiveDataFilter` masks a dict as record fields are masked, so it returns JSON data with its keys as text. Removed: `scalo.logger.filters.MASK_VALUE`, `mask_url_userinfo`, `url_passwords` and `get_sensitive_filter`, `scalo.logger.scrub.FieldNameScrubber`, `SecretsScrubber`, `LabelFn`, `make_hash_labeler` and `resolve_labeler`, the `pii`, `gitleaks_toml`, `labeler` and `parity_manifest` modules, `LayeredScrubber(layers=...)`, and the `scalo/data` pattern files.

**Consumer adjustment** -- import `MASK_VALUE`, `mask_url_userinfo` and `url_passwords` from `grippo`, build a scrubber with `build_scrubber(ScrubConfig(...))`, and match `[CREDENTIAL_FIELD_REDACTED]` where a search or alert matched `***REDACTED***`.

## 2.32.14 -- TRACE records are scrubbed (BEHAVIOUR CHANGE)

`LogLevelsConfig.trace` and the `logging.scrub.log_levels.trace` default are true, so a TRACE record's message and traceback go through the scrubber as every other level's do, as scalo-rs scrubs them. See [core-pillars/scrubbing.md](core-pillars/scrubbing.md). **Consumer adjustment** -- none for most. A service that logs at TRACE in volume and wants the old cost sets `logging.scrub.log_levels.trace: false`.

## 2.32.14 -- Page tokens are signed, not encrypted, and the `api` extra drops `cryptography` (BEHAVIOUR CHANGE)

A page token is base64url JSON with an HMAC-SHA256, so a client can read the offset in it but can't change it. A token an older release issued answers 400 `invalid_page_token`, and the client starts again from the first page. See [api/api-conventions.md](api/api-conventions.md). **Consumer adjustment** -- a service that imports `cryptography` itself and had it only through `scalo[api]` declares it.

## 2.32.14 -- CEL string escapes decode before a filter is pushed down (BEHAVIOUR CHANGE)

`transpile_to_clickhouse` kept `\x41`, `\101`, `\u00e9`, `\n` and the rest as written, so the SQL compared a different string than CEL does in process. It decodes every escape CEL defines, and writes a control character into the SQL as `\xHH`. See [api/expression.md](api/expression.md#transpile-to-clickhouse-sql). **Consumer adjustment** -- a pushed-down filter with an escape in a string literal matches the rows CEL matches, which may differ from what it matched before.

## 2.32.13 -- The drift check joins each catalogue field to its schema option (BEHAVIOUR CHANGE)

`FieldSpec` takes `schema_path`, the dotted path of the config option it describes (`store.protocol`, `tables[].format`, `outputs{}.levels[]`), and `check_config_artifact_drift` runs `check_catalogue_against_schema` before it compares files. It fails on a `schema_path` that reaches no option, and on a field with `enum_values` that has no `schema_path` or whose option allows a different set. `DeploymentContract` adds `openssl_conf`, default empty and always emitted, so the scalo-service chart sets no `OPENSSL_CONF` (it points it at `/tmp/scalo-openssl.cnf` when the key is missing, a file scalo-py never writes). **Consumer adjustment** -- set `schema_path` on every enum field, make a closed-set option an enum in the config model so the schema allows exactly its `enum_values`, then regenerate and commit `config-schema.*` and `capability-catalog.*`.

## 2.32.12 -- Credential names read past `data`, `primary` and `secondary` (BEHAVIOUR CHANGE)

`pgpass` is a sensitive field, and a trailing `data`, `primary` or `secondary` is read past as `value` and `hash` are, so `PGPASS`, `privateKeyData`, `x-api-key-primary` and `client_secret_secondary` mask. A bare `key`, `keys`, `value` or `values` masks when the name of the mapping or list holding it is a credential, so `client_auth={"key": ...}` and `credentials={"key": ...}` mask and `partitioner={"key": ...}` does not. See [core-pillars/scrubbing-layers.md](core-pillars/scrubbing-layers.md#layer-2-field-name-regex). **Consumer adjustment** -- expect more masking, and log a value an operator must read under a name that holds no field.

## 2.32.11 -- Hashed redaction labels are HMAC-SHA256, cut to 16 hex (BEHAVIOUR CHANGE)

With `hash_redaction=True` a label was keyed BLAKE2b cut to 6 hex, so a Python and a Rust service gave two labels for one value. It is HMAC-SHA256 keyed with `secret_hash_key` or `LOG_SCRUB_HASH_KEY`, cut to 16 hex (`[EMAIL_a3f5b2c4d6e8f001]`), as the Rust scrubber writes it, and a key longer than 64 bytes is no longer cut. **Consumer adjustment** -- a saved search, alert or dashboard that matches an old 6-hex label matches the 16-hex one.

## 2.32.11 -- L1 redacts only what gitleaks reports (BEHAVIOUR CHANGE)

L1 read only each rule's keywords and `secretGroup` from `gitleaks.toml`. It applies each rule's `entropy` threshold, the global allowlist and the rule's own allowlists and stopwords the way gitleaks does, so log prose a rule matched but gitleaks passes is no longer redacted. See [core-pillars/scrubbing.md](core-pillars/scrubbing.md#scrub-architecture). **Consumer adjustment** -- a value that must stay masked and that gitleaks passes is masked by its field name, with `SensitiveDataFilter.add_sensitive_fields`.

## 2.32.11 -- Credential names match their last words, and a card needs evidence (BEHAVIOUR CHANGE)

A name is a credential when its last words spell a sensitive field, so `TokenElevationType`, `PasswordLastSet`, `tokens_used`, `token_count`, `max_tokens`, `tokenizer`, `mapping`, `author`, `oauth`, `is_private` and `LogonSession` keep their values where the substring rule masked them. A trailing `value`, `pem`, `hash`, version (`v2`) or number word is read past, a short term's plural such as `tokens` masks any value but a number, and a field of six letters or more may end the last word part-way or take a plural (`PGPASSWORD`, `passwords`). `session` and `private` are no longer fields, and `bearer_token` and `session_key` are.

A Luhn-valid number is a card only when it is printed as 4-4-4-4, 4-6-5 or 4-6-4 with one separator, or follows `card`, `creditcard`, `cc`, `pan`, `visa`, `mastercard` or `amex` as a whole word within 30 characters, where a word inside a redaction label doesn't count. See [core-pillars/scrubbing-layers.md](core-pillars/scrubbing-layers.md#layer-2-field-name-regex). **Consumer adjustment** -- a bare 16-digit number in a log line is no longer redacted, so log a card under a name or a card word if it must be masked, and expect a field the substring rule masked, such as `session_timeout_ms`, to show.

## 2.32.10 -- `DirectoryConfigStore` reads return deep copies (BEHAVIOUR CHANGE)

`get` returned a shallow copy of a table and the cached value itself for a key, so changing a nested dict you got back changed the cache for every reader. It returns a deep copy, as `set` and the change callbacks now copy what they take or hand out. See [api/directory-config.md](api/directory-config.md). **Consumer adjustment** -- write a change back with `set`, because mutating what `get` returned no longer reaches the store.

## 2.32.10 -- A `ServiceApp` makes its config the module-level `settings` (BEHAVIOUR CHANGE)

The version check, span export, the expression profile and the Kafka health thresholds read `scalo.config.settings`, which had the import-time `ENV_PREFIX` and no `--config` file. `ServiceApp` now adopts the config it loads as `settings`, so they read the app's `env_prefix` and its `--config` file. An `otel_tracing` or `kafka.health` key set from the environment was also dropped for its upper-case name, and now takes effect. See [core-pillars/config.md](core-pillars/config.md#read-it-like-a-dict). **Consumer adjustment** -- export those keys under the app's prefix (`MYAPP_VERSION_CHECK__ENABLED`, not `VERSION_CHECK__ENABLED`), and check an `otel_tracing` or `kafka.health` env key you set that had no effect.

## 2.32.10 -- A `ServiceApp` applies `logging.scrub` (BEHAVIOUR CHANGE)

`ServiceApp` ignored `logging.scrub.*` and ran the default scrubber. It reads the section from the config it loaded, a `--config` file and the app's env prefix included, and `setup()` reads it from the process-wide settings. See [core-pillars/scrubbing.md](core-pillars/scrubbing.md). **Consumer adjustment** -- check a `logging.scrub` section already in your config, because `enabled: false` or `pii.enabled: false` now takes effect.

## 2.32.10 -- `libgit2_runtime_package` names the package each release carries (BEHAVIOUR CHANGE)

It returned `libgit2-1.7` for every release but trixie, so an image on bookworm, jammy or focal failed to build. It returns `libgit2-1.5`, `libgit2-1.1` and `libgit2-28` for those, and raises `ValueError` for a codename outside `BaseDistro`, where it guessed `libgit2-1.7` before. See [deployment/native-deps.md](deployment/native-deps.md#for_scalo_features-polyglot-apps). **Consumer adjustment** -- pass one of `trixie`, `bookworm`, `noble`, `jammy` or `focal` as `distro_codename`, and regenerate a committed `Dockerfile` built on bookworm, jammy or focal.

## 2.32.4 -- `DirectoryConfigStore` rejects a write over a table it cannot read (BEHAVIOUR CHANGE)

`set` read a malformed, non-mapping or unreadable table as empty and wrote back only the new key. It raises `ValueError` or the `OSError`, as `delete` does. **Consumer adjustment** -- fix or remove a broken table before writing to it.

## 2.32.4 -- The secrets disk cache is keyed by backend and principal (BEHAVIOUR CHANGE)

A disk entry was keyed `<provider name>:<path>:<key>`, so managers reading one path from different backends or principals shared it, and colons could collide. It is keyed by the provider's `cache_identity`, the path and the sub-key, and old entries are not read. See [api/secrets-operations.md](api/secrets-operations.md#caching). **Consumer adjustment** -- a custom `SecretProvider` whose reads depend on its config overrides `cache_identity(salt)`, passing each credential through `credential_digest(value, salt)`.

## 2.32.4 -- A Kafka consume error no longer skips its batch on the next commit (BEHAVIOUR CHANGE)

`consume` dropped a failed batch's good messages while librdkafka had stored their offsets, so the next `commit()` skipped them. `KafkaConsumer` and `AsyncKafkaConsumer` store an offset only once its message is returned, and seek a failed batch back. See [transport/kafka.md](transport/kafka.md#kafkaconsumer). **Consumer adjustment** -- a `commit()` with nothing returned since the last one raises `_NO_OFFSET`. Setting `enable.auto.offset.store` keeps the old behaviour.

## 2.32.4 -- Kafka broker calls end at `socket.timeout.ms`, and topic errors raise (BEHAVIOUR CHANGE)

Broker calls that waited forever wait at most `socket.timeout.ms` (30 s unset), or the `KafkaAdmin` method's `timeout`, then raise `KafkaTimeoutError`. A missing topic raises `TopicNotFoundError` where the read clients returned empty, and any other topic error raises `KafkaException`. `scalo.kafka.readonly.TopicNotFoundError` is now `scalo.kafka.TopicNotFoundError`. See [transport/kafka.md](transport/kafka.md#admin-defaults-admin_defaults). **Consumer adjustment** -- catch the new errors where an empty answer or a hang stood in for them.

## 2.32.4 -- A division with no fixed type no longer pushes down (BEHAVIOUR CHANGE)

`transpile_to_clickhouse` wrote [CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md)'s `/` as ClickHouse's double `/` even between ints. It writes `intDiv` where an operand is int-typed, `/` where one is double-typed, and raises `TranspileError` where neither is. See [api/expression.md](api/expression.md#transpile-to-clickhouse-sql). **Consumer adjustment** -- evaluate such a filter in process, or type an operand with `double()` or `int()`.

## 2.32.4 -- Generated images install no Kafka C libraries (API CHANGE)

`NativeDepsContract.for_scalo_extras` maps no extra to a package, and `for_scalo_features` maps only `directory-config-git` (libgit2), as scalo-rs does. `CONFLUENT_KEY_FINGERPRINT` is gone, and an `AptRepoContract` with an empty `codename` takes `distro_codename`. See [deployment/native-deps.md](deployment/native-deps.md). **Consumer adjustment** -- regenerate a committed `Dockerfile` or `Dockerfile.runtime`.

## 2.32.4 -- Shared test services, and the compose files gone (additive)

`scalo.deployment.test_support.pytest_plugin` gives a pytest run one ClickHouse, Kafka and OpenBao, shared by every xdist worker. See [deployment/test-support.md](deployment/test-support.md#shared-test-services). scalo-py's `docker-compose.kafka.yml` and `docker-compose.openbao.yml` are gone.

## 2.31.20 -- `matches()` needs `allow_regex` (BEHAVIOUR CHANGE)

The expression profile rejects `matches()` unless it allows regex, as scalo-rs's does, because regex cost per record is unbounded. `validate`, `diagnose`, `compile_expression`, `evaluate`, `evaluate_condition` and `transpile_to_clickhouse` all enforce it. The profile is now `ProfileConfig` (`allow_regex`, `allow_iteration`, `allow_time`), read from the cascade's `expression` key, and `validate`, `diagnose`, `compile_expression` and `transpile_to_clickhouse` take `profile=` to override it per call. `matches` moved from `ALLOWED_FUNCTIONS` to `DISALLOWED_FUNCTIONS` and `RESTRICTED_REGEX`.

The profile check reads string and bytes literals (quoted, triple-quoted and raw), `//` comments and the gap before a call the way CEL's lexer does. A function name inside a literal or comment is no longer reported, so `msg.contains("map(x)")` validates clean. A call hidden behind a raw literal's backslash, a triple-quoted literal, a comment, or a tab or newline before its `(` is refused, where it validated clean and ran: `r"\" == "x" || x.matches("a")` and `x.matches//\n("a")` are two. See [api/expression.md](api/expression.md#the-expression-profile).

**Consumer adjustment** -- an app that validates, evaluates or transpiles regex conditions sets `expression.allow_regex: true` in its config, or passes `profile=ProfileConfig(allow_regex=True)`. A test that expects `matches` in `ALLOWED_FUNCTIONS` looks in `RESTRICTED_REGEX`.

## 2.31.20 -- `evaluate_condition` returns `False` on every evaluation error (BEHAVIOUR CHANGE)

A missing map key, division by zero, an index out of range or an overflow raised `KeyError`, `ZeroDivisionError`, `IndexError` or `OverflowError` out of `evaluate_condition`. Each returns `False`, like a missing variable. Each distinct expression is compiled once and kept, where it was compiled on every call.

**Consumer adjustment** -- none, unless a caller caught one of those errors around `evaluate_condition`.

## 2.31.20 -- A reload that fails validation keeps the last good config (BEHAVIOUR CHANGE)

`ConfigReloader.reload_now` reloaded the live settings and then validated them, so a config `validate_fn` rejected stayed live. It reloads a copy, validates the copy and swaps it in only when it passes. `validate_fn` receives the copy, and `on_reload` still receives `scalo.config.settings`. See [core-pillars/config.md](core-pillars/config.md#hot-reload).

**Consumer adjustment** -- a `validate_fn` that read `scalo.config.settings` instead of its argument reads its argument.

## 2.31.20 -- The `expression` extra needs common-expression-language 0.10.0

The floor rose from 0.5.6 to 0.10.0. It is the first release that imports in a clean install and is built on cel-rust 0.14.5, the crate floor scalo-rs compiles against.

**Consumer adjustment** -- a lock holding an older release moves to 0.10.0 or later.

## 2.31.20 -- `scalo.rules` and `diagnose` (additive)

New `scalo.rules`, needing the `expression` extra: ordered first-match rule sets, with native tests and CEL Fast conditions, literal, copy and lookup actions, a per-call clamp and per-row hit counters, checked against scalo-rs's rules corpus. `diagnose` returns `validate`'s findings with the UTF-8 byte span each covers, and `Span.char_offsets` and `Span.utf16_offsets` convert a span for an editor that indexes by character or by UTF-16 code unit. See [api/rules.md](api/rules.md) and [api/expression.md](api/expression.md#validating-and-locating-a-problem).

**Consumer adjustment** -- none.

## 2.31.15 -- A configured secrets provider with no SDK is left out, not fatal (BEHAVIOUR CHANGE)

`SecretsManager.from_config` caught `ImportError` for a provider whose extra is not installed, but the providers raise `ProviderNotAvailableError`. The warning never fired and `from_config` raised at startup. It logs the warning and returns without that provider. Using the provider raises `ProviderNotConfiguredError`, and a named source falls back to ENV. See [api/secrets-providers.md](api/secrets-providers.md#a-provider-whose-sdk-is-not-installed).

**Consumer adjustment** -- code that relied on the startup exception to catch a missing extra checks that the provider is in `health_check()`, or builds it directly (`AWSProvider(...)`), which still raises `ProviderNotAvailableError`.

## 2.31.14 -- The AWS secrets provider has no default region (BEHAVIOUR CHANGE)

`AWSConfig.region` defaults to `None`, and the client sets a region only when one is configured. `SecretsManager.from_config` takes it from `aws.region`, then `AWS_REGION`, then `AWS_DEFAULT_REGION`. An unset region was forced to `us-east-1`, so a deployment with no region configured read and wrote secrets in the wrong region. It goes to the SDK, which reads the active profile's region. With none, every call fails because botocore cannot build a client (`NoRegionError`). scalo-rs dropped the same default in 2.12.3. See [api/secrets-providers.md](api/secrets-providers.md#aws-region-kms-key-and-deletion-window).

**Consumer adjustment** -- anything that relied on the `us-east-1` default names the region it means, in `aws.region`, `AWSConfig(region=...)`, `AWS_REGION` or `AWS_DEFAULT_REGION`.

## 2.31.14 -- A secret pending deletion raises `SecretPendingDeletionError` (BEHAVIOUR CHANGE)

AWS will not read, update or re-create a secret inside its deletion recovery window. That answer was a bare `ProviderError` reading `InvalidRequestException`. It is now `SecretPendingDeletionError`, a `ProviderError` subclass naming the operation and the path. New `AWSConfig` fields set the window and the encryption key: `recovery_window_days` (`None` keeps the AWS default of 30 days, `0` deletes at once, 7-30 sets the window, anything else is refused when the config is built) and `kms_key_id`, which encrypts the secrets the provider creates.

**Consumer adjustment** -- none. A handler for `ProviderError` still catches it.

## 2.31.14 -- File provider secrets are owner-only (BEHAVIOUR CHANGE)

`FileProvider` wrote each secret file with the process umask, which is `0644` under the usual `022`. `create` writes `0600` and makes each missing directory `0700`, whatever the umask. `update` sets an existing file to `0600` before it writes.

**Consumer adjustment** -- a reader running as another user gets `PermissionError` on a file scalo writes. Run it as the same user, or read the secret through scalo. An `update` of a file the process does not hold as owner fails with `SecretPermissionError` and leaves the file as it was.

## 2.31.12 -- URL passwords mask to the last `@`, and a list of two names is not a pair (BEHAVIOUR CHANGE)

The password in `scheme://user:password@host` is masked up to the last `@` a host follows, so `postgres://u:ab@cd/ef@host/db`, which logged `cd/ef`, logs as `postgres://u:***REDACTED***@host/db`. The same holds when `?` or `#` follows an `@` in the password. `scalo.logger.filters.mask_url_userinfo` applies the rule to any string. See [core-pillars/scrubbing-layers.md](core-pillars/scrubbing-layers.md#layer-2-field-name-regex).

A two-item list under a key is no longer read as a `(name, value)` pair, so `{"fields": ["email", "name"]}` is logged whole. A two-item tuple, and a two-item list inside a list or tuple, stay pairs. See [core-pillars/logging.md](core-pillars/logging.md#fields).

**Consumer adjustment** -- an `@` later in the path or query of a URL that has a password is masked with it: `https://u:p@host/x?to=ops@example.com` logs as `https://u:***REDACTED***@example.com`. Code carrying its URL-password regex calls `mask_url_userinfo` instead.

## 2.31.11 -- Credential names match by substring, in any spelling (BEHAVIOUR CHANGE)

Log fields, dict keys, `key=value` and `key: value` text, and Kafka config reprs mask a value whose name holds a sensitive field anywhere in it, the rule scalo-rs uses. Separators and camelCase do not hide one, so `sasl_password`, `x-api-key`, `secretAccessKey` and `PGPASSWORD`, which went out in clear, are masked. `SENSITIVE_FIELDS` is the union of the scalo-py and scalo-rs lists and the standard's sensitive-field floor, adding `pass`, `pin`, `session`, `private`, `email`, `phone` and qualified keys such as `signing_key`. A URL password holding `@` is masked whole. All of it goes through one matcher, `scalo.logger.filters.is_credential_name`. See [core-pillars/scrubbing-layers.md](core-pillars/scrubbing-layers.md#layer-2-field-name-regex).

**Consumer adjustment** -- expect more masking. A longer name that includes a field is masked as well: `token_count`, `tokenizer`, `mapping` (`pin`), `author` (`auth`), `session_timeout_ms` (`session`) and `email_count` (`email`). Log a value an operator must read under a name that holds no field. Code that matches a name against `SENSITIVE_FIELDS` itself calls `is_credential_name` instead.

## 2.31.6 -- scalo writes no Helm chart or ArgoCD Application (API CHANGE)

The chart generator, the ArgoCD generator and the chart check are removed: `generate_chart`, `generate_argocd_application`, `ArgocdConfig`, `argocd_repo_url_from_cascade`, `argocd_dest_namespace_from_cascade`, `validate_helm_values`, `ParseYamlError` and `scalo.deployment.generate.to_camel_suffix`, along with the `templates/helm/scalo-app` scaffold. `generate-artefacts` stops writing `argocd-application.yaml` and reads no `deployment.argocd.*` key. The Kubernetes objects come from the thin chart a chart assembler builds from `deployment-contract.json` on the [scalo-service](https://github.com/hyperi-io/scalo-rs/blob/main/charts/scalo-service/README.md) library chart. To preview a service's chart locally, run `hyperi-ci chart assemble` -- see [deployment/artefacts.md](deployment/artefacts.md#kubernetes-objects). `generate_argocd_app_project`, the sync-wave constants and `ContractIdentity.as_yaml_annotations` stay.

**Consumer adjustment** -- remove every call to the removed names and the tests that make them, in the same change as the bump, along with any committed `chart/` or `argocd-application.yaml` and any `deployment.argocd.*` setting. Deploy from the thin chart.

## 2.31.4 -- `SecretsManager.clear_memory_cache` is removed (API CHANGE)

The classmethod did nothing. The memory cache belongs to each instance, so there was no class-level cache for it to clear.

**Consumer adjustment** -- call `clear_cache()` on the instance, which empties its memory and disk tiers. `SecretsManager.clear_memory_cache()` now raises `AttributeError`.

## 2.31.4 -- `CacheConfig(enabled=False)` turns off the memory cache too (BEHAVIOUR CHANGE)

`enabled=False` used to switch off only the disk tier, and the in-process memory cache still served each value for `ttl_secs`. Every read goes to the provider, there is no stale-grace fallback, and a provider failure raises. See [api/secrets-operations.md](api/secrets-operations.md#caching).

**Consumer adjustment** -- a consumer that wants in-process caching sets `enabled: true`. One that turned caching off so a rotated secret is read at once needs no change.

## 2.31.4 -- The secrets disk tier writes only sealed entries, or plaintext under an opt-in (BEHAVIOUR CHANGE)

With no `encryption_key` the disk cache wrote each secret as hex JSON. It writes only with `encryption_key` set or `allow_plaintext_disk_cache: true`, and otherwise caches in memory only and does not read a plaintext file it finds. The opt-in is refused when the app environment is `production` or `prod`.

With `enabled=True` the stale-grace fallback serves from the in-memory tier as well as the disk tier, taking the newest fetched value still inside `stale_grace_secs`. Before 2.31.4 it read the disk entry alone. Without `encryption_key` or the opt-in there is no disk entry, so a stale value no longer survives a restart: after one, a provider failure raises until the first successful read.

**Consumer adjustment** -- a consumer that needs cached secrets, or the stale-grace fallback, to survive a restart sets `encryption_key`. Plaintext entries on disk are no longer read, so delete them.

## 2.31.4 -- L3 email redaction needs a letter in the domain's last label (BEHAVIOUR CHANGE)

`pkg@1.2.3`, npm and pip specs such as `@scope/pkg@2.0.0`, and `user@10.0.0.1` pass through unredacted. Literal, `%40` and `%2540` addresses are redacted as before. See [core-pillars/scrubbing-layers.md](core-pillars/scrubbing-layers.md#layer-3-email-addresses).

**Consumer adjustment** -- none. A consumer that must hide a user-at-IPv4 value masks its field by name with `SensitiveDataFilter.add_sensitive_fields`.

## 2.31.4 -- An unreachable OpenBao fails login as `ProviderError` (BEHAVIOUR CHANGE)

The AppRole and Kubernetes logins raised `AuthenticationError` for every failure, a refusal and a connection error alike, with the cause dropped. A 400-499 answer other than 429 is still `AuthenticationError`. A server that cannot be reached, rate limits the login (429), redirects it (3xx), answers 5xx or sends a body that is not JSON raises plain `ProviderError`. Both chain the underlying `httpx` error as `__cause__`.

**Consumer adjustment** -- code that catches `AuthenticationError` to handle an outage catches `ProviderError` as well, or instead. `AuthenticationError` subclasses `ProviderError`, so a handler for `ProviderError` still sees both.

## 2.31.4 -- Background refresh re-fetches fresh secrets (BEHAVIOUR CHANGE)

`start_refresh()` read each cached secret back through the normal read path, which answered from the memory cache while the entry was fresh. With the default `refresh_interval_secs` (1800) under `ttl_secs` (3600) it never reached a provider. Each refresh fetches every cached secret from its provider, replaces the cached value and reports a rotation when the version changed.

**Consumer adjustment** -- expect one provider read per cached secret per refresh interval. Lengthen `refresh_interval_secs` if that is more load than the secrets backend should take.

## 2.31.4 -- HTTP retry logs name the error by class and status (BEHAVIOUR CHANGE)

stamina's default retry hooks recorded `repr()` of the httpx error, which has the request URL. `HttpClient` and `AsyncHttpClient` hand them a carrier whose repr is the class plus any status, so `stamina.caused_by` reads `HTTPStatusError(status=503)` or `ConnectError`. The Prometheus `stamina_retries_total` `error_type` label for these retries reads `scalo.http.client._RetriedHTTPError` where it read `httpx.HTTPStatusError`, `httpx.ConnectError` and so on. Callers still receive the original httpx exception. See [api/http-client.md](api/http-client.md#observability).

**Consumer adjustment** -- a dashboard or alert that filters retries on an httpx `error_type` value filters on `scalo.http.client._RetriedHTTPError`, and reads the class and status from the log field.

## 2.31.4 -- Rotation events need a version on both sides (BEHAVIOUR CHANGE)

A `RotationEvent` fires only when the cached and the fetched `SecretValue.version` are both set and differ, so `new_version` is never `None` and an unversioned value no longer reports every fetch as a rotation.

**Consumer adjustment** -- none, unless a callback relied on events from a provider that returns no version.

## 2.31.3 -- `scalo.deployment.topology` is removed (API CHANGE)

The module (`DeploymentTopology`, `load_topology` and its errors) loaded a cross-app topology manifest for a `hyperi-ci` command that no longer exists, and nothing else read it. `scalo.deployment` never exported it.

**Consumer adjustment** -- an import of `scalo.deployment.topology` fails. Copy the model into the project that still reads such a manifest, or stay on 2.31.x.

## 2.31.3 -- The secret schema marker is `x-scalo-secret` alone (BEHAVIOUR CHANGE)

`config_schema_json` no longer writes `x-dfe-secret`, and `json_schema_extra={"x-dfe-secret": True}` no longer opts a field in. A secret field ends `"x-scalo-secret": true, "writeOnly": true`, as scalo-rs's `SensitiveString` emits.

**Consumer adjustment** -- a field marked with `x-dfe-secret` is marked with `x-scalo-secret` in the same change as the bump, or its schema stops calling it a secret. A reader that keyed on `x-dfe-secret` keys on `x-scalo-secret`. A committed `config-schema.*` loses the old marker on regeneration, so `check_config_artifact_drift` fails until it is regenerated.

## 2.31.3 -- The contract has every field scalo-rs writes (BEHAVIOUR CHANGE)

`DeploymentContract` parses a contract scalo-rs emitted, where it used to refuse it with `extra_forbidden`. New fields, each with scalo-rs's name, type and default: `unbound_listen_paths`, `PortContract.when` (`EnabledCondition`, `EqualsCondition` or `OneOfCondition`) and `bound_from`, `KedaContract.enabled` and `kafka_trigger` (`KafkaLagTrigger`), and `NativeDepsContract.distro` (`BaseDistro`), `unresolved_base_image` and `contradicted_base_image`. See [deployment/contract.md](deployment/contract.md).

- An emitted contract with a `keda` block adds `keda.enabled` and `keda.kafka_trigger`.
- One built through `for_scalo_extras` or `for_scalo_features` adds `native_deps.distro`.
- `KedaContract.from_config` copies `enabled`, where it dropped it, and `generate_chart` treats `enabled=False` as no KEDA.

**Consumer adjustment** -- an app that builds `KedaContract.from_config` from a `KedaConfig` with `enabled=False` gets a chart with no `ScaledObject`. A committed `deployment-contract.json` changes on regeneration as above.

## 2.31.3 -- Deployment contract schema 4 (BEHAVIOUR CHANGE)

`DEFAULT_SCHEMA_VERSION` and `MAX_SUPPORTED_SCHEMA_VERSION` are 4, matching scalo-rs. `DeploymentContract` adds `writable_paths` (`WritablePath`), `termination_grace_seconds` (45), `resources` (`ResourcesContract`, `ResourceList`), `security` (`SecurityContract`) and `singleton`. `HealthContract` adds `startup_budget_seconds` (150, at least 1), `PortContract` adds `public` and `app_protocol`, and `SecretGroupContract` adds `optional`. `config_mount_path` may be omitted or empty, meaning no config file. An app marks an operator dial with `json_schema_extra={DIAL_KEYWORD: "big"}` or `"small"`. The wheel ships scalo-rs's v4 contract JSON Schema. See [deployment/contract.md](deployment/contract.md).

**Consumer adjustment** -- an emitted contract has `schema_version: 4`, `termination_grace_seconds`, `security`, `singleton` and `health.startup_budget_seconds`, so a committed `deployment-contract.json` changes on regeneration. An app that passes `schema_version=3` passes nothing, or `DEFAULT_SCHEMA_VERSION`, because a v4 chart assembler rejects version 3. Construction rejects a malformed writable path, a capability that is not an upper-case name, a singleton with KEDA on, and an `x-scalo-dial` other than `big` or `small`.

## 2.31.3 -- Construction rejects the rest of what scalo-rs's `validate()` rejects (BEHAVIOUR CHANGE)

`DeploymentContract` now rejects five more things when it is built or parsed. Each was accepted before:

- An `app_name` that is not a Kubernetes Service name: 1 to 63 lowercase letters, digits and inner hyphens, starting with a letter.
- A port `name` that is not 1 to 15 lowercase letters, digits and single inner hyphens with a letter, or a `protocol` that is not `TCP`, `UDP` or `SCTP` in any case.
- A control character in a port's `when`, `bound_from` or `app_protocol`, or in a writable path's `path`, `size`, `size_limit` or `when`.
- KEDA on with no trigger, or with CPU the only trigger and `min_replicas` of 0.
- A `$ref` in `config_schema` that the dial search follows and that is remote, points at nothing or loops through a dial.

**Consumer adjustment** -- an app that builds one of these gets a `ValidationError` reading `<field>: <reason>`, and fixes the value in the same change as the bump. See [deployment/contract.md](deployment/contract.md).

## 2.31.0 -- Console logs: JSON off a TTY, fields in text, colour only on a TTY (BEHAVIOUR CHANGE)

`auto`, the default `LOG_FORMAT`, does what [core-pillars/logging.md](core-pillars/logging.md#format-selection) always said: JSON when stderr is not a TTY, text when it is. Before 2.31.0 it wrote coloured text everywhere, so a container's logs held ANSI escapes and no keyword fields. Text appends the fields as `key=value`, and colour is on only for a TTY unless `LOG_COLOR`, `NO_COLOR` or `logging.color` says otherwise.

`LOG_FORMAT=json` no longer dumps loguru's raw record (`{"text": ..., "record": {...}}`). Each line is one flat object, `timestamp`, `level`, `target`, `function`, `line_number`, `message` and `fields`, described in [core-pillars/logging.md](core-pillars/logging.md#json-records). `logfmt` was documented but never had a renderer. It is reported as unrecognised and treated as `auto`.

**Consumer adjustment** -- a deployment that wants text in a container sets `LOG_FORMAT=text`. A parser that read `record.extra` or `text` from the old JSON reads `fields` and `message` instead.

## 2.31.0 -- Stdlib logging goes through the scalo sinks (BEHAVIOUR CHANGE)

`setup()` now routes stdlib `logging` records into the scalo sinks, see [core-pillars/logging.md](core-pillars/logging.md#library-and-stdlib-loggers). Before, a library logging through `logging` (uvicorn, clickhouse_connect, scalo's secrets manager) wrote unformatted and unscrubbed lines, or nothing below WARNING. The root logger's existing handlers are replaced and its level follows the scalo level.

**Consumer adjustment** -- build any `uvicorn.Config` after `setup()` with `log_config=None`, or uvicorn's handlers come back. An app that relies on its root handler sets `logging.intercept_stdlib: false`.

## 2.31.0 -- Scrubbed tracebacks, bounded fields, httpx capped (BEHAVIOUR CHANGE)

Tracebacks are formatted the way the stdlib formats them and scrubbed before any sink writes them, in every format. loguru's extended frames above the `except` are gone. Keys and strings inside a field's containers are scrubbed up to 64 per record, and the rest of a larger list or dict is elided with a count, see [core-pillars/logging.md](core-pillars/logging.md#fields). `httpx` and `httpcore` join the loggers capped at WARNING, because their INFO request lines have whole URLs.

**Consumer adjustment** -- a sink added with `logger.add()` after `setup()` sees `record["extra"]` as the scrubbed fields in plain JSON data, not the objects passed in. An app that wants httpx's request lines sets `logging.getLogger("httpx").setLevel(logging.INFO)` after `setup()`, knowing a signed URL goes out whole.

## 2.31.0 -- Contract names and defaults have no organisation or product name

The names `scalo.deployment` writes into artefacts, and the defaults it falls back on, named one organisation and one product. They are scalo's or the app's, and an app that relied on the old value sets it explicitly. Once it does, every artefact is byte-for-byte what it was with three exceptions: `deployment-contract.json` adds the two new `oci_labels` fields, a secret field's schema adds `x-scalo-secret` and ends with the three marker keys, and `Chart.yaml` names only the app. scalo-rs's section of the same name is the same change.

The changes, each with how to keep the old value:

- The secret schema marker `x-dfe-secret` is now `x-scalo-secret`, with `x-dfe-secret` still emitted beside it. Either one in `json_schema_extra` opts a field in. A secret field ends `"x-scalo-secret": true, "x-dfe-secret": true, "writeOnly": true`, the order scalo-rs's `SensitiveString` emits. Both markers are emitted, so nothing needs setting to keep the old one. Move every reader to `x-scalo-secret`.
- The label keys `io.hyperi.profile`, `io.hyperi.app`, `io.hyperi.metrics_port` and `io.hyperi.contract.*` are now `io.scalo.*`, under the new `OciLabels.label_namespace`. `OciLabels(label_namespace="io.hyperi")` keeps the old keys.
- `KEY_PREFIX` (`io.hyperi.contract`) is now `KEY_SEGMENT` (`contract`), under the label namespace, and `DEFAULT_LABEL_NAMESPACE` (`io.scalo`) joins it. No setting keeps the old constant.
- `ContractIdentity.as_dockerfile_labels()` and `as_yaml_annotations(indent=0)` now take the namespace: `as_dockerfile_labels(namespace)` and `as_yaml_annotations(namespace, indent=0)`. The new `as_labels(namespace)` returns the keys as a dict. Passing `"io.hyperi"` keeps the old labels.

## 2.31.0 -- Contract defaults: labels and licence

2.31.0 removes the `vendor`, `licenses` and `copyright` defaults from `OciLabels` and the generated Dockerfile header. Each change below says how to keep the old value:

- `DEFAULT_VENDOR` (`HYPERI PTY LIMITED`), the `OciLabels.vendor` default, is removed. `vendor` is empty by default, and an empty `vendor` writes no label. `OciLabels(vendor="HYPERI PTY LIMITED")` keeps the old value.
- `DEFAULT_LICENSE` (`Apache-2.0`), the `OciLabels.licenses` default, is removed. `licenses` is empty by default, and an empty licence writes no `org.opencontainers.image.licenses` label and no `# License:` line. `OciLabels(licenses="Apache-2.0")`, or the app's licence, keeps the old value.
- The `generate_dockerfile` header `# License:   Apache-2.0` and `# Copyright: (c) 2026 HYPERI PTY LIMITED` was written whatever the contract named. Now `# License:` follows `OciLabels.licenses` and `# Copyright:` the new `OciLabels.copyright`, each when set. With neither set the header drops both lines and the `#` after them. `OciLabels(licenses="Apache-2.0", copyright="(c) 2026 HYPERI PTY LIMITED")` writes the header exactly as before. An app that set another licence gets it in the header as well.

## 2.31.0 -- Contract defaults: registry and ArgoCD

2.31.0 also changes the registry, ArgoCD and chart defaults. Each change below says how to keep the old value:

- `DeploymentContract.image_registry` had the default `localhost:5000`, and `DEFAULT_IMAGE_REGISTRY` held it. The field is now required, with no default. A missing or blank registry raises `ValidationError` when the contract is built, and `DEFAULT_IMAGE_REGISTRY` is removed. `image_registry="localhost:5000"`, or the registry the app pushes to, keeps the old value.
- `image_registry_from_cascade() -> str` fell back to `localhost:5000`. It is now `-> str | None`, `None` when unset. `image_registry_from_cascade() or "localhost:5000"` keeps the old value.
- `argocd_repo_url_from_cascade(app_name) -> str` fell back to `https://github.com/your-org/<app>`. It is now `argocd_repo_url_from_cascade() -> str | None`, and `generate-artefacts` writes no `argocd-application.yaml` without it and warns on stderr. `deployment.argocd.repo_url` in a config file the cascade reads keeps the old value.
- `ArgocdConfig().dest_namespace` was `dfe`. It is now empty, which deploys into a namespace named after `app_name`. The new cascade key `deployment.argocd.dest_namespace` is read by `argocd_dest_namespace_from_cascade()`. `ArgocdConfig(dest_namespace="dfe")`, or `deployment.argocd.dest_namespace: dfe` for `generate-artefacts`, keeps the old value.
- `generate_chart`'s `Chart.yaml` had the keywords `hyperi` and `dfe`, and the maintainer `HyperI` at `https://github.com/hyperi-io`. It now has one keyword, `app_name`, and no `maintainers` block. No setting keeps the old value: an app that wants its keywords or maintainers edits the generated `Chart.yaml`.

scalo-rs's rows for `KafkaSource` consumer groups, the DLQ paths and topic, and the spool and file-output paths have no counterpart here. scalo-py derives no consumer group (every consumer takes an explicit `group_id`) and has no DLQ, spool or file-output module.

**Consumer adjustment** -- set each value the app relied on, in code or config, before the bump. The ones that break something when missed:

- A contract built without `image_registry` raises `ValidationError`, and so does `DeploymentContract.from_json` on JSON without the key.
- A call to `argocd_repo_url_from_cascade(app_name)` raises `TypeError`. Call it with no argument and handle `None`.
- A script that edits the generated `Chart.yaml` by anchoring on the old `keywords:` block finds no anchor.
- Committed artefacts that `generate_dockerfile`, `generate_runtime_stage`, `generate_container_manifest`, `generate_chart` or `config_schema_json` produced change on regeneration, so regenerate them in the same change as the bump. `check_config_artifact_drift` fails until they are. A committed `argocd-application.yaml` stops regenerating unless `deployment.argocd.repo_url` is set.

## 2.30.2 -- Internal Kafka group ids derive from the client's config (BEHAVIOUR CHANGE)

The consumer that `KafkaClient`, `AsyncKafkaClient` and `ReadOnlyKafkaClient` build for watermark and offset-for-time queries used fixed scalo group ids: `scalo-offset-lookup-<n>`, `scalo-watermark-<n>`, `scalo-async-<n>`, `scalo-async-wm-<n>` and `scalo-readonly-<n>`, where `<n>` was the Python object id of the client. A broker granting groups by prefix rejected all five, logging `GroupAuthorizationFailed`. They are one id, `<group.id>-admin`, falling back to `<client.id>-admin` and then `scalo-admin`. From 2.32.56 these reads use no group. See [Consumer groups and broker ACLs](transport/kafka-security.md#consumer-groups-and-broker-acls).

None of those consumers ever joined its group or committed an offset, and `<n>` changed with every process, so no offsets are stranded under the old names.

**Consumer adjustment** -- none in code. A deployment that granted the old names is the only one affected, and since `<n>` changed with every process that grant was a prefix such as `scalo-`. It needs to cover `<group.id>-admin`, which an app's group prefix does. A client given neither `group.id` nor `client.id` gets `scalo-admin`, so set one of them to land inside the app's prefix.
