"""Credential specs resolve as scalo-rs's ``secrets::resolve`` does: one table per scheme, failures in the same table."""

import os
import threading
from dataclasses import replace

import pytest
from common.fake_secret_backends import running_fake_aws, running_fake_vault

from scalo.crypto import TlsException
from scalo.secrets import (
    CREDENTIAL_SCHEMES,
    AwsCredentialError,
    BadSpecError,
    FileCredentialError,
    MissingEnvVarError,
    ProviderError,
    VaultCredentialError,
    resolve,
    resolve_optional,
    resolve_optional_sync,
    resolve_sync,
    resolver,
)
from scalo.secrets.providers.openbao import OpenBaoProvider
from scalo.secrets.resolver import _parse_aws_spec
from scalo.secrets.types import OpenBaoConfig


@pytest.fixture
async def vault_env(monkeypatch, tmp_path):
    """No VAULT_* variable, HOME an empty directory, and a fresh set of shared providers."""
    for name in [name for name in os.environ if name.startswith("VAULT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(resolver, "_vault_providers", {})
    monkeypatch.setattr(resolver, "_aws_providers", {})
    yield monkeypatch
    for provider in [*resolver._vault_providers.values(), *resolver._aws_providers.values()]:
        await provider.close()


@pytest.mark.parametrize(
    "spec",
    ["my-secret-value", "p4ss:w0rd", "gcp:projects/p/secrets/s", "", "vault", "https://host:8200/x"],
    ids=["plain", "password with a colon", "unknown scheme", "empty", "scheme with no colon", "url"],
)
def test_a_spec_with_no_known_scheme_is_a_literal(spec):
    """Passwords have colons, so an unknown prefix stays a literal rather than claiming a vocabulary."""
    assert resolve_sync(spec) == spec


@pytest.mark.parametrize(("spec", "expected"), [(None, None), ("", None), ("literal", "literal")])
def test_resolve_optional(spec, expected):
    assert resolve_optional_sync(spec) == expected


@pytest.mark.asyncio
async def test_async_forms_resolve_on_a_worker(monkeypatch):
    monkeypatch.setenv("SCALO_TEST_CRED", "value-123")
    assert await resolve("env:SCALO_TEST_CRED") == "value-123"
    assert await resolve_optional(None) is None
    with pytest.raises(MissingEnvVarError):
        await resolve_optional("env:SCALO_NONEXISTENT_XYZ")


@pytest.mark.parametrize(
    ("env", "spec", "expected"),
    [
        ({"SCALO_TEST_CRED": "value-123"}, "env:SCALO_TEST_CRED", "value-123"),
        ({"SCALO_TEST_CRED": ""}, "env:SCALO_TEST_CRED", ""),
        ({}, "env:SCALO_NONEXISTENT_XYZ", MissingEnvVarError("SCALO_NONEXISTENT_XYZ")),
        ({}, "env:", MissingEnvVarError("")),
    ],
    ids=["set", "set empty", "unset", "no name"],
)
def test_env_specs(monkeypatch, env, spec, expected):
    monkeypatch.delenv("SCALO_NONEXISTENT_XYZ", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if isinstance(expected, Exception):
        with pytest.raises(MissingEnvVarError) as caught:
            resolve_sync(spec)
        assert str(caught.value) == str(expected)
        assert caught.value.name == expected.name
    else:
        assert resolve_sync(spec) == expected


@pytest.mark.parametrize(
    ("content", "expected", "message"),
    [
        (b"mounted-secret", "mounted-secret", None),
        (b"line\n", "line\n", None),
        (b"\xef\xbb\xbfmounted-secret", "mounted-secret", None),
        (b"", FileCredentialError, "file is empty"),
        (b"\xff\xfe", FileCredentialError, "not valid UTF-8"),
        (None, FileCredentialError, "not found"),
        ("dir", FileCredentialError, "failed to read"),
    ],
    ids=["contents", "kept as written", "byte-order mark dropped", "zero bytes", "not utf-8", "missing", "a directory"],
)
def test_file_specs(tmp_path, content, expected, message):
    path = tmp_path / "token"
    if content == "dir":
        path.mkdir()
    elif content is not None:
        path.write_bytes(content)
    if expected is FileCredentialError:
        with pytest.raises(FileCredentialError, match=message) as caught:
            resolve_sync(f"file:{path}")
        assert caught.value.path == str(path)
        assert str(path) in str(caught.value)
    else:
        assert resolve_sync(f"file:{path}") == expected


def test_file_spec_reads_a_rotated_value(tmp_path):
    """A mounted Secret is rewritten in place on rotation, so nothing is cached between reads."""
    path = tmp_path / "token"
    path.write_text("before-rotation", encoding="utf-8")
    assert resolve_sync(f"file:{path}") == "before-rotation"
    path.write_text("after-rotation", encoding="utf-8")
    assert resolve_sync(f"file:{path}") == "after-rotation"


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("file:", "invalid file spec, expected 'file:path'"),
        ("vault:secret/x:", "invalid vault spec 'secret/x:'"),
        ("vault:secret/x", "invalid vault spec 'secret/x'"),
        ("vault::k", "invalid vault spec ':k'"),
        ("bao:secret/x", "invalid vault spec"),
        ("openbao:secret/x:", "invalid vault spec"),
        ("aws:", "invalid aws spec, expected 'aws:secret_id' or 'aws:secret_id:key'"),
        ("aws::key", "invalid aws spec, expected"),
        ("aws:name:", "invalid aws spec 'name:', the key after the last ':' is empty"),
        ("aws:arn:aws:secretsmanager:ap-southeast-2:1:secret:x", "names an ARN"),
    ],
)
def test_malformed_specs_are_refused_before_any_lookup(vault_env, spec, message):
    """Shape is checked first, so a malformed spec reads the same whatever is configured or installed."""
    with pytest.raises(BadSpecError, match=message) as caught:
        resolve_sync(spec)
    assert str(caught.value).startswith("invalid credential spec: ")
    if "ARN" in message:
        assert "secrets.sources" in str(caught.value)


@pytest.mark.parametrize(("rest", "expected"), [("name", ("name", None)), ("name:key", ("name", "key"))])
def test_aws_spec_splits_the_id_and_key(rest, expected):
    assert _parse_aws_spec(rest) == expected


@pytest.mark.parametrize("scheme", ["vault", "bao", "openbao"])
def test_vault_with_no_connection_names_the_variables_to_set(vault_env, scheme):
    """With no address the error says what to set, not that a provider is unconfigured."""
    with pytest.raises(VaultCredentialError) as caught:
        resolve_sync(f"{scheme}:secret/x:k")
    message = str(caught.value)
    assert "VAULT_ADDR" in message
    assert "not configured" not in message
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("scheme", ["vault", "bao", "openbao"])
def test_vault_with_an_address_attempts_the_lookup(vault_env, closed_port, scheme):
    """An address and a token build the provider, so the failure is the lookup against a closed port."""
    vault_env.setenv("VAULT_ADDR", f"http://127.0.0.1:{closed_port}")
    vault_env.setenv("VAULT_TOKEN", "not-a-real-token")
    with pytest.raises(VaultCredentialError, match="lookup failed for secret/x:k") as caught:
        resolve_sync(f"{scheme}:secret/x:k")
    assert isinstance(caught.value.__cause__, ProviderError)


def test_vault_reads_the_token_file(vault_env, closed_port, tmp_path):
    """The token the vault CLI writes to ~/.vault-token is a connection on its own."""
    vault_env.setenv("VAULT_ADDR", f"http://127.0.0.1:{closed_port}")
    (tmp_path / ".vault-token").write_text("file-token\n", encoding="utf-8")
    with pytest.raises(VaultCredentialError, match="lookup failed"):
        resolve_sync("vault:secret/x:k")
    [provider] = resolver._vault_providers.values()
    assert isinstance(provider, OpenBaoProvider)
    assert provider._config.token == "file-token"


def test_vault_lookups_share_one_provider_per_connection(vault_env, closed_port):
    """Specs against one connection build one provider, and a changed token replaces it."""
    vault_env.setenv("VAULT_ADDR", f"http://127.0.0.1:{closed_port}")
    vault_env.setenv("VAULT_TOKEN", "first")
    for spec in ("vault:kv/a:k", "bao:kv/b:k", "openbao:kv/c:k"):
        with pytest.raises(VaultCredentialError):
            resolve_sync(spec)
    assert len(resolver._vault_providers) == 1
    [first] = resolver._vault_providers.values()
    vault_env.setenv("VAULT_TOKEN", "second")
    with pytest.raises(VaultCredentialError):
        resolve_sync("vault:kv/a:k")
    [second] = resolver._vault_providers.values()
    assert second is not first
    assert first._sync_client.held is None, "the replaced provider's client is closed"


def test_aws_spec_attempts_the_lookup_through_one_provider(vault_env, closed_port):
    """With a region the provider is built, every spec reaches the SDK, and three specs share one provider."""
    pytest.importorskip("boto3")
    vault_env.setenv("AWS_ENDPOINT_URL", f"http://127.0.0.1:{closed_port}")
    vault_env.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")
    vault_env.setenv("AWS_ACCESS_KEY_ID", "not-a-real-key")
    vault_env.setenv("AWS_SECRET_ACCESS_KEY", "not-a-real-secret")
    vault_env.setenv("AWS_MAX_ATTEMPTS", "1")
    for spec in ("aws:prod/a:bearer", "aws:prod/b:bearer", "aws:prod/c"):
        with pytest.raises(AwsCredentialError, match="lookup failed for prod/"):
            resolve_sync(spec)
    assert len(resolver._aws_providers) == 1


@pytest.mark.parametrize("scheme", CREDENTIAL_SCHEMES)
def test_every_listed_scheme_is_read_as_a_reference(scheme):
    from scalo.secrets import SecretsError
    from scalo.secrets.resolver import resolve_sync

    with pytest.raises(SecretsError):
        resolve_sync(f"{scheme}:")


@pytest.mark.parametrize("spec", ["https://example.com/x", "literal", "git:repo", "postgres://u@h/db"])
def test_a_value_outside_the_listed_schemes_is_a_literal(spec):
    from scalo.secrets.resolver import resolve_sync

    assert resolve_sync(spec) == spec


def test_a_token_ending_in_a_newline_is_sent_without_it(vault_env):
    """VAULT_TOKEN made with `echo | base64` ends in a newline, which no HTTP header can hold."""
    sent: list[str] = []

    def answer(path, headers, body):
        sent.append(headers["X-Vault-Token"])
        return 200, {"data": {"data": {"k": "value\n"}, "metadata": {"version": 1}}}

    with running_fake_vault() as vault:
        vault.answer = answer
        vault_env.setenv("VAULT_ADDR", vault.url)
        vault_env.setenv("VAULT_TOKEN", "made-up-token\n")
        assert resolve_sync("vault:secret/app:k") == "value\n", "a secret's value is left as it is"
    assert sent == ["made-up-token"]


def test_a_token_holding_a_control_character_fails_without_naming_it(vault_env, closed_port):
    vault_env.setenv("VAULT_ADDR", f"http://127.0.0.1:{closed_port}")
    vault_env.setenv("VAULT_TOKEN", "made-up\ntoken")
    with pytest.raises(VaultCredentialError, match="control character") as caught:
        resolve_sync("vault:secret/app:k")
    assert "made-up" not in str(caught.value)


def test_a_changed_aws_credential_reads_as_the_new_principal(vault_env):
    """The shared provider is keyed on the credentials, so a reloaded config does not keep the old ones."""
    pytest.importorskip("boto3")

    def answer(target, headers, body):
        key_id = headers["Authorization"].split("Credential=")[1].split("/")[0]
        return 200, {"Name": "app", "SecretString": key_id, "VersionId": "v" * 32}

    used = []
    with running_fake_aws() as aws:
        aws.answer = answer
        for key_id in ("made-up-old", "made-up-new"):
            section = {
                "region": "ap-southeast-2",
                "endpoint_url": aws.url,
                "access_key_id": key_id,
                "secret_access_key": "made-up",
            }
            vault_env.setattr(resolver, "_secrets_section", lambda _error, section=section: {"aws": section})
            assert resolve_sync("aws:app") == key_id
            [provider] = resolver._aws_providers.values()
            used.append(provider)
    assert [provider._sync_client.held is None for provider in used] == [True, False], "only the old client is closed"


def test_a_connection_production_refuses_is_a_credential_error(vault_env):
    for name, value in {
        "APP_ENV": "production",
        "VAULT_ADDR": "https://127.0.0.1:1",
        "VAULT_TOKEN": "made-up",
        "VAULT_SKIP_VERIFY": "true",
    }.items():
        vault_env.setenv(name, value)
    with pytest.raises(VaultCredentialError, match="skip_verify"):
        resolve_sync("vault:secret/app:k")


def test_a_lookup_from_a_signal_handler_does_not_wait_for_the_lookup_it_interrupted(vault_env, closed_port):
    """A config reload on SIGHUP runs on the main thread, which may be building a provider."""
    vault_env.setenv("VAULT_ADDR", f"http://127.0.0.1:{closed_port}")
    vault_env.setenv("VAULT_TOKEN", "made-up")
    answered = []

    def reload_during_a_build():
        with resolver._providers_lock, pytest.raises(VaultCredentialError, match="lookup failed"):
            resolve_sync("vault:secret/app:k")
        answered.append(True)

    interrupted = threading.Thread(target=reload_during_a_build, daemon=True)
    interrupted.start()
    interrupted.join(30)
    assert answered == [True]


def test_a_changed_tls_exception_is_a_new_connection():
    """The provider's TLS context is built once, from the settings it started with."""
    plain = OpenBaoConfig(address="https://made-up", token="made-up")
    widened = replace(plain, tls_exception=TlsException("vault", "made-up", signatures="public_pki"))
    assert resolver._connection_digest(plain) != resolver._connection_digest(widened)


def test_a_replaced_vault_provider_is_closed_only_after_its_last_lookup(vault_env):
    """A token rotating under a lookup in flight must not close the client that lookup is using."""
    arrived, release = threading.Event(), threading.Event()

    def answer(path, headers, body):
        if headers["X-Vault-Token"] == "first":
            arrived.set()
            assert release.wait(10)
        return 200, {"data": {"data": {"k": headers["X-Vault-Token"]}, "metadata": {"version": 1}}}

    with running_fake_vault() as vault:
        vault.answer = answer
        vault_env.setenv("VAULT_ADDR", vault.url)
        vault_env.setenv("VAULT_TOKEN", "first")
        read: list[str] = []
        slow = threading.Thread(target=lambda: read.append(resolve_sync("vault:secret/app:k")))
        slow.start()
        assert arrived.wait(10)
        [first] = resolver._vault_providers.values()

        vault_env.setenv("VAULT_TOKEN", "second")
        assert resolve_sync("vault:secret/app:k") == "second"
        assert first._sync_client.held is not None, "closed under a lookup in flight"

        release.set()
        slow.join(10)
    assert read == ["first"]
    assert first._sync_client.held is None
    assert len(resolver._vault_providers) == 1
