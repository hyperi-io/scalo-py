"""Tests for scalo logger filters: credential masking.

SensitiveDataFilter masks with grippo, so a masked value reads as grippo's
``[CREDENTIAL_FIELD_REDACTED]`` token. The throttle and RateLimitFilter are
tested in test_logger_rate_limit_filter.py.
"""

import io
import json
import logging

import pytest

from scalo.logger.filters import SENSITIVE_FIELDS, SensitiveDataFilter, is_credential_name

MASK_VALUE = "[CREDENTIAL_FIELD_REDACTED]"


def _mask(value, filter_inst: SensitiveDataFilter | None = None):
    """Return ``value`` as a stdlib record's message once the filter has run."""
    record = logging.LogRecord("filters", logging.INFO, __file__, 0, value, None, None)
    (filter_inst or SensitiveDataFilter()).filter(record)
    return record.msg


class TestSensitiveDataFilter:
    """Test the SensitiveDataFilter for log data masking."""

    def test_mask_password_key_value(self):
        """Test masking password in key=value format."""
        filter_inst = SensitiveDataFilter()

        cases = [
            ("password=secret123", f"password={MASK_VALUE}"),
            ("password=super_secret", f"password={MASK_VALUE}"),
            ("pwd=abc123", f"pwd={MASK_VALUE}"),
            ("passwd=test", f"passwd={MASK_VALUE}"),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    def test_mask_password_json(self):
        """Test masking password in JSON format."""
        filter_inst = SensitiveDataFilter()

        cases = [
            ('{"password":"secret"}', f'{{"password":"{MASK_VALUE}"}}'),
            ('{"password": "secret"}', f'{{"password": "{MASK_VALUE}"}}'),
            ('"password":"secret"', f'"password":"{MASK_VALUE}"'),
            ('password:"secret"', f'password:"{MASK_VALUE}"'),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    def test_mask_api_key(self):
        """Test masking API keys in various formats."""
        filter_inst = SensitiveDataFilter()

        cases = [
            ("api_key=sk-1234567890", f"api_key={MASK_VALUE}"),
            ("apikey=abc123", f"apikey={MASK_VALUE}"),
            ('"api_key":"sk-1234"', f'"api_key":"{MASK_VALUE}"'),
            ("api_key: sk-test", f"api_key: {MASK_VALUE}"),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    def test_mask_bearer_token(self):
        """Test masking bearer tokens."""
        filter_inst = SensitiveDataFilter()

        cases = [
            ("bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", f"bearer {MASK_VALUE}"),
            ("token=abc123xyz", f"token={MASK_VALUE}"),
            ("access_token=jwt-token-here", f"access_token={MASK_VALUE}"),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    @pytest.mark.parametrize(
        "credential",
        ["SSWS sentinel-ssws-4c1d", "Bearer sentinel-bearer-9e2a", "Basic c2VudGluZWwtYmFzaWMtN2Iz"],
        ids=["ssws", "bearer", "basic"],
    )
    @pytest.mark.parametrize(
        ("shape", "expected"),
        [
            ("Illegal header value b'{v}\\nX-Injected: 1'", f"Illegal header value b'{MASK_VALUE}'"),
            ("Illegal header value '{v}\\nX-Injected: 1'", f"Illegal header value '{MASK_VALUE}'"),
            ('Illegal header value b"{v}\\nX-Injected: it\'s"', f'Illegal header value b"{MASK_VALUE}"'),
            (
                "LocalProtocolError(\"Illegal header value b'{v}\\\\nX-Injected: 1'\")",
                f"LocalProtocolError(\"Illegal header value b'{MASK_VALUE}'\")",
            ),
            ("Illegal header value b'{v}", f"Illegal header value b'{MASK_VALUE}'"),
            ("return character(s) in header value: '{v}'", f"return character(s) in header value: '{MASK_VALUE}'"),
            ("Invalid header value b'{v}'", f"Invalid header value b'{MASK_VALUE}'"),
            (
                'net/http: invalid header field value "{v}" for key "X-Up"',
                f'net/http: invalid header field value "{MASK_VALUE}" for key "X-Up"',
            ),
        ],
        ids=[
            *("bytes-repr", "str-repr", "double-quoted", "inside-exception-repr", "unclosed"),
            *("requests", "http-client", "go"),
        ],
    )
    def test_mask_rejected_header_value(self, credential, shape, expected):
        """httpx, and each client named below, quotes a header value it rejects whole, so the value goes whatever its auth scheme."""
        result = _mask(shape.format(v=credential))

        assert result == expected
        assert credential.split()[1] not in result

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                r'400 Bad Request: {"detail":"{\u0022client_secret\u0022:\u0022sentinel-5b7e\u0022}"}',
                rf'400 Bad Request: {{"detail":"{{\u0022client_secret\u0022:\"{MASK_VALUE}\"}}"}}',
            ),
            (
                "GET /login?rd=%252Fcb%253Ftoken%253Dsentinel-5b7e HTTP/1.1",
                f"GET /login?rd=%252Fcb%253Ftoken%253D{MASK_VALUE} HTTP/1.1",
            ),
        ],
        ids=["escaped-quotes", "double-encoded-url"],
    )
    def test_mask_a_pair_with_an_encoded_quote_or_separator(self, text, expected):
        assert _mask(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ('Bearer "sentinel-5b7e"', f"Bearer {MASK_VALUE}"),
            ("sh -c 'password='\\''sentinel-5b7e'\\'' run'", f"sh -c 'password='{MASK_VALUE}'"),
            ('password="abc"x sentinel-5b7e next=1', f'password="{MASK_VALUE}"'),
            ('password="abc"user="bob"', f'password="{MASK_VALUE}"user="bob"'),
            ('X-Upstream: Basic "c2VudGluZWw6NWI3ZQ=="', f'X-Upstream: Basic "{MASK_VALUE}"'),
            ('X-Upstream: SSWS "c2VudGluZWw6NWI3ZQ=="', f'X-Upstream: SSWS "{MASK_VALUE}"'),
            (
                "ConvertTo-SecureString @'\nsentinel-5b7e\nsentinel-9c1d\n'@ -AsPlainText",
                f"ConvertTo-SecureString {MASK_VALUE}\n'@ -AsPlainText",
            ),
            (
                'ConvertTo-SecureString @"\nsentinel-5b7e\nsentinel-9c1d\n"@ -AsPlainText',
                f'ConvertTo-SecureString {MASK_VALUE}\n"@ -AsPlainText',
            ),
        ],
        ids=[
            *("bearer-quoted", "nested-quotes", "text-after-the-quote", "pair-after-the-quote"),
            *("basic-quoted", "ssws-quoted"),
            *("here-string", "here-string-expandable"),
        ],
    )
    def test_mask_a_quoted_or_multi_line_credential(self, text, expected):
        assert _mask(text) == expected

        body = _mask({"body": json.dumps({"why": text})})["body"]
        assert "sentinel" not in body
        assert "c2VudGluZWw6" not in body

    def test_mask_a_credential_named_beside_its_value(self):
        pair = json.dumps({"name": "password", "value": "sentinel-5b7e"})
        fields = {"body": pair, "HTTPHeaders": [{"Name": "Authorization", "Value": "sentinel-5b7e"}]}

        assert "sentinel-5b7e" not in str(_mask(fields))

    @pytest.mark.parametrize("name", ["TerminalSessionId", "MetadataHttpTokens", "p\u0430ssword", "p\u00e1ssword"])
    def test_a_name_that_holds_no_credential_is_left_alone(self, name):
        assert _mask(f"{name}=abc") == f"{name}=abc"

    @pytest.mark.parametrize("name", [r"pa\x73sword", "%70assword", r"api\_key"])
    def test_an_escaped_name_is_not_a_credential_name(self, name):
        assert _mask(f"{name}=abc") == f"{name}=abc"

    def test_refused_header_rule_leaves_other_text_alone(self):
        """Text that is not a refused header value is untouched by the rule."""
        text = "Illegal header name b'X Bad' and illegal header value without a quote"

        assert _mask(text) == text

    def test_mask_database_url(self):
        """Test masking passwords in database URLs."""
        filter_inst = SensitiveDataFilter()

        cases = [
            (
                "postgresql://user:secret@localhost/db",
                f"postgresql://user:{MASK_VALUE}@localhost/db",
            ),
            (
                "mysql://root:password123@host:3306/mydb",
                f"mysql://root:{MASK_VALUE}@host:3306/mydb",
            ),
            (
                "amqp://:password@broker.example.com/0",
                f"amqp://:{MASK_VALUE}@broker.example.com/0",
            ),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    def test_mask_secrets_in_dict(self):
        """Test masking sensitive fields in dictionaries."""
        filter_inst = SensitiveDataFilter()

        input_dict = {
            "username": "admin",
            "password": "secret123",
            "api_key": "sk-1234567890",
            "normal_field": "normal_value",
        }

        result = _mask(input_dict, filter_inst)

        assert result["username"] == "admin"  # Not sensitive
        assert result["password"] == MASK_VALUE
        assert result["api_key"] == MASK_VALUE
        assert result["normal_field"] == "normal_value"

    def test_mask_nested_dict(self):
        """Test masking sensitive fields in nested dictionaries."""
        filter_inst = SensitiveDataFilter()

        input_dict = {
            "config": {
                "database": {
                    "host": "localhost",
                    "password": "db_secret",
                },
                "api": {
                    "token": "api_token_123",
                },
            },
            "user": "admin",
        }

        result = _mask(input_dict, filter_inst)

        assert result["config"]["database"]["host"] == "localhost"
        assert result["config"]["database"]["password"] == MASK_VALUE
        assert result["config"]["api"]["token"] == MASK_VALUE
        assert result["user"] == "admin"

    def test_mask_list_of_dicts(self):
        """Test masking sensitive fields in lists of dictionaries."""
        filter_inst = SensitiveDataFilter()

        input_dict = {
            "users": [
                {"name": "alice", "password": "alice_pass"},
                {"name": "bob", "password": "bob_pass"},
            ]
        }

        result = _mask(input_dict, filter_inst)

        assert result["users"][0]["name"] == "alice"
        assert result["users"][0]["password"] == MASK_VALUE
        assert result["users"][1]["name"] == "bob"
        assert result["users"][1]["password"] == MASK_VALUE

    def test_mask_multiple_fields_in_string(self):
        """Test masking multiple sensitive fields in one string."""
        filter_inst = SensitiveDataFilter()

        input_text = "password=secret&api_key=sk-123&token=jwt-abc&username=admin"
        result = _mask(input_text, filter_inst)

        assert "password=" + MASK_VALUE in result
        assert "api_key=" + MASK_VALUE in result
        assert "token=" + MASK_VALUE in result
        assert "username=admin" in result  # username is NOT sensitive

    @pytest.mark.parametrize(
        ("text", "credential", "expected"),
        [
            ("authorization: Bearer {c}", "sentinel-bearer-3f1a", f"authorization: {MASK_VALUE}"),
            ("Authorization=Bearer {c}", "sentinel-bearer-8b2c", f"Authorization={MASK_VALUE}"),
            ('"authorization":"Bearer {c}"', "sentinel-bearer-5d7e", f'"authorization":"{MASK_VALUE}"'),
            ("Authorization: Basic {c}", "c2VudGluZWwtYmFzaWMtMWE", f"Authorization: {MASK_VALUE}"),
            ("authorization=Token {c} user=bob", "sentinel-token-6c4f", f"authorization={MASK_VALUE} user=bob"),
        ],
        ids=["colon-bearer", "equals-bearer", "json-bearer", "colon-basic", "equals-token-keeps-next"],
    )
    def test_mask_authorization_header(self, text, credential, expected):
        """The scheme and the credential after an authorization key go together, whatever the scheme."""
        result = _mask(text.format(c=credential))

        assert credential not in result
        assert result == expected

    def test_mask_aws_secrets(self):
        """Test masking AWS secret access keys."""
        filter_inst = SensitiveDataFilter()

        cases = [
            (
                "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                f"aws_secret_access_key={MASK_VALUE}",
            ),
            (
                "secret_access_key=abc123",
                f"secret_access_key={MASK_VALUE}",
            ),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    def test_mask_case_insensitive(self):
        """Test that masking is case-insensitive."""
        filter_inst = SensitiveDataFilter()

        cases = [
            ("PASSWORD=secret", f"PASSWORD={MASK_VALUE}"),
            ("Password=secret", f"Password={MASK_VALUE}"),
            ("PassWord=secret", f"PassWord={MASK_VALUE}"),
            ("API_KEY=sk-123", f"API_KEY={MASK_VALUE}"),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    def test_mask_preserves_non_sensitive(self):
        """Test that non-sensitive fields are preserved."""
        filter_inst = SensitiveDataFilter()

        input_text = "username=admin&region=ap-southeast-2&role=superuser"
        result = _mask(input_text, filter_inst)

        # These should NOT be masked
        assert "username=admin" in result
        assert "region=ap-southeast-2" in result
        assert "role=superuser" in result

    def test_custom_sensitive_fields_class_level(self):
        """Test adding custom sensitive fields at class level."""
        # Add custom field
        SensitiveDataFilter.add_sensitive_fields({"employee_id"})

        filter_inst = SensitiveDataFilter()
        input_text = "employee_id=123456&name=John"
        result = _mask(input_text, filter_inst)

        assert f"employee_id={MASK_VALUE}" in result
        assert "name=John" in result

        # Clean up
        SensitiveDataFilter._custom_fields.discard("employee_id")
        SensitiveDataFilter._generation += 1

    @pytest.mark.parametrize(
        "names",
        [
            [""],
            ["\uff3f\uff3f"],  # fullwidth underscores
            ["geheim", "--"],  # one bad name holds back the whole call
        ],
    )
    def test_custom_sensitive_fields_refuse_a_name_grippo_cannot_match(self, names):
        generation = SensitiveDataFilter._generation
        before = set(SensitiveDataFilter._custom_fields)

        with pytest.raises(ValueError, match="no letter or digit"):
            SensitiveDataFilter.add_sensitive_fields(names)
        with pytest.raises(ValueError, match="no letter or digit"):
            SensitiveDataFilter(extra_fields=names)
        with pytest.raises(ValueError, match="no letter or digit"):
            is_credential_name("id", extra=names)

        assert SensitiveDataFilter._custom_fields == before
        assert SensitiveDataFilter._generation == generation

    @pytest.mark.parametrize(
        ("name", "terms"),
        [
            ("\u043f\u0430\u0440\u043e\u043b\u044c", ["\u043f\u0430\u0440\u043e\u043b\u044c"]),  # Cyrillic
            ("\u5bc6\u7801", ["\u5bc6\u7801"]),  # CJK
            ("contrase\u00f1a", ["contrase\u00f1a"]),
            (
                "\u039a\u03a9\u0394\u0399\u039a\u038c\u03a3",
                ["\u039a\u03a9\u0394\u0399\u039a\u038c\u03a3"],
            ),  # Greek capitals, ending in sigma
            (
                "\u03ba\u03c9\u03b4\u03b9\u03ba\u03cc\u03c2",  # Greek, whose capital sigma has two small forms
                ["\u03ba\u03c9\u03b4\u03b9\u03ba\u03cc\u03c2", "\u03ba\u03c9\u03b4\u03b9\u03ba\u03cc\u03c3"],
            ),
        ],
    )
    def test_a_custom_field_in_any_script_masks(self, name, terms):
        filter_inst = SensitiveDataFilter(extra_fields=terms)

        assert _mask(f"db_{name}=abc", filter_inst) == f"db_{name}={MASK_VALUE}"
        assert _mask(f"{name.upper()}=abc", filter_inst) == f"{name.upper()}={MASK_VALUE}"
        assert is_credential_name(name, extra=terms)
        assert not is_credential_name("id", extra=terms)

    def test_a_custom_name_with_an_ascii_letter_is_taken_and_lower_cased_by_ascii_rules(self):
        assert SensitiveDataFilter(extra_fields=["Pa\xdfWort"])._instance_fields == {"pa\xdfwort"}
        assert is_credential_name("pa\xdfwort", extra=["PA\xdfWORT"])

    def test_custom_sensitive_fields_instance_level(self):
        """Test adding custom sensitive fields at instance level."""
        filter_inst = SensitiveDataFilter(extra_fields={"ssn", "credit_card"})

        input_text = "ssn=123-45-6789&credit_card=1234-5678-9012-3456&name=John"
        result = _mask(input_text, filter_inst)

        assert f"ssn={MASK_VALUE}" in result
        assert f"credit_card={MASK_VALUE}" in result
        assert "name=John" in result

    def test_all_default_sensitive_fields_covered(self):
        """Test that all default sensitive fields are properly masked."""
        filter_inst = SensitiveDataFilter()

        # Test a representative sample of all SENSITIVE_FIELDS
        test_fields = [
            "password",
            "token",
            "api_key",
            "secret",
            "authorization",
            "session_id",
            "private_key",
        ]

        for field in test_fields:
            assert field in SENSITIVE_FIELDS, f"{field} not in SENSITIVE_FIELDS"

            input_text = f"{field}=test_value"
            result = _mask(input_text, filter_inst)
            assert f"{field}={MASK_VALUE}" in result, f"Failed to mask {field}"

    def test_mask_complex_json_structure(self):
        """Test masking in complex nested JSON structures."""
        filter_inst = SensitiveDataFilter()

        input_dict = {
            "service": "api",
            "config": {
                "identity_provider": {  # A key holding "auth", as "authentication" does, is masked whole
                    "type": "oauth2",
                    "client_secret": "very_secret",
                    "access_token": "jwt_token_here",
                },
                "database": {
                    "host": "localhost",
                    "port": 5432,
                    "connection": {  # Changed from "credentials" (which is sensitive)
                        "username": "admin",
                        "password": "db_password",
                    },
                },
            },
            "metadata": {
                "created": "2025-11-07",
                "version": "1.0.0",
            },
        }

        result = _mask(input_dict, filter_inst)

        # Check that sensitive fields are masked
        assert result["config"]["identity_provider"]["client_secret"] == MASK_VALUE
        assert result["config"]["identity_provider"]["access_token"] == MASK_VALUE
        assert result["config"]["database"]["connection"]["password"] == MASK_VALUE

        # Check that non-sensitive fields are preserved
        assert result["service"] == "api"
        assert result["config"]["identity_provider"]["type"] == "oauth2"
        assert result["config"]["database"]["host"] == "localhost"
        assert result["config"]["database"]["port"] == 5432
        assert result["config"]["database"]["connection"]["username"] == "admin"
        assert result["metadata"]["created"] == "2025-11-07"

    def test_mask_form_encoded_data(self):
        """Test masking form-encoded data (application/x-www-form-urlencoded)."""
        filter_inst = SensitiveDataFilter()

        input_text = "username=admin&password=secret123&email=admin@example.com&token=jwt-abc"
        result = _mask(input_text, filter_inst)

        assert "username=admin" in result
        assert f"password={MASK_VALUE}" in result
        assert f"email={MASK_VALUE}" in result
        assert f"token={MASK_VALUE}" in result

    def test_mask_empty_values(self):
        """Test masking fields with empty values."""
        filter_inst = SensitiveDataFilter()

        cases = [
            ("password=", f"password={MASK_VALUE}"),
            ('{"password":""}', f'{{"password":"{MASK_VALUE}"}}'),
            ("token=&username=admin", f"token={MASK_VALUE}&username=admin"),
        ]

        for input_text, _expected in cases:
            result = _mask(input_text, filter_inst)
            assert MASK_VALUE in result, f"Failed for: {input_text}"

    def test_mask_special_characters_in_values(self):
        """Test masking values with special characters."""
        filter_inst = SensitiveDataFilter()

        cases = [
            ("password=p@ssw0rd!", f"password={MASK_VALUE}"),
            ("api_key=sk-123_ABC-xyz", f"api_key={MASK_VALUE}"),
            ("secret=$pec!al#Ch@rs", f"secret={MASK_VALUE}"),
        ]

        for input_text, expected in cases:
            result = _mask(input_text, filter_inst)
            assert result == expected, f"Failed for: {input_text}"

    def test_mask_mixed_formats_in_one_string(self):
        """Test masking when multiple formats are mixed in one string."""
        filter_inst = SensitiveDataFilter()

        input_text = (
            "Connecting to postgresql://user:secret@localhost/db "
            'with {"api_key":"sk-123","token":"jwt-abc"} '
            "and params password=test&username=admin"
        )

        result = _mask(input_text, filter_inst)

        # Database URL password should be masked
        assert f"user:{MASK_VALUE}@localhost" in result

        # JSON fields should be masked
        assert f'"api_key":"{MASK_VALUE}"' in result
        assert f'"token":"{MASK_VALUE}"' in result

        # Form data should be masked
        assert f"password={MASK_VALUE}" in result

        # Non-sensitive should be preserved
        assert "username=admin" in result

    def test_non_string_values_preserved(self):
        """Test that non-string values in dicts are preserved correctly."""
        filter_inst = SensitiveDataFilter()

        input_dict = {
            "count": 42,
            "ratio": 3.14,
            "enabled": True,
            "items": None,
            "password": "secret",
        }

        result = _mask(input_dict, filter_inst)

        assert result["count"] == 42
        assert result["ratio"] == 3.14
        assert result["enabled"] is True
        assert result["items"] is None
        assert result["password"] == MASK_VALUE


@pytest.mark.parametrize(
    ("template", "args", "kept", "expected"),
    [
        ("%d rows in %.2fs", (3, 1.5), (3, 1.5), "3 rows in 1.50s"),
        ("%(password)s ok", ({"password": "FAKEVALUE1"},), {"password": MASK_VALUE}, f"{MASK_VALUE} ok"),
        ("password=%s", ("FAKEVALUE2",), (), f"password={MASK_VALUE}"),
        ("token: %s for %s", ("FAKEVALUE3", "bob"), (), f"token: {MASK_VALUE} for bob"),
        ("password=%(p)s", ({"p": "FAKEVALUE4"},), (), f"password={MASK_VALUE}"),
        (
            "pair %s",
            ((1, "password=FAKEVALUE5"),),
            ((1, f"password={MASK_VALUE}"),),
            f"pair (1, 'password={MASK_VALUE}')",
        ),
        ("password=%s %s", ("FAKEVALUE6",), (), "<message not logged: TypeError while scrubbing it>"),
        ("%d left", ("FAKEVALUE7",), (), "<message not logged: TypeError while scrubbing it>"),
    ],
    ids=["numbers", "dict-key-name", "value", "two-args", "dict", "tuple-arg", "too-few-args", "wrong-type"],
)
def test_a_record_keeps_its_arguments_unless_the_line_needs_masking(template, args, kept, expected):
    """Masking the template alone ate a `%s`, and logging printed the raw arguments on stderr."""
    record = logging.LogRecord("filters", logging.INFO, __file__, 0, template, args, None)

    assert SensitiveDataFilter().filter(record) is True

    assert record.args == kept
    assert record.msg == (template if kept else expected)
    assert record.getMessage() == expected


def _logged_through(formatter: logging.Formatter, *call) -> str:
    """Return what a stdlib handler with the filter and ``formatter`` writes for ``log.info(*call)``."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    handler.addFilter(SensitiveDataFilter())
    log = logging.Logger("filters.handler")
    log.addHandler(handler)
    log.info(*call)
    return stream.getvalue()


def test_a_template_that_masking_would_break_leaves_no_secret_on_stderr(capsys):
    written = _logged_through(logging.Formatter("%(message)s"), "password=%s", "FAKEVALUE8")

    assert written == f"password={MASK_VALUE}\n"
    assert capsys.readouterr().err == ""


def test_a_formatter_that_reads_the_arguments_still_gets_them(capsys):
    """uvicorn's access formatter unpacks ``record.args`` into the request's five parts."""
    access = pytest.importorskip("uvicorn.logging").AccessFormatter(
        fmt="%(client_addr)s %(request_line)s %(status_code)s", use_colors=False
    )

    written = _logged_through(access, '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5", "GET", "/items", "1.1", 200)

    assert written == "127.0.0.1:5 GET /items HTTP/1.1 200 OK\n"
    assert capsys.readouterr().err == ""
