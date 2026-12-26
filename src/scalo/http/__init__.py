# Project:   scalo
# File:      http/__init__.py
# Purpose:   HTTP client module with retries, timeouts, and observability
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""scalo HTTP Client Module - Production HTTP with Retries and Observability.

Provides HTTP clients with automatic retries (via Stamina), default timeouts,
structured logging, and Prometheus metrics integration.

Quick Start:
    >>> from scalo.http import HttpClient, AsyncHttpClient
    >>>
    >>> # Sync client
    >>> client = HttpClient(base_url="https://api.example.com")
    >>> response = client.get("/users/123")
    >>>
    >>> # Async client
    >>> async with AsyncHttpClient() as client:
    ...     response = await client.get("https://api.example.com/users")

Features:
    - Default 30s timeout (solves B113 bandit warnings)
    - Automatic retries with exponential backoff (via Stamina)
    - Prometheus metrics auto-detected
    - structlog integration auto-detected
    - Testing mode: stamina.set_testing(attempts=1)

Configuration:
    - timeout: Request timeout in seconds (default: 30.0)
    - retries: Number of retry attempts (default: 3)
    - base_url: Optional base URL for all requests
    - max_response_bytes: Largest decoded body to read (default: 100 MiB)

Dependencies:
    - httpx2>=2.18
    - stamina>=25.1
"""

from scalo._http_reply import ResponseTooLargeError

from .client import AsyncHttpClient, HttpClient, new_idempotency_key
from .origins import OriginError

__all__ = [
    "AsyncHttpClient",
    "HttpClient",
    "OriginError",
    "ResponseTooLargeError",
    "new_idempotency_key",
]
