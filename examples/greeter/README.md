# Greeter

A small HTTP service with config, logs, metrics, health probes and a generated Dockerfile. All of its code is in [src/greeter/\_\_init\_\_.py](src/greeter/__init__.py).

## Run it

You need [uv](https://docs.astral.sh/uv/), which installs the Python version as well. From a clone of scalo-py:

```bash
cd examples/greeter
uv sync
uv run greeter run
```

Ask it for a greeting from another terminal:

```bash
curl http://localhost:8080/hello/Kay
```

```json
{"message":"Hello, Kay"}
```

## Change the greeting

The greeting is in `settings.yaml`. An environment variable beats the file. Stop the service with Ctrl+C and start it again:

```bash
GREETER_GREETING=Kia-ora uv run greeter run
```

`GREETER_HTTP_PORT` moves the public port the same way. `uv run greeter config-check` loads the config and exits.

## Look at the probes and metrics

Probes and metrics listen on port 9090. The public port never serves them. The counter appears with the first greeting:

```bash
curl http://localhost:8080/hello/Kay
curl http://localhost:9090/livez
curl http://localhost:9090/readyz
curl http://localhost:9090/metrics | grep greetings_total
```

## Build the image

The ports, the health check and the start command come from `deployment_contract()`. Stop the service first, because the container uses the same ports:

```bash
uv run greeter dockerfile
docker build -t greeter .
docker run --rm -p 8080:8080 -p 9090:9090 -v ./settings.yaml:/etc/greeter/settings.yaml:ro greeter
```

The image has no `settings.yaml` in it. Without that mount it says Hello.

`uv run greeter generate-artefacts` writes `docs/deployment-contract.json`. To make a Helm chart from it, follow [Kubernetes objects](../../docs/deployment/artefacts.md#kubernetes-objects).

## Make it yours

Copy this directory and rename `greeter` in `pyproject.toml`, `src/` and `tests/`. Replace `build_api` and the test that calls it. `uv run pytest` runs the tests.
