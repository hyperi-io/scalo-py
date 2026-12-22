#  Project:   scalo
#  File:      tests/unit/test_import.py
#  Purpose:   Every public name imports from scalo and scalo.logger, and importing the scrubber stays light
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""``scalo`` and ``scalo.logger`` load their names on first access.

Every public name still imports as it did. Importing ``scalo.logger.scrub`` in a fresh
process loads no config, dynaconf, CLI or loguru module.
"""

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import scalo

# The subprocess must import the same scalo tree as this test process, not whichever copy is installed.
_SRC = Path(scalo.__file__).resolve().parents[1]

# Each public name of scalo -> (module, attribute) it resolves to, with None meaning the module itself.
SCALO_NAMES = {
    "cli": ("scalo.cli", None),
    "config": ("scalo.config", None),
    "health": ("scalo.health", None),
    "logger": ("scalo.logger", None),
    "metrics": ("scalo.metrics", None),
    "prometheus": ("scalo.metrics", None),
    "runtime": ("scalo.runtime", None),
    "version_check": ("scalo.version_check", None),
    "create_metrics": ("scalo.metrics", "create_metrics"),
    "get_environment": ("scalo.config", "get_environment"),
    "get_logging_config": ("scalo.config", "get_logging_config"),
    "get_mount_config": ("scalo.config", "get_mount_config"),
    "get_runtime_paths": ("scalo.runtime", "get_runtime_paths"),
}

LOGGER_NAMES = {name: name for name in importlib.import_module("scalo.logger").__all__} | {
    "is_ci_environment": "_is_ci_environment",
    "is_github_actions": "_is_github_actions",
}


def test_the_tables_cover_every_public_name():
    assert set(SCALO_NAMES) | {"__version__"} == set(scalo.__all__)


@pytest.mark.parametrize(("name", "target"), SCALO_NAMES.items(), ids=list(SCALO_NAMES))
def test_a_scalo_name_imports_as_before(name, target):
    module_name, attribute = target
    module = importlib.import_module(module_name)
    expected = module if attribute is None else getattr(module, attribute)

    namespace: dict = {}
    exec(f"from scalo import {name}", namespace)  # noqa: S102 - the import statement is what is under test

    assert namespace[name] is expected
    assert getattr(scalo, name) is expected
    assert name in dir(scalo)


def test_the_version_is_the_installed_metadata():
    from importlib.metadata import version

    assert scalo.__version__ == version("scalo")


@pytest.mark.parametrize(("name", "private"), LOGGER_NAMES.items(), ids=list(LOGGER_NAMES))
def test_a_logger_name_is_the_logger_modules_object(name, private):
    import scalo.logger

    assert getattr(scalo.logger, name) is getattr(sys.modules["scalo.logger.logger"], private)


@pytest.mark.parametrize("package", ["scalo", "scalo.config", "scalo.logger"])
def test_an_unknown_name_is_an_attribute_error(package):
    module = importlib.import_module(package)

    with pytest.raises(AttributeError, match="no_such_name"):
        _ = module.no_such_name
    assert not hasattr(module, "no_such_name")


@pytest.mark.parametrize("name", ["ConfigReloader", "DirectoryConfigStore", "ReloaderConfig"])
def test_a_lazy_config_name_imports_as_before(name):
    config = importlib.import_module("scalo.config")

    assert name in dir(config)
    assert getattr(config, name).__name__ == name


_PROBE = """
import json
import sys

{code}
loaded = sorted(m for m in sys.modules if m.split(".")[0] in ("scalo", "dynaconf", "typer", "loguru", "dulwich", "grippo"))
print(json.dumps({{"loaded": loaded, "logger": type(sys.modules["scalo"].logger.logger).__name__}}))
"""

_HEAVY = ("scalo.config", "scalo.cli", "dynaconf", "typer", "loguru")


def _probe(code: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.endswith(("AUTO_LOGGER_CONFIG", "NO_LOGGER_CONFIG"))}
    result = subprocess.run(
        [sys.executable, "-c", _PROBE.format(code=code)],
        capture_output=True,
        check=False,
        encoding="utf-8",
        env={**env, "PYTHONPATH": str(_SRC)},
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# (code run in a fresh process, a heavy module it must load or None for none)
FRESH_IMPORTS = [
    pytest.param("import scalo", None, id="scalo"),
    pytest.param("import scalo.logger.scrub", None, id="scrub"),
    pytest.param("from scalo.logger.scrub import build_scrubber; build_scrubber()", None, id="scrub-built"),
    pytest.param("import scalo.config", "dynaconf", id="config-still-loads-dynaconf"),
    pytest.param("from scalo.logger import logger", "loguru", id="logger-loads-loguru"),
]


@pytest.mark.parametrize(("code", "loads"), FRESH_IMPORTS)
def test_a_fresh_import_loads_only_what_it_uses(code, loads):
    loaded = _probe(code)["loaded"]
    heavy = {name for name in loaded if name.startswith(_HEAVY)}

    if loads is None:
        assert heavy == set()
    else:
        assert any(name.startswith(loads) for name in heavy)


def test_reading_a_config_loads_no_git_scrubber_or_logger():
    # A debug line is what brings loguru in, and this suite may run with debug logging on.
    quiet = "import os; os.environ.pop('DEBUG', None); os.environ.pop('LOG_LEVEL', None)"
    loaded = _probe(f"{quiet}; from scalo.config import get_config; get_config(managed=None)")["loaded"]

    assert [name for name in loaded if name in ("dulwich", "grippo", "loguru", "scalo.logger")] == []


def test_the_logger_submodule_does_not_shadow_the_logger():
    reported = _probe("import importlib; importlib.import_module('scalo.logger.logger')")

    assert reported["logger"] == "Logger"
