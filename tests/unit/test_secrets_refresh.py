#  Project:   scalo
#  File:      tests/unit/test_secrets_refresh.py
#  Purpose:   Background refresh re-fetches cached secrets, fresh entries included
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Background refresh re-fetches cached secrets from their provider, fresh entries included."""

import asyncio
import threading
from pathlib import Path

import pytest

from scalo.concurrency import run_blocking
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


class _Held(FileProvider):
    """The file provider, whose reads wait once ``hold`` is set, holding a thread when ``worker``."""

    def __init__(self, *, worker: bool = False, fault: BaseException | None = None) -> None:
        super().__init__()
        self.worker = worker
        self.fault = fault
        self.hold = False
        self.answer = asyncio.Event()
        self.release = threading.Event()
        self.reading = asyncio.Event()
        self.reads = self.cancels = self.closes = 0

    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        self.reads += 1
        if self.hold:
            self.reading.set()
            try:
                if self.worker:
                    await run_blocking(self.release.wait, 30)
                await self.answer.wait()
            except asyncio.CancelledError:
                self.cancels += 1
                if self.fault is not None:
                    raise self.fault from None
                # Cleanup that a second cancel would cut short.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                raise
        return self.get_sync(path, key)

    async def close(self) -> None:
        self.closes += 1


async def _refreshing(tmp_path: Path, provider: _Held) -> tuple[SecretsManager, asyncio.Task]:
    """A manager whose refresh is waiting on the first of two reads, and its task."""
    config = CacheConfig(directory=str(tmp_path / "cache"), refresh_interval_secs=0.01, refresh_jitter_secs=0)
    manager = SecretsManager(providers={"file": provider}, cache_config=config)
    for name in ("one", "two"):
        (tmp_path / name).write_bytes(b"v1")
        await manager.get(str(tmp_path / name))
    provider.hold, provider.reads = True, 0
    await manager.start_refresh()
    assert manager._refresh_task is not None
    async with asyncio.timeout(10):
        await provider.reading.wait()
    return manager, manager._refresh_task


@pytest.mark.parametrize("worker", [False, True], ids=["async-read", "read-on-a-thread"])
async def test_closing_gives_up_on_a_refresh_the_provider_never_ends(tmp_path, monkeypatch, caplog, worker):
    monkeypatch.setattr("scalo.secrets.manager._REFRESH_STOP_SECS", 0.5)
    caplog.set_level("INFO", logger="scalo.secrets.manager")
    provider = _Held(worker=worker)
    manager, task = await _refreshing(tmp_path, provider)
    caplog.clear()
    try:
        async with asyncio.timeout(10):
            first = asyncio.create_task(manager.stop_refresh())
            await asyncio.sleep(0)
            await asyncio.gather(manager.close(), manager.close())
        assert task.cancelling() == 1, "three callers cancel it once"
        ended = [r.levelname for r in caplog.records if r.message.startswith("Background refresh")]
        assert ended == (["WARNING"] if worker else ["INFO"])
        assert task.cancelled() is not worker
        await first
    finally:
        provider.release.set()
        async with asyncio.timeout(10):
            await asyncio.wait([task])
    assert provider.reads == 1


async def test_a_read_that_ends_in_time_is_kept_and_no_other_starts(tmp_path):
    provider = _Held()
    manager, task = await _refreshing(tmp_path, provider)
    (tmp_path / "one").write_bytes(b"v2")
    closing = asyncio.create_task(manager.close())
    async with asyncio.timeout(10):
        while manager._refresh_stopper is None:
            await asyncio.sleep(0)
    provider.answer.set()
    async with asyncio.timeout(5):
        await closing
    assert (provider.reads, provider.cancels, task.cancelled()) == (1, 0, False)
    (tmp_path / "one").unlink()
    assert manager.get_sync(str(tmp_path / "one")).data == b"v2"


async def test_a_caller_that_stops_waiting_leaves_the_refresh_ending(tmp_path, monkeypatch):
    """A refresh started meanwhile runs, and is stopped on its own."""
    monkeypatch.setattr("scalo.secrets.manager._REFRESH_STOP_SECS", 0.5)
    provider = _Held()
    manager, task = await _refreshing(tmp_path, provider)
    closing = asyncio.create_task(manager.close())
    async with asyncio.timeout(10):
        while manager._refresh_stopper is None:
            await asyncio.sleep(0)
    stopper = manager._refresh_stopper
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    await manager.start_refresh()
    later = manager._refresh_task
    assert later not in (None, task)
    async with asyncio.timeout(10):
        await asyncio.wait([stopper])
        assert task.cancelled()
        assert not later.done()
        provider.answer.set()
        await manager.stop_refresh()
    assert later.done()


@pytest.mark.parametrize("eager", [False, True])
def test_a_refresh_starts_again_after_each_stop(tmp_path, eager):
    """A loop that ends, or starts tasks at once, may leave the task that stops a refresh finished or never begun."""

    async def run(*, cut_short: bool) -> bool:
        if eager:
            asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        provider.hold = False
        await manager.start_refresh()
        task = manager._refresh_task
        assert task is not None
        began = provider.reads
        async with asyncio.timeout(10):
            while provider.reads < began + 2:
                await asyncio.sleep(0.001)
        stopping = asyncio.create_task(manager.stop_refresh())
        if not cut_short:
            await stopping
        return True

    (tmp_path / "one").write_bytes(b"v1")
    provider = _Held()
    config = CacheConfig(directory=str(tmp_path / "cache"), refresh_interval_secs=0.001, refresh_jitter_secs=0)
    manager = SecretsManager(providers={"file": provider}, cache_config=config)
    manager.get_sync(str(tmp_path / "one"))
    for cut_short in (True, False, False):
        assert asyncio.run(run(cut_short=cut_short))
        asyncio.run(manager.close())


async def test_a_read_past_its_own_timeout_is_still_cancelled(tmp_path, monkeypatch):
    """``asyncio.timeout`` cancels the task as well, so a task being cancelled may not be ending."""
    monkeypatch.setattr("scalo.secrets.manager._REFRESH_STOP_SECS", 0.5)

    class Unwinding(_Held):
        async def get_async(self, path: str, key: str | None = None) -> SecretValue:
            if not self.hold:
                return await super().get_async(path, key)
            async with asyncio.timeout(0):
                try:
                    await asyncio.sleep(10)
                finally:
                    self.reading.set()
                    await self.answer.wait()
            raise AssertionError("the timeout never ended the read")

    provider = Unwinding()
    manager, task = await _refreshing(tmp_path, provider)
    async with asyncio.timeout(10):
        await manager.close()
    assert task.cancelled()


class _FatalError(BaseException):
    """What no handler for ``Exception`` catches."""


async def test_what_the_refresh_raised_reaches_the_caller_that_stops_it(tmp_path, monkeypatch):
    monkeypatch.setattr("scalo.secrets.manager._REFRESH_STOP_SECS", 0.5)
    provider = _Held(fault=_FatalError("made-up fault"))
    manager, _task = await _refreshing(tmp_path, provider)
    with pytest.raises(_FatalError, match="made-up fault"):
        async with asyncio.timeout(10):
            await manager.close()
    assert manager._refresh_task is None
    assert provider.closes == 1, "the provider is closed whatever the refresh raised"


def test_a_refresh_that_ended_on_a_closed_loop_still_reports_its_fault(tmp_path):
    async def run() -> SecretsManager:
        provider = _Held(fault=_FatalError("made-up fault"))
        manager, task = await _refreshing(tmp_path, provider)
        task.cancel()
        await asyncio.wait([task])
        return manager

    manager = asyncio.run(run())
    with pytest.raises(_FatalError, match="made-up fault"):
        asyncio.run(manager.close())
