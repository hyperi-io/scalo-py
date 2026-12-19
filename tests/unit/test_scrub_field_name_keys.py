#  Project:   scalo
#  File:      tests/unit/test_scrub_field_name_keys.py
#  Purpose:   Credential-pair masking on env-style, TOML and INI keys
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""grippo's text layer masks a value whose key ends in a sensitive field.

Every value is built at runtime, so no secret-shaped literal sits in source.
"""

import string

import pytest

from scalo.logger.scrub import FieldsConfig, PiiConfig, ScrubConfig, SecretsConfig, build_scrubber

_ALNUM = string.ascii_letters + string.digits
_HEX = "0123456789abcdef"

# Mixed-case with 40 distinct characters: enough entropy for gitleaks generic-api-key to fire.
TOKEN = "".join(_ALNUM[(i * 7 + 3) % len(_ALNUM)] for i in range(40))
KEY_ID = "".join(_HEX[(i * 5 + 1) % len(_HEX)] for i in range(32))

_EXCLUDE_GENERIC = SecretsConfig(exclude_rules=frozenset({"generic-api-key"}))

MASK_VALUE = "[CREDENTIAL_FIELD_REDACTED]"

# Credential pairs alone: the text layer with the secret and PII layers off.
PAIRS = build_scrubber(ScrubConfig(secrets=SecretsConfig(enabled=False), pii=PiiConfig(enabled=False)))

DEPRECATION_LINE = "Renamed config keys in .hyperi-ci.yaml: publish.container -> release.container"

# (line, the value that must not survive, exact text-layer output)
SIX_LINES = [
    pytest.param(
        f"CARGO_REGISTRY_TOKEN={TOKEN}", TOKEN, f"CARGO_REGISTRY_TOKEN={MASK_VALUE}", id="cargo-registry-token-env"
    ),
    pytest.param(
        f"R2_SECRET_ACCESS_KEY={TOKEN}", TOKEN, f"R2_SECRET_ACCESS_KEY={MASK_VALUE}", id="r2-secret-access-key-env"
    ),
    pytest.param(f"R2_ACCESS_KEY_ID={KEY_ID}", KEY_ID, f"R2_ACCESS_KEY_ID={MASK_VALUE}", id="r2-access-key-id-env"),
    pytest.param(f"JFROG_TOKEN={TOKEN}", TOKEN, f"JFROG_TOKEN={MASK_VALUE}", id="jfrog-token-env"),
    pytest.param(f'token = "{TOKEN}"', TOKEN, f'token = "{MASK_VALUE}"', id="cargo-credentials-toml"),
    pytest.param(
        f"aws_secret_access_key = {TOKEN}", TOKEN, f"aws_secret_access_key = {MASK_VALUE}", id="aws-credentials-ini"
    ),
    pytest.param("Your otp: 482913", "482913", f"Your otp: {MASK_VALUE}", id="otp-after-word"),
    pytest.param("Card pin: 4821", "4821", f"Card pin: {MASK_VALUE}", id="pin-after-word"),
]

UNTOUCHED = [
    pytest.param(DEPRECATION_LINE, id="hyperi-ci-deprecation"),
    pytest.param("if token == expected_token:", id="comparison"),
    pytest.param("the password policy requires 12 characters", id="prose"),
    pytest.param("Did not pass: quality", id="prose-pass-after-word"),
    pytest.param("Tests pass: 12", id="prose-pass-count"),
    pytest.param("Basic auth: enabled", id="prose-auth-after-word"),
    pytest.param("partition_key=order_id&retries=3", id="unqualified-key"),
]

# A key that only contains a sensitive field keeps its value: a name is a credential only when its last words spell one.
NARROWED = [
    pytest.param("token_count=5", id="token-count"),
    pytest.param("max_tokens=4096", id="max-tokens"),
    pytest.param("mapping=raw_events->events_load", id="mapping"),
    pytest.param('{"tokenizer":"whitespace"}', id="tokenizer-json"),
    pytest.param('{"token_type":"Bearer","expires_in":3600}', id="token-type-json"),
    pytest.param("oauth=enabled", id="oauth"),
    pytest.param("author: alice", id="author"),
]


@pytest.fixture(scope="module", params=["default", "exclude-generic-api-key"])
def chain(request):
    """The composed scrubber, with and without gitleaks generic-api-key."""
    if request.param == "default":
        return build_scrubber()
    return build_scrubber(ScrubConfig(secrets=_EXCLUDE_GENERIC))


class TestSixLinesMasked:
    @pytest.mark.parametrize(("line", "value", "expected"), SIX_LINES)
    def test_masked_through_the_chain(self, chain, line, value, expected):
        assert value not in chain.scrub(line)

    @pytest.mark.parametrize(("line", "value", "expected"), SIX_LINES)
    def test_the_pair_output_keeps_the_key(self, line, value, expected):
        assert PAIRS.scrub(line) == expected

    @pytest.mark.parametrize(("line", "value", "expected"), SIX_LINES)
    def test_leak_without_the_text_layer_when_generic_api_key_is_excluded(self, line, value, expected):
        # The control: proves the text layer is what masks these once the generic rule is gone.
        no_fields = build_scrubber(ScrubConfig(secrets=_EXCLUDE_GENERIC, fields=FieldsConfig(enabled=False)))
        assert value in no_fields.scrub(line)


class TestKeyShapes:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            pytest.param(f'token = "{TOKEN[:12]} {TOKEN[12:]}"', f'token = "{MASK_VALUE}"', id="double-quoted-spaced"),
            pytest.param(f"token = '{TOKEN[:12]} {TOKEN[12:]}'", f"token = '{MASK_VALUE}'", id="single-quoted-spaced"),
            pytest.param(f'token="{TOKEN}"&page=2', f'token="{MASK_VALUE}"&page=2', id="quoted-form-value"),
            pytest.param(f'"token" = "{TOKEN}"', f'"token" = "{MASK_VALUE}"', id="toml-quoted-key"),
            pytest.param(f"--api-token={TOKEN}", f"--api-token={MASK_VALUE}", id="cli-flag"),
            pytest.param(f"token=\n{TOKEN[:8]}", f"token={MASK_VALUE}\n{TOKEN[:8]}", id="stops-at-newline"),
            pytest.param(f"token = \n{TOKEN[:8]}", f"token = {MASK_VALUE}\n{TOKEN[:8]}", id="spaced-stops-at-newline"),
            pytest.param("handler => 'token' => 'abc'", "handler => 'token' => 'abc'", id="fat-arrow-not-assignment"),
        ],
    )
    def test_equals_forms(self, line, expected):
        assert PAIRS.scrub(line) == expected

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            pytest.param(f"JFROG_TOKEN: {TOKEN}", f"JFROG_TOKEN: {MASK_VALUE}", id="yaml-env-key"),
            pytest.param(f"x-auth-token: {TOKEN}", f"x-auth-token: {MASK_VALUE}", id="http-header"),
            pytest.param(
                f'{{"CARGO_REGISTRY_TOKEN": "{TOKEN}"}}',
                f'{{"CARGO_REGISTRY_TOKEN": "{MASK_VALUE}"}}',
                id="json-env-key",
            ),
            pytest.param(f"{{'password': '{TOKEN}'}}", f"{{'password': '{MASK_VALUE}'}}", id="python-repr"),
        ],
    )
    def test_colon_forms(self, line, expected):
        assert PAIRS.scrub(line) == expected

    def test_field_in_the_key_masks_whatever_the_value(self):
        # The rule is the key's name, not the value's shape: a count under max_token still goes.
        assert PAIRS.scrub("max_token=5") == f"max_token={MASK_VALUE}"


class TestOrdinaryTextUntouched:
    @pytest.mark.parametrize("line", UNTOUCHED)
    def test_the_text_layer_leaves_it(self, line):
        assert PAIRS.scrub(line) == line

    @pytest.mark.parametrize("line", UNTOUCHED)
    def test_chain_without_generic_api_key_leaves_it(self, line):
        assert build_scrubber(ScrubConfig(secrets=_EXCLUDE_GENERIC)).scrub(line) == line


class TestNameNarrowing:
    @pytest.mark.parametrize("line", NARROWED)
    def test_a_key_containing_a_field_keeps_its_value(self, line):
        assert PAIRS.scrub(line) == line
