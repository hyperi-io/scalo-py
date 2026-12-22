# --- Builder stage (reference; compose before the runtime stage) ---
FROM ubuntu:26.04 AS builder

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# This pin picks the Python patch release and the OpenSSL compiled into it.
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /usr/local/bin/uv

WORKDIR /app

# uv's own directory for Python is under root's home, which the runtime user can't read.
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy
# Compile bytecode at build time rather than on first import (startup).
ENV UV_COMPILE_BYTECODE=1
RUN uv python install --no-bin 3.15

# Phase 1: dependency manifests only, so this layer caches independently
# of source changes.
#
# UV_NO_BUILD is set on THIS command only, not as a stage-wide ENV:
# it must cover dependencies (a silent source build is invisible --
# green build, permanently slower service) but NOT the project, which
# is a local source tree with no wheel to install and would fail with
# "marked as --no-build but has no binary distribution". Note uv's
# naming trap: --no-build requires a wheel, --no-binary is the inverse.
COPY pyproject.toml uv.lock ./
RUN UV_NO_BUILD=1 uv sync --frozen --no-dev --no-install-project

# Phase 2: the project itself -- only this layer rebuilds on a source edit.
# The build backend reads the readme and license files the metadata names.
COPY src/ src/
COPY README* LICENSE* COPYING* NOTICE* ./
RUN uv sync --frozen --no-dev
