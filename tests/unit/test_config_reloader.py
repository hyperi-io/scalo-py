#  Project:      scalo
#  File:         test_config_reloader.py
#  Purpose:      Tests for ConfigReloader -- config reload with polling and callbacks
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for ConfigReloader."""

import asyncio
import logging
import os
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from scalo.config.reloader import ConfigReloader, ReloaderConfig

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def reload_log(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    """Capture the reloader's records and keep them off pytest's live log.

    ``log_cli`` echoes every propagated record to the runner's output, which CI renders
    as an annotation. Records stop at the reloader logger, so only ``caplog`` sees them.
    """
    reloader_logger = logging.getLogger("scalo.config.reloader")
    monkeypatch.setattr(reloader_logger, "propagate", False)
    caplog.set_level(logging.WARNING, logger=reloader_logger.name)
    reloader_logger.addHandler(caplog.handler)
    yield caplog
    reloader_logger.removeHandler(caplog.handler)


def _reload_records(log: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [(record.levelname, record.getMessage()) for record in log.records]


class CallTracker:
    """Track callback invocations with the settings object passed."""

    def __init__(self) -> None:
        self.calls: list[object] = []

    def __call__(self, settings: object) -> None:
        self.calls.append(settings)

    @property
    def call_count(self) -> int:
        return len(self.calls)


# ---------------------------------------------------------------------------
# reload_now() -- callback behaviour
# ---------------------------------------------------------------------------


class TestReloadNowCallback:
    """reload_now() calls on_reload callback after successful reload."""

    def test_on_reload_called_on_success(self) -> None:
        tracker = CallTracker()
        reloader = ConfigReloader(on_reload=tracker)

        result = reloader.reload_now()

        assert result is True
        assert tracker.call_count == 1

    def test_on_reload_receives_settings_object(self) -> None:
        from scalo.config import settings

        tracker = CallTracker()
        reloader = ConfigReloader(on_reload=tracker)
        reloader.reload_now()

        assert tracker.calls[0] is settings

    def test_no_callback_still_succeeds(self) -> None:
        reloader = ConfigReloader()
        result = reloader.reload_now()
        assert result is True


# ---------------------------------------------------------------------------
# reload_now() -- validation function
# ---------------------------------------------------------------------------


class TestReloadNowValidation:
    """reload_now() respects validate_fn -- returns False on validation failure."""

    def test_validation_pass_triggers_callback(self) -> None:
        tracker = CallTracker()
        reloader = ConfigReloader(
            on_reload=tracker,
            validate_fn=lambda _s: True,
        )

        result = reloader.reload_now()

        assert result is True
        assert tracker.call_count == 1

    def test_validation_fail_blocks_callback(self, reload_log: pytest.LogCaptureFixture) -> None:
        tracker = CallTracker()
        reloader = ConfigReloader(
            on_reload=tracker,
            validate_fn=lambda _s: False,
        )

        result = reloader.reload_now()

        assert result is False
        assert tracker.call_count == 0
        assert _reload_records(reload_log) == [("WARNING", "Config reload validation failed")]

    def test_validation_fail_increments_error_counter(self, reload_log: pytest.LogCaptureFixture) -> None:
        reloader = ConfigReloader(validate_fn=lambda _s: False)
        reloader.reload_now()

        assert reloader.reload_count_error == 1
        assert reloader.reload_count_success == 0
        assert _reload_records(reload_log) == [("WARNING", "Config reload validation failed")]


# ---------------------------------------------------------------------------
# reload_now() -- exception handling
# ---------------------------------------------------------------------------


class TestReloadNowExceptions:
    """reload_now() handles exceptions gracefully without crashing."""

    def test_callback_exception_returns_false(self, reload_log: pytest.LogCaptureFixture) -> None:
        def bad_callback(_s: object) -> None:
            raise RuntimeError("callback exploded")

        reloader = ConfigReloader(on_reload=bad_callback)
        result = reloader.reload_now()

        assert result is False
        assert reloader.reload_count_error == 1
        assert _reload_records(reload_log) == [("ERROR", "Config reload failed")]

    def test_validate_exception_returns_false(self, reload_log: pytest.LogCaptureFixture) -> None:
        def bad_validate(_s: object) -> bool:
            raise ValueError("validation exploded")

        reloader = ConfigReloader(validate_fn=bad_validate)
        result = reloader.reload_now()

        assert result is False
        assert reloader.reload_count_error == 1
        assert _reload_records(reload_log) == [("ERROR", "Config reload failed")]


# ---------------------------------------------------------------------------
# Reload counters
# ---------------------------------------------------------------------------


class TestReloadCounters:
    """Reload counters track success and error counts."""

    def test_initial_counters_are_zero(self) -> None:
        reloader = ConfigReloader()
        assert reloader.reload_count_success == 0
        assert reloader.reload_count_error == 0

    def test_success_counter_increments(self) -> None:
        reloader = ConfigReloader()
        reloader.reload_now()
        reloader.reload_now()
        reloader.reload_now()

        assert reloader.reload_count_success == 3
        assert reloader.reload_count_error == 0

    def test_error_counter_increments(self, reload_log: pytest.LogCaptureFixture) -> None:
        reloader = ConfigReloader(validate_fn=lambda _s: False)
        reloader.reload_now()
        reloader.reload_now()

        assert reloader.reload_count_error == 2
        assert reloader.reload_count_success == 0
        assert _reload_records(reload_log) == [("WARNING", "Config reload validation failed")] * 2


# ---------------------------------------------------------------------------
# reload_now() -- a failed validation keeps the last good config
# ---------------------------------------------------------------------------


@pytest.fixture
def probe_setting(monkeypatch: pytest.MonkeyPatch):
    """An env var the adopted settings read as ``RELOAD_PROBE``, with the live settings restored afterwards."""
    from scalo.config import adopt_config, get_config, settings

    live = settings._wrapped
    monkeypatch.setenv("RL_RELOAD_PROBE", "good")
    adopt_config(get_config(env_prefix="RL", load_dotenv=False, merge_existing=False))
    yield monkeypatch
    settings._wrapped = live


class TestFailedValidationKeepsLastGood:
    """A reload that fails validation never reaches the live settings."""

    def test_rejected_values_are_not_applied(
        self, probe_setting: pytest.MonkeyPatch, reload_log: pytest.LogCaptureFixture
    ) -> None:
        from scalo.config import settings

        assert settings.get("RELOAD_PROBE") == "good"
        reloader = ConfigReloader(validate_fn=lambda s: s.get("RELOAD_PROBE") != "bad")

        probe_setting.setenv("RL_RELOAD_PROBE", "bad")
        assert reloader.reload_now() is False
        assert settings.get("RELOAD_PROBE") == "good"
        assert _reload_records(reload_log) == [("WARNING", "Config reload validation failed")]

        probe_setting.setenv("RL_RELOAD_PROBE", "better")
        assert reloader.reload_now() is True
        assert settings.get("RELOAD_PROBE") == "better"

    def test_validation_sees_the_new_values(self, probe_setting: pytest.MonkeyPatch) -> None:
        seen: list[object] = []

        def record(candidate: Any) -> bool:
            seen.append(candidate.get("RELOAD_PROBE"))
            return True

        probe_setting.setenv("RL_RELOAD_PROBE", "next")
        assert ConfigReloader(validate_fn=record).reload_now() is True
        assert seen == ["next"]

    def test_a_raising_validator_keeps_the_last_good(
        self, probe_setting: pytest.MonkeyPatch, reload_log: pytest.LogCaptureFixture
    ) -> None:
        from scalo.config import settings

        def explode(_s: object) -> bool:
            raise ValueError("validation exploded")

        probe_setting.setenv("RL_RELOAD_PROBE", "bad")
        assert ConfigReloader(validate_fn=explode).reload_now() is False
        assert settings.get("RELOAD_PROBE") == "good"
        assert _reload_records(reload_log) == [("ERROR", "Config reload failed")]

    def test_mixed_success_and_error(self, reload_log: pytest.LogCaptureFixture) -> None:
        call_count = 0

        def alternating_validate(_s: object) -> bool:
            nonlocal call_count
            call_count += 1
            return call_count % 2 == 1

        reloader = ConfigReloader(validate_fn=alternating_validate)
        reloader.reload_now()  # pass (call 1)
        reloader.reload_now()  # fail (call 2)
        reloader.reload_now()  # pass (call 3)

        assert reloader.reload_count_success == 2
        assert reloader.reload_count_error == 1
        assert _reload_records(reload_log) == [("WARNING", "Config reload validation failed")]


# ---------------------------------------------------------------------------
# start() / stop() -- async lifecycle
# ---------------------------------------------------------------------------


POLL = 0.02


def _bump_mtime(path: Path, seconds: float = 10.0) -> None:
    """Move ``path``'s mtime by ``seconds``, back when negative, whatever the filesystem's timestamp resolution."""
    mtime = path.stat().st_mtime + seconds
    os.utime(path, (mtime, mtime))


def _replace_with_older(path: Path) -> None:
    """Swap in a new file for ``path`` with an mtime older than the one it replaces, as a rollback does."""
    older = path.stat().st_mtime - 60
    staged = path.with_name(f"{path.name}.staged")
    staged.write_text("a: 0\n", encoding="utf-8")
    os.utime(staged, (older, older))
    os.replace(staged, path)


def _project(volume: Path, generation: str, files: dict[str, str], mtime: float | None = None) -> None:
    """Publish ``files`` into ``volume`` as the kubelet updates a projected ConfigMap.

    Each file is a symlink through ``..data``. A new generation is written to its
    own directory, then ``..data`` is renamed over to point at it in one step.
    """
    (volume / generation).mkdir()
    for name, text in files.items():
        written = volume / generation / name
        written.write_text(text, encoding="utf-8")
        if mtime is not None:
            os.utime(written, (mtime, mtime))
        if not (volume / name).is_symlink():
            (volume / name).symlink_to(Path("..data") / name)
    (volume / "..data_tmp").symlink_to(generation)
    os.replace(volume / "..data_tmp", volume / "..data")


def _retire(volume: Path, generation: str) -> None:
    """Remove a generation the kubelet has swapped out."""
    for written in (volume / generation).iterdir():
        written.unlink()
    (volume / generation).rmdir()


async def _until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait for ``predicate`` to hold, failing the test after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(POLL)


@pytest.fixture
def watched(tmp_path: Path) -> Path:
    path = tmp_path / "app.yaml"
    path.write_text("a: 1\n", encoding="utf-8")
    return path


class TestFileWatch:
    """A poll reloads when a watched file appears, vanishes, is replaced or has its mtime moved."""

    @pytest.mark.parametrize("exists", [pytest.param(True, id="present"), pytest.param(False, id="never-there")])
    async def test_unchanged_files_never_reload(self, watched: Path, exists: bool) -> None:
        if not exists:
            watched.unlink()
        tracker = CallTracker()
        reloader = ConfigReloader(ReloaderConfig(poll_interval=POLL, config_paths=[watched]), on_reload=tracker)

        await reloader.start()
        await asyncio.sleep(POLL * 15)
        await reloader.stop()

        assert tracker.call_count == 0
        assert reloader.reload_count_success == 0

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(lambda p: _bump_mtime(p), id="mtime-forward"),
            pytest.param(lambda p: _bump_mtime(p, -10.0), id="mtime-back"),
            pytest.param(lambda p: p.write_text("a: 2\n", encoding="utf-8") or _bump_mtime(p), id="rewritten"),
            pytest.param(_replace_with_older, id="replaced-by-an-older-file"),
            pytest.param(lambda p: p.unlink(), id="vanishes"),
        ],
    )
    async def test_a_changed_file_reloads_once(self, watched: Path, change: Callable[[Path], None]) -> None:
        tracker = CallTracker()
        reloader = ConfigReloader(
            ReloaderConfig(poll_interval=POLL, config_paths=[watched], debounce=0.0), on_reload=tracker
        )

        await reloader.start()
        change(watched)
        await _until(lambda: tracker.call_count == 1)
        await asyncio.sleep(POLL * 10)
        await reloader.stop()

        assert tracker.call_count == 1
        assert reloader.reload_count_success == 1

    async def test_a_projected_configmap_rotation_reloads_the_new_content(self, tmp_path: Path) -> None:
        """A ``..data`` swap to a generation whose file is older than the last one still reloads it."""
        from scalo.config import adopt_config, get_config, settings

        volume = tmp_path / "config"
        volume.mkdir()
        _project(volume, "..2026_12_01_a", {"settings.yaml": "rotation_probe: first\n"})
        first = (volume / "..2026_12_01_a" / "settings.yaml").stat().st_mtime
        live = settings._wrapped
        try:
            adopt_config(get_config(additional_files=[str(volume / "settings.yaml")], merge_existing=False))
            reloader = ConfigReloader(ReloaderConfig(poll_interval=POLL, debounce=0.0, enable_sighup=False))
            await reloader.start()
            _project(volume, "..2026_12_01_b", {"settings.yaml": "rotation_probe: second\n"}, mtime=first - 60)
            _retire(volume, "..2026_12_01_a")
            await _until(lambda: settings.get("rotation_probe") == "second")
            await reloader.stop()
        finally:
            settings._wrapped = live

    async def test_a_file_that_appears_reloads(self, tmp_path: Path) -> None:
        missing = tmp_path / "settings.yaml"
        tracker = CallTracker()
        reloader = ConfigReloader(
            ReloaderConfig(poll_interval=POLL, config_paths=[missing], debounce=0.0), on_reload=tracker
        )

        await reloader.start()
        missing.write_text("a: 1\n", encoding="utf-8")
        await _until(lambda: tracker.call_count == 1)
        await reloader.stop()

    async def test_reloads_inside_the_debounce_window_wait_for_it(self, watched: Path) -> None:
        stamps: list[float] = []
        debounce = 0.3
        reloader = ConfigReloader(
            ReloaderConfig(poll_interval=POLL, config_paths=[watched], debounce=debounce),
            on_reload=lambda _s: stamps.append(time.monotonic()),
        )

        await reloader.start()
        _bump_mtime(watched)
        await _until(lambda: len(stamps) == 1)
        _bump_mtime(watched)
        await _until(lambda: len(stamps) == 2)
        await reloader.stop()

        assert stamps[1] - stamps[0] >= debounce

    async def test_default_watches_the_files_the_live_settings_loaded(self, watched: Path) -> None:
        from scalo.config import adopt_config, get_config, settings
        from scalo.config.reloader import _watch_paths

        live = settings._wrapped
        try:
            adopt_config(get_config(additional_files=[str(watched)], merge_existing=False))
            assert _watch_paths(None) == [watched]
        finally:
            settings._wrapped = live

    async def test_a_failed_reload_is_retried_without_another_change(
        self, watched: Path, reload_log: pytest.LogCaptureFixture
    ) -> None:
        verdicts = iter([False])
        tracker = CallTracker()
        reloader = ConfigReloader(
            ReloaderConfig(poll_interval=POLL, config_paths=[watched], debounce=0.0),
            on_reload=tracker,
            validate_fn=lambda _s: next(verdicts, True),
        )

        await reloader.start()
        _bump_mtime(watched)
        await _until(lambda: reloader.reload_count_success == 1)
        await asyncio.sleep(POLL * 10)
        await reloader.stop()

        assert (reloader.reload_count_error, reloader.reload_count_success, tracker.call_count) == (1, 1, 1)
        assert _reload_records(reload_log) == [("WARNING", "Config reload validation failed")]

    async def test_retries_of_a_failing_reload_back_off(
        self, watched: Path, reload_log: pytest.LogCaptureFixture
    ) -> None:
        reloader = ConfigReloader(
            ReloaderConfig(poll_interval=POLL, config_paths=[watched], debounce=0.0), validate_fn=lambda _s: False
        )

        await reloader.start()
        _bump_mtime(watched)
        await _until(lambda: reloader.reload_count_error >= 2)
        await asyncio.sleep(POLL * 25)
        await reloader.stop()

        # A retry every poll would fail 25 more times. Doubling from 4 polls allows at most 3.
        assert 2 <= reloader.reload_count_error <= 6
        assert reloader.reload_count_success == 0

    @pytest.mark.parametrize(
        ("poll_interval", "failures", "expected"),
        [
            pytest.param(5.0, 1, 10.0, id="first-failure-doubles"),
            pytest.param(5.0, 3, 40.0, id="third-failure"),
            pytest.param(5.0, 4, 60.0, id="capped-at-a-minute"),
            pytest.param(5.0, 10_000, 60.0, id="long-run-of-failures"),
            pytest.param(120.0, 1, 120.0, id="never-shorter-than-a-long-poll"),
        ],
    )
    def test_the_retry_delay(self, poll_interval: float, failures: int, expected: float) -> None:
        from scalo.config.reloader import _retry_delay

        assert _retry_delay(poll_interval, failures) == expected

    async def test_periodic_interval_reloads_without_a_change(self, watched: Path) -> None:
        tracker = CallTracker()
        reloader = ConfigReloader(
            ReloaderConfig(poll_interval=0.0, config_paths=[watched], periodic_interval=POLL, debounce=0.0),
            on_reload=tracker,
        )

        await reloader.start()
        await _until(lambda: tracker.call_count >= 2)
        await reloader.stop()


class TestAsyncLifecycle:
    """start() and stop() manage the reload loops."""

    async def test_stop_is_idempotent(self, watched: Path) -> None:
        config = ReloaderConfig(poll_interval=0.05, config_paths=[watched])
        reloader = ConfigReloader(config=config)

        await reloader.start()
        await asyncio.sleep(0.1)
        await reloader.stop()
        # Second stop should not raise
        await reloader.stop()

    @pytest.mark.parametrize("poll_interval", [0.0, -1.0])
    async def test_non_positive_poll_interval_disables_polling(self, watched: Path, poll_interval: float) -> None:
        tracker = CallTracker()
        config = ReloaderConfig(poll_interval=poll_interval, config_paths=[watched], debounce=0.0)
        reloader = ConfigReloader(config=config, on_reload=tracker)

        await reloader.start()
        _bump_mtime(watched)
        await asyncio.sleep(0.1)
        await reloader.stop()

        assert tracker.call_count == 0


# ---------------------------------------------------------------------------
# SIGHUP registration
# ---------------------------------------------------------------------------


class TestSighupRegistration:
    """SIGHUP registration doesn't crash on platforms without SIGHUP."""

    def test_sighup_registration_no_crash(self) -> None:
        config = ReloaderConfig(enable_sighup=True)
        reloader = ConfigReloader(config=config)

        # _register_sighup should not raise on any platform
        reloader._register_sighup()

    def test_sighup_disabled_skips_registration(self) -> None:
        config = ReloaderConfig(enable_sighup=False)
        reloader = ConfigReloader(config=config)

        # Should be a no-op
        reloader._register_sighup()

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIGHUP not available on Windows",
    )
    def test_sighup_triggers_reload(self) -> None:
        tracker = CallTracker()
        config = ReloaderConfig(enable_sighup=True)
        reloader = ConfigReloader(config=config, on_reload=tracker)
        reloader._register_sighup()

        # Send SIGHUP to ourselves
        import os

        os.kill(os.getpid(), signal.SIGHUP)

        assert tracker.call_count == 1
        assert reloader.reload_count_success == 1


# ---------------------------------------------------------------------------
# ReloaderConfig defaults
# ---------------------------------------------------------------------------


class TestReloaderConfig:
    """ReloaderConfig has sensible defaults."""

    def test_defaults(self) -> None:
        """The defaults are scalo-rs's: 5 s file poll, no periodic reload, 500 ms debounce."""
        config = ReloaderConfig()
        assert config.poll_interval == 5.0
        assert config.enable_sighup is True
        assert config.config_paths is None
        assert config.periodic_interval == 0.0
        assert config.debounce == 0.5

    def test_custom_values(self) -> None:
        config = ReloaderConfig(poll_interval=10.0, enable_sighup=False)
        assert config.poll_interval == 10.0
        assert config.enable_sighup is False
