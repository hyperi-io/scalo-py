#  Project:   scalo
#  File:      tests/unit/test_cli_scrub_metrics_wiring.py
#  Purpose:   ServiceApp wires scrub metrics into the logger
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""ServiceApp auto-wires the scrub layers to its metrics manager.

The parity manifest publishes six log_scrub_* metric names and states both
implementations must honour every key. Nothing emitted them: the runtime
path forced ScrubMetrics.noop(), and there was no way to hand a manager to
logger.setup() in the first place.

Asserted against a RUNNING service, because the wiring looked correct while
producing nothing.
"""

from __future__ import annotations

import pytest
from common.fake_secrets import github_server_token

from scalo.cli import ServiceApp, VersionInfo

pytestmark = pytest.mark.usefixtures("own_logger")

# Made at run time, because the scrubber leaves a placeholder such as the alphabet in order.
TOKEN = github_server_token()
SECRET_LINE = f"token {TOKEN} for a@b.com"


class _ScrubApp(ServiceApp):
    """Logs a line containing a secret + PII while running."""

    name = "scrub-wiring-app"
    env_prefix = "SCRUB_WIRING"
    serve_observability = False  # no port needed for this test

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0")

    def run_service(self, config) -> None:
        from scalo.logger import logger

        logger.info(SECRET_LINE)
        self.scraped = self._metrics.get_metrics().decode("utf-8")


def _run(app: ServiceApp) -> None:
    with pytest.raises(SystemExit) as exc:
        app.cli(["run"])
    assert exc.value.code in (0, None), f"service exited {exc.value.code}"


class TestServiceAppEmitsScrubMetrics:
    def test_what_was_masked_is_counted_and_never_shown(self, monkeypatch):
        for name in ("METRICS__NAMESPACE", "METRIC_PREFIX"):
            monkeypatch.delenv(f"SCRUB_WIRING_{name}", raising=False)
        app = _ScrubApp()
        _run(app)
        for name in ("log_scrub_matches_total", "log_scrub_redactions_total"):
            counts = [line.rsplit(" ", 1) for line in app.scraped.splitlines() if line.startswith(name + "{")]
            # The token and the email are of two types.
            assert len(counts) >= 2, app.scraped
            assert all(float(count) >= 1 for _, count in counts), app.scraped
        # Metric labels carry the TYPE, never the matched value.
        assert TOKEN not in app.scraped
        assert "a@b.com" not in app.scraped


class TestInitLoggerSignature:
    def test_accepts_metrics(self):
        import annotationlib
        import inspect

        from scalo.cli.app import CommonArgs

        signature = inspect.signature(CommonArgs.init_logger, annotation_format=annotationlib.Format.FORWARDREF)
        assert "metrics" in signature.parameters

    def test_default_still_works_without_metrics(self):
        from scalo.cli.app import CommonArgs

        # Must not raise -- the pre-metrics call on the startup path.
        CommonArgs().init_logger()
