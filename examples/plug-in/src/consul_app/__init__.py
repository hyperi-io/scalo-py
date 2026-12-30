#  Project:   scalo
#  File:      examples/plug-in/src/consul_app/__init__.py
#  Purpose:   Example service that registers its own provider
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A service that reads its database password from Consul."""

import asyncio

from scalo.cli import ServiceApp, VersionInfo
from scalo.logger import logger
from scalo.plugins import Plugins
from scalo.secrets import SecretsManager

from consul_app.consul_kv import ConsulKV


class ConsulApp(ServiceApp):
    """Read one secret at startup."""

    name = "consul-app"
    env_prefix = "CONSUL_APP"

    def version_info(self) -> VersionInfo:
        return VersionInfo(self.name, "0.1.0")

    def plugins(self) -> Plugins:
        plugins = Plugins()
        plugins.register_secrets("consul_kv", ConsulKV.from_config)
        return plugins

    def run_service(self, config) -> None:
        secrets = SecretsManager.from_config(
            config.get("secrets"), plugins=self.plugins()
        )
        try:
            password = secrets.get_string_sync("db_password")
        finally:
            asyncio.run(secrets.close())
        logger.info("Read the database password", length=len(password))


def main() -> None:
    ConsulApp().cli()
