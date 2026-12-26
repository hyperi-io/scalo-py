# Project:   scalo
# File:      tests/unit/deployment/test_validate.py
# Purpose:   Tests for the validate_dockerfile drift check
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Drift-detection tests for the deployment validate_* functions."""

from pathlib import Path

import pytest

from scalo.deployment import (
    DEFAULT_BASE_IMAGE,
    AddonBinary,
    generate_runtime_stage,
    validate_dockerfile,
)

from .support import deps_with_repo, py_contract


def test_validate_dockerfile_clean(tmp_path: Path):
    p = tmp_path / "Dockerfile.runtime"
    p.write_text(generate_runtime_stage(py_contract()), encoding="utf-8")
    assert validate_dockerfile(py_contract(), p) == []


def test_validate_dockerfile_flags_wrong_expose(tmp_path: Path):
    p = tmp_path / "Dockerfile.runtime"
    p.write_text(generate_runtime_stage(py_contract()).replace("EXPOSE 8000", "EXPOSE 9999"), encoding="utf-8")
    issues = validate_dockerfile(py_contract(), p)
    assert any(m.field == "expose" for m in issues)


@pytest.mark.parametrize("extra_stages", [False, True])
def test_validate_dockerfile_flags_wrong_base(tmp_path: Path, extra_stages: bool):
    """The key and add-on stages keep the contract's base when the runtime stage drifts."""
    contract = py_contract()
    if extra_stages:
        tool = AddonBinary(
            name="tool", version="1", url_template="https://dl.example.com/tool", sha256={"amd64": "0" * 64}
        )
        contract = contract.model_copy(update={"native_deps": deps_with_repo(DEFAULT_BASE_IMAGE), "addons": [tool]})
    written = generate_runtime_stage(contract)
    assert (" AS apt-keys\n" in written, " AS addon-tool-" in written) == (extra_stages, extra_stages)
    p = tmp_path / "Dockerfile.runtime"
    for base, found in ((DEFAULT_BASE_IMAGE, []), ("ubuntu:24.04", ["base_image"])):
        p.write_text(
            written.replace(f"FROM {DEFAULT_BASE_IMAGE} AS runtime", f"FROM {base} AS runtime"), encoding="utf-8"
        )
        assert [m.field for m in validate_dockerfile(contract, p)] == found


def test_validate_dockerfile_accepts_arg_parameterised_base(tmp_path: Path):
    # The container standard's parameterise-the-base pattern: `ARG BASE_IMAGE=<pinned>`
    # + `FROM ${BASE_IMAGE}`. The resolved base equals the contract base, so a
    # substring search for `FROM <pinned>` would wrongly flag drift - it must not.
    base = py_contract().effective_base_image()
    runtime = generate_runtime_stage(py_contract()).replace(f"FROM {base} AS runtime", "FROM ${BASE_IMAGE} AS runtime")
    p = tmp_path / "Dockerfile.runtime"
    p.write_text(f"ARG BASE_IMAGE={base}\n{runtime}", encoding="utf-8")
    assert not any(m.field == "base_image" for m in validate_dockerfile(py_contract(), p))


def test_validate_dockerfile_flags_arg_default_that_drifts(tmp_path: Path):
    # ARG resolution must not paper over a genuinely wrong pin: an ARG default
    # that resolves to a different base is still drift.
    base = py_contract().effective_base_image()
    runtime = generate_runtime_stage(py_contract()).replace(f"FROM {base} AS runtime", "FROM ${BASE_IMAGE} AS runtime")
    p = tmp_path / "Dockerfile.runtime"
    p.write_text(f"ARG BASE_IMAGE=ubuntu:24.04\n{runtime}", encoding="utf-8")
    assert any(m.field == "base_image" for m in validate_dockerfile(py_contract(), p))


def test_a_name_like_a_generated_stage_is_still_a_base(tmp_path: Path):
    contract = py_contract().model_copy(update={"base_image": "addon-base:1"})
    p = tmp_path / "Dockerfile.runtime"
    for line in ("FROM addon-base:1", "FROM addon-base:1 AS apt-keys-app"):
        text = generate_runtime_stage(contract).replace("FROM addon-base:1 AS runtime", line)
        p.write_text(text, encoding="utf-8")
        assert validate_dockerfile(contract, p) == []
