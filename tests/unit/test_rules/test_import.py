# Project:   scalo
# File:      tests/unit/test_rules/test_import.py
# Purpose:   scalo.rules without the expression extra names the extra
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""scalo.rules runs on grippo, a core dependency, so it imports with no cel package installed."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["scalo.rules", "scalo.rules._compiler", "scalo.rules._ruleset"])
def test_rules_import_without_the_cel_package(module, tmp_path):
    program = f"import sys\nsys.modules['cel'] = None\nimport {module}\n"
    result = subprocess.run(
        [sys.executable, "-c", program],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
