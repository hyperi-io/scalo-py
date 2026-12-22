#  Project:   scalo
#  File:      tests/unit/test_scrub_resolver.py
#  Purpose:   Tests for resolve_scrubber() -- config + kwargs -> Scrubber
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the scrubber resolver -- priority order, legacy mapping,
new schema parsing."""

import pytest

from scalo.logger.scrub import (
    LayeredScrubber,
    NoOpScrubber,
    ScrubConfig,
    SecretsConfig,
)
from scalo.logger.scrub_resolver import (
    _legacy_to_scrub_config,
    parse_scrub_config,
    resolve_scrubber,
)

# ---------------------------------------------------------------------------
# Priority order (highest wins)
# ---------------------------------------------------------------------------


class TestResolverPriority:
    def test_explicit_scrubber_wins(self):
        mock = NoOpScrubber()
        result = resolve_scrubber(
            scrubber=mock,
            scrub_config=ScrubConfig(enabled=False),  # ignored
            mask_sensitive=False,  # ignored
            config_dict={"scrub": {"enabled": False}},  # ignored
        )
        assert result is mock

    def test_scrub_config_wins_over_legacy(self):
        # ScrubConfig arg takes priority over legacy kwargs and config
        cfg = ScrubConfig(secrets=SecretsConfig(enabled=False))
        result = resolve_scrubber(
            scrub_config=cfg,
            mask_sensitive=True,  # legacy ignored
            config_dict={"mask_sensitive_data": True},  # legacy config ignored
        )
        assert isinstance(result, LayeredScrubber)
        # secrets disabled per the ScrubConfig
        assert result.config.secrets.enabled is False

    def test_legacy_kwargs_win_over_config_dict(self):
        result = resolve_scrubber(
            mask_sensitive=False,
            config_dict={"scrub": {"enabled": True}},  # ignored
        )
        # mask_sensitive=False -> ScrubConfig(enabled=False)
        assert isinstance(result, LayeredScrubber)
        assert result.config.enabled is False

    def test_new_schema_wins_over_legacy_in_config(self):
        # Both new and legacy keys present -- new wins, no deprecation warning
        import warnings as _w

        with _w.catch_warnings(record=True) as captured:
            _w.simplefilter("always")
            result = resolve_scrubber(
                config_dict={
                    "scrub": {"enabled": True},
                    "mask_sensitive_data": False,  # legacy -- ignored
                }
            )
        assert not any(issubclass(w.category, DeprecationWarning) for w in captured)
        assert isinstance(result, LayeredScrubber)
        assert result.config.enabled is True

    def test_legacy_config_emits_deprecation(self):
        with pytest.warns(DeprecationWarning, match="deprecated"):
            resolve_scrubber(config_dict={"mask_sensitive_data": True})

    def test_defaults_when_nothing_provided(self):
        result = resolve_scrubber()
        assert isinstance(result, LayeredScrubber)
        assert result.config.enabled is True


# ---------------------------------------------------------------------------
# Legacy -> ScrubConfig mapping
# ---------------------------------------------------------------------------


class TestLegacyMapping:
    def test_mask_sensitive_false_disables_all(self):
        cfg = _legacy_to_scrub_config(mask_sensitive=False, masking_level=None)
        assert cfg.enabled is False

    def test_masking_level_simple(self):
        cfg = _legacy_to_scrub_config(mask_sensitive=True, masking_level="simple")
        # simple = field-name only, no PII layer
        assert cfg.pii.enabled is False
        assert cfg.fields.enabled is True
        assert cfg.secrets.enabled is True

    def test_masking_level_advanced(self):
        cfg = _legacy_to_scrub_config(mask_sensitive=True, masking_level="advanced")
        assert cfg.pii.enabled is True

    def test_masking_level_advanced_ner_deprecated(self):
        # advanced-ner was the NLP/NER tier -- now deprecated, degrades to advanced
        with pytest.warns(DeprecationWarning, match="NLP/NER scrubbing"):
            cfg = _legacy_to_scrub_config(mask_sensitive=True, masking_level="advanced-ner")
        assert cfg.pii.enabled is True

    def test_masking_level_presidio_deprecated(self):
        # presidio was a legacy alias for advanced-ner -- same deprecation path
        with pytest.warns(DeprecationWarning, match="NLP/NER scrubbing"):
            cfg = _legacy_to_scrub_config(mask_sensitive=True, masking_level="presidio")
        assert cfg.pii.enabled is True

    def test_unknown_masking_level_warns(self):
        with pytest.warns(UserWarning, match="not recognised"):
            cfg = _legacy_to_scrub_config(mask_sensitive=True, masking_level="bogus")
        # Falls back to defaults
        assert cfg.enabled is True


# ---------------------------------------------------------------------------
# New schema parsing
# ---------------------------------------------------------------------------


class TestSchemaParsing:
    def test_empty_dict_gives_defaults(self):
        cfg = parse_scrub_config({})
        assert cfg.enabled is True
        assert cfg.observe_only is False
        assert cfg.pii.enabled is True
        assert cfg.log_levels.trace is True

    def test_master_disable(self):
        cfg = parse_scrub_config({"enabled": False})
        assert cfg.enabled is False

    def test_observe_only(self):
        cfg = parse_scrub_config({"observe_only": True})
        assert cfg.observe_only is True

    def test_secrets_patterns(self):
        cfg = parse_scrub_config({"secrets": {"patterns": "minimal"}})
        assert cfg.secrets.patterns == "minimal"

    def test_secrets_exclude_rules_list(self):
        cfg = parse_scrub_config({"secrets": {"exclude_rules": ["generic-api-key"]}})
        assert cfg.secrets.exclude_rules == frozenset({"generic-api-key"})

    def test_secrets_exclude_rules_csv_string(self):
        # Env-var convenience -- comma-separated string converts to a set
        cfg = parse_scrub_config({"secrets": {"exclude_rules": "generic-api-key, jwt"}})
        assert cfg.secrets.exclude_rules == frozenset({"generic-api-key", "jwt"})

    def test_secrets_exclude_rules_default_empty(self):
        assert parse_scrub_config({}).secrets.exclude_rules == frozenset()

    def test_config_dict_exclusion_reaches_the_scrubber(self):
        # The cascade key has to change what the built scrubber does, not only the parsed config.
        line = "Renamed config keys in .hyperi-ci.yaml: publish.binaries -> release.binaries"
        scrubber = resolve_scrubber(config_dict={"scrub": {"secrets": {"exclude_rules": ["generic-api-key"]}}})
        assert scrubber.scrub(line) == line

    def test_pii_nlp_key_in_legacy_config_silently_ignored(self):
        # Legacy configs may still carry `pii.nlp = true`. The resolver
        # silently drops it (NLP/NER was dropped from scope) and the
        # rest of the PiiConfig still parses correctly.
        cfg = parse_scrub_config({"pii": {"nlp": True, "enabled": True}})
        assert cfg.pii.enabled is True
        assert not hasattr(cfg.pii, "nlp")

    def test_log_levels_off_trace_on_others(self):
        cfg = parse_scrub_config({"log_levels": {"trace": False, "debug": True, "info": True}})
        assert cfg.log_levels.trace is False
        assert cfg.log_levels.debug is True
        assert cfg.log_levels.info is True

    def test_bool_coercion_from_strings(self):
        # Env vars come through as strings
        cfg = parse_scrub_config({"enabled": "true", "observe_only": "yes"})
        assert cfg.enabled is True
        assert cfg.observe_only is True

        cfg2 = parse_scrub_config({"enabled": "false", "observe_only": "0"})
        assert cfg2.enabled is False
        assert cfg2.observe_only is False

    def test_unknown_keys_ignored(self):
        cfg = parse_scrub_config({"bogus": True, "enabled": True})
        assert cfg.enabled is True

    @pytest.mark.parametrize("bare", [True, "on", 3, ["enabled"]])
    def test_a_bare_value_for_the_section_is_rejected(self, bare):
        with pytest.raises(TypeError, match="logger.scrub must be a mapping"):
            parse_scrub_config(bare)

    def test_grippos_options_parse_under_their_own_names(self):
        cfg = parse_scrub_config(
            {
                "allow": [{"regexes": ["ops@example\\.com"]}],
                "allow_rules": [{"rules": ["email"], "stopwords": ["example"]}],
                "allow_marker": "honour",
                "observe_rules": "email, phone",
                "log_fp": "all",
                "skip_log_fp": ["digit_columns"],
                "except_fields": ["audit.*"],
                "pii": {"regions": ["au"]},
                "secrets": {"config_file": "/etc/app/gitleaks.toml"},
            }
        )
        assert cfg.allow == ({"regexes": ["ops@example\\.com"]},)
        assert cfg.allow_rules == ({"rules": ["email"], "stopwords": ["example"]},)
        assert cfg.allow_marker == "honour"
        assert cfg.observe_rules == ("email", "phone")
        assert cfg.log_fp == "all"
        assert cfg.skip_log_fp == ("digit_columns",)
        assert cfg.except_fields == ("audit.*",)
        assert cfg.pii.regions == ("au",)
        assert cfg.secrets.config_file == "/etc/app/gitleaks.toml"

    def test_grippos_options_default_to_grippos_defaults(self):
        cfg = parse_scrub_config({})
        assert (cfg.allow, cfg.allow_rules, cfg.observe_rules, cfg.except_fields) == ((), (), (), ())
        assert (cfg.allow_marker, cfg.log_fp, cfg.skip_log_fp) == ("ignore", (), ())
        assert (cfg.pii.regions, cfg.secrets.config_file) == ((), None)

    @pytest.mark.parametrize(
        ("section", "error", "match"),
        [
            pytest.param({"allow": {"regexes": ["x"]}}, TypeError, "allow must be a list of mappings", id="allow-bare"),
            pytest.param(
                {"allow_rules": ["email"]}, TypeError, "allow_rules must be a list of mappings", id="rules-str"
            ),
            pytest.param({"allow_marker": "yes"}, ValueError, "allow_marker is 'ignore' or 'honour'", id="marker"),
        ],
    )
    def test_a_malformed_grippo_option_is_rejected(self, section, error, match):
        with pytest.raises(error, match=match):
            parse_scrub_config(section)


# ---------------------------------------------------------------------------
# Log-level gating via _scrub_level_enabled
# ---------------------------------------------------------------------------


from scalo.logger.logger import _scrub_level_enabled
from scalo.logger.scrub import LogLevelsConfig


class TestLogLevelGate:
    @pytest.mark.parametrize("level", ["TRACE", "trace", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"])
    def test_every_level_is_scrubbed_by_default(self, level):
        assert _scrub_level_enabled(level, LogLevelsConfig()) is True

    def test_trace_can_be_turned_off(self):
        gates = LogLevelsConfig(trace=False)
        assert _scrub_level_enabled("TRACE", gates) is False
        assert _scrub_level_enabled("trace", gates) is False  # case-insensitive

    def test_info_enabled_by_default(self):
        assert _scrub_level_enabled("INFO", LogLevelsConfig()) is True

    def test_warning_maps_to_warn(self):
        gates = LogLevelsConfig(warn=False)
        assert _scrub_level_enabled("WARNING", gates) is False

    def test_critical_maps_to_error(self):
        gates = LogLevelsConfig(error=False)
        assert _scrub_level_enabled("CRITICAL", gates) is False
        assert _scrub_level_enabled("ERROR", gates) is False

    def test_success_maps_to_info(self):
        # loguru's SUCCESS level is INFO-grade
        gates = LogLevelsConfig(info=False)
        assert _scrub_level_enabled("SUCCESS", gates) is False

    def test_unknown_level_defaults_to_info(self):
        gates = LogLevelsConfig(info=False)
        assert _scrub_level_enabled("UNKNOWN_LEVEL", gates) is False


@pytest.mark.parametrize(
    ("section", "key"),
    [
        ({"enabled": "ture"}, "logger.scrub.enabled"),
        ({"enabled": "enabled"}, "logger.scrub.enabled"),
        ({"enabled": 2}, "logger.scrub.enabled"),
        ({"secrets": {"enabled": "nope"}}, "logger.scrub.secrets.enabled"),
        ({"pii": {"validators": {"email": "nope"}}}, "logger.scrub.pii.validators.email"),
        ({"log_levels": {"error": "nope"}}, "logger.scrub.log_levels.error"),
    ],
)
def test_an_unreadable_scrub_bool_stops_startup_naming_its_key(section, key):
    with pytest.raises(ValueError, match=key.replace(".", r"\.")):
        parse_scrub_config(section)


@pytest.mark.parametrize(
    ("raw", "enabled"),
    [("", True), ("  ", True), (None, True), ("off", False), ("FALSE", False), (0, False), ("yes", True), (1, True)],
)
def test_a_scrub_bool_reads_as_yaml_and_the_env_spell_it(raw, enabled):
    assert parse_scrub_config({"enabled": raw}).enabled is enabled
