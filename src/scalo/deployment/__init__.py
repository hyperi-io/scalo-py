# Project:   scalo
# File:      deployment/__init__.py
# Purpose:   Public API for the deployment-contract subsystem
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Deployment contract and artefact generation for Python apps.

scalo-py is the Tier-2 producer of the scalo deployment contract (scalo-rs is
Tier 1 for Rust). The serialised JSON stays schema-compatible across both, but
artefact *generation* here is Python-native (uv venv runtime stage,
console-script entrypoint, Ubuntu base with uv's Python) -- it does not emit Rust
artefacts.

This subsystem is opt-in via the ``[deployment]`` extra; importing
``scalo.deployment`` without ``pydantic>=2.13`` raises a clear
``ProviderNotAvailableError`` so apps that don't use container artefact
generation aren't forced to install Pydantic.

Install with::

    pip install "scalo[deployment]"

or in ``pyproject.toml``::

    [project.optional-dependencies]
    dev = ["scalo[deployment]>=2.28.0"]
"""

from typing import TYPE_CHECKING, NoReturn

from ._schema_version import DEFAULT_SCHEMA_VERSION, MAX_SUPPORTED_SCHEMA_VERSION

# Contract Identity v1 has no pydantic dependency -- always available
# whenever the deployment package can be imported. Keep this import
# outside the pydantic-gated block so consumers can stamp identities
# even before installing the ``deployment`` extra.
from .contract_identity import (
    DEFAULT_LABEL_NAMESPACE,
    KEY_SEGMENT,
    VERSION,
    ContractIdentity,
    IdentityError,
)
from .errors import (
    ContractMismatch,
    CreateDirError,
    DeploymentError,
    NotFoundError,
    ReadFileError,
    WriteFileError,
)

try:
    import pydantic  # noqa: F401

    DEPLOYMENT_AVAILABLE = True
except ImportError:
    DEPLOYMENT_AVAILABLE = False


# Type checkers (here and in consumers) see only the real exports, because the placeholders are runtime-only.
if not DEPLOYMENT_AVAILABLE and not TYPE_CHECKING:
    # Defer the error until something is actually used so a bare
    # `from scalo import deployment` doesn't break import graphs.
    def _missing(*_args: object, **_kwargs: object) -> NoReturn:
        from scalo.secrets.exceptions import ProviderNotAvailableError

        raise ProviderNotAvailableError(
            "deployment",
            "pydantic",
            "pip install 'scalo[deployment]'",
        )

    def __getattr__(name: str) -> object:
        if name in __all__:
            return _missing
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted({*globals(), *__all__})

    ADDON_ARCHES: tuple[str, ...] = ("amd64", "arm64")
    WAVE_OPERATORS: int = -20
    WAVE_CRDS: int = -10
    WAVE_TOPICS: int = -5
    WAVE_APPS: int = 0
    WAVE_POST: int = 10
    # The dial keyword and image defaults are plain strings with no pydantic
    # dependency, so they come from the one source even on the degraded-import
    # path -- never re-spelled here, where they would silently drift.
    from .emit import DIAL_KEYWORD, DIAL_TIERS
    from .registry import (
        DEFAULT_BASE_IMAGE,
        DEFAULT_BUILDER_IMAGE,
        DEFAULT_DISTRO_CODENAME,
        DEFAULT_PYTHON_VERSION,
        DEFAULT_UV_IMAGE,
    )
else:
    from scalo.deployment.addon import ADDON_ARCHES, AddonBinary
    from scalo.deployment.memory_profile import BenchLoad, MemoryProfile, MemoryReading

    from .app_project import (
        AppProjectContract,
        AppProjectDestination,
        generate_argocd_app_project,
    )
    from .capability import Capability, FieldSpec, FieldType
    from .contract import (
        DeploymentContract,
        EnabledCondition,
        EqualsCondition,
        HealthContract,
        ImageProfile,
        OciLabels,
        OneOfCondition,
        PortCondition,
        PortContract,
        ResourceList,
        ResourcesContract,
        SecretEnvContract,
        SecretGroupContract,
        SecurityContract,
        ServiceAccount,
        WritablePath,
    )
    from .emit import (
        DIAL_KEYWORD,
        DIAL_TIERS,
        assert_no_config_artifact_drift,
        check_catalogue_against_schema,
        check_config_artifact_drift,
        config_schema_json,
        emit_config_artifacts,
    )
    from .generate import (
        generate_builder_stage,
        generate_compose_fragment,
        generate_container_manifest,
        generate_dockerfile,
        generate_dockerignore,
        generate_runtime_stage,
    )
    from .keda import KafkaLagTrigger, KedaConfig, KedaContract
    from .native_deps import (
        AptRepoContract,
        BaseDistro,
        NativeDepsContract,
        libgit2_runtime_package,
    )
    from .registry import (
        DEFAULT_BASE_IMAGE,
        DEFAULT_BUILDER_IMAGE,
        DEFAULT_DISTRO_CODENAME,
        DEFAULT_PYTHON_VERSION,
        DEFAULT_UV_IMAGE,
        base_image_from_cascade,
        image_registry_from_cascade,
    )
    from .validate import validate_base_image, validate_dockerfile
    from .waves import (
        WAVE_APPS,
        WAVE_CRDS,
        WAVE_OPERATORS,
        WAVE_POST,
        WAVE_TOPICS,
    )


__all__ = [
    "ADDON_ARCHES",
    "DEFAULT_BASE_IMAGE",
    "DEFAULT_BUILDER_IMAGE",
    "DEFAULT_DISTRO_CODENAME",
    "DEFAULT_LABEL_NAMESPACE",
    "DEFAULT_PYTHON_VERSION",
    "DEFAULT_SCHEMA_VERSION",
    "DEFAULT_UV_IMAGE",
    "DEPLOYMENT_AVAILABLE",
    "DIAL_KEYWORD",
    "DIAL_TIERS",
    "KEY_SEGMENT",
    "MAX_SUPPORTED_SCHEMA_VERSION",
    "VERSION",
    "WAVE_APPS",
    "WAVE_CRDS",
    "WAVE_OPERATORS",
    "WAVE_POST",
    "WAVE_TOPICS",
    "AddonBinary",
    "AppProjectContract",
    "AppProjectDestination",
    "AptRepoContract",
    "BaseDistro",
    "BenchLoad",
    "Capability",
    "ContractIdentity",
    "ContractMismatch",
    "CreateDirError",
    "DeploymentContract",
    "DeploymentError",
    "EnabledCondition",
    "EqualsCondition",
    "FieldSpec",
    "FieldType",
    "HealthContract",
    "IdentityError",
    "ImageProfile",
    "KafkaLagTrigger",
    "KedaConfig",
    "KedaContract",
    "MemoryProfile",
    "MemoryReading",
    "NativeDepsContract",
    "NotFoundError",
    "OciLabels",
    "OneOfCondition",
    "PortCondition",
    "PortContract",
    "ReadFileError",
    "ResourceList",
    "ResourcesContract",
    "SecretEnvContract",
    "SecretGroupContract",
    "SecurityContract",
    "ServiceAccount",
    "WritablePath",
    "WriteFileError",
    "assert_no_config_artifact_drift",
    "base_image_from_cascade",
    "check_catalogue_against_schema",
    "check_config_artifact_drift",
    "config_schema_json",
    "emit_config_artifacts",
    "generate_argocd_app_project",
    "generate_builder_stage",
    "generate_compose_fragment",
    "generate_container_manifest",
    "generate_dockerfile",
    "generate_dockerignore",
    "generate_runtime_stage",
    "image_registry_from_cascade",
    "libgit2_runtime_package",
    "validate_base_image",
    "validate_dockerfile",
]
