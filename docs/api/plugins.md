# Plug-ins

Add a part to scalo from your own project, under a name your config picks it by. The parts you can add are a secrets provider, a metrics backend, a Kafka provider and a log scrubber.

## Write a secrets provider

Subclass `SecretProvider` and give it `name` and `get_sync`. This one reads an HTTP service, with the `httpx2` that `scalo[http]` installs:

```python
from datetime import UTC, datetime
from urllib.parse import quote

import httpx2

from scalo.crypto import ssl_context
from scalo.secrets import (
    ProviderError,
    SecretNotFoundError,
    SecretPermissionError,
    SecretProvider,
    SecretValue,
    credential_digest,
    json_key,
)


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
            answer = self._http.get(f"/{region}/{quote(path)}")
        except httpx2.HTTPError as e:
            raise ProviderError(self.name, f"no answer: {type(e).__name__}") from None
        if answer.status_code == 404:
            raise SecretNotFoundError(path, self.name)
        if answer.status_code == 403:
            raise SecretPermissionError(self.name, "read", path)
        if answer.status_code != 200:
            raise ProviderError(self.name, f"HTTP {answer.status_code}")
        data = json_key(answer.content, path, key, self.name) if key else answer.content
        return SecretValue(data, datetime.now(UTC), source=self.name)

    async def close(self):
        self._http.close()
```

- `get_sync` raises `SecretNotFoundError` for a secret that isn't there, `SecretPermissionError` for one this login may not read and `ProviderError` for an outage. The manager serves a cached value through an outage and drops it on the other two, so a refusal raised as a plain `ProviderError` keeps a secret in use after access is taken away.
- Several threads call one provider at once.
- An error's text never quotes the secret, because errors are logged.
- An async method you leave out runs the sync one on a worker thread. Any other method you leave out, such as `create_sync` or `list_sync`, raises `OperationNotSupportedError`, and a provider with no `health_check_sync` is left out of `health_check()`.
- `cache_identity` names the backend and the login, so two configs never read each other's secrets from the disk cache. Without it your provider's secrets are cached in memory alone.
- `canonical_path` returns one spelling for the paths that name one secret, so changing it under one drops the others from the cache. Without it each path is its own secret.

## Write a metrics backend

Subclass `MetricsBackend` and give it `counter`, `gauge` and `histogram`. Each returns an object with the calls of `scalo.metrics.NoOpMetric`, so subclass that and override what you record. This one sends counters to a StatsD agent:

```python
import socket

from scalo.metrics import MetricsBackend, NoOpMetric


class Counter(NoOpMetric):
    def __init__(self, send, name, names, labels=()):
        self._send, self._name, self._names, self._labels = send, name, names, labels

    def labels(self, *values, **labels):
        given = dict(zip(self._names, values)) | labels
        return Counter(self._send, self._name, self._names, tuple(given.items()))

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
        return Counter(self._send, name, labels or ())

    def gauge(self, name, description, labels=None):
        return NoOpMetric()

    def histogram(self, name, description, labels=None, buckets=None):
        return NoOpMetric()
```

- The constructor gets the app's name and the `metrics.<name>` section, its keys in lower case.
- scalo asks for the same name more than once and from several threads, and every ask is one metric.
- `get_metrics` is the body of `/metrics`, empty unless you override it with `get_content_type`.
- `stop_auto_update` runs when a `ServiceApp` ends, or else when the process does, so send what you hold there. A second call must do nothing, and a metric recorded after it must not raise. A SIGTERM skips it unless the app [handles one](../core-pillars/shutdown.md).
- Python waits for every thread that isn't a daemon before it runs an exit hook. Outside a `ServiceApp`, a backend with such a thread hangs unless you call `stop_auto_update()` on the manager yourself.
- A subclass of a built-in backend needs a constructor of its own, because scalo builds those with other arguments.

## Write a Kafka provider

`KafkaProvider` says how one Kafka service differs from the next. Give it a name, the protocol and mechanism its login takes, and its capabilities:

```python
from scalo.kafka import KafkaProvider
from scalo.kafka.providers import AuthKind, ProviderCapabilities


class AutoMQ(KafkaProvider):
    def name(self):
        return "automq"

    def auth(self):
        return ("SASL_SSL", "SCRAM-SHA-512")

    def capabilities(self):
        return ProviderCapabilities(
            managed=False,
            always_on=False,
            has_billable_side_resources=False,
            serverless=False,
            requires_tls=False,
            auth_kind=AuthKind.USER_PASSWORD,
        )

    def transport_overrides(self):
        return {"metadata.max.age.ms": "60000"}
```

- `auth` is checked against the rules the built-ins keep, so a PLAIN password never goes out without TLS.
- `transport_overrides` holds librdkafka settings, each one line of text. Anything about the brokers, the login or TLS is refused.
- `metadata_mode` is KRaft and `schema_registry` is none unless you say otherwise.

## Write a log scrubber

A scrubber is any object with a `scrub` method that takes text and returns it masked. This one hides the names in a file:

```python
import re
from pathlib import Path


class StaffNames:
    def __init__(self, section):
        names = [name.strip() for name in Path(section["file"]).read_text(encoding="utf-8").splitlines()]
        found = sorted(filter(None, names), key=len, reverse=True)
        if not found:
            raise ValueError("the staff file has no names in it")
        self._names = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, found))})(?!\w)", re.IGNORECASE)

    def scrub(self, text):
        return self._names.sub("[STAFF_REDACTED]", text)
```

- It gets each message, traceback, field name and field value after scalo's own scrubber, so it can hide more and never less. A number arrives as text, and stays a number unless you change it.
- `logger.scrub.enabled: false`, `observe_only` and a level turned off in `log_levels` turn yours off too.
- When it raises, the logger writes a placeholder in place of the text.
- Several threads call it at once, and scrubbing a text twice must give the same text as once.
- Log nothing from `scrub`, because it runs inside the logger. scalo builds the scrubber each time the logger is set up, so open nothing in it that needs closing.

## Register it

```python
from scalo.config import settings
from scalo.plugins import Plugins
from scalo.secrets import SecretsManager

plugins = Plugins()
plugins.register_secrets("acme_vault", AcmeVault.from_config)

secrets = SecretsManager.from_config(settings.get("secrets"), plugins=plugins)
password = secrets.get_string_sync("db_password")  # an entry of secrets.sources, below
```

A `ServiceApp` builds its metrics backend itself, from the `plugins()` of the next section. Anywhere else, pass yours on:

```python
from scalo.config import settings
from scalo.metrics import create_metrics

plugins.register_metrics("statsd", StatsD)
metrics = create_metrics("orders", backend_config=settings.get("metrics"), plugins=plugins)
```

A Kafka provider is registered as an object, under the name it gives itself. `provider_config` and the tool configs in `scalo.kafka.toolconfig` then take that name:

```python
from scalo.kafka import KafkaProducer
from scalo.kafka.providers import provider_config

plugins.register_kafka("automq", AutoMQ())
producer = KafkaProducer(provider_config("automq", brokers, username, password, plugins=plugins))
```

A `ServiceApp` gives the logger its scrubber itself. Anywhere else, `setup` takes `plugins=`:

```python
from scalo.logger import setup

plugins.register_scrubber("staff_names", StaffNames)
setup(plugins=plugins)
```

Config, such as a `settings.yaml` in the working directory, picks the other three by name. The constructor gets its section with the keys in lower case:

```yaml
secrets:
  acme_vault:
    address: https://vault.acme.example  # the token comes from ACME_SECRETS__ACME_VAULT__TOKEN
  sources:
    db_password: {provider: acme_vault, path: prod/db, key: password, region: mel}
metrics:
  backend: statsd
  statsd: {host: statsd.acme.example}
logger:
  scrub:
    type: staff_names
    staff_names: {file: /etc/acme/staff.txt}
```

A source's `path` (or `secret_id`), `key` and `env_fallback` mean what they do for a built-in. Any other key, such as `region`, goes to `get_sync`, and to a `get_async` of your own, as a keyword argument. One they don't take fails when the config loads.

A name starts with a letter and has lowercase letters and digits, with single `_` between them, so `ACME_SECRETS__ACME_VAULT__TOKEN` can set the token of an app whose prefix is `ACME`. A name that is taken or built in is an error. To swap a built-in for yours, say so with `plugins.replace_secrets("openbao", ...)`, `plugins.replace_metrics("opentelemetry", ...)` or `plugins.replace_kafka("msk", ...)`. A backend that replaces `opentelemetry` gets the `metrics.otel` section. A scrubber name nothing is registered under stops the app from starting. scalo never searches installed packages for plug-ins, so a dependency can't add one unseen.

## Check it

In a `ServiceApp`, return your plug-ins from `plugins()`:

```python
from scalo.cli import ServiceApp, VersionInfo


class MyService(ServiceApp):
    name = "my-service"
    env_prefix = "ACME"

    def version_info(self):
        return VersionInfo(self.name, "1.0.0")

    def plugins(self):
        plugins = Plugins()
        plugins.register_secrets("acme_vault", AcmeVault.from_config)
        plugins.register_metrics("statsd", StatsD)
        plugins.register_scrubber("staff_names", StaffNames)
        return plugins

    def run_service(self, config):
        secrets = SecretsManager.from_config(config.get("secrets"), plugins=self.plugins())


def main():
    MyService().cli()
```

That adds a command, which exits 1 when a plug-in breaks a rule or there is none to check. It checks a secrets provider by reading the entries of `secrets.sources` that name it, so the backend must answer and each entry must exist. It skips one no entry names, and fails one that an entry names and that has no section. It checks a metrics backend or a scrubber that the app would run on, or that config has a section for, and every Kafka provider. A failure gives the error's type and the line that raised it, never its text, which can hold a secret:

```bash
my-service plugins check               # each plug-in the config uses
my-service plugins check acme_vault
```

The same check runs from a test. `options` holds a source's extra keys, and `other` is your provider built from a second config, which the cache rule needs:

```python
from scalo.plugins import check
from scalo.secrets import SourceConfig


def test_acme_vault(vault, other_vault):
    examples = [SourceConfig("acme_vault", path="demo/db", key="password", options={"region": "mel"})]
    results = check.secrets(vault, examples, other=other_vault)
    assert [str(result) for result in results if result.failed] == []
```

`check.metrics(StatsD("test", {}))` checks a backend the same way. It records metrics that start with `scalo_check_`, which go wherever the backend sends them.

`check.kafka(AutoMQ())` connects to no broker. It gives your settings to a producer and a consumer on scalo's defaults, which refuse one they don't know.

`check.scrubber(StaffNames(section), ["order for Jane Citizen"])` takes text your scrubber must change. A failure gives an example's number, never its text.

The secrets and metrics checks close what they check, `other` included. No check can know what your backend holds, so assert the values themselves in your own tests. Each result's `id` stays the same when its text changes.

[examples/plug-in](../../examples/plug-in/) is a whole project with a provider, its service and its tests.
