#  Project:   scalo
#  File:      tests/unit/test_vendor_freshness.py
#  Purpose:   Fail a release whose vendored scalo-rs pin predates scalo-rs's latest release
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The vendored scalo-rs files come from scalo-rs's latest release or later.

``hyperi-ci vendor check`` compares each copy with its own lock, so a pin many
releases behind passes it. The full tier runs before every release, and its
allow-skip list holds no reason this test skips with, so a stale pin or an
unreachable GitHub API fails the release.
"""

import os
from pathlib import Path

import httpx2
import pytest
import yaml

pytestmark = pytest.mark.full

_REPO = "hyperi-io/scalo-rs"
_API = "https://api.github.com"
_CONFIG = Path(__file__).parents[2] / ".hyperi-ci.yaml"


def _pinned_ref() -> str:
    config = yaml.safe_load(_CONFIG.read_text())
    refs = [entry["ref"] for entry in config.get("vendor", []) if entry.get("source") == _REPO]
    if len(refs) != 1:
        raise AssertionError(f"expected one vendor entry for {_REPO} in .hyperi-ci.yaml, found {len(refs)}")
    return refs[0]


def _client() -> httpx2.Client:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx2.Client(base_url=_API, headers=headers, timeout=20.0)


def test_vendored_scalo_rs_is_at_or_after_its_latest_release():
    pin = _pinned_ref()
    try:
        with _client() as client:
            latest = client.get(f"/repos/{_REPO}/releases/latest")
            latest.raise_for_status()
            tag = latest.json()["tag_name"]
            compare = client.get(f"/repos/{_REPO}/compare/{tag}...{pin}")
            compare.raise_for_status()
            status = compare.json()["status"]
    except httpx2.HTTPError as error:
        pytest.skip(f"vendor freshness unknown, GitHub API unreachable: {error}")
    assert status in ("identical", "ahead"), (
        f"vendored {_REPO} pin {pin[:12]} is {status} its latest release {tag}: "
        f"set its ref in .hyperi-ci.yaml to {tag}'s commit and run `hyperi-ci vendor sync`"
    )
