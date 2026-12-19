# Project:   scalo
# File:      tests/unit/test_secrets_mint.py
# Purpose:   mint_value and the pending-deletion retry
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Minted values and the retry that waits out a forced delete."""

import pytest

from scalo.secrets import (
    KEY_LENGTH,
    MINT_ALPHABET,
    SecretPendingDeletionError,
    mint_value,
    wait_out_pending_deletion,
    wait_out_pending_deletion_async,
)


@pytest.mark.parametrize("length", [16, 32, KEY_LENGTH])
def test_a_minted_value_has_its_length_and_only_letters_and_digits(length):
    values = {mint_value(length) for _ in range(50)}
    assert len(values) == 50
    assert all(len(value) == length and set(value) <= set(MINT_ALPHABET) for value in values)


@pytest.mark.parametrize("length", [0, 15, -1])
def test_a_short_value_is_refused(length):
    with pytest.raises(ValueError, match="at least 16"):
        mint_value(length)


def _held_for(attempts: int):
    calls = {"n": 0}

    def write() -> str:
        calls["n"] += 1
        if calls["n"] <= attempts:
            raise SecretPendingDeletionError("aws", "create", "app/db")
        return "created"

    return write, calls


@pytest.mark.parametrize(("held", "ok"), [(0, True), (2, True), (3, True), (4, False)])
def test_a_write_is_retried_while_the_name_is_held(held, ok):
    write, calls = _held_for(held)
    slept: list[float] = []
    if ok:
        assert wait_out_pending_deletion(write, waits=(1, 2, 3), sleep=slept.append) == "created"
    else:
        with pytest.raises(SecretPendingDeletionError):
            wait_out_pending_deletion(write, waits=(1, 2, 3), sleep=slept.append)
    assert calls["n"] == min(held, 3) + 1
    assert slept == [1, 2, 3][: min(held, 3)]


async def test_the_async_retry_matches(monkeypatch):
    write_sync, calls = _held_for(2)

    async def write() -> str:
        return write_sync()

    assert await wait_out_pending_deletion_async(write, waits=(0, 0, 0)) == "created"
    assert calls["n"] == 3


def test_another_error_is_not_retried():
    def write() -> str:
        raise PermissionError("denied")

    slept: list[float] = []
    with pytest.raises(PermissionError):
        wait_out_pending_deletion(write, waits=(1,), sleep=slept.append)
    assert slept == []
