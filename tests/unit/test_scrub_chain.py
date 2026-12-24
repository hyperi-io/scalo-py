#  Project:   scalo
#  File:      tests/unit/test_scrub_chain.py
#  Purpose:   Tests for the Scrubber protocol, LayeredScrubber, NoOpScrubber and ScrubConfig
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the scrubber protocol, NoOpScrubber, LayeredScrubber and ScrubConfig defaults."""

import hashlib
import hmac
import re

import grippo
import pytest
from common.fake_secrets import github_classic_pat
from common.grippo_panics import PanicsOnBuild

from scalo.logger.filters import SensitiveDataFilter
from scalo.logger.scrub import (
    LayeredScrubber,
    NoOpScrubber,
    PiiConfig,
    PiiValidatorsConfig,
    Scrubber,
    ScrubConfig,
    SecretsConfig,
)

# ---------------------------------------------------------------------------
# Protocol satisfaction
# ---------------------------------------------------------------------------


class TestScrubberProtocol:
    def test_noop_satisfies_protocol(self):
        assert isinstance(NoOpScrubber(), Scrubber)

    def test_layered_satisfies_protocol(self):
        assert isinstance(LayeredScrubber(), Scrubber)

    def test_plain_callable_does_not(self):
        # The Protocol requires a `scrub` METHOD, not a callable.
        assert not isinstance(lambda t: t, Scrubber)

    def test_any_class_with_scrub_method_satisfies_protocol(self):
        class _CustomScrubber:
            def scrub(self, text: str) -> str:
                return text.upper()

        assert isinstance(_CustomScrubber(), Scrubber)


# ---------------------------------------------------------------------------
# NoOpScrubber
# ---------------------------------------------------------------------------


class TestNoOpScrubber:
    def test_passes_through(self):
        s = NoOpScrubber()
        assert s.scrub("any text with password=hunter2") == "any text with password=hunter2"

    def test_empty_string(self):
        assert NoOpScrubber().scrub("") == ""

    def test_repr(self):
        assert repr(NoOpScrubber()) == "NoOpScrubber()"


# ---------------------------------------------------------------------------
# ScrubConfig -- defaults
# ---------------------------------------------------------------------------


class TestScrubConfigDefaults:
    def test_top_level_defaults(self):
        c = ScrubConfig()
        assert c.enabled is True
        assert c.observe_only is False
        assert c.hash_redaction is False

    def test_fields_enabled_by_default(self):
        assert ScrubConfig().fields.enabled is True

    def test_secrets_defaults(self):
        s = ScrubConfig().secrets
        assert s.enabled is True
        assert s.patterns == "gitleaks"
        assert s.entropy_filter is False
        assert s.token_efficiency is False

    def test_pii_defaults(self):
        p = ScrubConfig().pii
        assert p.enabled is True
        assert p.token_efficiency is False
        assert p.regions == ()
        # No `nlp` attribute -- NLP/NER was dropped from scope

    def test_pii_validators_all_default_true(self):
        v = ScrubConfig().pii.validators
        assert v.credit_card is True
        assert v.iban is True
        assert v.email is True
        assert v.phone is True

    def test_log_levels_defaults(self):
        lev = ScrubConfig().log_levels
        assert lev.error is True
        assert lev.warn is True
        assert lev.info is True
        assert lev.debug is True
        # every level is scrubbed by default, TRACE included
        assert lev.trace is True

    def test_overrides(self):
        c = ScrubConfig(
            observe_only=True,
            pii=PiiConfig(validators=PiiValidatorsConfig(email=False)),
            secrets=SecretsConfig(patterns="minimal"),
        )
        assert c.observe_only is True
        assert c.pii.validators.email is False
        assert c.pii.validators.credit_card is True  # untouched defaults still apply
        assert c.secrets.patterns == "minimal"


# ---------------------------------------------------------------------------
# LayeredScrubber -- credential terms, hashing, record fields
# ---------------------------------------------------------------------------


class TestLayeredScrubberTerms:
    @pytest.mark.parametrize("term", ["chain_scrub_term", "\u5bc6\u7801"], ids=["ascii", "cjk"])
    def test_a_field_added_after_the_first_scrub_masks_from_then_on(self, term):
        s = LayeredScrubber()
        assert s.scrub(f"{term}=abc") == f"{term}=abc"
        compiled = s._rules
        SensitiveDataFilter.add_sensitive_fields({term})
        try:
            assert s.scrub(f"{term}=abc") == f"{term}=[CREDENTIAL_FIELD_REDACTED]"
            assert s._rules is compiled, "a new term builds a policy over the rules already compiled"
        finally:
            SensitiveDataFilter._custom_fields.discard(term)
            SensitiveDataFilter._generation += 1


class TestLayeredScrubberRegions:
    """``pii.regions`` hands grippo its region codes, so scalo holds no region's checks itself."""

    @staticmethod
    def _rules(config: ScrubConfig) -> set[str]:
        s = LayeredScrubber(config)
        s.scrub("x")
        assert s._rules is not None
        return {rule.rule for rule in s._rules.rules()}

    @pytest.mark.parametrize("region", grippo.PII_REGIONS)
    def test_a_region_adds_grippos_checks_for_it(self, region):
        without = self._rules(ScrubConfig())
        with_region = self._rules(ScrubConfig(pii=PiiConfig(regions=(region,))))
        assert with_region > without

    def test_pii_off_adds_no_region(self):
        config = ScrubConfig(pii=PiiConfig(enabled=False, regions=grippo.PII_REGIONS))
        assert self._rules(config) == self._rules(ScrubConfig(pii=PiiConfig(enabled=False)))

    @pytest.mark.parametrize("regions", [("zz",), ("AU",), ("",)], ids=["unknown", "upper-case", "empty"])
    def test_a_region_grippo_lacks_fails_the_build(self, regions):
        with pytest.raises(ValueError, match="pii regions"):
            LayeredScrubber(ScrubConfig(pii=PiiConfig(regions=regions)))


class TestLayeredScrubberGrippoOptions:
    """Each grippo option the config names reaches the policy, and one grippo rejects fails the build."""

    @pytest.mark.parametrize(
        ("config", "text", "expected"),
        [
            pytest.param(
                ScrubConfig(allow=({"regexes": [r"ops@example\.com"]},)),
                "to ops@example.com and a@example.com",
                "to ops@example.com and [EMAIL_REDACTED]",
                id="allow",
            ),
            pytest.param(
                ScrubConfig(allow_rules=({"rules": ["email"], "stopwords": ["example"]},)),
                "to ops@example.com and a@foo.org",
                "to ops@example.com and [EMAIL_REDACTED]",
                id="allow-rules",
            ),
            pytest.param(
                ScrubConfig(allow_rules=({"rules": "email", "stopwords": ["example"]},)),
                "to ops@example.com",
                "to ops@example.com",
                id="allow-rules-one-id",
            ),
            pytest.param(ScrubConfig(observe_rules=("email",)), "to a@foo.org", "to a@foo.org", id="observe"),
            pytest.param(ScrubConfig(), "to a@foo.org", "to [EMAIL_REDACTED]", id="defaults"),
        ],
    )
    def test_an_option_changes_what_text_keeps(self, config, text, expected):
        assert LayeredScrubber(config).scrub(text) == expected

    @pytest.mark.parametrize(("marker", "kept"), [("honour", True), ("ignore", False)])
    def test_allow_marker_decides_whether_a_marked_line_keeps_its_secret(self, marker, kept):
        token = github_classic_pat()
        out = LayeredScrubber(ScrubConfig(allow_marker=marker)).scrub(f"key {token} gitleaks:allow")
        assert (token in out) is kept

    @pytest.mark.parametrize("names_only", [False, True], ids=["full", "names-only"])
    def test_an_excepted_field_path_is_left_as_written(self, names_only):
        value = {"debug": {"password": "x", "note": "a@example.com"}, "password": "y"}
        out = LayeredScrubber(ScrubConfig(except_fields=("debug.*",))).scrub_value(
            value, names_only=names_only, max_depth=8, max_strings=64
        )
        assert out == {"debug": {"password": "x", "note": "a@example.com"}, "password": "[CREDENTIAL_FIELD_REDACTED]"}

    def test_a_gitleaks_file_replaces_grippos_bundled_rules(self, tmp_path):
        rules = tmp_path / "gitleaks.toml"
        rules.write_text("[[rules]]\nid = \"custom-token\"\nregex = '''tok_[a-z]{8}'''\nkeywords = [\"tok_\"]\n")
        token = github_classic_pat()
        out = LayeredScrubber(ScrubConfig(secrets=SecretsConfig(config_file=str(rules)))).scrub(f"tok_abcdefgh {token}")
        assert out == f"[CUSTOM_TOKEN_REDACTED] {token}"

    def test_a_missing_gitleaks_file_fails_the_build(self, tmp_path):
        with pytest.raises(OSError):
            LayeredScrubber(ScrubConfig(secrets=SecretsConfig(config_file=str(tmp_path / "absent.toml"))))

    @pytest.mark.parametrize(
        ("rules", "patterns"),
        [
            pytest.param("[[rules]]\nid = \"bad\"\nregex = '''tok_[a-z'''\n", "gitleaks", id="bad-regex"),
            pytest.param("[[rules]]\nid = \"custom-token\"\nregex = '''tok_[a-z]{8}'''\n", "minimal", id="minimal"),
            pytest.param("[[rules\n", "gitleaks", id="not-toml"),
        ],
    )
    def test_a_gitleaks_file_that_cant_run_fails_the_build(self, tmp_path, rules, patterns):
        path = tmp_path / "gitleaks.toml"
        path.write_text(rules)
        with pytest.raises(ValueError):
            LayeredScrubber(ScrubConfig(secrets=SecretsConfig(patterns=patterns, config_file=str(path))))

    @pytest.mark.parametrize(
        ("config", "match"),
        [
            pytest.param(ScrubConfig(observe_rules=("nope",)), "unknown rule ids", id="observe-rule"),
            pytest.param(ScrubConfig(allow_rules=({"rules": ["nope"]},)), "unknown rule ids", id="allow-rule"),
            pytest.param(ScrubConfig(allow_rules=({"stopwords": ["x"]},)), "names no rules", id="allow-no-rules"),
            pytest.param(ScrubConfig(allow=({"bogus": "x"},)), "no key", id="allow-key"),
            pytest.param(ScrubConfig(log_fp=("nope",)), "LogFP", id="log-fp"),
            pytest.param(ScrubConfig(skip_log_fp=("nope",)), "LogFP", id="skip-log-fp"),
            pytest.param(ScrubConfig(except_fields=("a[",)), "malformed", id="field-path"),
        ],
    )
    def test_an_option_grippo_rejects_fails_the_build(self, config, match):
        with pytest.raises(ValueError, match=match):
            LayeredScrubber(config)

    @pytest.mark.parametrize("log_fp", ["all", ("epoch_ms", "digest")])
    def test_log_fp_selections_grippo_takes_build(self, log_fp):
        assert LayeredScrubber(ScrubConfig(log_fp=log_fp, skip_log_fp=("digit_columns",))).scrub("x") == "x"

    def test_every_scrub_is_a_policy_and_builds_no_scrubber_of_its_own(self, monkeypatch):
        monkeypatch.setattr(grippo, "Scrubber", PanicsOnBuild)
        s = LayeredScrubber()
        assert s.scrub("password=y") == "password=[CREDENTIAL_FIELD_REDACTED]"
        out = s.scrub_value({"password": "y"}, names_only=True, max_depth=8, max_strings=64)
        assert out == {"password": "[CREDENTIAL_FIELD_REDACTED]"}


class TestLayeredScrubberHash:
    def test_the_same_value_hashes_the_same_and_another_differently(self, monkeypatch):
        monkeypatch.setenv("LOG_SCRUB_HASH_KEY", "x" * 20)
        s = LayeredScrubber(ScrubConfig(hash_redaction=True))
        first, again, other = (
            s.scrub(f"to {address}") for address in ("a@example.com", "a@example.com", "b@example.com")
        )
        assert first == again != other
        assert re.fullmatch(r"to \[EMAIL_[0-9a-f]{32}\]", first)

    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            ("fleet-key-0123456789abcdef", "[EMAIL_5831ac0167904199ee24c79e615720e9]"),
            ("x" * 200, "[EMAIL_2639fb8ba04dbc722f378b163b660d7e]"),
        ],
    )
    def test_known_answers_from_the_configured_key(self, monkeypatch, key, expected):
        monkeypatch.setenv("LOG_SCRUB_HASH_KEY", key)
        assert LayeredScrubber(ScrubConfig(hash_redaction=True)).scrub("alice@example.com") == expected

    @pytest.mark.parametrize("key", ["k", "x" * 15, "é" * 7])
    def test_a_configured_key_under_16_bytes_is_rejected_at_build(self, monkeypatch, key):
        monkeypatch.setenv("LOG_SCRUB_HASH_KEY", key)
        with pytest.raises(ValueError, match="LOG_SCRUB_HASH_KEY is .* bytes"):
            LayeredScrubber(ScrubConfig(hash_redaction=True))

    def test_a_short_key_is_ignored_without_hash_redaction(self, monkeypatch):
        monkeypatch.setenv("LOG_SCRUB_HASH_KEY", "k")
        assert LayeredScrubber(ScrubConfig()).scrub("a@example.com") == "[EMAIL_REDACTED]"

    @pytest.mark.parametrize("key", [b"x" * 16, b"fleet-key-0123456789abcdef", b"x" * 200])
    def test_the_hash_is_hmac_sha384_of_the_value_truncated_to_32_hex(self, key):
        digest = hmac.new(key, b"alice@example.com", hashlib.sha384).hexdigest()[:32]
        hashed = grippo.Scrubber(layers=["pii"], redaction="hash", hash_key=key)
        assert hashed.scrub_text("alice@example.com")[0] == f"[EMAIL_{digest}]"

    def test_without_a_configured_key_each_scrubber_draws_its_own(self, monkeypatch):
        monkeypatch.delenv("LOG_SCRUB_HASH_KEY", raising=False)
        config = ScrubConfig(hash_redaction=True)
        assert LayeredScrubber(config).scrub("a@example.com") != LayeredScrubber(config).scrub("a@example.com")


class TestLayeredScrubberValue:
    """scrub_value reads a record's fields: credential values always, the rest as the config says."""

    FIELDS = {"password": "hunter2", "note": "password=hunter2", "to": "a@example.com"}

    def _value(self, scrubber, **kwargs):
        return scrubber.scrub_value(dict(self.FIELDS), max_depth=32, max_strings=64, **kwargs)

    def test_every_layer_reads_the_fields(self):
        assert self._value(LayeredScrubber()) == {
            "password": "[CREDENTIAL_FIELD_REDACTED]",
            "note": "password=[CREDENTIAL_FIELD_REDACTED]",
            "to": "[EMAIL_REDACTED]",
        }

    @pytest.mark.parametrize(
        ("config", "names_only"),
        [
            pytest.param(ScrubConfig(), True, id="names-only"),
            pytest.param(ScrubConfig(enabled=False), False, id="disabled"),
            pytest.param(ScrubConfig(observe_only=True), False, id="observe-only"),
        ],
    )
    def test_a_credential_name_masks_its_value_when_nothing_else_is_scrubbed(self, config, names_only):
        assert self._value(LayeredScrubber(config), names_only=names_only) == {
            "password": "[CREDENTIAL_FIELD_REDACTED]",
            "note": "password=hunter2",
            "to": "a@example.com",
        }


# ---------------------------------------------------------------------------
# LayeredScrubber -- repr
# ---------------------------------------------------------------------------


class TestLayeredScrubberRepr:
    def test_repr_lists_the_grippo_layers(self):
        r = repr(LayeredScrubber())
        assert "layers=['field', 'secret', 'text', 'pii']" in r
        assert "enabled=True" in r

    def test_repr_shows_observe_only(self):
        assert "observe_only=True" in repr(LayeredScrubber(config=ScrubConfig(observe_only=True)))
