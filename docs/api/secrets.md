# Secrets

Unified async/sync secrets API across the supported providers: file, OpenBao, HashiCorp Vault (same protocol as OpenBao), AWS Secrets Manager, GCP Secret Manager, Azure Key Vault, and the keys of a Kubernetes Secret. One `SecretsManager` object and one configuration dict give two-tier caching, stale-grace fallback, background refresh, and rotation callbacks.

```bash
pip install scalo[secrets-vault]        # OpenBao / Vault
pip install scalo[secrets-aws]          # AWS Secrets Manager
pip install scalo[secrets-gcp]          # GCP Secret Manager
pip install scalo[secrets-azure]        # Azure Key Vault
pip install scalo[secrets-kubernetes]   # Kubernetes Secret keys
```

File provider is always available, with no extra install. There is no Ansible Vault provider: its libraries are GPL-3.0, and a GPL import would bind every application that ships scalo with it.

`import scalo.secrets` imports no provider SDK. A provider's module, and its SDK with it, loads when `from_config` builds that provider or when its name (`AWSProvider`, `BOTO3_AVAILABLE` and the like) is first read from `scalo.secrets` or `scalo.secrets.providers`.

## Quick start

```python
from scalo.secrets import SecretsManager

sm = SecretsManager.from_config({
    "openbao": {"address": "https://vault:8200", "auth": {"method": "token"}},
    "sources": {"db_password": {"provider": "openbao", "path": "secret/data/db", "key": "password"}},
})
password = await sm.get_string("db_password")
```

## Provider matrix

| Provider | Extra | Versioned | Native async | Listing filter | Auth chain |
|----------|-------|-----------|--------------|----------------|------------|
| `file` | (always available) | no | thread-pool | `prefix` is the directory listed, required, and tags are ignored | n/a |
| `openbao` | `secrets-vault` | yes (KV v2) | yes (httpx) | `prefix` is the path LIST reads, required, and tags are ignored | token, approle, kubernetes |
| `aws` | `secrets-aws` | yes | yes (aiobotocore) | prefix + tags, server-side | boto3 default chain |
| `gcp` | `secrets-gcp` | yes | yes (async client) | prefix + labels, server-side | ADC |
| `azure` | `secrets-azure` | yes | yes (`azure.identity.aio`) | prefix client-side, tags ignored | `DefaultAzureCredential` or service principal |
| `kubernetes` | `secrets-kubernetes` | no | yes (httpx) | prefix client-side, tags ignored | pod service account token |

`pattern` is a client-side fnmatch on every provider.

OpenBao and HashiCorp Vault share the KV v2 protocol, so the same provider talks to both. Use the `openbao` provider for Vault as well. `vault`, as a config section, a source's `provider` or a `provider=` argument, still works for one release and logs a deprecation warning once. The provider is registered under both names until then.

## Configuration

```python
sm = SecretsManager.from_config({
    "file": {"root": "/run/secrets"},  # file paths must resolve under it
    "openbao": {
        "address": "https://vault:8200",
        "namespace": "team-a",
        "auth": {"method": "kubernetes", "role": "my-service"},
    },
    "aws": {"region": "ap-southeast-2"},
    "azure": {"vault_url": "https://my-vault.vault.azure.net/"},
    "cache": {
        "enabled": True,  # False turns off the memory and disk tiers
        "ttl_secs": 3600,
        "stale_grace_secs": 86400,
        "refresh_interval_secs": 1800,
        "encryption_key": "...",  # seals disk entries; without it the disk tier is off
        "allow_plaintext_disk_cache": False,  # True permits unencrypted disk entries; refused in production
    },
    "env_prefix": "MYSVC",
    "sources": {
        "db_password": {"provider": "openbao", "path": "secret/data/db", "key": "password"},
        "api_key":     {"provider": "aws",     "secret_id": "prod/api-key"},
        "tls_cert":    {"provider": "file",    "path": "/run/secrets/tls.crt"},
    },
})
```

A configured provider falls back to the usual env vars for a key the dict leaves out: the `VAULT_*` names in [OpenBao connection](#openbao-connection), `AWS_REGION`, `AWS_DEFAULT_REGION`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_APPLICATION_CREDENTIALS`, `AZURE_VAULT_URL`, `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET`. The cache and fallback settings read `SECRETS_CACHE_DIR`, `SECRETS_CACHE_TTL`, `SECRETS_CACHE_KEY` and `SECRETS_ENV_PREFIX`, as `<PREFIX>_SECRETS_CACHE_DIR` and so on under an env prefix.

### OpenBao connection

Each key the `openbao` section leaves out is read from Vault's own env name, the one the `vault` and `bao` CLIs read:

| Key | Default | Env |
| --- | --- | --- |
| `address` | none | `VAULT_ADDR` |
| `auth.token` | none | `VAULT_TOKEN`, then the file `VAULT_TOKEN_FILE` names, then `~/.vault-token` |
| `auth.role_id`, `auth.secret_id` | none | `VAULT_ROLE_ID`, `VAULT_SECRET_ID` |
| `auth.role` | none | `VAULT_K8S_ROLE` |
| `auth.mount`, `auth.token_path` | `approle` or `kubernetes`, the pod's service account token | |
| `namespace` | none | `VAULT_NAMESPACE` |
| `ca_cert` | the system trust store | `VAULT_CACERT` |
| `skip_verify` | false | `VAULT_SKIP_VERIFY`: `true`, `1`, `yes` or `on` |
| `timeout_secs` | 60, the Vault CLI's, and `0` sets no limit | `VAULT_CLIENT_TIMEOUT`: whole seconds, a trailing `s` allowed |

`skip_verify` drops the server certificate check and keeps the TLS 1.3 floor, with a warning. In production, when the app environment ([core-pillars/config.md](../core-pillars/config.md)) is `production` or `prod`, `OpenBaoProvider` raises `ValueError` for it, as scalo-rs does. `ca_cert` is the way to trust a private CA. The connection runs the `cnsa2` TLS profile, and a server outside it, such as one on a public CA chain, takes `tls.exception` in the section ([crypto.md](crypto.md#exceptions)).

With no `auth.method` the method is `token` when a token is found, else `approle` when a role id and secret id are, else `kubernetes` when a role is. scalo-rs reads the same names, and its legacy `OPENBAO_*`, `BAO_*`, `VAULT_TLS_SKIP_VERIFY` and `VAULT_CA_CERT` as well, but only when the config has no `secrets.openbao` section. A section there must be complete.

### Confining the file provider

A secret name that is not a named source is read as a file path, so a caller that passes a name through from its own input can read any file the process can. `file.root` confines the file provider to one directory: a relative path is read under it, and a path that resolves outside it, symlinks followed, raises `SecretPermissionError`. `FileProvider(root=...)` does the same when built directly. With no root, any path is read. The check reads the tree as the call starts, so it confines the paths a caller names, not a directory another process rewrites during the call.

### A provider whose SDK is not installed

A provider named in the config whose extra is not installed is logged at WARN and left out, and `from_config` still returns. Using it then raises `ProviderNotConfiguredError`, and a named source falls back to ENV (see [ENV fallback](#env-fallback)). Building the provider directly raises `ProviderNotAvailableError`. A provider whose SDK is present but whose config is bad, such as a Kubernetes provider with an `ftp://` API server, still raises from `from_config`.

### AWS region, KMS key and deletion window

The region comes from `aws.region`, then `AWS_REGION`, then `AWS_DEFAULT_REGION`. With none set the SDK reads the active profile's region. With no profile region every call fails, because botocore cannot build a client without one (`NoRegionError`). There is no default region.

```python
sm = SecretsManager.from_config({
    "aws": {
        "region": "ap-southeast-2",
        "kms_key_id": "alias/my-service",  # unset = the AWS managed key
        "recovery_window_days": 0,         # unset = AWS default (30), 0 = no recovery, or 7-30
    },
})
```

`kms_key_id` takes a key ID, ARN or alias and encrypts each secret the provider creates. A secret that exists keeps its key.

`recovery_window_days` applies to `delete()`. Unset, AWS keeps a deleted secret recoverable for 30 days. `0` deletes it with no recovery, and 7-30 sets the window. Any other value is refused when the config is built. Inside the window a read, update or create of the name raises `SecretPendingDeletionError`.

Even a forced delete (`0`) completes asynchronously on AWS. The DeleteSecret reference says Secrets Manager performs it "with an asynchronous background process", so a `create()` of the same name straight after can be refused for a short while, and AWS says to back off and retry. scalo does not retry. A caller that deletes and re-creates a name retries on `SecretPendingDeletionError`. Reference: <https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_DeleteSecret.html>

## Kubernetes Secret

The `kubernetes` provider reads and writes the data keys of one named Secret from inside a pod. A path is a data key, so `get("http", provider="kubernetes")` reads `data.http`. It uses the pod's service account, re-reading the token on every request because the kubelet rotates it, and checks the API server against the service account CA.

```python
sm = SecretsManager.from_config({"kubernetes": {"secret_name": "my-app-tokens"}})  # namespace unset = the pod's own
await sm.update("api-key", b"rotated", provider="kubernetes")
```

It never creates, deletes or lists Secrets. So the chart creates the Secret empty, and a Role grants `get` and `update` on that one `resourceName`:

```yaml
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["my-app-tokens"]
    verbs: ["get", "update"]
```

A write reads the Secret, changes one key and replaces the object with the `resourceVersion` it read. On a 409 it starts again from a fresh read, up to `conflict_retries` (5) times, then raises `ProviderError`, as a write to a missing Secret does. A key outside the Secret key rule (letters, digits, `-`, `_` and `.`, at most 253 characters, not `.` or starting `..`) raises `ValueError` before any request. `tags` are ignored, and a value's version is the Secret's `resourceVersion`.

A read answered 429 or 5xx, or not answered, is tried 3 times in all, honouring `Retry-After` up to 2 s. A replace is never repeated, because one whose answer was lost may have landed. The health check logs a warning with the reason when the Secret stops being readable, and once more when it recovers.

The other settings are `namespace`, `api_server`, `token_path`, `ca_cert` (`None` = the system trust store), `namespace_path`, `timeout_secs` and `tls.exception`, which an API server on a P-256 or RSA chain needs beside the `cnsa2` TLS profile ([crypto.md](crypto.md#exceptions)). An `http://` `api_server` is refused, because it would send the token in cleartext, unless `allow_insecure_http` is set. A token file holding anything but an RFC 6750 bearer token is an `AuthenticationError` that names the file and never its content.

A pod mounting the Secret sees a write after the kubelet's next sync of the mount. A `subPath` mount never does.

## Reading secrets

Three ways to call it:

```python
# Named source (recommended)
pw = await sm.get_string("db_password")

# Direct provider + path
val = await sm.get("secret/data/prod", key="token", provider="openbao")

# File path (backwards compatible)
cert = await sm.get_string("/etc/ssl/cert.pem")
```

Sync siblings exist for every method (`get_sync`, `get_string_sync`, `list_sync`, ...). Use them in startup code, signal handlers, or any non-async context.

`SecretValue` has the raw `data: bytes`, `fetched_at`, `version` (for rotation detection), and `source` (provider name).

## Credential specs

A config value that holds a credential can name where it lives instead, and `resolve` reads it through the providers. The spec table and the errors are scalo-rs's `secrets::resolve`, so one config string reads the same in both.

```python
from scalo.secrets import resolve, resolve_sync

password = await resolve(settings.kafka.sasl_password)   # "vault:kv/app/kafka:password"
token = resolve_sync("env:API_TOKEN")
```

| Spec | Resolves to |
| --- | --- |
| `vault:mount/path:key`, `bao:...`, `openbao:...` | the key in OpenBao, the KV v2 `data` segment optional |
| `file:path` | the file's contents, typically a mounted Kubernetes Secret |
| `aws:secret_id` or `aws:secret_id:key` | the AWS secret, or one JSON key of it |
| `env:VAR` | the variable |
| anything else | itself, so a password with a colon stays a literal |

The OpenBao connection is the cascade's `secrets.openbao` section, else the env names above. The AWS settings are `secrets.aws`, else the region from `AWS_REGION` or `AWS_DEFAULT_REGION` and the endpoint from `AWS_ENDPOINT_URL`. One provider serves every lookup against one connection, and nothing is cached, so a rotated secret is read afresh. `resolve_optional` returns None for None or an empty string, and each has a `_sync` form.

Every failure is a `CredentialError`: `MissingEnvVarError` for an unset `env:` variable, `FileCredentialError` for a file that can't be read, is empty or is not UTF-8, `VaultCredentialError` and `AwsCredentialError` for a lookup, `BadSpecError` for a malformed spec (a `vault:` spec with no key, an `aws:` ARN, whose colons can't be split), and `VaultUnsupportedError` or `AwsUnsupportedError` without the extra. A failed lookup chains the provider's error as `__cause__`, so a missing path (`SecretNotFoundError`), a policy denial (`SecretPermissionError`) and an expired or revoked token (`AuthenticationError`) are told apart, and no connection configured has no cause.

## ENV fallback

When a named source's read fails -- a `ProviderError`, a provider left out of the config, or `SecretNotFoundError` -- `SecretsManager` reads one ENV variable, picked for each source when the manager is built:

1. `source.env_fallback` (explicit override on the source config), when set
2. else `{env_prefix}_{NAME.upper()}` when the manager has an `env_prefix` (the config's `env_prefix`, else `SECRETS_ENV_PREFIX`)
3. else `NAME.upper()` (no prefix)

An unset variable does not fall through to the next one. For `env_prefix="APP"` and source `db_password`, the manager reads `APP_DB_PASSWORD` only, so a set `DB_PASSWORD` is never used. The fallback is logged at WARNING, naming the source and the variable.

## When a read fails

scalo-py and scalo-rs answer a failed read differently:

| Failure | scalo-py | scalo-rs |
| --- | --- | --- |
| An outage: refused connection, timeout, 5xx, a refused login | the newest cached value within `stale_grace_secs`, else the error | the same |
| `SecretNotFoundError`, `SecretPendingDeletionError`, `SecretPermissionError` | drops the path from both cache tiers and raises | a cached value within the grace, else the error |
| Any error on a named source, once the cache has no answer | the source's ENV fallback, when set | the error: there is no ENV fallback |
| A name that is not a configured source | read as a file path, confined by `file.root` | `NotFound` |

scalo-py's answer to a deleted or forbidden secret keeps a revoked credential from being served for `stale_grace_secs` (a day by default) past its TTL.

OpenBao answers 403 for an expired or revoked token as well as for a policy denial, so on a 403 the provider reads `auth/token/lookup-self` with the same token. A token that can read its own lookup was refused by policy: `SecretPermissionError`. A 401 or 403 on the lookup raises `AuthenticationError`, which serves stale, and an AppRole or Kubernetes login runs again on the next read. AWS sends an expired session as `ExpiredTokenException`, which is an outage, and only `AccessDeniedException` is `SecretPermissionError`.

## Caching

Two tiers: an in-process memory cache, one per `SecretsManager` instance, and a disk cache. Both expire on `ttl_secs`. On an outage (a `ProviderError` such as a refused connection, a timeout or a 5xx, or an `AuthenticationError`) the manager returns the most recent cached value from either tier while it is within `stale_grace_secs` past TTL. A `SecretNotFoundError`, `SecretPendingDeletionError` or `SecretPermissionError` is an answer about the secret itself: the manager drops the path from both tiers and raises it.

The disk tier writes only when `encryption_key` is set, which seals each entry with AES-256-GCM under a key HKDF-SHA384 derives from it, or when `allow_plaintext_disk_cache` is True. Sealing needs the `cryptography` package, which no secrets extra installs (the `api` extra does), and a key set without it logs a warning and leaves the disk tier off. Without either it is off, the cache is memory-only, and a plaintext file found in the cache directory is not read. The plaintext opt-in is ignored once `encryption_key` is set, and refused at startup when the app environment is `production` or `prod`.

An entry is envelope version 2, the format scalo-rs writes, so the two read each other's entries under one `encryption_key`. A version 1 entry, from before HKDF-SHA384, reads as a miss: the file is dropped and the next fetch writes version 2.

Every manager on a host shares the disk directory, so each entry is keyed by the provider's backend and principal (`cache_identity`: address, namespace, mount, role, region, project or vault, with any credential as a scrypt digest salted from the directory's 0600 `.salt` file) as well as the path and sub-key. An `update` or `delete` through the manager drops the path and its sub-keys from both tiers, and a read that began before it caches nothing. A change made outside the manager is served from cache until `ttl_secs`.

The disk directory is `directory`, else `SECRETS_CACHE_DIR`, else `<user cache dir>/scalo/secrets`, the directory scalo-rs uses: `$XDG_CACHE_HOME` or `~/.cache` on Linux, `~/Library/Caches` on macOS, `%LOCALAPPDATA%` on Windows. For one release the cache also reads, and deletes from, the old default (`$XDG_CACHE_HOME/hs-secrets`, else `scalo/secrets-cache` under `~/.cache` or `%LOCALAPPDATA%`), and a new directory takes its `.salt`, so entries written there still serve.

`scalo.metrics.groups.SecretsMetrics` registers `secrets_cache_hits_total`, `secrets_cache_misses_total` and `secrets_fetch_total`, the counters scalo-rs emits. Pass a metrics manager as `SecretsManager(metrics=...)` and it counts a read either cache tier serves, a read neither does, and each value fetched from a backend.

`"enabled": False` turns off both tiers. Every read goes to the provider, nothing is held in memory or written to disk, there is no stale-grace fallback, and a provider failure raises. Use it where a secret rotates and a stale value is worse than an error.

```python
# Background refresh prevents cold-cache thundering herds
await sm.start_refresh()  # spawns asyncio task
...
await sm.stop_refresh()   # on shutdown
```

Background refresh runs every `refresh_interval_secs` (default 1800) plus jitter (`refresh_jitter_secs`, default 300), so a fleet doesn't hit the secrets backend at the same instant.

Each refresh re-reads every secret held in the memory cache from its provider, fresh entries included, replaces the cached value and reports any rotation it finds. A secret whose provider has an outage keeps its cached value, and the failure is logged. One the provider says is gone or forbidden is dropped. With `"enabled": False` the memory cache is empty, so there is nothing to refresh.

## Rotation callbacks

```python
def on_rotate(event):
    logger.info("Secret rotated",
                name=event.name,
                old=event.old_version,
                new=event.new_version)
    reload_db_pool()

sm.on_rotation(on_rotate, names=["db_password"])  # None = all secrets
```

Triggered when the cached and the freshly fetched `SecretValue.version` are both set and differ. A value with no version never reports a rotation. The file provider derives its version from `mtime:size`, and the cloud providers use the native version ID.

With `"enabled": False` there is no cached version to compare against, so no rotation event fires.

## Versioning

OpenBao, AWS, GCP, Azure support per-version reads:

```python
old = await sm.get_version("secret/data/api-key", version="3", provider="openbao")
history = await sm.list_versions("secret/data/api-key", provider="openbao")
```

File and Kubernetes providers raise `VersioningNotSupportedError`.

## CRUD

```python
await sm.create("secret/data/new-key", b"value", tags={"env": "prod"}, provider="openbao")
await sm.update("secret/data/new-key", b"rotated", provider="openbao")
await sm.delete("secret/data/old-key", provider="openbao")
```

Tags are stored by the providers that have them and ignored by the file and Kubernetes providers. Writes raise `SecretAlreadyExistsError`, `SecretPermissionError`, or `ProviderError`, and never fail silently.

The file provider writes each secret file as `0600` and makes any missing directory `0700`, whatever the umask. A create or update writes a private sibling, flushes it to disk and then renames it into place, so a reader sees the old secret or the new one, never an empty or partial file, and a write that fails (a full disk) leaves the old secret. Updating a file the process cannot write, or does not hold as owner, raises `SecretPermissionError` and leaves the file as it was. An update through a symlink replaces the file it points to.

On AWS, `delete()` follows `recovery_window_days` (see [AWS region, KMS key and deletion window](#aws-region-kms-key-and-deletion-window)).

## Listing and filtering

```python
from scalo.secrets import SecretFilter

paths = await sm.list(
    filter=SecretFilter(prefix="prod/", tags={"team": "data"}),
    provider="aws",
)
```

Which filters run where is in the [provider matrix](#provider-matrix): AWS and GCP filter the prefix and tags on the server, OpenBao and the file provider need a prefix and ignore tags, and Azure and Kubernetes filter the prefix in process and ignore tags. `pattern` is a client-side fnmatch.

`get_metadata(path, provider=...)` returns `SecretMetadata` without fetching the value: `created_at`, `updated_at`, `expires_at`, `version`, `version_count`, `tags`.

## Batch get

```python
secrets = await sm.batch_get(
    ["prod/db", "prod/cache", "prod/queue"],
    provider="aws",
)
```

AWS uses its native `BatchGetSecretValue` API. Other providers fall back to `asyncio.gather` with per-item error isolation: a `SecretNotFoundError` or `ProviderError` is logged and the path omitted from the result. `batch_get` reads the provider directly, never the cache.

## Health

```python
status = await sm.health_check()
# {"file": True, "openbao": True, "vault": True, "aws": False}
```

An OpenBao provider is reported under both its names. To surface a secrets-backend outage in `/readyz`, register a check that reduces the map to one answer. Registering `sm.health_check` itself reports ready whatever the providers say, because a readiness check counts as passed when its result is truthy, and a non-empty map always is:

```python
async def secrets_ready() -> bool:
    return all((await sm.health_check()).values())

health.register_ready_check("secrets", secrets_ready)
```

The OpenBao, AWS, GCP, Azure and Kubernetes providers catch their errors, so each logs its reason and still returns `False` to a direct caller. The warning names the provider with the error type and message. A sealed OpenBao store gives the status it answered, such as `503 (sealed)`. The message is scrubbed first ([scrubbing.md](../core-pillars/scrubbing.md#scrub-architecture)), and one the scrubbers cannot process is withheld.

The warning is written when the check first fails and not again while it keeps failing, so a probe that runs every few seconds writes one line per outage. The first check to pass writes one INFO line. A provider whose check raises is reported `False` and logged by the manager the same way, once per error type until its check stops raising. Scrubbing runs on a worker thread, because the first one builds the scrubber and the event loop must not wait for it.

## Exceptions

| Exception | When |
|-----------|------|
| `SecretsError` | base class |
| `SecretNotFoundError` | path doesn't exist |
| `ProviderError` | transport / API call failed, including an OpenBao login that could not reach the server or got a 429, 3xx or 5xx |
| `ProviderNotConfiguredError` | requested provider not in `from_config`, including one left out for a missing SDK |
| `ProviderNotAvailableError` | provider extra not installed, raised by the provider's constructor and caught by `from_config`, which logs a warning and leaves the provider out |
| `AuthenticationError` | the provider refused the credentials, for OpenBao a 400-499 login answer other than 429 (a `ProviderError` subclass, so catch it first) |
| `SecretPermissionError` | read-only token tried a write |
| `SecretPendingDeletionError` | AWS: the secret is inside its deletion recovery window, so its name can be neither read nor reused (a `ProviderError` subclass) |
| `SecretAlreadyExistsError` | `create()` on existing path |
| `SecretVersionNotFoundError` | `get_version()` for unknown version |
| `VersioningNotSupportedError` | versioned op on file/kubernetes |
| `CacheError` | disk cache I/O failed |
| `CredentialError` | a credential spec could not be resolved, see [Credential specs](#credential-specs) |

## Lifecycle

```python
sm = SecretsManager.from_config(settings.get("secrets"))
await sm.start_refresh()      # at startup
...
await sm.close()              # on SIGTERM (closes providers + stops refresh)
```

`close()` stops the refresh task, then closes every provider, which releases httpx clients, aiobotocore sessions and Azure credentials.
