#  Project:   scalo
#  File:      tests/unit/test_scrub_factory.py
#  Purpose:   Tests for build_scrubber() and the layers each ScrubConfig toggle runs
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""build_scrubber() gives a LayeredScrubber, and each config toggle turns one grippo layer or rule on or off."""

import pytest
from common.fake_pii import au_abn_bare, au_abn_with_context, au_tfn_with_context, email, gb_iban, visa_card
from common.fake_secrets import aws_access_key, github_classic_pat, stripe_live_key

from scalo.logger.scrub import (
    FieldsConfig,
    LayeredScrubber,
    NationalIdsConfig,
    PiiConfig,
    PiiValidatorsConfig,
    Scrubber,
    ScrubConfig,
    SecretsConfig,
    build_scrubber,
)


def _gone(scrubber: LayeredScrubber, text: str, value: str) -> bool:
    """Return True when scrubbing ``text`` removes ``value`` from it."""
    return value not in scrubber.scrub(text)


class TestBuildScrubberDefaults:
    def test_returns_a_layered_scrubber(self):
        s = build_scrubber()
        assert isinstance(s, LayeredScrubber)
        assert isinstance(s, Scrubber)

    def test_none_config_uses_defaults(self):
        assert build_scrubber(None).config == ScrubConfig()

    @pytest.mark.parametrize(
        ("text", "value"),
        [
            pytest.param(f"AWS_ACCESS_KEY={aws_access_key()}", aws_access_key(), id="secret"),
            pytest.param("user logged in with password=hunter2", "hunter2", id="credential-pair"),
            pytest.param(f"contact {email()} please", email(), id="email"),
            pytest.param(f"paid with {visa_card().replace(' ', '-')}", visa_card().replace(" ", "-"), id="card"),
            pytest.param(au_abn_with_context(), au_abn_bare(), id="abn-with-its-keyword"),
        ],
    )
    def test_every_layer_runs_by_default(self, text, value):
        assert _gone(build_scrubber(), text, value)

    def test_an_abn_with_no_keyword_before_it_stays(self):
        bare = au_abn_bare().replace(" ", "")
        assert bare in build_scrubber().scrub(f"Request {bare} logged")

    def test_tokens_are_grippos_rule_tokens(self):
        out = build_scrubber().scrub(f"password=hunter2 {email()} {github_classic_pat()}")
        assert out == "password=[CREDENTIAL_FIELD_REDACTED] [EMAIL_REDACTED] [GITHUB_PAT_REDACTED]"


# (config, text, value, removed): each toggle turns exactly its own finding off.
_TOGGLES = [
    (ScrubConfig(secrets=SecretsConfig(enabled=False)), f"key {aws_access_key()}", aws_access_key(), False),
    (ScrubConfig(secrets=SecretsConfig(patterns="off")), f"key {aws_access_key()}", aws_access_key(), False),
    (ScrubConfig(secrets=SecretsConfig(patterns="minimal")), f"key {aws_access_key()}", aws_access_key(), True),
    (ScrubConfig(secrets=SecretsConfig(patterns="minimal")), f"key {stripe_live_key()}", stripe_live_key(), True),
    (
        ScrubConfig(secrets=SecretsConfig(exclude_rules=frozenset({"github-pat"}))),
        f"x {github_classic_pat()}",
        github_classic_pat(),
        False,
    ),
    (ScrubConfig(fields=FieldsConfig(enabled=False)), "password=hunter2", "hunter2", False),
    (ScrubConfig(pii=PiiConfig(enabled=False)), f"to {email()}", email(), False),
    (ScrubConfig(pii=PiiConfig(validators=PiiValidatorsConfig(email=False))), f"to {email()}", email(), False),
    (
        ScrubConfig(pii=PiiConfig(validators=PiiValidatorsConfig(credit_card=False))),
        f"paid {visa_card()}",
        visa_card(),
        False,
    ),
    (ScrubConfig(pii=PiiConfig(validators=PiiValidatorsConfig(iban=False))), f"iban {gb_iban()}", gb_iban(), False),
    (
        ScrubConfig(
            fields=FieldsConfig(enabled=False),
            pii=PiiConfig(validators=PiiValidatorsConfig(national_ids=NationalIdsConfig(enabled=[]))),
        ),
        au_abn_with_context(),
        au_abn_bare(),
        False,
    ),
    (
        ScrubConfig(
            fields=FieldsConfig(enabled=False),
            pii=PiiConfig(validators=PiiValidatorsConfig(national_ids=NationalIdsConfig(enabled=["AU", "us"]))),
        ),
        au_tfn_with_context(),
        au_tfn_with_context().split(": ")[-1],
        True,
    ),
]


class TestBuildScrubberToggles:
    @pytest.mark.parametrize(("config", "text", "value", "removed"), _TOGGLES)
    def test_each_toggle_runs_or_skips_its_own_layer(self, config, text, value, removed):
        assert _gone(build_scrubber(config), text, value) is removed

    def test_a_github_token_still_goes_with_generic_api_key_excluded(self):
        s = build_scrubber(ScrubConfig(secrets=SecretsConfig(exclude_rules=frozenset({"generic-api-key"}))))
        assert s.scrub(f"token {github_classic_pat()}") == "token [GITHUB_PAT_REDACTED]"

    def test_every_layer_off_leaves_text_alone(self):
        config = ScrubConfig(
            secrets=SecretsConfig(enabled=False), fields=FieldsConfig(enabled=False), pii=PiiConfig(enabled=False)
        )
        text = f"password=hunter2 {email()} {aws_access_key()}"
        assert build_scrubber(config).scrub(text) == text

    def test_observe_only_leaves_text_alone(self):
        assert build_scrubber(ScrubConfig(observe_only=True)).scrub("password=hunter2") == "password=hunter2"

    def test_master_disable_leaves_text_alone(self):
        text = f"password=hunter2 {email()}"
        assert build_scrubber(ScrubConfig(enabled=False)).scrub(text) == text


class TestBuildScrubberRefusals:
    @pytest.mark.parametrize("selector", ["detect-secrets", "detect-secrets-minimal"])
    def test_a_removed_selector_is_refused(self, selector):
        with pytest.raises(ValueError, match="was removed"):
            build_scrubber(ScrubConfig(secrets=SecretsConfig(patterns=selector)))

    def test_an_unknown_excluded_rule_warns_and_the_rest_still_run(self):
        with pytest.warns(RuntimeWarning, match="no-such-rule"):
            s = build_scrubber(ScrubConfig(secrets=SecretsConfig(exclude_rules=frozenset({"no-such-rule"}))))
        assert _gone(s, f"x {github_classic_pat()}", github_classic_pat())
