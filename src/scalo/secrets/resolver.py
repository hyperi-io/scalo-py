"""Credential specs: one string that says where a secret lives, resolved through the secrets providers.

| Spec | Resolves to |
| --- | --- |
| ``vault:mount/path:key``, ``bao:...``, ``openbao:...`` | the key in OpenBao, the KV v2 ``data`` segment optional |
| ``file:path`` | the file's contents, typically a mounted Kubernetes Secret |
| ``aws:secret_id`` or ``aws:secret_id:key`` | the AWS Secrets Manager secret, or one JSON key of it |
| ``env:VAR`` | the variable, an error when it is unset |
| anything else | itself, as a literal |

The spec table, the checks and the errors are scalo-rs's ``secrets::resolve``. Nothing is cached, so
a secret rotated at the source is read afresh on the next call.
"""

import hashlib
import logging
import os
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import astuple
from typing import TYPE_CHECKING, Any

from scalo._env_compat import env_var
from scalo.secrets.exceptions import (
    AwsCredentialError,
    AwsUnsupportedError,
    BadSpecError,
    CredentialError,
    FileCredentialError,
    MissingEnvVarError,
    ProviderNotAvailableError,
    SecretsError,
    VaultCredentialError,
    VaultUnsupportedError,
)
from scalo.secrets.manager import SecretsManager, _deprecated, _openbao_config, _openbao_config_from_env
from scalo.secrets.providers.file import FileProvider
from scalo.secrets.types import AWSConfig, OpenBaoConfig, SecretValue

if TYPE_CHECKING:
    # Importing them loads httpx2 and boto3, which a lookup of any other scheme does not need.
    from scalo.secrets.providers.aws import AWSProvider
    from scalo.secrets.providers.openbao import OpenBaoProvider

logger = logging.getLogger(__name__)

_VAULT_SCHEMES = frozenset({"vault", "bao", "openbao"})

CREDENTIAL_SCHEMES: tuple[str, ...] = ("vault", "bao", "openbao", "file", "aws", "env")
"""The ``<scheme>:`` prefixes :func:`resolve` reads as a reference. Any other value is a literal."""

_NO_OPENBAO = (
    "no OpenBao connection configured. Set VAULT_ADDR plus one of VAULT_TOKEN, a token in VAULT_TOKEN_FILE "
    "or ~/.vault-token, VAULT_ROLE_ID + VAULT_SECRET_ID or VAULT_K8S_ROLE, or declare a `secrets.openbao` "
    "section in the config"
)

# The current connection's provider, so it logs in once and later lookups reuse its client.
_vault_providers: dict[bytes, OpenBaoProvider] = {}
_aws_providers: dict[bytes, AWSProvider] = {}
# Lookups using each provider, so a replaced one is closed only once none is.
_lookups: dict[OpenBaoProvider | AWSProvider, int] = {}
# Held across a provider build, so concurrent first lookups build it once. Reentrant, because a config reload in
# a signal handler can resolve a credential on the thread holding it.
_providers_lock = threading.RLock()


def resolve_sync(spec: str) -> str:
    """Resolve a credential spec to its plaintext value.

    Args:
        spec: A ``vault:``, ``bao:``, ``openbao:``, ``file:``, ``aws:`` or ``env:`` spec, or a literal.

    Returns:
        The secret, or ``spec`` itself when it names no scheme above.

    Raises:
        MissingEnvVarError: An ``env:`` variable is unset.
        FileCredentialError: A ``file:`` path can't be read, is empty or is not UTF-8.
        VaultCredentialError: No OpenBao connection is configured, or the lookup failed.
        AwsCredentialError: The AWS lookup failed.
        BadSpecError: The spec is malformed.
        VaultUnsupportedError: A ``vault:`` spec without the ``secrets-vault`` extra.
        AwsUnsupportedError: An ``aws:`` spec without the ``secrets-aws`` extra.
    """
    scheme, colon, rest = spec.partition(":")
    if not colon:
        return spec
    if scheme in _VAULT_SCHEMES:
        path, key = _parse_vault_spec(rest)
        return _resolve_vault(path, key)
    if scheme == "file":
        return _resolve_file(_parse_file_spec(rest))
    if scheme == "aws":
        secret_id, key = _parse_aws_spec(rest)
        return _resolve_aws(secret_id, key)
    if scheme == "env":
        return _resolve_env(rest)
    return spec


async def resolve(spec: str) -> str:
    """Resolve a credential spec on a worker thread. See :func:`resolve_sync`.

    Raises:
        CredentialError: As :func:`resolve_sync` raises it.
    """
    from scalo.concurrency import run_blocking

    return await run_blocking(resolve_sync, spec)


def resolve_optional_sync(spec: str | None) -> str | None:
    """Resolve an optional credential spec, returning None for None or an empty string.

    Raises:
        CredentialError: As :func:`resolve_sync` raises it for a non-empty spec.
    """
    return resolve_sync(spec) if spec else None


async def resolve_optional(spec: str | None) -> str | None:
    """Resolve an optional credential spec on a worker thread. See :func:`resolve_optional_sync`.

    Raises:
        CredentialError: As :func:`resolve_sync` raises it for a non-empty spec.
    """
    return await resolve(spec) if spec else None


def _parse_vault_spec(rest: str) -> tuple[str, str]:
    """Split the path and key out of a ``vault:`` spec, checked before any provider work."""
    path, _, key = rest.partition(":")
    if not path or not key:
        raise BadSpecError(f"invalid vault spec '{rest}', expected 'mount/path:key' with both parts present")
    return path, key


def _parse_file_spec(path: str) -> str:
    """Check the path of a ``file:`` spec."""
    if not path:
        raise BadSpecError("invalid file spec, expected 'file:path'")
    return path


def _parse_aws_spec(rest: str) -> tuple[str, str | None]:
    """Split the secret id and the optional JSON key out of an ``aws:`` spec.

    An ARN has colons of its own, so this shape can't say where its id ends, and it is refused.
    """
    if rest.startswith("arn:"):
        raise BadSpecError(
            f"aws spec '{rest}' names an ARN, which this shape cannot express because an ARN contains "
            "colons -- use the secret name, or declare an `aws` source in `secrets.sources` to look one up by ARN"
        )
    secret_id, colon, key = rest.partition(":")
    if not secret_id:
        raise BadSpecError("invalid aws spec, expected 'aws:secret_id' or 'aws:secret_id:key'")
    if colon and not key:
        raise BadSpecError(
            f"invalid aws spec '{rest}', the key after the last ':' is empty -- drop the trailing ':' for "
            "the whole secret, or name the JSON key"
        )
    return secret_id, key if colon else None


def _resolve_env(name: str) -> str:
    """Read an ``env:`` spec's variable. One that is not UTF-8 reads as unset."""
    value = env_var(name)
    if value is None:
        raise MissingEnvVarError(name)
    return value


def _resolve_file(path: str) -> str:
    """Read a ``file:`` spec straight from disk."""
    try:
        value = FileProvider().get_sync(path)
    except (SecretsError, OSError) as exc:
        raise FileCredentialError(path, str(exc)) from exc
    if not value.data:
        raise FileCredentialError(path, "file is empty, which is a mount or rotation failure rather than a credential")
    text = _text(value, lambda reason: FileCredentialError(path, f"file secret not valid UTF-8: {reason}"))
    logger.debug("Resolved file credential", extra={"path": path})
    # A Windows editor saves a leading byte-order mark, which no credential holds.
    return text.removeprefix("\ufeff")


def _resolve_vault(path: str, key: str) -> str:
    """Look up a ``vault:`` spec through the shared provider for the configured connection."""
    from scalo.secrets.providers.openbao import HTTPX_AVAILABLE

    if not HTTPX_AVAILABLE:
        raise VaultUnsupportedError()
    config = _vault_lookup_config()
    with _shared(_vault_providers, _connection_digest(config), lambda: _vault_provider(config)) as provider:
        try:
            value = provider.get_sync(path, key)
        except SecretsError as exc:
            raise VaultCredentialError(f"lookup failed for {path}:{key}: {exc}") from exc
    text = _text(value, lambda reason: VaultCredentialError(f"vault secret not valid UTF-8: {reason}"))
    logger.debug("Resolved vault credential", extra={"path": path, "key": key})
    return text


def _resolve_aws(secret_id: str, key: str | None) -> str:
    """Look up an ``aws:`` spec through the shared provider for the configured AWS settings."""
    from scalo.secrets.providers.aws import BOTO3_AVAILABLE

    if not BOTO3_AVAILABLE:
        raise AwsUnsupportedError()
    config = _aws_lookup_config()
    digest = hashlib.sha256(repr(astuple(config)).encode("utf-8")).digest()
    with _shared(_aws_providers, digest, lambda: _aws_provider(config)) as provider:
        try:
            value = provider.get_sync(secret_id, key)
        except Exception as exc:
            # botocore raises its own errors from building a client, outside the provider's mapping.
            raise AwsCredentialError(f"lookup failed for {secret_id}: {exc}") from exc
    text = _text(value, lambda reason: AwsCredentialError(f"aws secret not valid UTF-8: {reason}"))
    logger.debug("Resolved aws credential", extra={"secret_id": secret_id})
    return text


def _text(value: SecretValue, error: Callable[[UnicodeDecodeError], CredentialError]) -> str:
    """Decode a secret as UTF-8, raising the scheme's error when it isn't."""
    try:
        return value.decode()
    except UnicodeDecodeError as exc:
        raise error(exc) from exc


def _secrets_section(error: Callable[[str], CredentialError]) -> Mapping[str, Any]:
    """Return the cascade's ``secrets`` section, ``{}`` when it has none."""
    try:
        from scalo.config import settings

        section = settings.get("secrets", None)
    except Exception as exc:
        raise error(f"the secrets config could not be read: {exc}") from exc
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise error("the secrets config is not a mapping")
    return section


def _vault_lookup_config() -> OpenBaoConfig:
    """The OpenBao connection from the cascade's ``secrets.openbao`` section, else from env alone."""
    section = _secrets_section(VaultCredentialError)
    openbao = section.get("openbao") or None
    if openbao is None and section.get("vault"):
        _deprecated("secrets.vault", "secrets.openbao")
        openbao = section["vault"]
    try:
        config = _openbao_config(openbao) if openbao is not None else _openbao_config_from_env()
    except ValueError as exc:
        raise VaultCredentialError(str(exc)) from None
    if config is None:
        raise VaultCredentialError(_NO_OPENBAO)
    return config


def _aws_lookup_config() -> AWSConfig:
    """The AWS settings from the cascade's ``secrets.aws`` section, each key it leaves out read from env.

    ``AWS_ENDPOINT_URL`` is read here, not left to botocore, so it keys the shared provider.
    """
    section = _secrets_section(AwsCredentialError)
    try:
        config = SecretsManager._parse_aws_config(section.get("aws") or {})
    except ValueError as exc:
        raise AwsCredentialError(str(exc)) from None
    if config.endpoint_url is None:
        config.endpoint_url = os.environ.get("AWS_ENDPOINT_URL") or None
    return config


def _connection_digest(config: OpenBaoConfig) -> bytes:
    """Return a SHA-256 over every field of an OpenBao connection, credentials included, each NUL-terminated.

    A token file rewritten while the process runs then reads as a new connection, not the old token.
    """
    digest = hashlib.sha256()
    for field in (
        config.address,
        config.namespace or "",
        config.ca_cert or "",
        "1" if config.skip_verify else "0",
        str(config.timeout_secs),
        config.auth_method,
        config.token or "",
        config.role_id or "",
        config.secret_id or "",
        config.mount or "",
        config.role or "",
        config.token_path,
        repr(config.tls_exception),
    ):
        digest.update(field.encode())
        digest.update(b"\0")
    return digest.digest()


def _vault_provider(config: OpenBaoConfig) -> OpenBaoProvider:
    from scalo.secrets.providers.openbao import OpenBaoProvider

    try:
        return OpenBaoProvider(config)
    except ValueError as exc:
        raise VaultCredentialError(f"the OpenBao connection is refused: {exc}") from exc


def _aws_provider(config: AWSConfig) -> AWSProvider:
    from scalo.secrets.providers.aws import AWSProvider

    try:
        return AWSProvider(config)
    except (ProviderNotAvailableError, ValueError) as exc:
        raise AwsCredentialError(f"failed to initialise secrets manager: {exc}") from exc


@contextmanager
def _shared[P: (OpenBaoProvider, AWSProvider)](
    providers: dict[bytes, P], digest: bytes, build: Callable[[], P]
) -> Generator[P]:
    """Lend the provider every lookup with these settings shares, building it on the first.

    Changed settings replace it, and the old one is closed when its last lookup returns.
    """
    with _providers_lock:
        provider = providers.get(digest)
        if provider is None:
            provider = build()
            for old in list(providers):
                replaced = providers.pop(old)
                if replaced not in _lookups:
                    replaced._sync_client.close()
            providers[digest] = provider
        _lookups[provider] = _lookups.get(provider, 0) + 1
    try:
        yield provider
    finally:
        with _providers_lock:
            _lookups[provider] -= 1
            if not _lookups[provider]:
                del _lookups[provider]
                if provider not in providers.values():
                    provider._sync_client.close()


__all__ = ["CREDENTIAL_SCHEMES", "resolve", "resolve_optional", "resolve_optional_sync", "resolve_sync"]
