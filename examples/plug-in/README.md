# Plug-in

A secrets provider for the Consul KV store, in a project of its own. The provider is [consul_kv.py](src/consul_app/consul_kv.py), and [\_\_init\_\_.py](src/consul_app/__init__.py) is the service that registers it. The guide is [docs/api/plugins.md](../../docs/api/plugins.md).

## Run it

You need [uv](https://docs.astral.sh/uv/). The tests bring their own stand-in for Consul:

```bash
cd examples/plug-in
uv sync
uv run pytest
```

With a Consul agent on its default port, store a secret and read it. Change `dc` in `settings.yaml` when the agent's datacentre isn't `dc1`.

```bash
consul kv put prod/db '{"password": "made-up"}'
export CONSUL_APP_SECRETS__CONSUL_KV__TOKEN='your ACL token'
uv run consul-app plugins check
uv run consul-app run
```

`plugins check` reads each entry of `secrets.sources` that names `consul_kv`, so Consul must answer and the key must exist. It exits 1 when the provider breaks a rule.

## Settings

`settings.yaml` holds the address and the one secret the service reads:

- `path` is the Consul key.
- `key` picks one field out of a JSON value.
- `dc` picks the datacentre, and without it Consul answers for its own. scalo doesn't know `dc`, so it hands it to `get_sync`.

## When Consul refuses

| Consul says | The provider raises | A cached value |
|-------------|---------------------|----------------|
| 404 | `SecretNotFoundError` | Dropped |
| 403 | `SecretPermissionError` | Dropped |
| Any other error, or no answer | `ProviderError` | Served for the grace period |
