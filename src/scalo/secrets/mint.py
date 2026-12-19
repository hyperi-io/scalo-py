# Project:   scalo
# File:      secrets/mint.py
# Purpose:   Mint a secret value, and retry a write while AWS finishes a forced delete
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Mint a value for a secret, and recreate a secret whose name a forced delete still holds.

AWS Secrets Manager finishes a forced delete in the background, so a create on that name
fails for a few seconds with :class:`SecretPendingDeletionError`. A delete with a recovery
window holds the name for days, which no wait outlasts.
"""

import asyncio
import secrets
import string
import time
from collections.abc import Awaitable, Callable, Iterable

from scalo.secrets.exceptions import SecretPendingDeletionError

__all__ = [
    "FORCED_DELETE_WAITS",
    "KEY_LENGTH",
    "MINT_ALPHABET",
    "PASSWORD_LENGTH",
    "mint_value",
    "wait_out_pending_deletion",
    "wait_out_pending_deletion_async",
]

MINT_ALPHABET = string.ascii_letters + string.digits
"""Letters and digits only: shells, .env files and URL-form DSNs rewrite ``$``, ``-`` and ``_``."""

PASSWORD_LENGTH = 32
"""Characters in a minted password, about 190 bits."""

KEY_LENGTH = 64
"""Characters in a minted signing key, about 380 bits."""

FORCED_DELETE_WAITS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0)
"""Seconds between retries while a forced delete finishes, 30 in all."""


def mint_value(length: int = PASSWORD_LENGTH) -> str:
    """Return a random string of letters and digits from the ``secrets`` module.

    Args:
        length: ``PASSWORD_LENGTH`` for a password, ``KEY_LENGTH`` for a signing key.

    Raises:
        ValueError: ``length`` is below 16.
    """
    if length < 16:
        raise ValueError(f"a minted value needs at least 16 characters, not {length}")
    return "".join(secrets.choice(MINT_ALPHABET) for _ in range(length))


def wait_out_pending_deletion[T](
    write: Callable[[], T], *, waits: Iterable[float] = FORCED_DELETE_WAITS, sleep: Callable[[float], None] = time.sleep
) -> T:
    """Return ``write()``, retrying after each of ``waits`` while the name is pending deletion.

    Raises:
        SecretPendingDeletionError: The name is still held once ``waits`` is spent.
    """
    for wait in waits:
        try:
            return write()
        except SecretPendingDeletionError:
            sleep(wait)
    return write()


async def wait_out_pending_deletion_async[T](
    write: Callable[[], Awaitable[T]], *, waits: Iterable[float] = FORCED_DELETE_WAITS
) -> T:
    """Return ``await write()``, retrying after each of ``waits`` while the name is pending deletion.

    Raises:
        SecretPendingDeletionError: The name is still held once ``waits`` is spent.
    """
    for wait in waits:
        try:
            return await write()
        except SecretPendingDeletionError:
            await asyncio.sleep(wait)
    return await write()
