# Project:   scalo
# File:      deployment/registry.py
# Purpose:   Config-cascade-driven container registry resolution
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""Container registry resolution, mirroring scalo-rs's ``scalo::deployment::registry``.

The publish-target registry (where the built image is pushed) and the base
image (the ``FROM`` line) are org-wide decisions, not per-app. This module
reads them from the Dynaconf cascade so they live in YAML config rather than
being hardcoded in each app's contract source.

Cascade keys::

    deployment:
      image_registry: registry.example.com/team          # no default -- required
      base_image: ubuntu:26.04@sha256:<digest>           # default: DEFAULT_BASE_IMAGE

There is no default registry: where an organisation pushes its images is not
something a library can guess, and a guess sends images to someone else's.
"""

DEFAULT_PYTHON_VERSION = "3.15"
"""Python version the builder stage installs with uv.

The single source for the version: ``DeploymentContract.python_version`` defaults to it.
"""

# renovate: datasource=docker depName=ubuntu
_UBUNTU_TAG = "26.04"
_UBUNTU_DIGEST = "sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd"
DEFAULT_BASE_IMAGE = f"ubuntu:{_UBUNTU_TAG}@{_UBUNTU_DIGEST}"
"""Default image for the runtime and builder stages, scalo-rs's default as well.

Both stages on one release keep the rule ``glibc(runtime) >= glibc(build)``. Break it and
the container fails at start with ``version 'GLIBC_x.yz' not found``. Override the runtime
per environment through the ``deployment.base_image`` cascade key.
"""

DEFAULT_BUILDER_IMAGE = DEFAULT_BASE_IMAGE
"""Default builder image. It has no uv, so the builder stage copies uv from :data:`DEFAULT_UV_IMAGE`."""

# renovate: datasource=docker depName=ghcr.io/astral-sh/uv
_UV_TAG = "0.13.15"
_UV_DIGEST = "sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027"
DEFAULT_UV_IMAGE = f"ghcr.io/astral-sh/uv:{_UV_TAG}@{_UV_DIGEST}"
"""Image the default builder stage copies uv from.

Its version picks the Python patch release and the OpenSSL compiled into it, so ``apt
upgrade`` patches neither: a newer uv does.
"""

DEFAULT_DISTRO_CODENAME = "resolute"
"""Release of :data:`DEFAULT_BASE_IMAGE`, which runtime package names are chosen for.

Stated beside the image it belongs to, because a base image does not always say its
release: ``debian:stable-slim`` and a digest-only reference name none.
"""


def _from_settings(key: str) -> str | None:
    """Look up a dotted key in the active Dynaconf settings, if available."""
    try:
        from scalo.config import settings
    except Exception:
        return None
    try:
        value = settings.get(key)
    except Exception:
        return None
    if value is None:
        return None
    text = str(value)
    return text if text else None


def image_registry_from_cascade() -> str | None:
    """Read the publish-target image registry from the config cascade.

    Reads ``deployment.image_registry`` from the Dynaconf cascade. ``None``
    when it is not set or empty, or when config isn't loaded -- there is no
    default registry, so the caller names its own::

        registry = image_registry_from_cascade() or "registry.example.com/team"

    Returns:
        The registry, or ``None`` when the cascade names none.
    """
    return _from_settings("deployment.image_registry")


def base_image_from_cascade() -> str:
    """Read the runtime base image from the config cascade.

    Reads ``deployment.base_image``. Falls back to ``DEFAULT_BASE_IMAGE``.
    """
    return _from_settings("deployment.base_image") or DEFAULT_BASE_IMAGE


__all__ = [
    "DEFAULT_BASE_IMAGE",
    "DEFAULT_BUILDER_IMAGE",
    "DEFAULT_DISTRO_CODENAME",
    "DEFAULT_PYTHON_VERSION",
    "DEFAULT_UV_IMAGE",
    "base_image_from_cascade",
    "image_registry_from_cascade",
]
