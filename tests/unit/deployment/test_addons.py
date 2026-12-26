# Project:   scalo
# File:      tests/unit/deployment/test_addons.py
# Purpose:   Add-on binaries in the deployment contract and the Dockerfile stages that fetch them
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Add-on binaries: the contract refuses an unpinned or malformed one, and the Dockerfile fetches it checked."""

import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from pydantic import ValidationError

from scalo.deployment import (
    AddonBinary,
    DeploymentContract,
    generate_dockerfile,
    generate_runtime_stage,
)

from .support import deps_with_repo

DIGEST = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _addon(**changes: Any) -> dict[str, Any]:
    addon: dict[str, Any] = {
        "name": "tool",
        "version": "1.2.3",
        "url_template": "https://dl.example.com/{version}/tool-{machine}.tar.gz",
        "sha256": {"amd64": DIGEST},
        "binary_path": "tool-1.2.3/bin/tool",
        "licence_paths": ["tool-1.2.3/LICENSE"],
    }
    addon.update(changes)
    return addon


def _contract(*addons: dict[str, Any]) -> DeploymentContract:
    return DeploymentContract(
        app_name="app",
        metrics_port=9090,
        env_prefix="APP",
        metric_prefix="app",
        image_registry="r.example.com",
        addons=[AddonBinary.model_validate(addon) for addon in addons],
    )


def test_the_url_names_the_machine_and_version_for_each_arch() -> None:
    tool = AddonBinary.model_validate(_addon())
    assert tool.fault() is None
    assert tool.url_for("arm64") == "https://dl.example.com/1.2.3/tool-aarch64.tar.gz"
    assert tool.url_for("amd64") == "https://dl.example.com/1.2.3/tool-x86_64.tar.gz"
    assert tool.url_for("riscv64") is None


def _clear(key: str) -> Callable[[dict[str, Any]], None]:
    def change(addon: dict[str, Any]) -> None:
        addon[key] = type(addon[key])()

    return change


def _set(key: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def change(addon: dict[str, Any]) -> None:
        addon[key] = value

    return change


def _digest(arch: str, digest: str) -> Callable[[dict[str, Any]], None]:
    def change(addon: dict[str, Any]) -> None:
        addon["sha256"] = {**addon["sha256"], arch: digest}

    return change


@pytest.mark.parametrize(
    ("change", "field"),
    [
        pytest.param(_clear("name"), "addons[0].name", id="empty-name"),
        pytest.param(_set("name", "Tool"), "addons[Tool].name", id="upper-case-name"),
        pytest.param(_set("name", "../tool"), "addons[../tool].name", id="path-as-name"),
        pytest.param(_set("name", "t" * 64), f"addons[{'t' * 64}].name", id="64-char-name"),
        pytest.param(_set("name", "tı"), "addons[tı].name", id="non-ascii-name"),
        pytest.param(_set("url_template", "http://dl.example.com/t"), "addons[tool].url_template", id="http"),
        pytest.param(_set("url_template", "dl.example.com/t"), "addons[tool].url_template", id="no-scheme"),
        pytest.param(_set("url_template", "https://dl.example.com/'t"), "addons[tool].url_template", id="quote"),
        pytest.param(_set("url_template", "https://dl.example.com/a b"), "addons[tool].url_template", id="space"),
        pytest.param(_set("url_template", "https://dl.example.com/${X}"), "addons[tool].url_template", id="dollar"),
        pytest.param(_set("url_template", "https://dl.example.com/\nt"), "addons[tool].url_template", id="newline"),
        pytest.param(_set("url_template", "https://dl.example.com/é"), "addons[tool].url_template", id="non-ascii"),
        pytest.param(_set("url_template", "https:///t"), "addons[tool].url_template", id="no-host"),
        pytest.param(
            _set("url_template", "https://{arch}.example.com/t"), "addons[tool].url_template", id="placeholder-host"
        ),
        pytest.param(
            _set("url_template", "https://dl.example.com/{os}"), "addons[tool].url_template", id="unknown-placeholder"
        ),
        pytest.param(_clear("version"), "addons[tool].url_template", id="version-unset"),
        pytest.param(_set("version", "1 2"), "addons[tool].version", id="version-with-space"),
        pytest.param(_clear("sha256"), "addons[tool].sha256", id="no-checksum"),
        pytest.param(_digest("riscv64", DIGEST), "addons[tool].sha256.riscv64", id="odd-arch"),
        pytest.param(_digest("arm64", DIGEST.upper()), "addons[tool].sha256.arm64", id="upper-case-digest"),
        pytest.param(_digest("arm64", "abc"), "addons[tool].sha256.arm64", id="short-digest"),
        pytest.param(_set("binary_path", "/bin/tool"), "addons[tool].binary_path", id="absolute-binary-path"),
        pytest.param(_set("binary_path", "a//tool"), "addons[tool].binary_path", id="empty-segment"),
        pytest.param(
            _set("licence_paths", ["a/../../LICENSE"]), "addons[tool].licence_paths[0]", id="parent-in-licence-path"
        ),
        pytest.param(_clear("binary_path"), "addons[tool].licence_paths", id="licences-without-tarball"),
        pytest.param(_set("name", "app"), "addons[app].name", id="the-apps-own-name"),
    ],
)
def test_an_unsound_add_on_is_refused_by_its_field(change: Callable[[dict[str, Any]], None], field: str) -> None:
    addon = _addon()
    change(addon)
    with pytest.raises(ValidationError, match=f"{re.escape(field)}: "):
        _contract(addon)


def test_two_add_ons_of_one_name_are_refused() -> None:
    with pytest.raises(ValidationError, match=r"addons\[tool\]\.name: is the app's binary or another add-on's name"):
        _contract(_addon(), _addon())


def test_an_unknown_key_is_refused() -> None:
    with pytest.raises(ValidationError, match="extra"):
        _contract(_addon(mirror="https://other.example.com"))


def test_addons_are_left_out_while_empty_and_round_trip_when_set() -> None:
    bare = _contract()
    assert "addons" not in json.loads(bare.to_json())
    assert DeploymentContract.from_json(bare.to_json()).addons == []

    contract = _contract(_addon(sha256={"arm64": DIGEST, "amd64": DIGEST}))
    emitted = json.loads(contract.to_json())
    assert list(emitted["addons"][0]["sha256"]) == ["amd64", "arm64"]
    assert DeploymentContract.from_json(contract.to_json()).addons == contract.addons


def test_a_bare_binary_add_on_leaves_its_empty_fields_out() -> None:
    contract = _contract(
        {"name": "tool", "url_template": "https://dl.example.com/tool-{arch}", "sha256": {"amd64": DIGEST}}
    )
    assert json.loads(contract.to_json())["addons"] == [
        {"name": "tool", "url_template": "https://dl.example.com/tool-{arch}", "sha256": {"amd64": DIGEST}}
    ]


def _artefacts(contract: DeploymentContract) -> list[tuple[str, str, str]]:
    """Each Dockerfile generator's output, with the line that opens the image's own stage."""
    base = contract.effective_base_image()
    return [
        ("dockerfile", generate_dockerfile(contract), f"FROM {base} AS runtime\n"),
        ("runtime stage", generate_runtime_stage(contract), f"FROM {base} AS runtime\n"),
    ]


def test_a_contract_without_add_ons_writes_no_add_on_text() -> None:
    for what, text, _ in _artefacts(_contract()):
        assert "addon" not in text, what
        assert "--checksum" not in text, what
        assert "/download" not in text, what


def test_an_add_on_is_fetched_against_its_pinned_digest() -> None:
    contract = _contract(_addon())
    base = contract.effective_base_image()
    for what, text, own_stage in _artefacts(contract):
        for line in [
            f"FROM {base} AS addon-tool-amd64\n",
            f"ADD --checksum=sha256:{DIGEST} https://dl.example.com/1.2.3/tool-x86_64.tar.gz /download\n",
            f'FROM {base} AS addon-tool-arm64\nRUN echo "add-on tool pins no SHA-256 for arm64" >&2 && exit 1\n',
            "FROM addon-tool-${TARGETARCH} AS addon-tool\n",
            "&& tar --extract --gzip --file /download --directory /x --no-same-owner",
            "&& install -D -m 0755 /x/tool-1.2.3/bin/tool /out/bin/tool",
            "&& install -D -m 0644 /x/tool-1.2.3/LICENSE /out/licences/tool/tool-1.2.3/LICENSE",
            "COPY --from=addon-tool /out/bin/tool /usr/local/bin/tool\n",
            "COPY --from=addon-tool /out/licences/tool /usr/share/licenses/tool\n",
        ]:
            assert line in text, f"{what}: {line}"
        assert text.index("AS addon-tool-amd64") < text.index(own_stage), what
        assert text.index("COPY --from=addon-tool ") > text.index(own_stage), what


def test_a_bare_binary_add_on_is_installed_without_extracting() -> None:
    contract = _contract(
        {
            "name": "tool",
            "url_template": "https://dl.example.com/tool-{arch}",
            "sha256": {"amd64": DIGEST, "arm64": DIGEST},
        }
    )
    dockerfile = generate_dockerfile(contract)
    assert "https://dl.example.com/tool-arm64 /download\n" in dockerfile
    assert "RUN install -D -m 0755 /download /out/bin/tool\n" in dockerfile
    assert "tar --extract" not in dockerfile
    assert "licences" not in dockerfile
    assert "pins no SHA-256" not in dockerfile


def test_the_key_stage_comes_before_the_addons() -> None:
    contract = _contract(_addon()).model_copy(update={"native_deps": deps_with_repo("")})
    stages = re.findall(r"^FROM .* AS (\S+)$", generate_runtime_stage(contract), re.MULTILINE)
    assert (stages[0], stages[-1]) == ("apt-keys", "runtime")
    assert "addon-tool-amd64" in stages
