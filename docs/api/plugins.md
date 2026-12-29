# Plug-ins

Add a part to scalo from your own project, under a name your config picks it by. Secrets providers are the parts you can add today.

## Write a secrets provider

Subclass `SecretProvider` and give it `name` and `get_sync`. This one reads an HTTP service:

```python
from datetime import UTC, datetime

import httpx2

from scalo.crypto import ssl_context
from scalo.secrets import ProviderError, SecretNotFoundError, SecretProvider, SecretValue, credential_digest, json_key


class AcmeVault(SecretProvider):
    def __init__(self, address: str, token: str):
        self._address = address
        self._token = token
        self._http = httpx2.Client(
            base_url=address, headers={"Authorization": f"Bearer {token}"}, verify=ssl_context()
        )

    @classmethod
    def from_config(cls, section):
        return cls(**section)

    @property
    def name(self):
        return "acme_vault"

    def cache_identity(self, salt):
        return (self.name, self._address, credential_digest(self._token, salt))

    def get_sync(self, path, key=None, *, region="syd"):
        try:
            answer = self._http.get(f"/{region}/{path}")
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"no answer: {type(e).__name__}") from None
        if answer.status_code == 404:
            raise SecretNotFoundError(path, self.name)
        if answer.status_code != 200:
            raise ProviderError(self.name, f"HTTP {answer.status_code}")
        data = json_key(answer.content, path, key, self.name) if key else answer.content
        return SecretValue(data, datetime.now(UTC), source=self.name)

    async def close(self):
        self._http.close()
```

- `get_sync` raises `SecretNotFoundError` for a secret that isn't there and `ProviderError` for an outage. The manager serves a cached value through an outage and drops it when the secret is gone.
- Several threads call one provider at once.
- An error's text never quotes the secret, because errors are logged.
- An async method you leave out runs the sync one on a worker thread. Any other method you leave out, such as `create_sync` or `list_sync`, raises `OperationNotSupportedError`, and a provider with no `health_check_sync` is left out of `health_check()`.
- `cache_identity` names the backend and the login, so two configs never read each other's secrets from the disk cache. Without it your provider's secrets are cached in memory alone.

## Register it

```python
from scalo.plugins import Plugins
from scalo.secrets import SecretsManager

plugins = Plugins()
plugins.register_secrets("acme_vault", AcmeVault.from_config)

secrets = SecretsManager.from_config(settings.get("secrets"), plugins=plugins)
```

Config picks it by that name, and the constructor gets its section with the keys in lower case:

```yaml
secrets:
  acme_vault:
    address: https://vault.acme.example  # the token comes from ACME_SECRETS__ACME_VAULT__TOKEN
  sources:
    db_password: {provider: acme_vault, path: prod/db, key: password, region: mel}
```

A source's `path` (or `secret_id`), `key` and `env_fallback` mean what they do for a built-in. Any other key, such as `region`, goes to `get_sync`, and to a `get_async` of your own, as a keyword argument. One they don't take fails when the config loads.

A name is lowercase letters and digits with single `_` between them, so `ACME_SECRETS__ACME_VAULT__TOKEN` can set the token of an app whose prefix is `ACME`. A name that is taken or built in is an error. To swap a built-in for yours, say so with `plugins.replace_secrets("openbao", ...)`. scalo never searches installed packages for plug-ins, so a dependency can't add one unseen.

## Check it

In a `ServiceApp`, return your plug-ins from `plugins()`:

```python
class MyService(ServiceApp):
    def plugins(self):
        plugins = Plugins()
        plugins.register_secrets("acme_vault", AcmeVault.from_config)
        return plugins

    def run_service(self, config):
        secrets = SecretsManager.from_config(config.get("secrets"), plugins=self.plugins())
```

That adds a command, which reads the entries of `secrets.sources` that name your plug-in and exits 1 when it breaks a rule. A plug-in no entry names has its checks skipped, and the command exits 1 when no entry names any plug-in. A failure gives the error's type and the line that raised it, never its text, which can hold a secret:

```bash
my-service plugins check               # each plug-in the config has a section for
my-service plugins check acme_vault
```

The same check runs from a test. `other` is your provider built from a second config, which the cache rule needs:

```python
from scalo.plugins import check
from scalo.secrets import SourceConfig


def test_acme_vault(vault, other_vault):
    examples = [SourceConfig("acme_vault", path="demo/db", key="password")]
    results = check.secrets(vault, examples, other=other_vault)
    assert [str(result) for result in results if result.failed] == []
```

It closes the provider at the end. It can't know what your backend holds, so assert the values themselves in your own tests. Each result's `id` stays the same when its text changes.
