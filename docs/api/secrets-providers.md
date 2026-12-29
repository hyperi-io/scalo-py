# Secrets providers

Configuration for each provider: the `secrets` config section, the OpenBao connection, the file provider's root, a missing SDK, AWS options and the Kubernetes Secret provider. Reading, writing and listing secrets are in [secrets.md](secrets.md), and failures, caching, rotation, health and shutdown in [secrets-operations.md](secrets-operations.md).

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
    "batch_concurrency": 20,
    "sources": {
        "db_password": {"provider": "openbao", "path": "secret/data/db", "key": "password"},
        "api_key":     {"provider": "aws",     "secret_id": "prod/api-key"},
        "tls_cert":    {"provider": "file",    "path": "/run/secrets/tls.crt"},
    },
})
```

A section that is neither a provider's name nor `cache`, `sources`, `env_prefix` or `batch_concurrency` raises `ValueError`, unless it names a registered [plug-in](plugins.md).

A configured provider falls back to the usual env vars for a key the dict leaves out: the `VAULT_*` names in [OpenBao connection](#openbao-connection), `AWS_REGION`, `AWS_DEFAULT_REGION`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_APPLICATION_CREDENTIALS`, `AZURE_VAULT_URL`, `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET`. The cache and fallback settings read `SECRETS_CACHE_DIR`, `SECRETS_CACHE_TTL`, `SECRETS_CACHE_KEY` and `SECRETS_ENV_PREFIX`, as `<PREFIX>_SECRETS_CACHE_DIR` and so on under an env prefix.

A token, role id, secret id, AWS key or Azure client secret is used without the white space around it. One that still holds a control character raises `ValueError`, which names the field and never the value. A secret a provider returns is not touched.

For AWS, GCP and Azure, `timeout_secs` (default 30) bounds one whole call, the SDK's retries included, and a call that overruns raises `ProviderError`. `0` sets no limit. A sync create, update or delete waits for the SDK's own timeouts, so a write reported as failed does not land later.

## OpenBao connection

Each key the `openbao` section leaves out is read from Vault's own env name, the one the `vault` and `bao` CLIs read:

`address` -- default `None`. `VAULT_ADDR`.

`auth.token` -- default `None`. `VAULT_TOKEN`, then the file `VAULT_TOKEN_FILE` names, then `~/.vault-token`.

`auth.role_id`, `auth.secret_id` -- default `None`. `VAULT_ROLE_ID`, `VAULT_SECRET_ID`.

`auth.role` -- default `None`. `VAULT_K8S_ROLE`.

`auth.mount`, `auth.token_path` -- default `approle` or `kubernetes`, the pod's service account token.

`namespace` -- default `None`. `VAULT_NAMESPACE`.

`ca_cert` -- default the system trust store. `VAULT_CACERT`.

`skip_verify` -- default false. `VAULT_SKIP_VERIFY`: `true`, `1`, `yes` or `on`.

`timeout_secs` -- default 60, the Vault CLI's, and `0` sets no limit. `VAULT_CLIENT_TIMEOUT`: whole seconds, a trailing `s` allowed.

`skip_verify` drops the server certificate check and keeps the TLS 1.3 floor, with a warning. In production, when the app environment ([core-pillars/config.md](../core-pillars/config.md)) is `production` or `prod`, `OpenBaoProvider` raises `ValueError` for it, as scalo-rs does. `ca_cert` is the way to trust a private CA. The connection runs the `cnsa2` TLS profile, and a server outside it, such as one on a public CA chain, takes `tls.exception` in the section ([crypto.md](crypto.md#exceptions)).

With no `auth.method` the method is `token` when a token is found, else `approle` when a role id and secret id are, else `kubernetes` when a role is. scalo-rs reads the same names, and its legacy `OPENBAO_*`, `BAO_*`, `VAULT_TLS_SKIP_VERIFY` and `VAULT_CA_CERT` as well, but only when the config has no `secrets.openbao` section. A section there must be complete.

## Confining the file provider

A secret name that is not a named source is read as a file path, so a caller that passes a name through from its own input can read any file the process can. `file.root` confines the file provider to one directory: a relative path is read under it, and a path that resolves outside it, symlinks followed, raises `SecretPermissionError`. `FileProvider(root=...)` does the same when built directly. With no root, any path is read. The check reads the tree as the call starts, so it confines caller-supplied paths at call start and cannot guard against another process rewriting the directory during the call.

## A provider whose SDK is not installed

A provider named in the config whose extra is not installed is logged at WARN and left out, and `from_config` still returns. Using it then raises `ProviderNotConfiguredError`, and a named source falls back to ENV (see [ENV fallback](#env-fallback)). Building the provider directly raises `ProviderNotAvailableError`. A provider whose SDK is present but whose config is bad, such as a Kubernetes provider with an `ftp://` API server, still raises from `from_config`.

## AWS region, KMS key and deletion window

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

## GCP create and Azure update

GCP creates a secret and writes its value in two calls. When the second fails, `create()` raises `ProviderError` saying the secret exists, and `update()` sets the value. When the create runs out of `timeout_secs`, check for the secret before trying again.

Key Vault keeps tags on each version. An Azure `update()` copies the current version's tags to the new one, and not its content type or expiry.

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

A write the API server rejects as invalid, or an admission webhook denies, raises `ProviderError` with the status code, the reason, the top-level fields at fault (`data`, `metadata`) and the admission webhook's name. The server's message is left out, because it can quote the Secret's data.

A read answered 429 or 5xx, or not answered, is tried 3 times in all, honouring `Retry-After` up to 2 s. A replace is never repeated, because one whose answer was lost may have landed. The health check logs a warning with the reason when the Secret stops being readable, and one info line when it recovers.

The other settings are `namespace`, `api_server`, `token_path`, `ca_cert` (`None` = the system trust store), `namespace_path`, `timeout_secs` and `tls.exception`, which an API server on a P-256 or RSA chain needs beside the `cnsa2` TLS profile ([crypto.md](crypto.md#exceptions)). An `http://` `api_server` is refused, because it would send the token in cleartext, unless `allow_insecure_http` is set. A token file holding anything but an RFC 6750 bearer token is an `AuthenticationError` that names the file and never its content.

A pod mounting the Secret sees a write after the kubelet's next sync of the mount. A `subPath` mount never does.

## ENV fallback

When a named source's read fails -- a `ProviderError`, a provider left out of the config, or `SecretNotFoundError` -- `SecretsManager` reads one ENV variable, picked for each source when the manager is built:

1. `source.env_fallback` (explicit override on the source config), when set
2. else `{env_prefix}_{NAME.upper()}` when the manager has an `env_prefix` (the config's `env_prefix`, else `SECRETS_ENV_PREFIX`)
3. else `NAME.upper()` (no prefix)

The variable holds the value of the source's own `key`, so a `get` asking for another key raises the provider's error. An unset variable does not fall through to the next one. For `env_prefix="APP"` and source `db_password`, the manager reads `APP_DB_PASSWORD` only, so a set `DB_PASSWORD` is never used. The fallback is logged at WARNING, naming the source and the variable.
