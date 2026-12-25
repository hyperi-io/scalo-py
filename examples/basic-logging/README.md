# Basic Logging Example

Demonstrates scalo's structured logging with automatic environment detection.

## Features

- RFC 3339 timestamps with timezone
- Structured key-value logging
- Automatic console/JSON format switching
- Log level convenience functions

## Quick Start

```bash
# Install dependencies
uv sync

# Run the example
uv run python main.py

# Run with JSON output, as in a container
LOG_FORMAT=json uv run python main.py

# Run tests
uv run pytest
```

## What It Shows

1. **Basic logging** - info, debug, warning, error levels
2. **Structured context** - key-value pairs in log messages
3. **Environment detection** - auto-switches format based on environment
4. **Success/failure helpers** - semantic logging functions

## Output Formats

A terminal gets text and a container JSON:

```text
2026-12-25T04:06:57.281Z | INFO     | __main__:main:81 - Application starting version=1.0.0
2026-12-25T04:06:57.349Z | INFO     | __main__:demonstrate_structured_logging:47 - Database query executed table=users rows=42 duration_ms=15.3
```

```json
{"timestamp":"2026-12-25T04:06:57.601958Z","level":"INFO","fields":{"message":"Application starting","version":"1.0.0"},"target":"__main__","filename":"main.py","line_number":81}
```

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `LOG_LEVEL` | Logging level (DEBUG, INFO, WARNING, ERROR) | INFO |
| `LOG_FORMAT` | Output format (text, json) | auto-detected |
| `NO_COLOR` | Disable coloured output | unset |

## See Also

- [scalo Logging Documentation](../../docs/core-pillars/logging.md)
