# Project:   scalo
# File:      examples/config-cascade/main.py
# Purpose:   Demonstrate scalo configuration cascade
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""
Config Cascade Example.

Demonstrates scalo's 7-layer configuration cascade system.
Run with: uv run python main.py
"""

import os
from pathlib import Path

from scalo.config import adopt_config, get_config, settings
from scalo.logger import info


def show_database_config() -> dict:
    """Display database configuration from cascade."""
    # Access config using attribute syntax
    config = {
        "host": settings.get("database.host", "localhost"),
        "port": settings.get("database.port", 5432),
        "name": settings.get("database.name", "myapp"),
        "pool_size": settings.get("database.pool_size", 5),
    }

    info("Database configuration loaded", **config)
    return config


def show_api_config() -> dict:
    """Display API configuration from cascade."""
    config = {
        "host": settings.get("api.host", "0.0.0.0"),
        "port": settings.get("api.port", 8000),
        "timeout": settings.get("api.timeout", 30),
    }

    info("API configuration loaded", **config)
    return config


def show_cache_config() -> dict:
    """Display cache configuration from cascade."""
    config = {
        "enabled": settings.get("cache.enabled", True),
        "ttl_seconds": settings.get("cache.ttl_seconds", 300),
        "backend": settings.get("cache.backend", "memory"),
    }

    info("Cache configuration loaded", **config)
    return config


def demonstrate_env_override() -> None:
    """Show how environment variables override config files."""
    print("\n=== Environment Variable Override ===")

    resolved = settings.get("database.host", "localhost")
    print(f"Resolved database.host: {resolved}")

    # A double underscore nests the key: MYAPP_DATABASE__HOST is database.host.
    env_value = os.environ.get("MYAPP_DATABASE__HOST")
    if env_value:
        print(f"MYAPP_DATABASE__HOST env var: {env_value}")
        print("(Environment variable takes precedence over config file)")
    else:
        print("No MYAPP_DATABASE__HOST env var set")
        print("Set it with: MYAPP_DATABASE__HOST=prod-db uv run python main.py")


def demonstrate_config_files() -> None:
    """Show which config files are loaded."""
    print("\n=== Configuration Files ===")

    config_dir = Path(__file__).parent
    files = [
        ("settings.yaml", "Base configuration"),
        ("settings.dev.yaml", "Development overrides"),
        ("settings.prod.yaml", "Production overrides"),
        (".env", "Local secrets (gitignored)"),
    ]

    for filename, description in files:
        filepath = config_dir / filename
        status = "✓ exists" if filepath.exists() else "✗ not found"
        print(f"  {filename}: {description} [{status}]")


def get_all_config() -> dict:
    """Get all configuration as a dictionary."""
    return {
        "database": show_database_config(),
        "api": show_api_config(),
        "cache": show_cache_config(),
    }


def main() -> None:
    """Run the configuration demonstration."""
    # Importing scalo reads no .env and no MYAPP_ env vars, so load both before reading settings.
    adopt_config(get_config(env_prefix="MYAPP"))
    info("Config cascade example starting")

    print("=== scalo Configuration Cascade Demo ===\n")

    print("=== Current Configuration ===")
    config = get_all_config()

    demonstrate_config_files()
    demonstrate_env_override()

    print("\n=== Summary ===")
    print(f"Database: {config['database']['host']}:{config['database']['port']}")
    print(f"API: {config['api']['host']}:{config['api']['port']}")
    print(f"Cache: {config['cache']['backend']} (TTL: {config['cache']['ttl_seconds']}s)")

    info("Config cascade example finished")


if __name__ == "__main__":
    main()
