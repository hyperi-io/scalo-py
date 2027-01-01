# Secrets operations

How reads fail, what the manager caches and refreshes, rotation callbacks, health, exceptions and shutdown. Reading and writing secrets are in [secrets.md](secrets.md), and provider configuration is in [secrets-providers.md](secrets-providers.md).

## When a read fails

scalo-py and scalo-rs answer a failed read differently:

- An outage: refused connection, timeout, 5xx, a refused login -- scalo-py: the newest cached value within `stale_grace_secs`, else the error. scalo-rs: the same.
- `SecretNotFoundError`, `SecretPendingDeletionError`, `SecretPermissionError` -- scalo-py: drops what that source cached, from both tiers, and raises. scalo-rs: a cached value within the grace, else the error.
- Any error on a named source, once the cache has no answer -- scalo-py: the source's ENV fallback, when set. scalo-rs: the error: there is no ENV fallback.
- A name that is not a configured source -- scalo-py: read as a file path, confined by `file.root`. scalo-rs: `NotFound`.

scalo-py's answer to a deleted or forbidden secret keeps a revoked credential from being served for `stale_grace_secs` (a day by default) past its TTL.

OpenBao answers 403 for an expired or revoked token as well as for a policy denial, so on a 403 the provider reads `auth/token/lookup-self` with the same token. A token that can read its own lookup was refused by policy: `SecretPermissionError`. A 401 or 403 on the lookup raises `AuthenticationError`, which serves stale, and an AppRole or Kubernetes login runs again on the next read. AWS sends an expired session as `ExpiredTokenException`, which is an outage, and only `AccessDeniedException` is `SecretPermissionError`. A GCP `PermissionDenied` and an Azure 403 are `SecretPermissionError`. A GCP `Unauthenticated` and an Azure authentication failure serve stale. A file this process may not read is `SecretPermissionError`, and only a missing one is `SecretNotFoundError`.

## Caching

Two tiers: an in-process memory cache, one per `SecretsManager` instance, and a disk cache. Both expire on `ttl_secs`. On an outage (a `ProviderError` such as a refused connection, a timeout or a 5xx, or an `AuthenticationError`) the manager returns the most recent cached value from either tier while it is within `stale_grace_secs` past TTL. A `SecretNotFoundError`, `SecretPendingDeletionError` or `SecretPermissionError` is an answer about the secret itself: the manager drops what that source cached, from both tiers, and raises it. A source at the same path with other keys keeps its value.

## Disk cache

The disk tier writes only when `encryption_key` is set, which seals each entry with AES-256-GCM under a key HKDF-SHA384 derives from it, or when `allow_plaintext_disk_cache` is True. Sealing needs the `cryptography` package, which the `metrics` extra installs. A key set without it logs a warning and leaves the disk tier off. Without either it is off, the cache is memory-only, and a plaintext file found in the cache directory is not read. The plaintext opt-in is ignored once `encryption_key` is set, and refused at startup when the app environment is `production` or `prod`.

An entry is envelope version 2, the format scalo-rs writes. The two name their entries differently, so neither serves one the other wrote. A version 1 entry, from before HKDF-SHA384, reads as a miss: the file is dropped and the next fetch writes version 2.

Every manager on a host shares the disk directory, so each entry is keyed by the provider's backend and principal (`cache_identity`: address, namespace, mount, role, region, profile, project or vault, with a token, key id, role id or client secret as a scrypt digest salted from the directory's 0600 `.salt` file) as well as the path and sub-key. Two apps on an EC2 instance role or temporary AWS keys, with no `AWS_ROLE_ARN` or profile set, look the same to it, so give each its own `directory`. An `update` or `delete` through the manager drops the path from both tiers, for every sub-key and every source, and a read that began before it caches nothing. A change made outside the manager is served from cache until `ttl_secs`.

The disk directory is `directory`, else `SECRETS_CACHE_DIR`, else `<user cache dir>/scalo/secrets`, the directory scalo-rs uses: `$XDG_CACHE_HOME` or `~/.cache` on Linux, `~/Library/Caches` on macOS, `%LOCALAPPDATA%` on Windows. For migration, the cache also reads, and deletes from, the old default (`$XDG_CACHE_HOME/hs-secrets`, else `scalo/secrets-cache` under `~/.cache` or `%LOCALAPPDATA%`), and a new directory takes its `.salt`, so entries written there still serve. A directory that cannot be created, or a salt file there that cannot be read or created, logs a warning and leaves that manager's disk tier off, and reads go on.

`scalo.metrics.groups.SecretsMetrics` registers `secrets_cache_hits_total`, `secrets_cache_misses_total` and `secrets_fetch_total`, the counters scalo-rs emits. Pass a metrics manager as `SecretsManager(metrics=...)` and it counts a read either cache tier serves, a read neither does, and each value fetched from a backend.

`"enabled": False` turns off both tiers. Every read goes to the provider, nothing is held in memory or written to disk, there is no stale-grace fallback, and a provider failure raises. Use it where a secret rotates and a stale value is worse than an error.

## Background refresh

```python
# Background refresh prevents cold-cache thundering herds
await sm.start_refresh()  # spawns asyncio task
...
await sm.stop_refresh()   # on shutdown
```

Background refresh runs every `refresh_interval_secs` (default 1800, `0` turns it off) plus jitter (`refresh_jitter_secs`, default 300), so a fleet doesn't hit the secrets backend at the same instant.

Each refresh re-reads every secret held in the memory cache from its provider, fresh entries included, replaces the cached value and reports any rotation it finds. A secret whose provider has an outage keeps its cached value, and the failure is logged. One the provider says is gone or forbidden is dropped. With `"enabled": False` the memory cache is empty, so there is nothing to refresh.

## Rotation callbacks

```python
def on_rotate(event):
    logger.info("Secret rotated",
                name=event.name,
                old=event.old_version,
                new=event.new_version)
    reload_db_pool()

sm.on_rotation(on_rotate, names=["openbao:secret/data/db:password"])  # None = all secrets
```

`event.name` and `names` use `{provider}:{path}:{key}`, with a trailing colon when there is no sub-key, and not the source name.

Triggered when the cached and the freshly fetched `SecretValue.version` are both set and differ. A value with no version never reports a rotation. The file provider derives its version from `mtime:size`, and the cloud providers use the native version ID.

An event's name is the provider, path and key. Two sources of a [plug-in](plugins.md) that differ only in a key of its own, such as a region, share one name.

With `"enabled": False` there is no cached version to compare against, so no rotation event fires.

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

Each exception and when it is raised:

`SecretsError` -- base class

`SecretNotFoundError` -- path doesn't exist

`ProviderError` -- transport / API call failed, including an OpenBao login that could not reach the server or got a 429, 3xx or 5xx

`ProviderNotConfiguredError` -- requested provider not in `from_config`, including one left out for a missing SDK

`ProviderNotAvailableError` -- provider extra not installed, raised by the provider's constructor and caught by `from_config`, which logs a warning and leaves the provider out

`AuthenticationError` -- the provider refused the credentials, for OpenBao a 400-499 login answer other than 429 (a `ProviderError` subclass, so catch it first)

`SecretPermissionError` -- the caller lacks permission for the read or write, or a file path escapes `file.root` (a `ProviderError` subclass, so catch it first)

`SecretPendingDeletionError` -- AWS: the secret is inside its deletion recovery window, so its name can be neither read nor reused (a `ProviderError` subclass)

`SecretAlreadyExistsError` -- `create()` on existing path

`SecretVersionNotFoundError` -- `get_version()` for unknown version

`OperationNotSupportedError` -- an operation a plug-in leaves out

`VersioningNotSupportedError` -- versioned op on file/kubernetes

`CacheError` -- a refused disk cache configuration (such as `allow_plaintext_disk_cache` in production) or an envelope seal or open failure. Disk read and write errors log a warning

`CredentialError` -- a credential spec could not be resolved, see [Credential specs](secrets.md#credential-specs)

## Lifecycle

```python
sm = SecretsManager.from_config(settings.get("secrets", {}))
await sm.start_refresh()      # at startup
...
await sm.close()              # on SIGTERM (closes providers + stops refresh)
```

`close()` stops the refresh task, then closes every provider: the OpenBao and Kubernetes `httpx2` clients, the GCP gRPC channels, and the AWS and Azure sync clients.
