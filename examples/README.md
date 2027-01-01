# scalo Examples

Standalone example projects demonstrating scalo features.

Each example is a complete, runnable project with its own `pyproject.toml`, tests, and documentation.

## Examples

| Example | Description | Key Features |
|---------|-------------|--------------|
| [greeter](greeter/) | A whole service | `run` command, health probes, metrics, generated Dockerfile, Kubernetes manifest |
| [plug-in](plug-in/) | Your own secrets provider | A provider for Consul KV, `plugins check`, tests against a local server |
| [basic-logging](basic-logging/) | Structured logging | RFC 3339 timestamps, log levels, structured context |
| [config-cascade](config-cascade/) | Configuration system | 7-layer cascade, YAML/ENV, environment detection |
| [kafka-producer-consumer](kafka-producer-consumer/) | Kafka client | Producer and consumer, delivery callback, manual commit |
| [fastapi-metrics](fastapi-metrics/) | Prometheus metrics | Counters, gauges, histograms, `/metrics` endpoint |

## Quick Start

Each example runs like this. The [Kafka example](kafka-producer-consumer/) has `producer.py` and `consumer.py` in place of `main.py`. [greeter](greeter/) runs with `uv run greeter run` and [plug-in](plug-in/) with `uv run consul-app run`, once a [Consul agent](plug-in/README.md#run-it) has its secret:

```bash
cd examples/<example-name>

# Install dependencies
uv sync

# Run the example
uv run python main.py

# Run tests
uv run pytest
```

## Example Structure

Most examples have this structure:

```
<example-name>/
├── pyproject.toml      # Project config with scalo dependency
├── README.md           # Documentation
├── main.py             # Main example code
├── tests/
│   ├── __init__.py
│   └── test_main.py    # Tests for the example
└── [optional files]    # docker-compose.yml, settings.yaml, etc.
```

## Requirements

- Python at the `requires-python` floor in `pyproject.toml`
- [uv](https://github.com/astral-sh/uv) package manager (recommended)
- Docker (for the Kafka example and the greeter's image), and kind and kubectl to run the greeter on Kubernetes

## Installing scalo

Examples install scalo from PyPI. For local development against the library source:

```bash
# From the example directory
uv add --editable ../..
```

## Running Tests

Run tests for a single example:

```bash
cd examples/basic-logging
uv run pytest
```

Run tests for all examples:

```bash
for dir in examples/*/; do
    echo "Testing $dir"
    (cd "$dir" && uv sync && uv run pytest)
done
```

## Docker Dependencies

The Kafka example needs a broker. Run `docker compose up -d` in its directory.

## Contributing

When adding new examples:

1. Create a new directory under `examples/`
2. Include `pyproject.toml` with scalo dependency
3. Include `README.md` with quick start and explanation
4. Include `main.py` as the entry point
5. Include `tests/test_main.py` with basic tests
6. Add the example to this README

## See Also

- [scalo Documentation](../docs/)
- [scalo source](../src/scalo/)
