#  Project:   scalo
#  File:      tests/unit/test_health_manager.py
#  Purpose:   Unit tests for HealthManager
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for the HealthManager -- pure Python health state tracking.

Tests liveness, readiness, and startup probe logic with registered checks,
the ``{"status": ...}`` body scalo-rs's health probes send, and the log line
that says which check failed and why.
"""

import asyncio
import logging

import pytest

from scalo.health.manager import HealthManager, HealthStatus


class TestHealthStatus:
    """HealthStatus enum behaves as string (StrEnum)."""

    def test_alive_value(self):
        assert HealthStatus.ALIVE == "alive"

    def test_ready_value(self):
        assert HealthStatus.READY == "ready"

    def test_not_ready_value(self):
        assert HealthStatus.NOT_READY == "not_ready"

    def test_starting_value(self):
        assert HealthStatus.STARTING == "starting"

    def test_str_usage(self):
        assert f"status={HealthStatus.ALIVE}" == "status=alive"


class TestHealthManagerDefaults:
    """Fresh HealthManager with no checks registered."""

    def test_is_live_default(self):
        """No live checks registered means the process is alive."""
        mgr = HealthManager()
        assert mgr.is_live() is True

    def test_is_ready_default_false(self):
        """Ready defaults to False until explicitly set."""
        mgr = HealthManager()
        assert mgr.is_ready() is False

    def test_is_started_default_false(self):
        """Started defaults to False until explicitly set."""
        mgr = HealthManager()
        assert mgr.is_started() is False


class TestHealthManagerSetters:
    """set_ready and set_started toggle state."""

    def test_set_ready(self):
        mgr = HealthManager()
        mgr.set_ready()
        assert mgr.is_ready() is True

    def test_set_ready_false(self):
        mgr = HealthManager()
        mgr.set_ready()
        mgr.set_ready(False)
        assert mgr.is_ready() is False

    def test_set_started(self):
        mgr = HealthManager()
        mgr.set_started()
        assert mgr.is_started() is True

    def test_set_started_false(self):
        mgr = HealthManager()
        mgr.set_started()
        mgr.set_started(False)
        assert mgr.is_started() is False


class TestLivenessChecks:
    """Registered liveness checks gate is_live()."""

    def test_single_passing_check(self):
        mgr = HealthManager()
        mgr.register_live_check("always_ok", lambda: True)
        assert mgr.is_live() is True

    def test_single_failing_check(self):
        mgr = HealthManager()
        mgr.register_live_check("always_fail", lambda: False)
        assert mgr.is_live() is False

    def test_mixed_checks_fails_on_any(self):
        mgr = HealthManager()
        mgr.register_live_check("ok", lambda: True)
        mgr.register_live_check("bad", lambda: False)
        assert mgr.is_live() is False

    def test_all_checks_pass(self):
        mgr = HealthManager()
        mgr.register_live_check("check_a", lambda: True)
        mgr.register_live_check("check_b", lambda: True)
        assert mgr.is_live() is True

    def test_exception_in_check_treated_as_failure(self):
        """A check that raises is treated as unhealthy, not propagated."""
        mgr = HealthManager()

        def bad_check():
            raise RuntimeError("boom")

        mgr.register_live_check("exploding", bad_check)
        assert mgr.is_live() is False


class TestReadinessChecks:
    """Registered readiness checks AND _ready flag must all be True."""

    def test_ready_flag_false_ignores_checks(self):
        """Even if all checks pass, ready flag must be set."""
        mgr = HealthManager()
        mgr.register_ready_check("ok", lambda: True)
        assert mgr.is_ready() is False

    def test_ready_flag_true_no_checks(self):
        mgr = HealthManager()
        mgr.set_ready()
        assert mgr.is_ready() is True

    def test_ready_flag_true_passing_checks(self):
        mgr = HealthManager()
        mgr.register_ready_check("db", lambda: True)
        mgr.set_ready()
        assert mgr.is_ready() is True

    def test_ready_flag_true_failing_check(self):
        mgr = HealthManager()
        mgr.register_ready_check("db", lambda: False)
        mgr.set_ready()
        assert mgr.is_ready() is False

    def test_exception_in_ready_check_treated_as_failure(self):
        mgr = HealthManager()
        mgr.set_ready()
        mgr.register_ready_check("exploding", lambda: (_ for _ in ()).throw(ValueError("oops")))
        assert mgr.is_ready() is False


def _manager(started: bool, ready: bool, checks: tuple[bool, ...]) -> HealthManager:
    mgr = HealthManager()
    mgr.set_started(started)
    mgr.set_ready(ready)
    for index, result in enumerate(checks):
        mgr.register_ready_check(f"check_{index}", lambda result=result: result)
    return mgr


# (started, set_ready, check results) -> the readiness body. scalo-rs answers
# starting before the app is handed control, then ready or not_ready.
READINESS_CASES = [
    pytest.param(False, False, (), {"status": "starting"}, id="fresh"),
    pytest.param(False, False, (True,), {"status": "starting"}, id="fresh-passing-check"),
    pytest.param(True, False, (), {"status": "not_ready"}, id="started-not-ready"),
    pytest.param(True, True, (), {"status": "ready"}, id="started-ready"),
    pytest.param(True, True, (True, True), {"status": "ready"}, id="ready-checks-pass"),
    pytest.param(True, True, (True, False), {"status": "not_ready"}, id="ready-one-check-fails"),
    pytest.param(False, True, (), {"status": "ready"}, id="ready-without-set-started"),
    pytest.param(False, True, (False,), {"status": "not_ready"}, id="ready-without-set-started-check-fails"),
]


class TestReadinessResponse:
    """The readiness body is scalo-rs's: ``status`` alone, ready, starting or not_ready."""

    @pytest.mark.parametrize(("started", "ready", "checks", "body"), READINESS_CASES)
    def test_sync_body(self, started, ready, checks, body):
        assert _manager(started, ready, checks).readiness_response() == body

    @pytest.mark.parametrize(("started", "ready", "checks", "body"), READINESS_CASES)
    async def test_async_body(self, started, ready, checks, body):
        assert await _manager(started, ready, checks).readiness_response_async() == body


class TestLivenessAndStartupResponse:
    """Liveness and startup bodies carry ``status`` alone too."""

    @pytest.mark.parametrize(
        ("checks", "body"),
        [
            ((), {"status": "alive"}),
            ((True,), {"status": "alive"}),
            ((True, False), {"status": "not_alive"}),
        ],
    )
    async def test_liveness_body(self, checks, body):
        mgr = HealthManager()
        for index, result in enumerate(checks):
            mgr.register_live_check(f"check_{index}", lambda result=result: result)
        assert mgr.liveness_response() == body
        assert await mgr.liveness_response_async() == body

    @pytest.mark.parametrize(("started", "body"), [(False, {"status": "starting"}), (True, {"status": "started"})])
    def test_startup_body(self, started, body):
        mgr = HealthManager()
        mgr.set_started(started)
        assert mgr.startup_response() == body


_LOGGER = "scalo.health.manager"

# Built at run time so no source-scanning tool sees a credential in the file.
_PASSWORD = "pw" + "-sentinel-" + "5d17c0"


def _raises(fault: BaseException):
    def check():
        raise fault

    return check


# (check, the reason its failure logs). A check gives its reason by raising with it.
# Only the times-out row runs on a short timeout, so a loaded runner can't time the others out.
FAILING_CHECKS = [
    pytest.param(lambda: False, "returned False", 5.0, id="returns-false"),
    pytest.param(lambda: None, "returned None", 5.0, id="returns-none"),
    pytest.param(
        _raises(RuntimeError("schema not migrated")), "RuntimeError: schema not migrated", 5.0, id="raises-reason"
    ),
    pytest.param(_raises(ConnectionRefusedError()), "ConnectionRefusedError", 5.0, id="raises-bare"),
    pytest.param(lambda: asyncio.sleep(5, result=True), "timed out after 0.05s", 0.05, id="times-out"),
    pytest.param(_raises(TimeoutError("pool exhausted")), "TimeoutError: pool exhausted", 5.0, id="own-timeout-error"),
]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOGGER and r.levelno == logging.WARNING]


def _infos(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOGGER and r.levelno == logging.INFO]


def _failing_manager(check, timeout: float = 5.0) -> HealthManager:
    mgr = HealthManager()
    mgr.set_started()
    mgr.set_ready()
    mgr.register_ready_check("schema", check, per_check_timeout=timeout)
    return mgr


class TestFailureReason:
    """The body keeps ``status`` alone, and the log says which check failed and why."""

    @pytest.fixture(autouse=True)
    def _capture(self, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)

    @pytest.mark.parametrize(("check", "reason", "timeout"), FAILING_CHECKS)
    def test_sync_path_logs_the_reason(self, check, reason, timeout, caplog):
        assert _failing_manager(check, timeout).readiness_response() == {"status": "not_ready"}
        assert _warnings(caplog) == [f"Health check of readiness check schema failed: {reason}"]

    @pytest.mark.parametrize(("check", "reason", "timeout"), FAILING_CHECKS)
    async def test_async_path_logs_the_reason(self, check, reason, timeout, caplog):
        assert await _failing_manager(check, timeout).readiness_response_async() == {"status": "not_ready"}
        assert _warnings(caplog) == [f"Health check of readiness check schema failed: {reason}"]

    async def test_a_credential_in_the_reason_is_masked(self, caplog):
        leak = OSError(f"connect to postgres://app:{_PASSWORD}@db.internal:5432/app refused")
        mgr = _failing_manager(_raises(leak))

        assert mgr.is_ready() is False
        assert await mgr.is_ready_async() is False

        assert len(_warnings(caplog)) == 1
        assert _PASSWORD not in caplog.text
        assert "db.internal" in _warnings(caplog)[0]

    @pytest.mark.parametrize("path", ["sync", "async"])
    async def test_one_warning_per_outage_and_one_info_on_recovery(self, path, caplog):
        results = iter([False, False, True, True, False, True])
        mgr = HealthManager()
        mgr.register_live_check("loop", lambda: next(results))

        for _ in range(6):
            if path == "sync":
                mgr.is_live()
            else:
                await mgr.is_live_async()

        assert _warnings(caplog) == ["Health check of liveness check loop failed: returned False"] * 2
        assert _infos(caplog) == ["Health check of liveness check loop passes again"] * 2

    async def test_passing_checks_log_nothing(self, caplog):
        mgr = _failing_manager(lambda: True)

        assert mgr.readiness_response() == {"status": "ready"}
        assert await mgr.readiness_response_async() == {"status": "ready"}
        assert [r for r in caplog.records if r.name == _LOGGER] == []
