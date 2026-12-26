#  Project:   scalo
#  File:      examples/greeter/src/greeter/__init__.py
#  Purpose:   Example service with probes, metrics and a generated image
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A service that says hello, with config, logs, metrics and probes from scalo."""

import signal
import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from scalo import logger
from scalo.cli import ServiceApp, VersionInfo
from scalo.deployment import DeploymentContract, PortContract, generate_dockerfile, generate_dockerignore

HTTP_PORT = 8080


def build_api(greeting: str, greetings) -> FastAPI:
    api = FastAPI(title="greeter")

    @api.get("/hello/{name}")
    def hello(name: str) -> dict[str, str]:
        greetings.inc()
        logger.info("greeted", name=name)
        return {"message": f"{greeting}, {name}"}

    return api


class Greeter(ServiceApp):
    name = "greeter"
    env_prefix = "GREETER"
    manual_readiness = True

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0")

    def run_service(self, config) -> None:
        greetings = self.metrics().counter("greetings_total", "Greetings sent")
        api = build_api(config.get("greeting", "Hello"), greetings)
        # Kubernetes can set GREETER_PORT to a URL for a Service named greeter, so the setting isn't "port".
        port = config.get("http_port", HTTP_PORT)
        server = uvicorn.Server(uvicorn.Config(api, host="0.0.0.0", port=port, log_config=None, access_log=False))
        self.health().register_ready_check("http", lambda: server.started and not server.should_exit)
        self.health().set_ready()
        # uvicorn raises SIGTERM again once it has drained. A normal exit sends the last metrics.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        server.run()

    def deployment_contract(self) -> DeploymentContract:
        return DeploymentContract(
            app_name=self.name,
            env_prefix=self.env_prefix,
            metric_prefix="",
            metrics_port=9090,
            extra_ports=[PortContract(name="http", port=HTTP_PORT)],
            config_mount_path="/etc/greeter/settings.yaml",
            image_registry="localhost",
            entrypoint_args=["run"],
            default_config={"greeting": "Hello"},
        )

    def register_commands(self, app) -> None:
        @app.command()
        def dockerfile() -> None:
            """Write the Dockerfile and .dockerignore that build this service's image."""
            contract = self.deployment_contract()
            Path("Dockerfile").write_text(generate_dockerfile(contract), encoding="utf-8")
            Path(".dockerignore").write_text(generate_dockerignore(contract), encoding="utf-8")


def main() -> None:
    Greeter().cli()
