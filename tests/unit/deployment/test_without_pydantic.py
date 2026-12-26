# Project:   scalo
# File:      tests/unit/deployment/test_without_pydantic.py
# Purpose:   scalo.deployment imports without pydantic, and says what to install when used
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Without pydantic every public name still imports, and calling one names the extra to install."""

import subprocess
import sys

import pytest

_SCRIPT = """
import sys

if sys.argv[1] == "without":
    sys.modules["pydantic"] = None

from scalo import deployment
from scalo.deployment import *  # fails on a name in __all__ that doesn't exist


def check(held, what):
    if not held:
        raise SystemExit(f"failed: {what}")


for name in sys.argv[2:]:
    check(name in deployment.__all__ and name in dir(deployment), f"{name} is public")
check(deployment.DEPLOYMENT_AVAILABLE is (sys.argv[1] == "with"), "it says whether pydantic is there")
check(isinstance(DeploymentContract, type) is (sys.argv[1] == "with"), "a model is a class with pydantic")
check(not hasattr(deployment, "no_such_name"), "an unknown name is an AttributeError")
check(isinstance(DEFAULT_SCHEMA_VERSION, int) and isinstance(DEFAULT_BASE_IMAGE, str), "constants keep their type")
for error in (CreateDirError, NotFoundError, ReadFileError, WriteFileError):
    check(issubclass(error, DeploymentError), f"{error} can be caught")
if sys.argv[1] == "without":
    from scalo.secrets.exceptions import ProviderNotAvailableError

    for call in (DeploymentContract, check_catalogue_against_schema, generate_dockerfile):
        try:
            call()
        except ProviderNotAvailableError as error:
            check("scalo[deployment]" in str(error), error)
        else:
            check(False, f"{call} names the extra")
"""

# Documented in docs/deployment/, so each stays public.
_DOCUMENTED = [
    "DEFAULT_SCHEMA_VERSION",
    "MAX_SUPPORTED_SCHEMA_VERSION",
    "CreateDirError",
    "DeploymentContract",
    "NotFoundError",
    "ReadFileError",
    "WriteFileError",
    "check_catalogue_against_schema",
]


@pytest.mark.parametrize("pydantic", ["with", "without"])
def test_every_public_name_imports_and_a_call_names_the_extra(pydantic):
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT, pydantic, *_DOCUMENTED],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
