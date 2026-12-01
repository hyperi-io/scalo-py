# Project:   scalo
# File:      tests/unit/deployment/test_contract_identity.py
# Purpose:   Unit tests for the Contract Identity v1 annotation scheme
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for ``scalo.deployment.contract_identity``.

Covers validators, the auto-detect classmethod, and the two serialisers
(``as_dockerfile_labels``, ``as_yaml_annotations``). These tests define
byte-equivalent output that the cross-language parity test will verify
against the shared golden fixture once scalo-rs lands its implementation.
"""

import logging
import subprocess
import threading
from pathlib import Path

import pytest

from scalo.deployment import contract_identity
from scalo.deployment.contract_identity import (
    DEFAULT_LABEL_NAMESPACE,
    KEY_SEGMENT,
    VERSION,
    ContractIdentity,
    IdentityError,
)
from scalo.deployment.errors import DeploymentError

VALID_SHA = "0123456789abcdef0123456789abcdef01234567"
VALID_REF = "ghcr.io/hyperi-io/dfe-loader:v2.7.3"
NS = DEFAULT_LABEL_NAMESPACE


# ---- Constants ------------------------------------------------------------


def test_keys_sit_under_io_scalo_contract_by_default() -> None:
    assert DEFAULT_LABEL_NAMESPACE == "io.scalo"
    assert KEY_SEGMENT == "contract"


def test_version_is_literal_v1() -> None:
    assert VERSION == "v1"


# ---- source_commit validators ---------------------------------------------


def test_valid_source_commit_accepted() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    assert ident.source_commit == VALID_SHA


def test_source_commit_rejects_39_chars() -> None:
    with pytest.raises(IdentityError, match="source_commit"):
        ContractIdentity(source_commit=VALID_SHA[:-1], image_ref=VALID_REF)


def test_source_commit_rejects_41_chars() -> None:
    with pytest.raises(IdentityError, match="source_commit"):
        ContractIdentity(source_commit=VALID_SHA + "0", image_ref=VALID_REF)


def test_source_commit_rejects_uppercase_hex() -> None:
    with pytest.raises(IdentityError, match="source_commit"):
        ContractIdentity(source_commit=VALID_SHA.upper(), image_ref=VALID_REF)


def test_source_commit_rejects_sha256_prefix() -> None:
    with pytest.raises(IdentityError, match="source_commit"):
        ContractIdentity(source_commit=f"sha256:{VALID_SHA}", image_ref=VALID_REF)


def test_source_commit_rejects_whitespace() -> None:
    with pytest.raises(IdentityError, match="source_commit"):
        ContractIdentity(source_commit=f" {VALID_SHA}", image_ref=VALID_REF)


def test_source_commit_rejects_non_hex_chars() -> None:
    bad = "g" + VALID_SHA[1:]
    with pytest.raises(IdentityError, match="source_commit"):
        ContractIdentity(source_commit=bad, image_ref=VALID_REF)


# ---- image_ref validators -------------------------------------------------


def test_image_ref_rejects_empty() -> None:
    with pytest.raises(IdentityError, match="image_ref"):
        ContractIdentity(source_commit=VALID_SHA, image_ref="")


def test_image_ref_rejects_whitespace_only() -> None:
    with pytest.raises(IdentityError, match="image_ref"):
        ContractIdentity(source_commit=VALID_SHA, image_ref="   ")


@pytest.mark.parametrize("ref", [f" {VALID_REF}", f"{VALID_REF} ", f"\t{VALID_REF}\n"])
def test_image_ref_accepts_edge_whitespace_as_scalo_rs_does(ref: str) -> None:
    assert ContractIdentity(source_commit=VALID_SHA, image_ref=ref).image_ref == ref


def test_image_ref_rejects_bare_path_no_slash() -> None:
    with pytest.raises(IdentityError, match="image_ref"):
        ContractIdentity(source_commit=VALID_SHA, image_ref="nginx:1.25")


def test_image_ref_rejects_implicit_docker_hub() -> None:
    with pytest.raises(IdentityError, match="image_ref"):
        ContractIdentity(source_commit=VALID_SHA, image_ref="library/nginx")


def test_image_ref_accepts_ghcr() -> None:
    ContractIdentity(source_commit=VALID_SHA, image_ref="ghcr.io/hyperi-io/x:v1")


def test_image_ref_accepts_localhost() -> None:
    ContractIdentity(source_commit=VALID_SHA, image_ref="localhost/x:dev")


def test_image_ref_accepts_localhost_with_port() -> None:
    ContractIdentity(source_commit=VALID_SHA, image_ref="localhost:5000/x:dev")


def test_image_ref_accepts_digest_form() -> None:
    digest_ref = "ghcr.io/hyperi-io/x@sha256:" + "a" * 64
    ContractIdentity(source_commit=VALID_SHA, image_ref=digest_ref)


# ---- Exception type -------------------------------------------------------


def test_identity_error_subclasses_deployment_error() -> None:
    assert issubclass(IdentityError, DeploymentError)


def test_identity_error_subclasses_value_error() -> None:
    assert issubclass(IdentityError, ValueError)


# ---- Frozen dataclass -----------------------------------------------------


def test_identity_is_immutable() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    with pytest.raises((AttributeError, Exception)):
        ident.source_commit = "x" * 40  # ty: ignore[invalid-assignment]  # the refused write is the point of the test


# ---- as_dockerfile_labels -------------------------------------------------


def test_as_dockerfile_labels_format() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    out = ident.as_dockerfile_labels(NS)
    expected = (
        f'LABEL io.scalo.contract.version="v1"\n'
        f'LABEL io.scalo.contract.source-commit="{VALID_SHA}"\n'
        f'LABEL io.scalo.contract.image-ref="{VALID_REF}"'
    )
    assert out == expected


def test_as_dockerfile_labels_no_trailing_newline() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    assert not ident.as_dockerfile_labels(NS).endswith("\n")


def test_as_dockerfile_labels_grep_prefix() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    out = ident.as_dockerfile_labels(NS)
    assert out.count("io.scalo.contract.") == 3


def test_keys_follow_the_namespace() -> None:
    """An app that sets its own namespace keeps the keys it already ships."""
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    labels = ident.as_labels("com.example")
    assert list(labels) == [
        "com.example.contract.version",
        "com.example.contract.source-commit",
        "com.example.contract.image-ref",
    ]
    for out in (ident.as_dockerfile_labels("com.example"), ident.as_yaml_annotations("com.example", indent=2)):
        assert out.count("com.example.contract.") == 3, out
        assert "io.scalo" not in out, out


def test_as_labels_values() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    assert ident.as_labels(NS) == {
        "io.scalo.contract.version": "v1",
        "io.scalo.contract.source-commit": VALID_SHA,
        "io.scalo.contract.image-ref": VALID_REF,
    }


# ---- as_yaml_annotations --------------------------------------------------


def test_as_yaml_annotations_indent_0() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    out = ident.as_yaml_annotations(NS, indent=0)
    expected = (
        f'io.scalo.contract.version: "v1"\n'
        f'io.scalo.contract.source-commit: "{VALID_SHA}"\n'
        f'io.scalo.contract.image-ref: "{VALID_REF}"'
    )
    assert out == expected


def test_as_yaml_annotations_indent_4() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    out = ident.as_yaml_annotations(NS, indent=4)
    expected = (
        f'    io.scalo.contract.version: "v1"\n'
        f'    io.scalo.contract.source-commit: "{VALID_SHA}"\n'
        f'    io.scalo.contract.image-ref: "{VALID_REF}"'
    )
    assert out == expected


def test_as_yaml_annotations_no_trailing_newline() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    assert not ident.as_yaml_annotations(NS).endswith("\n")


def test_as_yaml_annotations_values_double_quoted() -> None:
    ident = ContractIdentity(source_commit=VALID_SHA, image_ref=VALID_REF)
    out = ident.as_yaml_annotations(NS)
    # v1 must be quoted so YAML doesn't parse it as a partial-version literal
    assert '"v1"' in out
    # SHA must be quoted
    assert f'"{VALID_SHA}"' in out


# ---- detect classmethod ---------------------------------------------------


OTHER_SHA = "f" * 40


@pytest.fixture
def git_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Make the working directory a fresh one-commit repo and return its HEAD SHA."""
    git = ["git", "-c", "user.email=t@e.t", "-c", "user.name=t"]
    for args in (["init", "--quiet"], ["commit", "--allow-empty", "-m", "init", "--quiet"]):
        subprocess.run([*git, *args], cwd=tmp_path, check=True, encoding="utf-8", errors="replace")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, encoding="utf-8", errors="replace"
    ).stdout.strip()
    monkeypatch.chdir(tmp_path)
    return head


@pytest.mark.parametrize(
    ("github_sha", "ci_commit_sha", "expected"),
    [
        (VALID_SHA, OTHER_SHA, VALID_SHA),
        (f"  {VALID_SHA.upper()}\n", None, VALID_SHA),
        (None, f" {VALID_SHA.upper()} ", VALID_SHA),
        ("not-a-sha", OTHER_SHA, OTHER_SHA),
        ("not-a-sha", None, "git"),
        (VALID_SHA[:-1], "also-not-a-sha", "git"),
        ("", "", "git"),
        (None, None, "git"),
    ],
)
def test_detect_resolves_as_scalo_rs_does(
    github_sha: str | None,
    ci_commit_sha: str | None,
    expected: str,
    git_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GITHUB_SHA is trimmed and lowercased, and an invalid one falls through rather than failing."""
    for name, value in (("GITHUB_SHA", github_sha), ("CI_COMMIT_SHA", ci_commit_sha)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    ident = ContractIdentity.detect(image_ref=VALID_REF)
    assert ident.source_commit == (git_head if expected == "git" else expected)


def test_ci_commit_sha_logs_one_deprecation_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(contract_identity, "_legacy_sha_warned", threading.Event())
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    monkeypatch.setenv("CI_COMMIT_SHA", VALID_SHA)
    with caplog.at_level(logging.WARNING, logger=contract_identity.__name__):
        for _ in range(3):
            assert ContractIdentity.detect(image_ref=VALID_REF).source_commit == VALID_SHA
    warnings = [r.getMessage() for r in caplog.records if r.name == contract_identity.__name__]
    assert len(warnings) == 1
    assert "CI_COMMIT_SHA is deprecated" in warnings[0]


def test_detect_raises_when_no_sha_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_SHA", "not-a-sha")
    monkeypatch.delenv("CI_COMMIT_SHA", raising=False)
    # Not a git repo, so rev-parse fails too.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(IdentityError, match="source_commit"):
        ContractIdentity.detect(image_ref=VALID_REF)


def test_detect_rejects_invalid_image_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_SHA", VALID_SHA)
    with pytest.raises(IdentityError, match="image_ref"):
        ContractIdentity.detect(image_ref="nginx:1.25")
