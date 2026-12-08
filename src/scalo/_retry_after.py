# Project:   scalo
# File:      _retry_after.py
# Purpose:   Read a Retry-After header as seconds, for every scalo HTTP client
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Read a ``Retry-After`` value, delay-seconds or an HTTP date (RFC 9110 10.2.3), as seconds to wait."""

import email.utils
from datetime import UTC, datetime


def retry_after_seconds(value: str) -> float | None:
    """Return the wait ``value`` asks for in seconds, 0 for a past date, or None when it is neither form."""
    value = value.strip()
    # RFC 9110 delay-seconds is ASCII digits, and isdigit() alone also passes superscripts and other scripts.
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    # RFC 9110 dates are GMT, and a date with no zone, or "-0000", parses naive.
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())
