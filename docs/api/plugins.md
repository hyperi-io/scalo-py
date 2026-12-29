# Plug-ins

Add a part to scalo from your own project, under a name your config picks it by. A secrets provider and a metrics backend are the parts you can add today.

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

## Write a metrics backend

Subclass `MetricsBackend` and give it `counter`, `gauge` and `histogram`. Each returns an object with the calls of `scalo.metrics.NoOpMetric`, so subclass that and override what you record. This one sends counters to a StatsD agent:

```python
import socket

from scalo.metrics import MetricsBackend, NoOpMetric


class Counter(NoOpMetric):
    def __init__(self, send, name, labels=()):
        self._send, self._name, self._labels = send, name, labels

    def labels(self, **labels):
        return Counter(self._send, self._name, tuple(labels.items()))

    def inc(self, amount=1):
        tags = ",".join(f"{key}:{value}" for key, value in self._labels)
        self._send(f"{self._name}:{amount}|c" + (f"|#{tags}" if tags else ""))


class StatsD(MetricsBackend):
    def __init__(self, app_name, config):
        super().__init__(app_name, config)
        self._agent = (config.get("host", "127.0.0.1"), int(config.get("port", 8125)))
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def _send(self, line):
        self._socket.sendto(line.encode(), self._agent)

    def counter(self, name, description, labels=None):
        return Counter(self._send, name)

    def gauge(self, name, description, labels=None):
        return NoOpMetric()

    def histogram(self, name, description, labels=None, buckets=None):
        return NoOpMetric()
```

- The constructor gets the app's name and the `metrics.<name>` section, its keys in lower case.
- scalo asks for the same name more than once and from several threads, and every ask is one metric.
- `get_metrics` is the body of `/metrics`, empty unless you override it with `get_content_type`.
- `stop_auto_update` runs when a `ServiceApp` ends, or else when the process does, so send what you hold there. A second call must do nothing, and a metric recorded after it must not raise. A SIGTERM skips it unless the app [handles one](../core-pillars/shutdown.md).
- A subclass of a built-in backend needs a constructor of its own, because scalo builds those with other arguments.

## Register it

```python
from scalo.plugins import Plugins
from scalo.secrets import SecretsManager

plugins = Plugins()
plugins.register_secrets("acme_vault", AcmeVault.from_config)

secrets = SecretsManager.from_config(settings.get("secrets"), plugins=plugins)
```

A `ServiceApp` builds its metrics backend itself, from the `plugins()` of the next section. Anywhere else, pass yours on:

```python
from scalo.config import settings
from scalo.metrics import create_metrics

plugins.register_metrics("statsd", StatsD)
metrics = create_metrics("orders", backend_config=settings.get("metrics"), plugins=plugins)
```

Config picks each by its name, and the constructor gets its section with the keys in lower case:

```yaml
secrets:
  acme_vault:
    address: https://vault.acme.example  # the token comes from ACME_SECRETS__ACME_VAULT__TOKEN
  sources:
    db_password: {provider: acme_vault, path: prod/db, key: password, region: mel}
metrics:
  backend: statsd
  statsd: {host: statsd.acme.example}
```

A source's `path` (or `secret_id`), `key` and `env_fallback` mean what they do for a built-in. Any other key, such as `region`, goes to `get_sync`, and to a `get_async` of your own, as a keyword argument. One they don't take fails when the config loads.

A name is lowercase letters and digits with single `_` between them, so `ACME_SECRETS__ACME_VAULT__TOKEN` can set the token of an app whose prefix is `ACME`. A name that is taken or built in is an error. To swap a built-in for yours, say so with `plugins.replace_secrets("openbao", ...)` or `plugins.replace_metrics("opentelemetry", ...)`. A backend that replaces `opentelemetry` gets the `metrics.otel` section. scalo never searches installed packages for plug-ins, so a dependency can't add one unseen.

## Check it

In a `ServiceApp`, return your plug-ins from `plugins()`:

```python
class MyService(ServiceApp):
    def plugins(self):
        plugins = Plugins()
        plugins.register_secrets("acme_vault", AcmeVault.from_config)
        plugins.register_metrics("statsd", StatsD)
        return plugins

    def run_service(self, config):
        secrets = SecretsManager.from_config(config.get("secrets"), plugins=self.plugins())
```

That adds a command, which exits 1 when a plug-in breaks a rule or there is none to check. It checks a secrets provider by reading the entries of `secrets.sources` that name it, and skips one no entry names. It checks a metrics backend that the app would run on, or that config has a section for. A failure gives the error's type and the line that raised it, never its text, which can hold a secret:

```bash
my-service plugins check               # each plug-in the config uses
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

`check.metrics(StatsD("test", {}))` checks a backend the same way. It records metrics that start with `scalo_check_`, which go wherever the backend sends them.

Each check closes the plug-in at the end. It can't know what your backend holds, so assert the values themselves in your own tests. Each result's `id` stays the same when its text changes.
