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

What each provider needs and supports:

| Provider | Extra | Versioned | Native async |
| --- | --- | --- | --- |
| `file` | none, always available | no | thread-pool |
| `openbao` | `secrets-vault` | yes (KV v2) | yes (httpx2) |
| `aws` | `secrets-aws` | yes | yes (aiobotocore) |
| `gcp` | `secrets-gcp` | yes | yes (async client) |
| `azure` | `secrets-azure` | yes | yes (`azure.identity.aio`) |
| `kubernetes` | `secrets-kubernetes` | no | yes (httpx2) |

How each lists and authenticates:

| Provider | Listing filter | Auth chain |
| --- | --- | --- |
| `file` | `prefix`, required | - |
| `openbao` | `prefix`, required | token, approle, kubernetes |
| `aws` | `prefix` + tags, server-side | boto3 default chain |
| `gcp` | `prefix` + labels, server-side | ADC |
| `azure` | `prefix` + tags, client-side | `DefaultAzureCredential` or service principal |
| `kubernetes` | `prefix`, client-side | pod service account token |

`file` and `openbao` ignore tags, and `prefix` is required: it is the directory `file` lists and the path `openbao` LIST reads. `azure` filters `prefix` and tags client-side. `kubernetes` filters `prefix` client-side and ignores tags.

`pattern` is a client-side fnmatch on every provider.

OpenBao and HashiCorp Vault share the KV v2 protocol, so the same provider talks to both. Use the `openbao` provider for Vault as well. `vault`, as a config section, a source's `provider` or a `provider=` argument, is deprecated and logs a warning once. The provider is registered under both names.

## Reading secrets

Three ways to call it:

```python
# Named source (recommended); sm.get("db_password", key="user") reads another key of it
pw = await sm.get_string("db_password")

# Direct provider + path
val = await sm.get("secret/data/prod", key="token", provider="openbao")

# File path (backwards compatible)
cert = await sm.get_string("/etc/ssl/cert.pem")
```

Every read, write, list, metadata, versioning and health method has a `_sync` sibling (`get_sync`, `get_string_sync`, `list_sync`, ...). Use them in startup code, signal handlers, or any non-async context.

`SecretValue` has the raw `data: bytes`, `fetched_at`, `version` (for rotation detection), and `source` (provider name).

## Credential specs

`CREDENTIAL_SCHEMES` holds the schemes `resolve` reads as a reference: `vault`, `bao`, `openbao`, `file`, `aws` and `env`. Any other value is a literal, so a check that a field holds a reference and not a secret reads this tuple.

A config value that holds a credential can name where it lives instead, and `resolve` reads it through the providers. The spec table and the errors are scalo-rs's `secrets::resolve`, so one config string reads the same in both.

```python
from scalo.secrets import resolve, resolve_sync

password = await resolve(settings.kafka.sasl_password)   # "vault:kv/app/kafka:password"
token = resolve_sync("env:API_TOKEN")
```

Each spec and what it resolves to:

| Spec | Resolves to |
| --- | --- |
| `vault:mount/path:key`, `bao:...`, `openbao:...` | the key in OpenBao, the KV v2 `data` segment optional |
| `file:path` | the file's contents, typically a mounted Kubernetes Secret |
| `aws:secret_id` or `aws:secret_id:key` | the AWS secret, or one JSON key of it |
| `env:VAR` | the variable |
| anything else | itself, so a password with a colon stays a literal |

The OpenBao connection is the cascade's `secrets.openbao` section, else the `VAULT_*` env names in [OpenBao connection](secrets-providers.md#openbao-connection). The AWS settings are `secrets.aws`, else the region from `AWS_REGION` or `AWS_DEFAULT_REGION` and the endpoint from `AWS_ENDPOINT_URL`. One provider serves every lookup against one connection, and nothing is cached, so a rotated secret is read afresh. `resolve_optional` returns None for None or an empty string, and each has a `_sync` form.

Every failure is a `CredentialError`: `MissingEnvVarError` for an unset `env:` variable, `FileCredentialError` for a file that can't be read, is empty or is not UTF-8, `VaultCredentialError` and `AwsCredentialError` for a lookup, `BadSpecError` for a malformed spec (a `vault:` spec with no key, an `aws:` ARN, whose colons can't be split), and `VaultUnsupportedError` or `AwsUnsupportedError` without the extra. A failed lookup chains the provider's error as `__cause__`, so a missing path (`SecretNotFoundError`), a policy denial (`SecretPermissionError`) and an expired or revoked token (`AuthenticationError`) are told apart, and no connection configured has no cause.

## CRUD

```python
await sm.create("secret/data/new-key", b"value", tags={"env": "prod"}, provider="openbao")
await sm.update("secret/data/new-key", b"rotated", provider="openbao")
await sm.delete("secret/data/old-key", provider="openbao")
```

Tags are stored by the providers that have them and ignored by the file and Kubernetes providers. Writes raise `SecretAlreadyExistsError`, `SecretPermissionError`, or `ProviderError`, and never fail silently.

The file provider writes each secret file as `0600` and makes any missing directory `0700`, whatever the umask. A create or update writes a private sibling, flushes it to disk and then renames it into place, so a reader sees the old secret or the new one, never an empty or partial file, and a write that fails (a full disk) leaves the old secret. Updating a file the process can't write or doesn't hold as owner raises `SecretPermissionError` and leaves the file as it was. An update through a symlink replaces the file it points to.

On AWS, `delete()` follows `recovery_window_days` (see [AWS region, KMS key and deletion window](secrets-providers.md#aws-region-kms-key-and-deletion-window)).

AWS finishes a forced delete in the background, so a create on that name raises `SecretPendingDeletionError` for a few seconds. `wait_out_pending_deletion(lambda: sm.create_sync(...))` retries after 1, 2, 4, 8 and 15 seconds, and `wait_out_pending_deletion_async` takes a coroutine function. A recovery window holds the name for days, which no retry outlasts.

`mint_value()` returns 32 random letters and digits from the `secrets` module, and `mint_value(KEY_LENGTH)` returns 64 for a signing key. The alphabet leaves out `$`, `-` and `_`, which shells, `.env` files and URL-form DSNs rewrite.

## Listing and filtering

```python
from scalo.secrets import SecretFilter

paths = await sm.list(
    filter=SecretFilter(prefix="prod/", tags={"team": "data"}),
    provider="aws",
)
```

Which filters run where is in the [provider matrix](#provider-matrix): AWS and GCP filter the prefix and tags on the server and scalo checks AWS tag pairs and the GCP prefix again, OpenBao and the file provider need a prefix and ignore tags, Azure filters the prefix and tags in process, and Kubernetes filters the prefix in process and ignores tags. `pattern` is a client-side fnmatch.

`get_metadata(path, provider=...)` returns `SecretMetadata` without fetching the value: `created_at`, `updated_at`, `expires_at`, `version`, `version_count`, `tags`.

## Batch get

```python
secrets = await sm.batch_get(
    ["prod/db", "prod/cache", "prod/queue"],
    provider="aws",
)
```

AWS uses its native `BatchGetSecretValue` API, twenty ids a call, and keys each value by the id asked for, a name or an ARN. A failed call raises, and an error for one secret is logged and its path omitted. Other providers are read 20 secrets at a time, or as many as `secrets.batch_concurrency` says. A `SecretNotFoundError` or `ProviderError` is logged and the path omitted from the result. Once as many reads in a row as it runs at once (at least 3) get no answer inside `timeout_secs`, it stops and logs the paths left unread in one warning. `batch_get` reads the provider directly, never the cache, and drops the cached value of a secret the provider says is gone or forbidden. `batch_get_sync` reads one secret at a time from every provider.

## Versioning

OpenBao, AWS, GCP and Azure support per-version reads:

```python
old = await sm.get_version("secret/data/api-key", version="3", provider="openbao")
history = await sm.list_versions("secret/data/api-key", provider="openbao")
```

File and Kubernetes providers raise `VersioningNotSupportedError`.

To add a provider of your own, see [plugins.md](plugins.md). Provider configuration and the env fallback are in [secrets-providers.md](secrets-providers.md). Failures, caching, rotation, health, exceptions and shutdown are in [secrets-operations.md](secrets-operations.md).
