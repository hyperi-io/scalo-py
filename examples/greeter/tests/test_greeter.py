#  Project:   scalo
#  File:      examples/greeter/tests/test_greeter.py
#  Purpose:   Tests for the greeter example
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The greeting comes from config, each one is counted, and the Dockerfile and k8s.yaml match the contract."""

import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from greeter import Greeter, build_api
from scalo.config import get_config
from scalo.deployment import validate_dockerfile
from scalo.metrics import create_metrics


@pytest.mark.parametrize(("variable", "greeting"), [(None, "Hello"), ("Kia-ora", "Kia-ora")])
def test_the_environment_beats_the_file(tmp_path, monkeypatch, variable, greeting):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "settings.yaml").write_text("greeting: Hello\n", encoding="utf-8")
    monkeypatch.delenv("GREETER_GREETING", raising=False)
    if variable:
        monkeypatch.setenv("GREETER_GREETING", variable)
    metrics = create_metrics("greeter-test", backend="prometheus", enable_auto_update=False, metric_prefix="")
    api = build_api(get_config(env_prefix="GREETER").greeting, metrics.counter("greetings_total", "Greetings sent"))

    assert TestClient(api).get("/hello/Kay").json() == {"message": f"{greeting}, Kay"}
    assert re.search(rb"^greetings_total 1\.0$", metrics.metrics, re.MULTILINE)


def test_the_dockerfile_matches_the_contract(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as done:
        Greeter().cli(["dockerfile"])

    assert done.value.code in (0, None)
    assert validate_dockerfile(Greeter().deployment_contract(), tmp_path / "Dockerfile") == []
    dockerfile = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "8080" in dockerfile
    assert 'CMD ["run"]' in dockerfile
    assert (tmp_path / ".dockerignore").is_file()


def test_the_manifest_matches_the_contract():
    contract = Greeter().deployment_contract()
    manifest = (Path(__file__).parents[1] / "k8s.yaml").read_text(encoding="utf-8")
    deployment, service = yaml.safe_load_all(manifest)
    pod = deployment["spec"]["template"]
    (container,) = pod["spec"]["containers"]
    (http,) = contract.extra_ports

    assert {port["name"]: port["containerPort"] for port in container["ports"]} == {
        http.name: http.port,
        "metrics": contract.metrics_port,
    }
    assert container["livenessProbe"]["httpGet"] == {"path": contract.health.liveness_path, "port": "metrics"}
    assert container["readinessProbe"]["httpGet"] == {"path": contract.health.readiness_path, "port": "metrics"}
    assert deployment["spec"]["selector"]["matchLabels"] == pod["metadata"]["labels"] == service["spec"]["selector"]
    assert service["spec"]["ports"] == [{"name": http.name, "port": http.port}]
