#  Project:   scalo
#  File:      tests/unit/test_scrub_gitleaks_parity.py
#  Purpose:   The secret layer redacts what gitleaks reports and leaves what it allows
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Gitleaks' own rule vectors, run through grippo's secret layer one rule at a time.

``tests/fixtures/patterns/gitleaks_vectors.json`` holds the true and false positives
each upstream rule asserts about itself, compressed because GitHub push protection
rejects them in clear. A true positive has to be redacted and a false positive has to
come through unchanged, with the rule's entropy and allowlists and the global allowlist
applied.
"""

import base64
import json
import zlib
from pathlib import Path

import grippo
import pytest

from scalo.logger.scrub import FieldsConfig, PiiConfig, ScrubConfig, build_scrubber

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "patterns" / "gitleaks_vectors.json"


def _load_vectors() -> dict[str, dict[str, list[str]]]:
    packed = json.loads(_FIXTURE.read_text(encoding="utf-8"))["data"]
    return json.loads(zlib.decompress(base64.b64decode("".join(packed))))


_VECTORS = _load_vectors()


def _preview(vectors: list[str]) -> str:
    return "\n".join(f"  {v[:100]!r}" for v in vectors[:5])


@pytest.mark.parametrize("rule_id", sorted(_VECTORS))
def test_rule_agrees_with_gitleaks_on_its_own_vectors(rule_id: str) -> None:
    scrubber = grippo.Scrubber(layers=["secret"], only_rules=[rule_id])
    vectors = _VECTORS[rule_id]
    missed = [tp for tp in vectors["tp"] if scrubber.scrub_text_or_none(tp) is None]
    flagged = [fp for fp in vectors["fp"] if scrubber.scrub_text_or_none(fp) is not None]
    assert not missed, f"{rule_id}: {len(missed)} true positives left unredacted, first:\n{_preview(missed)}"
    assert not flagged, f"{rule_id}: {len(flagged)} false positives redacted, first:\n{_preview(flagged)}"


def test_the_bundled_global_allowlist_excuses_a_placeholder() -> None:
    # The global list allows ${VAR} style references and template placeholders.
    secrets_only = build_scrubber(ScrubConfig(fields=FieldsConfig(enabled=False), pii=PiiConfig(enabled=False)))
    text = 'password = "${DB_PASSWORD}"'
    assert secrets_only.scrub(text) == text
