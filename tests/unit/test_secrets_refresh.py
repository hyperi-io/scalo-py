#  Project:   scalo
#  File:      tests/unit/test_secrets_refresh.py
#  Purpose:   Background refresh re-fetches cached secrets, fresh entries included
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Background refresh re-fetches cached secrets from their provider, fresh entries included."""

import asyncio
from pathlib import Path

import pytest

from scalo.secrets.manager import SecretsManager
from scalo.secrets.providers.file import FileProvider
from scalo.secrets.types import CacheConfig, RotationEvent, SecretValue


def _manager(tmp_path: Path) -> SecretsManager:
    return SecretsManager(
        providers={"file": FileProvider()},
        cache_config=CacheConfig(directory=str(tmp_path / "cache"), ttl_secs=3600),
    )


async def test_refresh_replaces_a_fresh_cached_value(tmp_path):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_bytes(b"v1")
    manager = _manager(tmp_path)
    assert manager.get_sync(str(secret_file)).data == b"v1"
    secret_file.write_bytes(b"v2-rotated")

    await manager._refresh_all()

    assert manager.get_sync(str(secret_file)).data == b"v2-rotated"


async def test_refresh_reports_a_rotation_it_finds(tmp_path):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_bytes(b"v1")
    events: list[RotationEvent] = []
    manager = _manager(tmp_path)
    manager.on_rotation(events.append)
    first = manager.get_sync(str(secret_file))
    secret_file.write_bytes(b"v2-rotated")

    await manager._refresh_all()

    assert [(e.old_version, e.new_version is not None) for e in events] == [(first.version, True)]
    assert events[0].new_version != first.version


async def test_refresh_reports_nothing_when_nothing_changed(tmp_path):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_bytes(b"v1")
    events: list[RotationEvent] = []
    manager = _manager(tmp_path)
    manager.on_rotation(events.append)
    manager.get_sync(str(secret_file))

    await manager._refresh_all()

    assert events == []


class _Counting(FileProvider):
    """The file provider, counting its reads."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        self.reads += 1
        return await super().get_async(path, key)


@pytest.mark.parametrize(("interval", "refreshes"), [(0, False), (60, False), (float("inf"), False), (0.01, True)])
async def test_the_refresh_task_reads_on_its_interval_until_stopped(tmp_path, interval, refreshes):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_bytes(b"v1")
    provider = _Counting()
    config = CacheConfig(
        directory=str(tmp_path / "cache"), ttl_secs=3600, refresh_interval_secs=interval, refresh_jitter_secs=0
    )
    manager = SecretsManager(providers={"file": provider}, cache_config=config)
    await manager.get(str(secret_file))
    await manager.start_refresh()
    task = manager._refresh_task
    assert (task is None) is (interval == 0)
    try:
        async with asyncio.timeout(10):
            while refreshes and provider.reads < 4:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert (provider.reads == 1) is not refreshes
        assert task is None or not task.done()
    finally:
        await manager.stop_refresh()
    assert manager._refresh_task is None
    assert task is None or task.done()
