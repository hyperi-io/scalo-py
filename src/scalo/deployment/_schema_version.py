# Project:   scalo
# File:      src/scalo/deployment/_schema_version.py
# Purpose:   The deployment contract's schema versions, importable without pydantic
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The deployment contract's schema versions."""

# Must equal scalo-rs's CONTRACT_SCHEMA_VERSION, the version data/contract.schema.json pins.
DEFAULT_SCHEMA_VERSION = 4
MAX_SUPPORTED_SCHEMA_VERSION = 4
