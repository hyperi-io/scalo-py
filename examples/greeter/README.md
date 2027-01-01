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
docker build -t greeter:local .
docker run --rm -p 8080:8080 -p 9090:9090 -v ./settings.yaml:/etc/greeter/settings.yaml:ro greeter:local
```

The image has no `settings.yaml` in it. Without that mount it says Hello.

## Run it on Kubernetes

With [kind](https://kind.sigs.k8s.io/) and kubectl installed, and the container stopped:

```bash
kind create cluster --name greeter
kind load docker-image greeter:local --name greeter
kubectl --context kind-greeter apply -f k8s.yaml
kubectl --context kind-greeter rollout status deployment/greeter
kubectl --context kind-greeter port-forward service/greeter 8080:8080
```

The same curl now answers from the pod. `kind delete cluster --name greeter` removes the cluster, and `docker image rm greeter:local` the image.

For a Helm chart, `uv run greeter generate-artefacts` writes `docs/deployment-contract.json`. [Kubernetes objects](../../docs/deployment/artefacts.md#kubernetes-objects) says how to use it.

## Make it yours

Copy this directory and rename `greeter` in `pyproject.toml`, `src/`, `tests/` and `k8s.yaml`. Replace `build_api` and the test that calls it. `uv run pytest` runs the tests.
