#  Project:      scalo
#  File:         reloader.py
#  Purpose:      Config reload wrapper with file watching, callbacks, and SIGHUP handling
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Config Reloader -- wraps Dynaconf reload with file watching and callbacks.

Mirrors scalo-rs's ConfigReloader and ConfigWatch. Provides:
- File polling: reload when a watched config file appears, vanishes, is
  replaced or has its mtime moved, retried with backoff until a reload succeeds
- An optional periodic reload (off by default)
- A debounce window between reloads (500 ms by default)
- on_reload callback after successful reload
- Optional validation of the reloaded config before it replaces the live one
- SIGHUP handler for immediate reload trigger (Unix only)
- Reload counters (success/error) for metrics integration
"""

import asyncio
import logging
import os
import signal
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# The longest a failed reload waits for its retry, in seconds, unless one poll is longer.
_RETRY_CEILING = 60.0
# Caps the exponent, so a long run of failures cannot overflow a float.
_RETRY_DOUBLINGS = 32


@dataclass(slots=True)
class ReloaderConfig:
    """Configuration for the ConfigReloader.

    Attributes:
        poll_interval: Seconds between looks at the watched files. 0 or
            negative turns the file poll off.
        enable_sighup: Register SIGHUP handler for immediate reload (Unix only).
        config_paths: Files to watch. None watches the files the live settings
            were loaded from.
        periodic_interval: Seconds between unconditional reloads. 0 or negative,
            the default, turns it off.
        debounce: Minimum seconds between two reloads. A trigger inside the
            window reloads once the window ends.
    """

    poll_interval: float = 5.0
    enable_sighup: bool = True
    config_paths: Sequence[str | Path] | None = None
    periodic_interval: float = 0.0
    debounce: float = 0.5


class ConfigReloader:
    """Watch for config changes and call callbacks on reload.

    Wraps Dynaconf's settings.reload() with file watching, validation and
    callback support. A poll that finds every watched file as the last good
    reload saw it reloads nothing, so ``on_reload`` and ``reload_count_success``
    move only on a real reload. Tracks success/error counts for metrics integration.
    """

    def __init__(
        self,
        config: ReloaderConfig | None = None,
        on_reload: Callable[[Any], None] | None = None,
        validate_fn: Callable[[Any], bool] | None = None,
    ) -> None:
        self._config = config or ReloaderConfig()
        self._on_reload = on_reload
        self._validate_fn = validate_fn
        self._running = False
        self._tasks: list[asyncio.Task[None]] = []
        self._reload_count_success = 0
        self._reload_count_error = 0
        self._prev_sighup: Any = None
        self._paths: list[Path] = []
        self._stamps: dict[Path, _FileStamp | None] = {}
        self._last_reload = float("-inf")

    async def start(self) -> None:
        """Start the reloader: SIGHUP handler, file poll and periodic reload.

        Each trigger is independent -- "reload on SIGHUP, never poll" is a
        documented configuration, so the handler is registered before the
        interval checks. The watched files are stamped here, so only a change
        after ``start`` triggers a reload.
        """
        if self._config.enable_sighup:
            self._register_sighup()
        self._running = True
        if self._config.poll_interval > 0:
            self._paths = _watch_paths(self._config.config_paths)
            if self._paths:
                self._stamps = await asyncio.to_thread(_read_stamps, self._paths)
                self._tasks.append(asyncio.create_task(self._poll_loop()))
            else:
                logger.debug("Config reloader has no config file to watch")
        if self._config.periodic_interval > 0:
            self._tasks.append(asyncio.create_task(self._periodic_loop()))

    async def stop(self) -> None:
        """Stop the reload loops and release the SIGHUP handler."""
        self._running = False
        self._restore_sighup()
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass

    def reload_now(self) -> bool:
        """Trigger an immediate reload. Returns True on success.

        The cascade is reloaded into a copy, and ``validate_fn`` judges the copy. Only a
        copy that loads and validates replaces the live settings, so a failed reload
        leaves the last good config in place.
        """
        from scalo.config import settings

        try:
            candidate = settings.dynaconf_clone()
            candidate.reload()

            if self._validate_fn is not None and not self._validate_fn(candidate):
                self._reload_count_error += 1
                logger.warning("Config reload validation failed")
                return False

            # Swap the wrapped object so every holder of the shared settings sees the new config at once.
            settings._wrapped = candidate

            if self._on_reload is not None:
                self._on_reload(settings)

            self._reload_count_success += 1
            return True
        except Exception:
            self._reload_count_error += 1
            logger.exception("Config reload failed")
            return False
        finally:
            self._last_reload = time.monotonic()

    @property
    def reload_count_success(self) -> int:
        """Number of successful reloads."""
        return self._reload_count_success

    @property
    def reload_count_error(self) -> int:
        """Number of failed reloads."""
        return self._reload_count_error

    async def _poll_loop(self) -> None:
        """Reload while a watched file differs from what the last good reload saw.

        A failed reload leaves the change pending. The poll tries it again once
        the backoff ends, or at once when the files change again.
        """
        failures = 0
        retry_at = 0.0
        tried: dict[Path, _FileStamp | None] | None = None
        while self._running:
            await asyncio.sleep(self._config.poll_interval)
            current = await asyncio.to_thread(_read_stamps, self._paths)
            changed = [path for path in self._paths if current[path] != self._stamps.get(path)]
            if not changed or not self._running:
                continue
            if current == tried and time.monotonic() < retry_at:
                continue
            logger.info("Config file changed, reloading: %s", ", ".join(str(path) for path in changed))
            if await self._reload_debounced():
                self._stamps = current
                failures = 0
                tried = None
            else:
                failures += 1
                tried = current
                retry_at = time.monotonic() + _retry_delay(self._config.poll_interval, failures)

    async def _periodic_loop(self) -> None:
        """Reload every ``periodic_interval`` seconds whether or not anything changed."""
        while self._running:
            await asyncio.sleep(self._config.periodic_interval)
            if self._running:
                logger.info("Periodic config reload triggered")
                await self._reload_debounced()

    async def _reload_debounced(self) -> bool:
        """Reload once the debounce window since the last reload has ended. Returns True on success."""
        while (wait := self._last_reload + self._config.debounce - time.monotonic()) > 0:
            await asyncio.sleep(wait)
        return self._running and self.reload_now()

    def _register_sighup(self) -> None:
        """Register SIGHUP handler for manual reload trigger.

        No-op if enable_sighup is False or SIGHUP is unavailable (Windows).
        Keeps the previous handler so :meth:`stop` can put it back.
        """
        if not self._config.enable_sighup:
            return
        try:
            self._prev_sighup = signal.getsignal(signal.SIGHUP)
            signal.signal(signal.SIGHUP, lambda *_: self.reload_now())
        except OSError, AttributeError, ValueError:
            # SIGHUP unavailable (Windows), or not on the main thread.
            self._prev_sighup = None

    def _restore_sighup(self) -> None:
        """Put the previous SIGHUP handler back.

        Without this the handler outlives the reloader: a signal arriving
        after ``stop()`` still calls ``reload_now()`` on an object the
        caller believes is torn down. That was survivable while the handler
        was only installed alongside polling; it is not now that
        SIGHUP-only (``poll_interval <= 0``) is a supported configuration.
        """
        prev, self._prev_sighup = self._prev_sighup, None
        if prev is None:
            return
        try:
            signal.signal(signal.SIGHUP, prev)
        except OSError, AttributeError, ValueError:
            pass


def _watch_paths(configured: Sequence[str | Path] | None) -> list[Path]:
    """Return the files to watch: ``configured``, else the files the live settings name."""
    if configured is None:
        from scalo.config import settings

        configured = settings.settings_module or []
        if isinstance(configured, str):
            configured = [configured]
    return [Path(path) for path in configured]


@dataclass(frozen=True, slots=True)
class _FileStamp:
    """What the poll compares to tell that a watched file changed.

    Attributes:
        target: The file a symlink at the watched path resolves to, so a
            projected ConfigMap's ``..data`` swap reads as a change.
        device: Device of the file read.
        inode: Inode of the file read, so a file replaced by another reads as a change.
        mtime_ns: Modification time, compared for any move, back as well as forward.
        size: Size in bytes.
    """

    target: str
    device: int
    inode: int
    mtime_ns: int
    size: int


def _read_stamps(paths: Sequence[Path]) -> dict[Path, _FileStamp | None]:
    """Return each file's stamp, following symlinks, or None where it cannot be read."""
    stamps: dict[Path, _FileStamp | None] = {}
    for path in paths:
        try:
            stat = os.stat(path)
            target = os.path.realpath(path)
        except OSError:
            stamps[path] = None
            continue
        stamps[path] = _FileStamp(target, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    return stamps


def _retry_delay(poll_interval: float, failures: int) -> float:
    """Return the wait before the poll retries a reload that failed ``failures`` times in a row.

    It doubles with each failure, up to a minute, or one poll when the poll is longer.
    """
    return min(poll_interval * 2 ** min(failures, _RETRY_DOUBLINGS), max(_RETRY_CEILING, poll_interval))
