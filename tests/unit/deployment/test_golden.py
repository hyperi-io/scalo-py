# Project:   scalo
# File:      tests/unit/deployment/test_golden.py
# Purpose:   Golden-file snapshot + determinism tests for python artefacts
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Golden snapshots of the generated Python deployment artefacts.

Each generated artefact is diffed byte-for-byte against a committed fixture
under ``tests/fixtures/deployment/``. Drift fails the build -- regenerate the
fixtures (and review the diff) when the generator output legitimately changes.
"""

from pathlib import Path

import pytest

from scalo.deployment import (
    DEFAULT_BASE_IMAGE,
    DEFAULT_UV_IMAGE,
    generate_builder_stage,
    generate_container_manifest,
    generate_runtime_stage,
)

from .support import py_contract

GOLDEN = Path(__file__).parent.parent.parent / "fixtures" / "deployment"


def _check(name: str, text: str) -> None:
    # A variable stands in for each pinned image, so a bump leaves the fixtures alone and no scan takes it for a real one.
    text = text.replace(DEFAULT_BASE_IMAGE, "${DEFAULT_BASE_IMAGE}").replace(DEFAULT_UV_IMAGE, "${DEFAULT_UV_IMAGE}")
    expected = (GOLDEN / name).read_text(encoding="utf-8")
    assert text == expected, f"golden drift: {name} -- regenerate tests/fixtures/deployment/"


def test_runtime_stage_golden():
    _check("Dockerfile.runtime", generate_runtime_stage(py_contract()))


def test_builder_stage_golden():
    _check("Dockerfile.builder", generate_builder_stage(py_contract()))


def test_container_manifest_golden():
    _check("container-manifest.json", generate_container_manifest(py_contract()))


def test_runtime_stage_deterministic():
    assert generate_runtime_stage(py_contract()) == generate_runtime_stage(py_contract())


def test_container_manifest_deterministic():
    assert generate_container_manifest(py_contract()) == generate_container_manifest(py_contract())
