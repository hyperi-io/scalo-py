#  Project:   scalo
#  File:      tests/unit/test_credential_masking_parity.py
#  Purpose:   Run every case of the shared credential-masking corpus against scalo-py
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Every entry of the credential-masking corpus scalo-rs runs too, run against scalo-py.

The corpus is scalo-rs's ``crates/scalo/tests/fixtures/credential_masking_parity.json``,
vendored to ``tests/fixtures/patterns/`` by ``tools/vendor_patterns.sh``.
Placeholders are filled the way its ``_comment`` says, so no credential-shaped
literal sits on disk.
"""

import json
import logging
import sys
import tomllib
from pathlib import Path

import pytest
from common.fake_secrets import opaque_secret
from common.log_capture import LOGGER_ENV_VARS, StreamDouble, preserved_stdlib_logging
from grippo import mask_url_userinfo
from loguru import logger

from scalo.logger.filters import SensitiveDataFilter, is_credential_name
from scalo.logger.logger import setup
from scalo.logger.scrub import LayeredScrubber, PiiConfig, ScrubConfig, SecretsConfig, build_scrubber

CORPUS_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "patterns" / "credential_masking_parity.json"
CORPUS = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
SECRET = opaque_secret("credname")

# grippo's token for a value masked by its name.
MASK_VALUE = "[CREDENTIAL_FIELD_REDACTED]"

# Credential pairs alone: the text layer with the secret and PII layers off.
PAIRS = build_scrubber(ScrubConfig(secrets=SecretsConfig(enabled=False), pii=PiiConfig(enabled=False)))

# Cases scalo-rs and scalo-py both assert since the name and card rules narrowed. Its `supersedes` table replaces the expectation of the corpus cases it names.
NARROWING_PATH = CORPUS_PATH.with_name("narrowing_fixtures.toml")
NARROWING = tomllib.loads(NARROWING_PATH.read_text(encoding="utf-8"))
SUPERSEDED = {
    "text_cases": ("expected", NARROWING["supersedes"]["text_cases"]),
    "coarse_cases": ("should_mask", NARROWING["supersedes"]["coarse_cases"]),
}

SECTIONS = ("parent_cases", "text_cases", "url_cases", "structured_cases", "coarse_cases", "hash_cases")


def _fill(text: str, mask: str = MASK_VALUE) -> str:
    """Replace the corpus placeholders with the runtime secret, the window filler and ``mask``."""
    text = text.replace("{pw}", "p" + "@" + SECRET).replace("{secret}", SECRET).replace("{window}", "x" * 4096)
    return text.replace("{mask}", mask)


def _fill_value(value):
    """Fill the placeholders in every string of a JSON value."""
    return json.loads(_fill(json.dumps(value)))


def _cases(section: str) -> list:
    field, replaced = SUPERSEDED.get(section, ("", {}))
    return [
        pytest.param({**case, field: replaced[case["id"]]} if case["id"] in replaced else case, id=case["id"])
        for case in CORPUS[section]
    ]


def _names(*lists: str) -> list:
    return [pytest.param(name, id=f"{name_list}:{name}") for name_list in lists for name in CORPUS["names"][name_list]]


@pytest.fixture
def json_logger(monkeypatch):
    """Route the logger's JSON output to a stream the test reads back."""
    for name in LOGGER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    stream = StreamDouble(False)
    with preserved_stdlib_logging():
        monkeypatch.setattr(sys, "stderr", stream)
        setup(otel_tracing=False, log_format="json")
        yield stream
        logger.remove()


def test_every_superseded_case_is_in_the_corpus():
    for section, (_field, replaced) in SUPERSEDED.items():
        assert set(replaced) <= {case["id"] for case in CORPUS[section]}


@pytest.mark.parametrize("name", NARROWING["credential_names"]["credential"])
def test_a_name_ending_in_a_term_is_a_credential(name):
    assert is_credential_name(name)


@pytest.mark.parametrize("name", NARROWING["credential_names"]["not_credential"])
def test_a_name_with_a_term_inside_it_is_not_a_credential(name):
    assert not is_credential_name(name)


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=f"{case['name']}-under-{case['parent']}") for case in NARROWING["parent_cases"]]
)
def test_a_bare_name_is_a_credential_when_its_parent_is(case):
    assert is_credential_name(case["name"], case["parent"]) is case["credential"]


VALUE_CASES = [pytest.param(case, id=f"{case['name']}={case['value']}") for case in NARROWING["value_cases"]]


@pytest.mark.parametrize("case", VALUE_CASES)
def test_a_short_plural_name_keeps_a_number_in_text(case):
    text = f"{case['name']}={case['value']}"

    assert (PAIRS.scrub(text) != text) is case["masked"]


@pytest.mark.parametrize("case", VALUE_CASES)
def test_a_short_plural_name_keeps_a_number_in_a_dict(case):
    record = logging.LogRecord("corpus", logging.INFO, __file__, 0, {case["name"]: case["value"]}, None, None)
    SensitiveDataFilter().filter(record)
    masked = record.msg

    assert (masked[case["name"]] == MASK_VALUE) is case["masked"]


@pytest.mark.parametrize("case", VALUE_CASES)
def test_a_short_plural_name_keeps_a_number_in_a_record(json_logger, case):
    logger.warning("corpus", **{case["name"]: case["value"]})

    fields = json.loads(json_logger.getvalue().splitlines()[0])["fields"]
    assert (fields[case["name"]] == MASK_VALUE) is case["masked"]


@pytest.mark.parametrize(
    ("value", "is_number"),
    [
        ("4096", True),
        ("-1", True),
        ("3.14", True),
        (' "4096" ', True),
        ("4096.", False),
        (".5", False),
        ("1e5", False),
        ("12 34", False),
    ],
)
def test_a_number_is_digits_with_one_optional_fraction(value, is_number):
    name = "max_tokens"

    assert (PAIRS.scrub(f"{name}={value}") == f"{name}={value}") is is_number


@pytest.mark.parametrize("section", SECTIONS)
def test_every_section_holds_cases(section):
    assert CORPUS[section], f"{section} is empty"


@pytest.mark.parametrize("name", _names("credential", "spellings_of_api_key", "previous_scalo_rs_defaults"))
def test_a_credential_name_is_a_credential(name):
    assert is_credential_name(name)


@pytest.mark.parametrize("name", _names("shown", "no_term"))
def test_a_setting_name_is_not_a_credential(name):
    assert not is_credential_name(name)


@pytest.mark.parametrize("case", _cases("parent_cases"))
def test_a_parent_qualifies_only_a_bare_key_or_value(case):
    assert is_credential_name(case["name"], case["parent"]) is case["credential"]


@pytest.mark.parametrize("case", _cases("text_cases"))
def test_text_is_masked_as_the_corpus_says(case):
    assert PAIRS.scrub(_fill(case["input"])) == _fill(case["expected"])


@pytest.mark.parametrize("case", _cases("url_cases"))
def test_a_url_is_masked_as_the_corpus_says(case):
    mask = _fill(case["mask"])

    masked = mask_url_userinfo(_fill(case["input"]), mask, keep_user=case["keep_user"])

    assert masked == _fill(case["expected"], mask)


@pytest.mark.parametrize("case", _cases("coarse_cases"))
def test_a_coarse_case_is_masked_or_left_as_the_corpus_says(case):
    text = _fill(case["input"])

    assert (PAIRS.scrub(text) != text) is case["should_mask"]


@pytest.mark.parametrize("case", _cases("hash_cases"))
def test_a_value_is_hashed_as_the_corpus_says(monkeypatch, case):
    monkeypatch.setenv("LOG_SCRUB_HASH_KEY", case["key"])

    hashed = LayeredScrubber(ScrubConfig(hash_redaction=True))

    assert hashed.scrub(_fill(case["input"])) == _fill(case["expected"])


@pytest.mark.parametrize("case", _cases("structured_cases"))
def test_record_fields_are_masked_as_the_corpus_says(json_logger, case):
    expected = _fill_value(case["expected"])

    logger.warning("corpus", **_fill_value(case["input"]))

    lines = json_logger.getvalue().splitlines()
    assert len(lines) == 1, lines
    fields = json.loads(lines[0])["fields"]
    assert {key: fields.get(key) for key in expected} == expected
    assert SECRET not in json_logger.getvalue()
