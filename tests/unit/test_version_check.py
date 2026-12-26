# Project:   scalo
# File:      tests/unit/test_version_check.py
# Purpose:   Unit tests for startup version check
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Unit tests for the version_check module."""

import json
import threading
from datetime import UTC

import pytest


class TestVersionCheckConfig:
    """Test VersionCheckConfig defaults (opt-out, no default endpoint)."""

    def test_default_config_is_on_but_inert(self):
        from scalo.version_check.checker import VersionCheckConfig

        config = VersionCheckConfig()
        # Opt-out: on by default, inert until an api_url is supplied.
        assert config.enabled is True
        assert config.api_url is None
        assert config.timeout == 5.0
        assert config.product == ""

    def test_explicit_config(self):
        from scalo.version_check.checker import VersionCheckConfig

        config = VersionCheckConfig(enabled=True, api_url="https://x.example.com/check", timeout=2.0)
        assert config.enabled is True
        assert config.api_url == "https://x.example.com/check"
        assert config.timeout == 2.0

    def test_config_from_cascade(self):
        from scalo.config import settings
        from scalo.version_check.checker import VersionCheckConfig

        settings.set("version_check.enabled", True)
        settings.set("version_check.api_url", "https://cascade.example.com/check")
        try:
            config = VersionCheckConfig()
            assert config.enabled is True
            assert config.api_url == "https://cascade.example.com/check"
        finally:
            settings.unset("VERSION_CHECK")

    @pytest.mark.parametrize(
        ("raw", "seconds"),
        [("5s", 5.0), (" 2 ", 2.0), ("1.5", 1.5), (3, 3.0), ("soon", 5.0), (None, 5.0), ([1], 5.0)],
    )
    def test_an_unreadable_timeout_takes_the_default(self, raw, seconds):
        from scalo.config import settings
        from scalo.version_check.checker import VersionCheckConfig

        settings.set("version_check.timeout", raw)
        try:
            assert VersionCheckConfig().timeout == seconds
            assert VersionCheckConfig.from_cascade_or().timeout == seconds
        finally:
            settings.unset("VERSION_CHECK")

    def test_from_cascade_or_defaults_apply_when_unset(self):
        from scalo.config import settings
        from scalo.version_check.checker import VersionCheckConfig

        settings.unset("VERSION_CHECK")
        config = VersionCheckConfig.from_cascade_or(enabled=True, api_url="https://releases.example.com/api/v1/check")
        assert config.enabled is True
        assert config.api_url == "https://releases.example.com/api/v1/check"
        assert config.timeout == 5.0
        assert config.send_instance_id is True

    def test_from_cascade_or_explicit_false_wins(self):
        from scalo.config import settings
        from scalo.version_check.checker import VersionCheckConfig

        settings.set("version_check.enabled", False)
        try:
            config = VersionCheckConfig.from_cascade_or(
                enabled=True, api_url="https://releases.example.com/api/v1/check"
            )
            assert config.enabled is False
        finally:
            settings.unset("VERSION_CHECK")

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param("off", False, id="off"),
            pytest.param("no", False, id="no"),
            pytest.param(" OFF ", False, id="padded-upper"),
            pytest.param("0", False, id="zero-text"),
            pytest.param(0, False, id="zero"),
            pytest.param("on", True, id="on"),
            pytest.param("Yes", True, id="yes"),
            pytest.param(1, True, id="one"),
            pytest.param("maybe", True, id="unreadable-keeps-default"),
            pytest.param(2, True, id="other-number-keeps-default"),
        ],
    )
    def test_enabled_and_send_instance_id_read_lenient_bools(self, value, expected):
        from scalo.config import settings
        from scalo.version_check.checker import VersionCheckConfig

        settings.set("version_check.enabled", value)
        settings.set("version_check.send_instance_id", value)
        try:
            for config in (VersionCheckConfig(), VersionCheckConfig.from_cascade_or(enabled=True)):
                assert config.enabled is expected
                assert config.send_instance_id is expected
        finally:
            settings.unset("VERSION_CHECK")

    def test_from_cascade_or_cascade_url_wins(self):
        from scalo.config import settings
        from scalo.version_check.checker import VersionCheckConfig

        settings.set("version_check.api_url", "https://mirror.example.com/")
        try:
            config = VersionCheckConfig.from_cascade_or(
                enabled=True, api_url="https://releases.example.com/api/v1/check"
            )
            assert config.enabled is True
            assert config.api_url == "https://mirror.example.com/"
        finally:
            settings.unset("VERSION_CHECK")


class TestVersionCheckResponse:
    """Test VersionCheckResponse dataclass."""

    def test_default_response(self):
        from scalo.version_check.checker import VersionCheckResponse

        resp = VersionCheckResponse()
        assert resp.latest_version is None
        assert not resp.update_available
        assert resp.release_url is None
        assert resp.message is None

    def test_update_available(self):
        from scalo.version_check.checker import VersionCheckResponse

        resp = VersionCheckResponse(
            latest_version="2.0.0",
            update_available=True,
            release_url="https://github.com/hyperi-io/test/releases/tag/v2.0.0",
        )
        assert resp.update_available
        assert resp.latest_version == "2.0.0"


class TestPayloadShape:
    """The wire payload: minimal fields plus the config-gated instance id."""

    @staticmethod
    def _capture_payload(**config_overrides) -> dict:
        import http.server

        from scalo.version_check import check_on_startup
        from scalo.version_check.checker import VersionCheckConfig

        received: list[dict] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append(json.loads(body))
                resp = b'{"update_available": false}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, format: str, *args: object) -> None:
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            cfg = VersionCheckConfig(
                product="",
                current_version="",
                api_url=f"http://127.0.0.1:{srv.server_address[1]}/",
                enabled=True,
                **config_overrides,
            )
            thread = check_on_startup(product="test", version="1.0.0", config=cfg)
            assert thread is not None
            thread.join(timeout=10)
        finally:
            srv.shutdown()
            srv.server_close()

        assert len(received) == 1
        return received[0]

    def test_default_payload_carries_a_stable_instance_id(self):
        import uuid as uuid_mod

        payload = self._capture_payload(deployment="secret-site-name")
        assert "deployment" not in payload
        assert set(payload) == {"product", "current_version", "os", "arch", "instance_id"}
        uuid_mod.UUID(payload["instance_id"])
        assert payload["instance_id"] == self._capture_payload()["instance_id"]

    def test_tls_exception_field_wins_over_the_cascade(self):
        from scalo.config import settings
        from scalo.crypto import TlsException

        # A malformed cascade value raises if it is read, so the POST only goes out when the field wins.
        settings.set("version_check.tls.exception", "tls12")
        try:
            payload = self._capture_payload(
                tls_exception=TlsException("releases", "public CA", signatures="public_pki")
            )
        finally:
            settings.unset("VERSION_CHECK")
        assert payload["current_version"] == "1.0.0"

    def test_send_instance_id_false_strips_the_id(self):
        payload = self._capture_payload(send_instance_id=False)
        assert set(payload) == {"product", "current_version", "os", "arch"}

    def test_payload_sends_the_host_platform_as_scalo_rs_names_it(self):
        import platform

        from scalo.version_check.checker import _payload_arch, _payload_os

        payload = self._capture_payload()
        assert payload["os"] == _payload_os(platform.system())
        assert payload["arch"] == _payload_arch(platform.machine())
        assert payload["os"] == payload["os"].lower()

    @pytest.mark.parametrize(
        ("system", "machine", "os_name", "arch"),
        [
            ("Linux", "x86_64", "linux", "x86_64"),
            ("Linux", "aarch64", "linux", "aarch64"),
            ("Darwin", "arm64", "macos", "aarch64"),
            ("Darwin", "x86_64", "macos", "x86_64"),
            ("Windows", "AMD64", "windows", "x86_64"),
            ("Windows", "ARM64", "windows", "aarch64"),
            ("Linux", "i686", "linux", "x86"),
            ("Linux", "ppc64le", "linux", "powerpc64"),
            ("FreeBSD", "riscv64", "freebsd", "riscv64"),
            (" Linux\n", " x86_64 ", "linux", "x86_64"),
            ("", "", "", ""),
        ],
    )
    def test_os_and_arch_take_scalo_rs_names(self, system, machine, os_name, arch):
        from scalo.version_check.checker import _payload_arch, _payload_os

        assert _payload_os(system) == os_name
        assert _payload_arch(machine) == arch

    def test_explicit_instance_id_wins(self):
        payload = self._capture_payload(instance_id="operator-chosen")
        assert payload["instance_id"] == "operator-chosen"

    def test_machine_derivation_matches_scalo_rs(self):
        # Both chassis share the UUIDv5 namespace, so one platform yields one
        # id whichever chassis reports first. Fixture mirrored in scalo-rs.
        import uuid as uuid_mod

        from scalo.version_check.checker import INSTANCE_ID_NS

        derived = uuid_mod.uuid5(INSTANCE_ID_NS, "machine:test-fixture")
        assert str(derived) == "4f9f9577-e391-5835-8236-3e88e902b11b"


class TestCheckOnStartup:
    """Test the fire-and-forget check_on_startup function."""

    def test_http_check_without_an_endpoint_sends_nothing(self):
        from scalo.version_check.checker import VersionCheckConfig, VersionCheckResponse, _do_http_check

        cfg = VersionCheckConfig(product="test", current_version="1.0.0", api_url=None, enabled=True)
        assert _do_http_check(cfg) == VersionCheckResponse()

    def test_no_endpoint_returns_none(self):
        from scalo.version_check import check_on_startup

        # On by default but inert: no api_url -> no thread, returns None.
        result = check_on_startup(product="test", version="1.0.0")
        assert result is None

    def test_explicit_opt_out_returns_none(self):
        from scalo.version_check import check_on_startup
        from scalo.version_check.checker import VersionCheckConfig

        config = VersionCheckConfig(
            enabled=False,
            api_url="https://releases.example.com/api/v1/check",
        )
        result = check_on_startup(product="test", version="1.0.0", config=config)
        assert result is None

    def test_empty_product_returns_immediately(self):
        from scalo.version_check.checker import VersionCheckConfig, check_on_startup

        config = VersionCheckConfig(enabled=True, api_url="https://test.example.com/api/v1/check")
        assert check_on_startup(product="", version="1.0.0", config=config) is None

    def test_empty_version_returns_immediately(self):
        from scalo.version_check.checker import VersionCheckConfig, check_on_startup

        config = VersionCheckConfig(enabled=True, api_url="https://test.example.com/api/v1/check")
        assert check_on_startup(product="test", version="", config=config) is None

    def test_spawns_daemon_thread(self, httpx_mock):
        """Verify check_on_startup spawns a thread and doesn't block."""
        from scalo.version_check.checker import VersionCheckConfig, check_on_startup

        httpx_mock.add_response(
            method="POST",
            url="https://test.example.com/api/v1/check",
            json={
                "latest_version": "2.0.0",
                "update_available": True,
                "release_url": None,
                "message": None,
            },
        )

        config = VersionCheckConfig(
            enabled=True,
            api_url="https://test.example.com/api/v1/check",
        )

        thread = check_on_startup(
            product="test-app",
            version="1.0.0",
            config=config,
        )

        # The function returned a live daemon thread -- confirm + join
        # deterministically rather than racing on time.sleep(). Without
        # the join, a busy test runner can finish the test before the
        # daemon's HTTP request completes, leaving pytest-httpx's
        # registered mock response unconsumed at teardown (which
        # pytest-httpx then reports as an error).
        assert thread is not None
        assert thread.daemon is True
        thread.join(timeout=30)
        assert not thread.is_alive()

    @pytest.mark.parametrize(
        ("reply", "error", "reason"),
        [
            ({"status_code": 500}, "HTTPStatusError", "500"),
            ({"content": b"not json"}, "JSONDecodeError", ""),
            (
                {"json": {"latest_version": "2.0.0", "message": "x" * 65_536}},
                "ResponseTooLargeError",
                "over 65536 bytes",
            ),
            (None, "ConnectError", "Connection refused"),
        ],
        ids=["status", "not-json", "too-large", "no-connection"],
    )
    def test_a_failed_check_is_one_warning(self, httpx_mock, caplog, reply, error, reason):
        import httpx2

        from scalo.version_check.checker import VersionCheckConfig, check_on_startup

        if reply is None:
            httpx_mock.add_exception(httpx2.ConnectError("Connection refused"))
        else:
            httpx_mock.add_response(**reply)
        config = VersionCheckConfig(enabled=True, api_url="https://test.example.com/api/v1/check")

        with caplog.at_level("WARNING", logger="scalo.version_check"):
            thread = check_on_startup(product="test-app", version="1.0.0", config=config)
            assert thread is not None
            thread.join(timeout=30)

        assert not thread.is_alive()
        (record,) = [r for r in caplog.records if r.name.startswith("scalo.version_check")]
        assert record.levelname == "WARNING"
        assert [type(arg).__name__ for arg in record.args] == [error]
        message = record.getMessage()
        assert message.startswith("version check failed (non-fatal)")
        assert reason in message

    def test_the_reply_is_parsed(self, httpx_mock):
        from scalo.version_check.checker import VersionCheckConfig, _do_http_check

        httpx_mock.add_response(json={"latest_version": "2.0.0", "update_available": True, "message": "x" * 60_000})
        config = VersionCheckConfig(product="p", current_version="1.0.0", api_url="https://test.example.com/check")

        reply = _do_http_check(config)

        assert (reply.latest_version, reply.update_available) == ("2.0.0", True)

    def test_no_thread_to_run_it_is_not_an_error(self, monkeypatch, caplog):
        from scalo.version_check.checker import VersionCheckConfig, check_on_startup

        def refuse(_thread: threading.Thread) -> None:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(threading.Thread, "start", refuse)
        config = VersionCheckConfig(enabled=True, api_url="https://test.example.com/api/v1/check")

        with caplog.at_level("WARNING", logger="scalo.version_check"):
            assert check_on_startup(product="test-app", version="1.0.0", config=config) is None

        assert "can't start new thread" in caplog.text


class TestLogResponse:
    """Test the log output for different response types."""

    def test_log_update_available_with_age(self, caplog):
        import logging

        from scalo.version_check.checker import VersionCheckConfig, VersionCheckResponse, _log_response

        config = VersionCheckConfig(product="dfe-loader", current_version="1.8.0")
        resp = VersionCheckResponse(
            latest_version="1.9.0",
            update_available=True,
            release_url="https://github.com/hyperi-io/dfe-loader/releases/tag/v1.9.0",
            published_at="2026-01-15T10:00:00Z",
        )

        with caplog.at_level(logging.INFO, logger="scalo.version_check"):
            _log_response(config, resp)

        assert "new version available" in caplog.text
        assert "1.9.0" in caplog.text
        assert "1.8.0" in caplog.text
        assert "released" in caplog.text

    def test_log_update_available_without_published_at(self, caplog):
        import logging

        from scalo.version_check.checker import VersionCheckConfig, VersionCheckResponse, _log_response

        config = VersionCheckConfig(product="dfe-loader", current_version="1.8.0")
        resp = VersionCheckResponse(
            latest_version="1.9.0",
            update_available=True,
        )

        with caplog.at_level(logging.INFO, logger="scalo.version_check"):
            _log_response(config, resp)

        assert "new version available" in caplog.text
        assert "1.9.0" in caplog.text

    def test_log_up_to_date(self, caplog):
        import logging

        from scalo.version_check.checker import VersionCheckConfig, VersionCheckResponse, _log_response

        config = VersionCheckConfig(product="dfe-loader", current_version="1.8.0")
        resp = VersionCheckResponse(
            latest_version="1.8.0",
            update_available=False,
        )

        with caplog.at_level(logging.DEBUG, logger="scalo.version_check"):
            _log_response(config, resp)

        assert "latest version" in caplog.text


class TestFormatAge:
    """Test the age formatting function."""

    def test_format_age_today(self):
        from datetime import datetime

        from scalo.version_check.checker import _format_age

        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert _format_age(now) == "released today"

    def test_format_age_days(self):
        from datetime import datetime, timedelta

        from scalo.version_check.checker import _format_age

        ten_days_ago = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert _format_age(ten_days_ago) == "released 10 days ago"

    def test_format_age_one_day(self):
        from datetime import datetime, timedelta

        from scalo.version_check.checker import _format_age

        yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert _format_age(yesterday) == "released 1 day ago"

    def test_format_age_months(self):
        from datetime import datetime, timedelta

        from scalo.version_check.checker import _format_age

        three_months_ago = (datetime.now(UTC) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert _format_age(three_months_ago) == "released 3 months ago"

    def test_format_age_invalid(self):
        from scalo.version_check.checker import _format_age

        assert _format_age("not-a-date") == ""
