#  Project:   scalo
#  File:      tests/smoke/test_examples.py
#  Purpose:   Run the example projects as their own processes against this checkout
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The examples run on the scalo in this checkout, on ports the system picks."""

import http.client
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLES = _ROOT / "examples"
_SETTINGS = (
    *("GREETER_", "CONSUL_APP_", "METRIC_", "METRICS_", "OTEL_", "LOG_", "CLI_CONFIG"),
    *("SECRETS_", "DYNACONF_", "PYTEST_ADDOPTS"),
)


def _get(port: int, path: str) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        assert response.status == 200, (path, response.status)
        return response.read().decode()
    finally:
        connection.close()


def _env(example: Path, **extra: str) -> dict[str, str]:
    kept = {name: value for name, value in os.environ.items() if not name.startswith(_SETTINGS)}
    # Blank turns the OTLP push off, and unset dials localhost.
    kept["OTEL_EXPORTER_OTLP_ENDPOINT"] = ""
    return kept | {"PYTHONPATH": os.pathsep.join([str(example / "src"), str(_ROOT / "src"), *sys.path])} | extra


@pytest.mark.smoke
@pytest.mark.parametrize("name", ["greeter", "plug-in"])
def test_an_examples_own_tests_pass(name):
    example = _EXAMPLES / name
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    done = subprocess.run(
        command, cwd=example, env=_env(example), capture_output=True, encoding="utf-8", errors="replace", timeout=60
    )

    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.smoke
def test_the_greeter_example_serves_greetings_probes_and_metrics(tmp_path):
    log = tmp_path / "greeter.log"
    example = _EXAMPLES / "greeter"
    env = _env(example, GREETER_GREETING="Kia-ora", GREETER_HTTP_PORT="0", METRICS_ADDR="127.0.0.1:0")
    with log.open("w", encoding="utf-8") as output:
        service = subprocess.Popen(
            [sys.executable, "-c", "from greeter import main; main()", "run"],
            cwd=example,
            env=env,
            stdout=output,
            stderr=output,
        )

    def logged_port(pattern: str) -> int:
        deadline = time.monotonic() + 60
        while (found := re.search(pattern, log.read_text(encoding="utf-8"))) is None:
            assert service.poll() is None, log.read_text(encoding="utf-8")
            assert time.monotonic() < deadline, log.read_text(encoding="utf-8")
            time.sleep(0.1)
        return int(found[1])

    try:
        probe_port = logged_port(r"127\.0\.0\.1:([1-9]\d*)")
        api_port = logged_port(r"http://0\.0\.0\.0:([1-9]\d*)")
        assert api_port != 8080

        assert json.loads(_get(api_port, "/hello/Kay")) == {"message": "Kia-ora, Kay"}
        assert json.loads(_get(probe_port, "/livez")) == {"status": "alive"}
        assert json.loads(_get(probe_port, "/readyz")) == {"status": "ready"}
        assert re.search(r"^greetings_total(\{.*\})? 1\.0$", _get(probe_port, "/metrics"), re.MULTILINE)
        service.terminate()
        assert service.wait(timeout=30) == 0
    finally:
        service.kill()
        service.wait()
    # OpenTelemetry logs this when a process makes a second metrics manager.
    assert "Overriding of current MeterProvider" not in log.read_text(encoding="utf-8")
