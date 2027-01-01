"""SecretsManager - main orchestrator for secrets management."""

import annotationlib
import asyncio
import builtins
import functools
import hashlib
import inspect
import json
import logging
import math
import os
import random
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from scalo._ignored import note_ignored

from .._bools import read_bool
from .._env_compat import _standard_name, control_var, lower_keys
from ..crypto import TlsException, exception_from_config
from .cache import DiskCache
from .exceptions import (
    OperationNotSupportedError,
    ProviderError,
    ProviderNotAvailableError,
    ProviderNotConfiguredError,
    SecretNotFoundError,
    SecretPendingDeletionError,
    SecretPermissionError,
    SecretsError,
    VersioningNotSupportedError,
)
from .providers.base import (
    ON_GONE,
    NoAnswerError,
    SecretProvider,
    VersionedProvider,
    mask_fault,
    mask_fault_off_loop,
    read_async,
)
from .providers.file import FileProvider
from .types import (
    SECRETS_SETTINGS,
    AWSConfig,
    AzureConfig,
    CacheConfig,
    GCPConfig,
    KubernetesConfig,
    OpenBaoConfig,
    ProviderType,
    RotationCallback,
    RotationEvent,
    SecretFilter,
    SecretMetadata,
    SecretValue,
    SourceConfig,
)

if TYPE_CHECKING:
    from scalo.plugins import Plugins

logger = logging.getLogger(__name__)

# A provider's answer about the secret itself, not an outage: it is gone, going, or no longer ours to read.
_AUTHORITATIVE = (SecretNotFoundError, SecretPendingDeletionError, SecretPermissionError)

_FAULT_LOG = "Health check of provider %s raised %s: %s"

_VAULT_TIMEOUT_SECS = 60
# A float holds every whole number up to here exactly.
_LONGEST_AGE_SECS = 2**53
# The longest closing waits for a refresh read: a provider with no timeout may never end one.
_REFRESH_STOP_SECS = 10.0
DEFAULT_BATCH_CONCURRENCY = 20
# The fewest reads in a row with no answer that batch_get takes for an outage.
_OUTAGE_READS = 3
_VAULT_TRUE = ("true", "1", "yes", "on")

# Each old spelling warns once per process.
_deprecations_logged: set[str] = set()


def _deprecated(old: str, new: str) -> None:
    """Log that ``old`` is a deprecated spelling of ``new``, once per process."""
    if old not in _deprecations_logged:
        _deprecations_logged.add(old)
        logger.warning("%s is deprecated and goes in the next release: use %s", old, new)


def _vault_env(name: str) -> str | None:
    """Return a ``VAULT_*`` variable, or None when it is unset or empty."""
    return os.environ.get(name) or None


def _vault_token_from_file() -> str | None:
    """Return the token the ``vault`` and ``bao`` CLIs fall back to, trimmed, or None.

    The file is the one ``VAULT_TOKEN_FILE`` names, else ``~/.vault-token``.
    """
    named = os.environ.get("VAULT_TOKEN_FILE")
    try:
        path = Path(named) if named else Path.home() / ".vault-token"
        token = path.read_text(encoding="utf-8").strip()
    except OSError, RuntimeError, ValueError:
        return None
    if not token:
        return None
    logger.debug("Using the OpenBao token from the token file", extra={"path": str(path)})
    return token


def _vault_timeout() -> float:
    """Return ``VAULT_CLIENT_TIMEOUT`` in whole seconds, a trailing ``s`` allowed, else 60."""
    raw = (os.environ.get("VAULT_CLIENT_TIMEOUT") or "").strip().rstrip("s")
    return _number("VAULT_CLIENT_TIMEOUT", raw or None, _VAULT_TIMEOUT_SECS, whole=True)


def _openbao_config(cfg: Mapping[str, Any]) -> OpenBaoConfig:
    """Build an :class:`OpenBaoConfig` from a ``secrets.openbao`` section, filling each key it leaves out from env.

    The env names are Vault's own: ``VAULT_ADDR``, ``VAULT_TOKEN`` (then the file ``VAULT_TOKEN_FILE``
    names, then ``~/.vault-token``), ``VAULT_ROLE_ID``, ``VAULT_SECRET_ID``, ``VAULT_K8S_ROLE``,
    ``VAULT_NAMESPACE``, ``VAULT_CACERT``, ``VAULT_SKIP_VERIFY`` and ``VAULT_CLIENT_TIMEOUT``. With no
    ``auth.method`` the method is token when a token is found, else approle when a role and secret id
    are, else kubernetes when a role is, else token.

    Args:
        cfg: The section, ``{}`` to read env alone.

    Returns:
        The connection config.
    """
    auth = lower_keys(cfg.get("auth"))
    method = auth.get("method")
    token = auth.get("token") or _vault_env("VAULT_TOKEN")
    role_id = auth.get("role_id") or _vault_env("VAULT_ROLE_ID")
    secret_id = auth.get("secret_id") or _vault_env("VAULT_SECRET_ID")
    role = auth.get("role")
    k8s_role = _vault_env("VAULT_K8S_ROLE")
    if not token and method in (None, "token"):
        token = _vault_token_from_file()
    if method is None:
        if token:
            method = "token"
        elif role_id and secret_id:
            method = "approle"
        elif role or k8s_role:
            method = "kubernetes"
        else:
            method = "token"
    if method == "kubernetes" and not role:
        role = k8s_role
    skip_verify = cfg.get("skip_verify")
    if skip_verify is None:
        skip_verify = os.environ.get("VAULT_SKIP_VERIFY", "").lower() in _VAULT_TRUE
    else:
        skip_verify = read_bool(skip_verify, "secrets.openbao.skip_verify")
    timeout = _number("secrets.openbao.timeout_secs", cfg.get("timeout_secs"), None)
    return OpenBaoConfig(
        address=cfg.get("address") or os.environ.get("VAULT_ADDR", ""),
        auth_method=method,
        token=token,
        role_id=role_id,
        secret_id=secret_id,
        role=role,
        token_path=auth.get("token_path", "/var/run/secrets/kubernetes.io/serviceaccount/token"),
        mount=auth.get("mount"),
        namespace=cfg.get("namespace") or _vault_env("VAULT_NAMESPACE"),
        ca_cert=cfg.get("ca_cert") or _vault_env("VAULT_CACERT"),
        skip_verify=bool(skip_verify),
        timeout_secs=_vault_timeout() if timeout is None else timeout,
        tls_exception=_tls_exception(cfg),
    )


def _number[D](setting: str, value: Any, default: D, *, whole: bool = False, endless: bool = False) -> float | D:
    """Return ``value`` as a number of 0 or more, quoted or not, or ``default`` when it is None.

    One past ``_LONGEST_AGE_SECS`` is infinite when ``endless``. Anything else a thread can't wait for gives
    ``default`` and a warning that leaves the value out, since it may be a secret.
    """
    if value is None:
        return default
    try:
        number = _parse_number(value, whole=whole)
    except TypeError, ValueError, OverflowError:
        number = math.nan
    if 0 <= number <= (_LONGEST_AGE_SECS if endless else threading.TIMEOUT_MAX):
        return number
    if endless and number > 0:
        return math.inf
    note_ignored(setting)
    logger.warning(
        "%s is not a %s of 0 or more, so its default applies", setting, "whole number" if whole else "number"
    )
    return default


def _parse_number(value: Any, *, whole: bool) -> float:
    """Return ``value`` as a number, exactly where it is a whole one.

    Raises:
        TypeError: It is a boolean, or no text or number.
        ValueError: It is text that is not a number, or has a fraction when ``whole``.
    """
    if isinstance(value, bool):
        raise TypeError("a boolean is not a number")
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            if whole:
                raise
    elif isinstance(value, int):
        return value
    number = float(value)
    if whole and not number.is_integer():
        raise ValueError("a whole number has no fraction")
    return int(number) if whole else number


def _tls_exception(cfg: Mapping[str, Any]) -> TlsException | None:
    """Read the TLS exception under a provider section's ``tls.exception``.

    Raises:
        TlsExceptionError: What :func:`scalo.crypto.exception_from_config` refuses.
    """
    return exception_from_config(lower_keys(cfg.get("tls")).get("exception"))


def _openbao_config_from_env() -> OpenBaoConfig | None:
    """Build an :class:`OpenBaoConfig` from env alone, as scalo-rs's ``OpenBaoConfig::from_env`` does.

    Returns:
        The config, or None when ``VAULT_ADDR`` is unset or no token, AppRole pair or Kubernetes
        role is found.
    """
    config = _openbao_config({})
    has_auth = config.token or (config.role_id and config.secret_id) or config.role
    return config if config.address and has_auth else None


class _CacheKey(NamedTuple):
    """Memory-cache key: the provider name, the path, the sub-key and a source's other keys as JSON, "" for none."""

    provider: str
    path: str
    key: str
    options: str = ""

    def label(self) -> str:
        """Name the entry in logs and rotation events, never as a cache key: colons make it ambiguous."""
        return f"{self.provider}:{self.path}:{self.key}"


def _file_provider(section: Mapping[str, Any]) -> SecretProvider:
    return FileProvider(root=section.get("root"))


def _openbao_provider(section: Mapping[str, Any]) -> SecretProvider:
    from scalo.secrets.providers.openbao import OpenBaoProvider

    return OpenBaoProvider(_openbao_config(section))


def _aws_provider(section: Mapping[str, Any]) -> SecretProvider:
    from scalo.secrets.providers.aws import AWSProvider

    return AWSProvider(SecretsManager._parse_aws_config(section))


def _gcp_provider(section: Mapping[str, Any]) -> SecretProvider:
    from scalo.secrets.providers.gcp import GCPProvider

    return GCPProvider(SecretsManager._parse_gcp_config(section))


def _azure_provider(section: Mapping[str, Any]) -> SecretProvider:
    from scalo.secrets.providers.azure import AzureProvider

    return AzureProvider(SecretsManager._parse_azure_config(section))


def _kubernetes_provider(section: Mapping[str, Any]) -> SecretProvider:
    from scalo.secrets.providers.kubernetes import KubernetesProvider

    return KubernetesProvider(SecretsManager._parse_kubernetes_config(section))


# Config section -> how its provider is built. A plug-in's constructor joins it under the plug-in's name.
_BUILT_IN: dict[str, Callable[[Mapping[str, Any]], SecretProvider]] = {
    "file": _file_provider,
    "openbao": _openbao_provider,
    "aws": _aws_provider,
    "gcp": _gcp_provider,
    "azure": _azure_provider,
    "kubernetes": _kubernetes_provider,
}


def _known_providers(registered: Mapping[str, Any]) -> str:
    """Say which providers config may name, for an error about one it may not."""
    added = ", ".join(sorted(registered.keys() - _BUILT_IN.keys()))
    return f"the built-in providers are {', '.join(_BUILT_IN)}, and this app registered {added or 'none'}"


def read_sections(config: Mapping[str, Any] | None, registered: Mapping[str, Any]) -> dict[str, Any]:
    """Return the ``secrets`` section with its keys in lower case, a provider to build for each provider's name in it.

    ``vault`` is read as ``openbao``, because OpenBao and HashiCorp Vault speak the same KV API. ``file``
    is always there. An empty ``openbao`` section names no server, so it counts only for a plug-in.

    Raises:
        ValueError: A section belongs to no provider and is no setting.
    """
    sections = lower_keys(config)
    if "vault" in sections:
        vault = sections.pop("vault")
        replaced = "openbao" in registered
        if (vault or replaced) and not ("openbao" in sections if replaced else sections.get("openbao")):
            _deprecated("secrets.vault", "secrets.openbao")
            sections["openbao"] = vault
    if not sections.get("openbao") and "openbao" not in registered:
        sections.pop("openbao", None)
    sections.setdefault("file", None)
    if unknown := sorted(sections.keys() - _BUILT_IN.keys() - registered.keys() - SECRETS_SETTINGS):
        named = ", ".join(f"secrets.{name}" for name in unknown)
        raise ValueError(f"no secrets provider reads {named}: {_known_providers(registered)}")
    return sections


def read_source(name: str, section: Mapping[str, Any] | None, plugins: Plugins | None = None) -> SourceConfig:
    """Read one entry of ``secrets.sources``.

    Args:
        name: The source's name, for an error.
        section: Its keys.
        plugins: The app's plug-ins, whose sources may have keys of their own.

    Returns:
        The source.

    Raises:
        ValueError: Its provider is neither built in nor registered.
    """
    registered = plugins.secrets if plugins is not None else {}
    given = lower_keys(section)
    provider = str(given.pop("provider", "file"))
    if provider == ProviderType.VAULT:
        _deprecated("secrets source provider vault", "provider openbao")
        provider = "openbao"
    if provider not in _BUILT_IN and provider not in registered:
        raise ValueError(f"secrets.sources.{name}.provider is {provider!r}: {_known_providers(registered)}")
    own = {field: given.pop(field, None) for field in ("path", "secret_id", "key", "env_fallback")}
    return SourceConfig(
        provider=ProviderType(provider) if provider in _BUILT_IN else provider,
        options=given if provider in registered else {},
        **own,
    )


def options_key(named: str, source: SourceConfig) -> str:
    """Return a source's other keys as JSON, which the caches key its value by, "" for none.

    Args:
        named: What an error calls the source.
        source: The source.

    Raises:
        ValueError: A value has no JSON form, a YAML date for example.
    """
    if not source.options:
        return ""
    try:
        text = json.dumps(source.options)
    except TypeError as e:
        raise ValueError(f"{named} has a value that JSON can't hold: {e}") from e
    if json.loads(text) != source.options:
        raise ValueError(f"{named} has a value that JSON can't hold: use text keys, and a list for a tuple")
    return text


def _options_digest(options: str) -> str:
    """Return a source's other keys, in any order, as a digest, because the cache logs its keys, or "" for none."""
    if not options:
        return ""
    return hashlib.sha384(json.dumps(json.loads(options), sort_keys=True).encode()).hexdigest()


def _options(cache_key: _CacheKey) -> dict[str, Any]:
    return json.loads(cache_key.options) if cache_key.options else {}


def check_options(named: str, source: SourceConfig, provider: SecretProvider) -> None:
    """Refuse a source whose keys its provider's reads don't take, so a misspelt one fails at load.

    Args:
        named: What an error calls the source.
        source: The source.
        provider: The one that reads it.

    Raises:
        ValueError: They don't fit.
    """
    reads = [provider.get_sync]
    if type(provider).get_async is not SecretProvider.get_async:
        reads.append(provider.get_async)
    for read in reads:
        try:
            # FORWARDREF, because an annotation may name something imported for type checking alone.
            signature = inspect.signature(read, annotation_format=annotationlib.Format.FORWARDREF)
            signature.bind(source.path, source.key, **source.options)
        except TypeError as e:
            raise ValueError(f"{named}: {source.provider}'s {read.__name__} {e}") from None


def _secrets_metrics(metrics: Any | None) -> Any | None:
    """Return the secrets counters registered on ``metrics``, or None without a manager."""
    if metrics is None:
        return None
    from scalo.metrics.groups import SecretsMetrics

    return SecretsMetrics(metrics)


class SecretsManager:
    """Main secrets manager orchestrating providers, caching, and refresh.

    Features:
    - Providers: file, OpenBao/Vault, AWS, GCP, Azure, Kubernetes, and an app's own (``scalo.plugins``)
    - Two-tier caching (memory + disk), which ``CacheConfig(enabled=False)`` turns off
    - Stale cache fallback when providers unavailable
    - Background refresh with jitter
    - Rotation detection and callbacks
    - Backward compatible with file paths

    Usage:
        # Simple file-based usage
        secrets = SecretsManager()
        cert = await secrets.get("/etc/ssl/cert.pem")

        # With configuration
        secrets = SecretsManager.from_config({
            "openbao": {"address": "https://vault:8200", ...},
            "sources": {"api_key": {"provider": "openbao", "path": "secret/data/myapp", "key": "api_key"}}
        })
        api_key = await secrets.get("api_key")
    """

    def __init__(
        self,
        providers: dict[str, SecretProvider] | None = None,
        sources: dict[str, SourceConfig] | None = None,
        cache_config: CacheConfig | None = None,
        cache: CacheConfig | None = None,  # Alias for cache_config
        env_prefix: str | None = None,
        metrics: Any | None = None,
        batch_concurrency: int = DEFAULT_BATCH_CONCURRENCY,
    ) -> None:
        """Initialize SecretsManager.

        Args:
            providers: Map of provider name to provider instance.
            sources: Map of secret name to source configuration.
            cache_config: Cache configuration.
            cache: Alias for cache_config (for convenience).
            env_prefix: Optional prefix for automatic ENV fallback lookup.
                When a provider fetch fails and no explicit env_fallback is set on
                the source, the manager looks up {PREFIX}_{NAME.upper()} in the
                environment. E.g. prefix="DFE", name="fred_key" -> DFE_FRED_KEY.
                Without a prefix it looks up NAME.upper() directly.
            metrics: A ``MetricsManager`` to count cache hits, misses and backend
                fetches on, as ``secrets_cache_hits_total``, ``secrets_cache_misses_total``
                and ``secrets_fetch_total``. None counts nothing.
            batch_concurrency: How many secrets :meth:`batch_get` reads at once from a
                provider with no batch API.

        Raises:
            ValueError: ``batch_concurrency`` is not a whole number of 1 or more.
        """
        # str() first, because int() reads True as 1 and cuts 2.9 to 2.
        if not (word := str(batch_concurrency).strip()).isdecimal() or int(word) < 1:
            raise ValueError(f"batch_concurrency must be a whole number of 1 or more, not {batch_concurrency!r}")
        self._batch_concurrency = int(word)
        # Default to file provider
        self._providers: dict[str, SecretProvider] = providers.copy() if providers else {}
        if "file" not in self._providers:
            self._providers["file"] = FileProvider()

        self._sources = sources or {}
        for name, source in self._sources.items():
            options_key(f"secrets.sources.{name}", source)
        self._metrics = _secrets_metrics(metrics)
        self._cache = DiskCache(cache or cache_config or CacheConfig())
        self._env_prefix = env_prefix.rstrip("_") if env_prefix else None
        self._rotation_callbacks: list[tuple[RotationCallback, list[str] | None]] = []
        self._refresh_task: asyncio.Task | None = None
        self._refresh_stop_event: asyncio.Event | None = None
        # One task ends a refresh for every caller, so the refresh is cancelled once.
        self._refresh_stopper: asyncio.Task | None = None
        # Instance-scoped, so managers for different tenants never share it.
        self._memory_cache: dict[_CacheKey, SecretValue] = {}
        self._memory_cache_lock = threading.Lock()
        # Provider name -> its cache identity, derived on first use.
        self._identities: dict[str, tuple[str, ...]] = {}
        # Bumped by every change to a secret, so a read that began before the change caches nothing.
        self._generations: dict[tuple[str, str], int] = {}
        # The same for a refused read, which says nothing about the secret's other spellings.
        self._refusals: dict[tuple[str, str], int] = {}
        # Groups and parts holding a dropped file that could not be removed, so they are read no more. A part of
        # None is the whole group.
        self._unremovable: set[tuple[str, str | None]] = set()
        # Bumped by clear_cache, so a read that began before it caches nothing.
        self._clears = 0
        # Held across a generation check and the cache writes it allows, and across a change's eviction.
        self._store_lock = threading.RLock()
        # Provider name -> error type its health check last raised, so a probe loop logs one outage once.
        self._health_faults: dict[str, str] = {}

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None, plugins: Plugins | None = None) -> SecretsManager:
        """Create manager from configuration dictionary.

        The config classes in ``scalo.secrets.types`` have the keys of each provider.

        A provider named in ``config`` whose SDK is not installed is logged at WARNING and left
        out. Using it then raises ``ProviderNotConfiguredError``, or falls back to ENV for a named
        source.

        Args:
            config: Configuration mapping, or ``None`` (as ``settings.get("secrets")`` returns
                with no ``secrets`` key) for the file provider alone. Optional keys:
                - file: File provider config, ``root`` confining it to one directory
                - openbao: OpenBao/Vault provider config
                - aws: AWS Secrets Manager config
                - gcp: GCP Secret Manager config
                - azure: Azure Key Vault config
                - kubernetes: Kubernetes Secrets config
                - cache: Cache configuration
                - sources: Named secret sources
                - env_prefix: Prefix of the ENV fallback for a named source
                - batch_concurrency: Secrets ``batch_get`` reads at once (default 20)
                - A registered plug-in's name: that plug-in's config
            plugins: The app's plug-ins, whose secrets providers config may name.

        Returns:
            Configured SecretsManager instance.

        Raises:
            ValueError: A section or a source's provider is neither built in nor registered, a source has a key
                its plug-in doesn't take, or a provider refuses its config.
            TypeError: A plug-in's constructor returned something other than a ``SecretProvider``.
        """
        registered = plugins.secrets if plugins is not None else {}
        config = read_sections(config, registered)

        providers: dict[str, SecretProvider] = {}
        for name, build in {**_BUILT_IN, **registered}.items():
            if name not in config:
                continue
            try:
                providers[name] = build(lower_keys(config[name]))
            except ProviderNotAvailableError as exc:
                # Left out, the built-in file provider would stand in for the one that replaced it.
                if name == "file":
                    raise
                logger.warning("Provider left out, SDK not installed: %s", exc)
        if "openbao" in providers:
            providers["vault"] = providers["openbao"]  # Same provider under both keys

        sources = {name: read_source(name, section, plugins) for name, section in (config.get("sources") or {}).items()}
        for name, source in sources.items():
            if str(source.provider) in providers.keys() & registered.keys():
                check_options(f"secrets.sources.{name}", source, providers[str(source.provider)])

        # Parse cache config
        cache_cfg = lower_keys(config.get("cache"))
        encryption_key = cls._get_encryption_key(cache_cfg)

        def cache_number[D](key: str, default: D) -> float | D:
            return _number(f"secrets.cache.{key}", cache_cfg.get(key), default, endless=True)

        ttl_secs = cache_number("ttl_secs", None)
        if ttl_secs is None:
            variable = "SECRETS_CACHE_TTL"
            ttl_secs = _number(_standard_name(variable), control_var(variable) or None, 3600, endless=True)
        cache_config = CacheConfig(
            enabled=read_bool(cache_cfg.get("enabled"), "secrets.cache.enabled", default=True),
            directory=cache_cfg.get("directory") or control_var("SECRETS_CACHE_DIR"),
            ttl_secs=ttl_secs,
            stale_grace_secs=cache_number("stale_grace_secs", 86400),
            refresh_interval_secs=cache_number("refresh_interval_secs", 1800),
            refresh_jitter_secs=cache_number("refresh_jitter_secs", 300),
            encryption_key=encryption_key,
            allow_plaintext_disk_cache=read_bool(
                cache_cfg.get("allow_plaintext_disk_cache"), "secrets.cache.allow_plaintext_disk_cache", default=False
            ),
        )

        env_prefix = config.get("env_prefix") or control_var("SECRETS_ENV_PREFIX")
        batch_concurrency = config.get("batch_concurrency")
        return cls(
            providers=providers,
            sources=sources,
            cache_config=cache_config,
            env_prefix=env_prefix,
            batch_concurrency=DEFAULT_BATCH_CONCURRENCY if batch_concurrency is None else batch_concurrency,
        )

    @staticmethod
    def _get_encryption_key(cache_cfg: Mapping[str, Any]) -> bytes | None:
        """Get encryption key from config or environment."""
        key = cache_cfg.get("encryption_key") or control_var("SECRETS_CACHE_KEY")
        if key:
            return key.encode("utf-8") if isinstance(key, str) else key
        return None

    @staticmethod
    def _parse_openbao_config(cfg: Mapping[str, Any]) -> OpenBaoConfig:
        """Parse OpenBao config, filling each key it leaves out from Vault's env vars."""
        return _openbao_config(cfg)

    @staticmethod
    def _parse_aws_config(cfg: Mapping[str, Any]) -> AWSConfig:
        """Parse AWS config with env var fallbacks.

        The region comes from config, then ``AWS_REGION``, then ``AWS_DEFAULT_REGION``. With none set it stays
        None and the SDK takes it from the active profile, or cannot build a client.
        """
        window = cfg.get("recovery_window_days")
        return AWSConfig(
            region=cfg.get("region") or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or None,
            access_key_id=cfg.get("access_key_id"),
            secret_access_key=cfg.get("secret_access_key"),
            endpoint_url=cfg.get("endpoint_url"),
            timeout_secs=_number("secrets.aws.timeout_secs", cfg.get("timeout_secs"), 30),
            kms_key_id=cfg.get("kms_key_id"),
            recovery_window_days=int(window) if isinstance(window, str) and window.isdecimal() else window,
        )

    @staticmethod
    def _parse_gcp_config(cfg: Mapping[str, Any]) -> GCPConfig:
        """Parse GCP config with env var fallbacks."""
        return GCPConfig(
            project_id=cfg.get("project_id") or os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
            credentials_file=cfg.get("credentials_file") or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
            timeout_secs=_number("secrets.gcp.timeout_secs", cfg.get("timeout_secs"), 30),
        )

    @staticmethod
    def _parse_azure_config(cfg: Mapping[str, Any]) -> AzureConfig:
        """Parse Azure config with env var fallbacks."""
        return AzureConfig(
            vault_url=cfg.get("vault_url") or os.environ.get("AZURE_VAULT_URL", ""),
            tenant_id=cfg.get("tenant_id") or os.environ.get("AZURE_TENANT_ID"),
            client_id=cfg.get("client_id") or os.environ.get("AZURE_CLIENT_ID"),
            client_secret=cfg.get("client_secret") or os.environ.get("AZURE_CLIENT_SECRET"),
            timeout_secs=_number("secrets.azure.timeout_secs", cfg.get("timeout_secs"), 30),
        )

    @staticmethod
    def _parse_kubernetes_config(cfg: Mapping[str, Any]) -> KubernetesConfig:
        """Parse Kubernetes config. Every path defaults to where the kubelet mounts the pod's service account.

        Raises:
            ValueError: No ``secret_name``, a malformed Secret name or namespace, or a malformed ``tls.exception``.
        """
        if not cfg.get("secret_name"):
            raise ValueError("kubernetes secrets config needs secret_name, the Secret whose keys it reads and writes")
        optional = (
            "namespace",
            "api_server",
            "allow_insecure_http",
            "token_path",
            "ca_cert",
            "namespace_path",
        )
        settings = {name: cfg[name] for name in optional if name in cfg}
        if "allow_insecure_http" in settings:
            settings["allow_insecure_http"] = read_bool(
                settings["allow_insecure_http"], "secrets.kubernetes.allow_insecure_http", default=False
            )
        retries = _number("secrets.kubernetes.conflict_retries", cfg.get("conflict_retries"), 5, whole=True)
        return KubernetesConfig(
            secret_name=cfg["secret_name"],
            timeout_secs=_number("secrets.kubernetes.timeout_secs", cfg.get("timeout_secs"), 30),
            conflict_retries=int(retries),
            tls_exception=_tls_exception(cfg),
            **settings,
        )

    async def get(
        self,
        name_or_path: str,
        key: str | None = None,
        provider: str | None = None,
    ) -> SecretValue:
        """Get secret by name or file path.

        If name matches a configured source, uses that source, with ``key`` in place of the source's own.
        The source's ENV fallback holds the value of its own key, so it answers no other.
        Otherwise treats as file path (backwards compatible).

        Args:
            name_or_path: Secret name or file path.
            key: Optional key to extract from JSON secret.
            provider: Optional provider override.

        Returns:
            SecretValue with data and metadata.

        Raises:
            SecretNotFoundError: Secret not found.
            ProviderError: Provider communication failed.
            ProviderNotConfiguredError: Provider not configured.
        """
        # Provider override takes precedence
        if provider:
            return await self._get_from_provider(provider, name_or_path, key)

        # Check if it's a named source
        if name_or_path in self._sources:
            return await self._get_by_source(name_or_path, key)

        # Treat as file path (backwards compatible)
        return await self._get_from_provider("file", name_or_path, key)

    def get_sync(
        self,
        name_or_path: str,
        key: str | None = None,
        provider: str | None = None,
    ) -> SecretValue:
        """Get secret synchronously.

        Args:
            name_or_path: Secret name or file path.
            key: Optional key to extract from JSON secret.
            provider: Optional provider override.

        Returns:
            SecretValue with data and metadata.
        """
        # Provider override takes precedence
        if provider:
            return self._get_from_provider_sync(provider, name_or_path, key)

        # Check if it's a named source
        if name_or_path in self._sources:
            return self._get_by_source_sync(name_or_path, key)

        # Treat as file path
        return self._get_from_provider_sync("file", name_or_path, key)

    async def get_string(self, name_or_path: str, encoding: str = "utf-8") -> str:
        """Get secret as string.

        Args:
            name_or_path: Secret name or file path.
            encoding: String encoding (default: utf-8).

        Returns:
            Secret data as string.
        """
        value = await self.get(name_or_path)
        return value.decode(encoding)

    def get_string_sync(self, name_or_path: str, encoding: str = "utf-8") -> str:
        """Get secret as string synchronously.

        Args:
            name_or_path: Secret name or file path.
            encoding: String encoding (default: utf-8).

        Returns:
            Secret data as string.
        """
        value = self.get_sync(name_or_path)
        return value.decode(encoding)

    # -------------------------------------------------------------------------
    # List
    # -------------------------------------------------------------------------

    # Annotations in this class name `builtins.list`, because the `list` method shadows the builtin here.
    async def list(
        self,
        filter: SecretFilter | None = None,
        provider: str | None = None,
    ) -> builtins.list[str]:
        """List secret names/paths matching filter.

        Args:
            filter: Optional filter (prefix, tags, pattern).
            provider: Provider name. Defaults to "file".

        Returns:
            List of secret names/paths.

        Raises:
            ProviderNotConfiguredError: Provider not configured.
            ProviderError: Provider communication failed.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        return await p.list_async(filter)

    def list_sync(
        self,
        filter: SecretFilter | None = None,
        provider: str | None = None,
    ) -> builtins.list[str]:
        """List secret names/paths matching filter (sync)."""
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        return p.list_sync(filter)

    # -------------------------------------------------------------------------
    # Metadata
    # -------------------------------------------------------------------------

    async def get_metadata(
        self,
        path: str,
        provider: str | None = None,
    ) -> SecretMetadata:
        """Get secret metadata without fetching the value.

        Args:
            path: Secret path/name.
            provider: Provider name. Defaults to "file".

        Returns:
            SecretMetadata with available fields populated.

        Raises:
            SecretNotFoundError: Secret does not exist.
            ProviderNotConfiguredError: Provider not configured.
            ProviderError: Provider communication failed.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        return await p.get_metadata_async(path)

    def get_metadata_sync(
        self,
        path: str,
        provider: str | None = None,
    ) -> SecretMetadata:
        """Get secret metadata without fetching the value (sync)."""
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        return p.get_metadata_sync(path)

    # -------------------------------------------------------------------------
    # Create / Update / Delete
    # -------------------------------------------------------------------------

    async def create(
        self,
        path: str,
        value: bytes,
        tags: dict[str, str] | None = None,
        provider: str | None = None,
    ) -> SecretMetadata:
        """Create a new secret.

        Args:
            path: Secret path/name.
            value: Secret value as bytes.
            tags: Optional tags/labels. Ignored by file-based providers.
            provider: Provider name. Defaults to "file".

        Returns:
            SecretMetadata of the created secret.

        Raises:
            SecretAlreadyExistsError: Secret already exists.
            SecretPermissionError: Caller lacks write permission.
            ProviderNotConfiguredError: Provider not configured.
            ProviderError: Write failed.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        try:
            return await p.create_async(path, value, tags)
        finally:
            self._forget(provider_name, path)

    def create_sync(
        self,
        path: str,
        value: bytes,
        tags: dict[str, str] | None = None,
        provider: str | None = None,
    ) -> SecretMetadata:
        """Create a new secret (sync)."""
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        try:
            return p.create_sync(path, value, tags)
        finally:
            self._forget(provider_name, path)

    async def update(
        self,
        path: str,
        value: bytes,
        provider: str | None = None,
    ) -> SecretMetadata:
        """Update an existing secret's value.

        Args:
            path: Secret path/name.
            value: New secret value as bytes.
            provider: Provider name. Defaults to "file".

        Returns:
            SecretMetadata of the updated secret.

        Raises:
            SecretNotFoundError: Secret does not exist.
            SecretPermissionError: Caller lacks write permission.
            ProviderNotConfiguredError: Provider not configured.
            ProviderError: Write failed.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        try:
            return await p.update_async(path, value)
        finally:
            self._forget(provider_name, path)

    def update_sync(
        self,
        path: str,
        value: bytes,
        provider: str | None = None,
    ) -> SecretMetadata:
        """Update an existing secret's value (sync)."""
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        try:
            return p.update_sync(path, value)
        finally:
            self._forget(provider_name, path)

    async def delete(
        self,
        path: str,
        provider: str | None = None,
    ) -> None:
        """Delete a secret.

        Args:
            path: Secret path/name.
            provider: Provider name. Defaults to "file".

        Raises:
            SecretNotFoundError: Secret does not exist.
            SecretPermissionError: Caller lacks write permission.
            ProviderNotConfiguredError: Provider not configured.
            ProviderError: Delete failed.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        try:
            await p.delete_async(path)
        finally:
            self._forget(provider_name, path)

    def delete_sync(
        self,
        path: str,
        provider: str | None = None,
    ) -> None:
        """Delete a secret (sync)."""
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        try:
            p.delete_sync(path)
        finally:
            self._forget(provider_name, path)

    # -------------------------------------------------------------------------
    # Batch get
    # -------------------------------------------------------------------------

    async def batch_get(
        self,
        paths: builtins.list[str],
        provider: str | None = None,
    ) -> dict[str, SecretValue]:
        """Fetch multiple secrets concurrently.

        AWS uses its batch API. Any other provider is read ``batch_concurrency``
        secrets at a time.

        Args:
            paths: List of secret paths/names to fetch.
            provider: Provider name. Defaults to "file".

        Returns:
            Dict mapping each path to its SecretValue. Paths that fail are
            omitted and a warning is logged rather than raising. So are the
            paths left when a provider stops answering.

        Raises:
            ProviderNotConfiguredError: Provider not configured.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)

        if provider_name == "aws" and hasattr(p, "batch_get_async"):
            # hasattr narrows the attribute to `object`, but the AWS provider defines it as an async method.
            token = ON_GONE.set(functools.partial(self._forget_gone, provider_name))
            try:
                return await p.batch_get_async(paths)  # ty: ignore[not-callable]
            finally:
                ON_GONE.reset(token)

        found: dict[str, SecretValue] = {}
        unique = dict.fromkeys(paths)
        waiting = iter(unique)
        readers = min(self._batch_concurrency, len(unique))
        unanswered = 0

        async def _work() -> None:
            nonlocal unanswered
            # The workers share one iterator, so each path is read once.
            for path in waiting:
                try:
                    found[path] = await p.get_async(path)
                    unanswered = 0
                except (SecretNotFoundError, ProviderError) as e:
                    if isinstance(e, _AUTHORITATIVE):
                        self._forget_gone(provider_name, path)
                    unanswered = unanswered + 1 if isinstance(e, NoAnswerError) else 0
                    logger.warning("batch_get: failed to fetch secret", extra={"path": path, "error": str(e)})
                # Each read left would wait out the whole timeout as well.
                if unanswered >= max(readers, _OUTAGE_READS):
                    return

        workers = [asyncio.create_task(_work()) for _ in range(readers)]
        try:
            await asyncio.gather(*workers)
        finally:
            # An unexpected error in one leaves the others reading.
            for worker in workers:
                worker.cancel()
            # The caller may close the provider next.
            await asyncio.gather(*workers, return_exceptions=True)
        if unread := list(waiting):
            logger.warning(
                "batch_get: provider stopped answering, secrets left unread",
                extra={"provider": provider_name, "paths": unread},
            )
        return {path: found[path] for path in paths if path in found}

    def batch_get_sync(
        self,
        paths: builtins.list[str],
        provider: str | None = None,
    ) -> dict[str, SecretValue]:
        """Fetch multiple secrets (sync). Errors are logged and omitted.

        Args:
            paths: List of secret paths/names to fetch.
            provider: Provider name. Defaults to "file".

        Returns:
            Dict mapping each path to its SecretValue.

        Raises:
            ProviderNotConfiguredError: Provider not configured.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)

        results: dict[str, SecretValue] = {}
        for path in dict.fromkeys(paths):
            try:
                results[path] = p.get_sync(path)
            except (SecretNotFoundError, ProviderError) as e:
                if isinstance(e, _AUTHORITATIVE):
                    self._forget_gone(provider_name, path)
                logger.warning("batch_get_sync: failed to fetch secret", extra={"path": path, "error": str(e)})
        return results

    # -------------------------------------------------------------------------
    # Versioning (VersionedProvider only)
    # -------------------------------------------------------------------------

    async def get_version(
        self,
        path: str,
        version: str,
        key: str | None = None,
        provider: str | None = None,
    ) -> SecretValue:
        """Fetch a specific version of a secret.

        Only available on versioned providers (OpenBao, AWS, GCP, Azure).

        Args:
            path: Secret path.
            version: Version identifier (provider-specific format).
            key: Optional key to extract from structured secret.
            provider: Provider name. Defaults to "file".

        Returns:
            SecretValue for the requested version.

        Raises:
            VersioningNotSupportedError: Provider does not support versioning.
            SecretVersionNotFoundError: Version does not exist.
            SecretNotFoundError: Secret does not exist.
            ProviderNotConfiguredError: Provider not configured.
            ProviderError: Provider communication failed.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        if not isinstance(p, VersionedProvider):
            raise VersioningNotSupportedError(provider_name)
        return await p.get_version_async(path, version, key)

    def get_version_sync(
        self,
        path: str,
        version: str,
        key: str | None = None,
        provider: str | None = None,
    ) -> SecretValue:
        """Fetch a specific version of a secret (sync)."""
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        if not isinstance(p, VersionedProvider):
            raise VersioningNotSupportedError(provider_name)
        return p.get_version_sync(path, version, key)

    async def list_versions(
        self,
        path: str,
        provider: str | None = None,
    ) -> builtins.list[SecretMetadata]:
        """List all versions of a secret, newest first.

        Only available on versioned providers (OpenBao, AWS, GCP, Azure).

        Args:
            path: Secret path.
            provider: Provider name. Defaults to "file".

        Returns:
            List of SecretMetadata, one per version.

        Raises:
            VersioningNotSupportedError: Provider does not support versioning.
            SecretNotFoundError: Secret does not exist.
            ProviderNotConfiguredError: Provider not configured.
            ProviderError: Provider communication failed.
        """
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        if not isinstance(p, VersionedProvider):
            raise VersioningNotSupportedError(provider_name)
        return await p.list_versions_async(path)

    def list_versions_sync(
        self,
        path: str,
        provider: str | None = None,
    ) -> builtins.list[SecretMetadata]:
        """List all versions of a secret, newest first (sync)."""
        provider_name = provider or "file"
        p = self._get_provider(provider_name)
        if not isinstance(p, VersionedProvider):
            raise VersioningNotSupportedError(provider_name)
        return p.list_versions_sync(path)

    # -------------------------------------------------------------------------
    # Internal helpers
    # -------------------------------------------------------------------------

    def _get_provider(self, provider_name: str) -> SecretProvider:
        """Return named provider or raise ProviderNotConfiguredError."""
        p = self._providers.get(provider_name)
        if p is None:
            raise ProviderNotConfiguredError(provider_name)
        if provider_name == ProviderType.VAULT.value and p is self._providers.get(ProviderType.OPENBAO.value):
            _deprecated('provider="vault"', 'provider="openbao"')
        return p

    def _memory_get(self, cache_key: _CacheKey) -> SecretValue | None:
        """Return the memory-cache entry at any age, or None when absent or caching is disabled."""
        if not self._cache.config.enabled:
            return None
        with self._memory_cache_lock:
            return self._memory_cache.get(cache_key)

    def _stale_fallback(self, cache_key: _CacheKey) -> SecretValue | None:
        """Return the most recently cached value still inside the stale-grace window, or None.

        Both tiers are read again, so a value refused or replaced during the read that failed is not served.
        """
        with self._store_lock:
            candidates = (self._memory_get(cache_key), self._disk_get(cache_key))
        cfg = self._cache.config
        freshest: SecretValue | None = None
        for candidate in candidates:
            if candidate is None or not candidate.is_within_grace(cfg.ttl_secs, cfg.stale_grace_secs):
                continue
            if freshest is None or candidate.fetched_at > freshest.fetched_at:
                freshest = candidate
        return freshest

    def _disk_key(self, cache_key: _CacheKey) -> str:
        """Key the shared disk tier by the provider's backend identity, the path and the sub-key, as JSON.

        Every manager on a host shares the disk directory, so the provider name alone would let two
        backends, or two principals on one backend, read each other's entries. A source's other keys are
        a digest, because the cache logs this key.

        Raises:
            ProviderNotConfiguredError: No provider by that name is configured.
        """
        identity = self._identity(cache_key.provider)
        options = _options_digest(cache_key.options)
        named = [list(identity), cache_key.path, cache_key.key, *([options] if options else [])]
        return json.dumps(named, separators=(",", ":"))

    def _disk_group(self, provider_name: str, path: str) -> str:
        """Group a path's disk entries, every sub-key and spelling of it, so one change can drop them all."""
        identity = self._identity(provider_name)
        secret = self._get_provider(provider_name).canonical_path(path)
        return json.dumps([list(identity), secret], separators=(",", ":"))

    def _disk_get(self, cache_key: _CacheKey) -> SecretValue | None:
        """Return the disk entry, or None for a provider whose secrets stay out of that cache."""
        if not self._identity(cache_key.provider):
            return None
        group = self._disk_group(cache_key.provider, cache_key.path)
        part = self._disk_part(cache_key.provider, cache_key.path, cache_key.options)
        if not self._unremovable.isdisjoint({(group, None), (group, part)}):
            return None
        return self._cache.get(self._disk_key(cache_key), group, part)

    def _disk_part(self, provider_name: str, path: str, options: str) -> str:
        """Tell one source's entries from the rest of its group, by its spelling of the path and its other keys."""
        digest = _options_digest(options)
        if path == self._get_provider(provider_name).canonical_path(path):
            return digest
        return json.dumps([path, digest], separators=(",", ":"))

    def _identity(self, provider_name: str) -> tuple[str, ...]:
        """Return a provider's cache identity, deriving it once: its credential digests cost a KDF each.

        A class that isn't scalo's leads its identity with its own name, or one that replaces or extends
        a built-in would read the entries the built-in left on disk.

        Raises:
            ProviderNotConfiguredError: No provider by that name is configured.
        """
        provider = self._get_provider(provider_name)
        identity = self._identities.get(provider_name)
        if identity is None:
            identity = provider.cache_identity(self._cache.salt())
            own = type(provider)
            if identity and not own.__module__.startswith("scalo.secrets."):
                identity = (f"{own.__module__}.{own.__qualname__}", *identity)
            self._identities[provider_name] = identity
        return identity

    def _forget(self, provider_name: str, path: str, options: str | None = None) -> None:
        """Drop cached entries for ``path`` from both tiers.

        Args:
            provider_name: The provider they came from.
            path: The path.
            options: The other keys of the source whose read was refused, which drops that source's entries. None
                after a write, which may change what every source at the path reads, under any spelling of it.

        Raises:
            OSError: A disk entry could not be removed, so it could still be served.
        """
        provider = self._get_provider(provider_name)
        # OpenBao's is held under its old name as well.
        names = [name for name, held in self._providers.items() if held is provider]
        part = None if options is None else self._disk_part(provider_name, path, options)
        secret = provider.canonical_path(path)
        with self._store_lock:
            counts, counted = (self._generations, secret) if part is None else (self._refusals, path)
            for name in names:
                counts[(name, counted)] = counts.get((name, counted), 0) + 1
            with self._memory_cache_lock:
                for cache_key in [
                    k for k in self._memory_cache if k.provider in names and provider.canonical_path(k.path) == secret
                ]:
                    if part in (None, self._disk_part(provider_name, cache_key.path, cache_key.options)):
                        del self._memory_cache[cache_key]
            group = self._disk_group(provider_name, path)
            try:
                self._cache.delete_group(group, part)
            except OSError:
                self._unremovable.add((group, part))
                raise
            self._unremovable -= {held for held in self._unremovable if held[0] == group and part in (None, held[1])}

    def _forget_gone(self, provider_name: str, path: str, options: str = "") -> None:
        """Drop what a refused read of ``path`` had cached, logging an entry that can't be removed."""
        try:
            self._forget(provider_name, path, options)
        except OSError as e:
            logger.error("A dropped secret's cache file can't be removed", extra={"path": path, "error": str(e)})

    def _generation(self, provider_name: str, path: str) -> tuple[int, int, int]:
        """The cache clears, and the changes to and refusals of ``path`` so far: a read records them before it starts."""
        with self._store_lock:
            secret = self._get_provider(provider_name).canonical_path(path)
            changes = self._generations.get((provider_name, secret), 0)
            return self._clears, changes, self._refusals.get((provider_name, path), 0)

    def _store(
        self, cache_key: _CacheKey, value: SecretValue, generation: tuple[int, int, int], *, fetched: bool
    ) -> None:
        """Cache a value read at ``generation``, unless ``path`` has changed since.

        A value ``fetched`` from the provider goes to both tiers and is checked for rotation. One
        read from the disk tier goes to memory only.
        """
        old_value = None
        with self._store_lock:
            if self._generation(cache_key.provider, cache_key.path) != generation:
                logger.debug("Secret changed during the read, so it is not cached", extra={"key": cache_key.label()})
                return
            old_value = self._memory_put(cache_key, value)
            if fetched and self._identity(cache_key.provider):
                group = self._disk_group(cache_key.provider, cache_key.path)
                part = self._disk_part(cache_key.provider, cache_key.path, cache_key.options)
                self._cache.set(self._disk_key(cache_key), value, group, part)
        if fetched:
            self._check_rotation(cache_key.label(), old_value, value)

    def _count_hit(self) -> None:
        if self._metrics is not None:
            self._metrics.record_cache_hit()

    async def _fetch(self, cache_key: _CacheKey) -> SecretValue:
        """Read ``cache_key`` from its provider, skipping both cache tiers, and cache the result."""
        provider = self._get_provider(cache_key.provider)
        generation = self._generation(cache_key.provider, cache_key.path)
        value = await read_async(provider, cache_key.path, cache_key.key or None, _options(cache_key))
        if self._metrics is not None:
            self._metrics.record_fetch()
        self._store(cache_key, value, generation, fetched=True)
        return value

    def _check_rotation(self, name: str, old_value: SecretValue | None, value: SecretValue) -> None:
        """Emit a rotation event only when both versions are known and they differ."""
        old_version = old_value.version if old_value is not None else None
        if old_version is not None and value.version is not None and old_version != value.version:
            self._emit_rotation(name, old_version, value.version)

    def _memory_put(self, cache_key: _CacheKey, value: SecretValue) -> SecretValue | None:
        """Store a value in the memory cache and return the entry it replaced.

        Stores nothing and returns None when caching is disabled, so rotation
        detection has no previous version to compare against.
        """
        if not self._cache.config.enabled:
            return None
        with self._memory_cache_lock:
            old_value = self._memory_cache.get(cache_key)
            self._memory_cache[cache_key] = value
        return old_value

    def _env_fallback_var(self, name: str, source: SourceConfig) -> str | None:
        """Compute the ENV var name to use as fallback for a source.

        Priority:
        1. source.env_fallback (explicit override)
        2. {env_prefix}_{NAME.upper()} if manager has env_prefix
        3. NAME.upper() (auto, no prefix)
        """
        if source.env_fallback:
            return source.env_fallback
        upper = name.upper()
        if self._env_prefix:
            return f"{self._env_prefix}_{upper}"
        return upper

    def _resolve_env_fallback(self, name: str, source: SourceConfig) -> SecretValue | None:
        """Look up a configured source's ENV fallback, or None when it is not set.

        The log names the source and the variable from configuration, so nothing a caller
        passed in, which may be a secret's path, reaches it.
        """
        source_name = next((known for known in list(self._sources) if known == name), None)
        if source_name is None or (env_var := self._env_fallback_var(source_name, source)) is None:
            return None
        env_value = os.environ.get(env_var)
        if env_value is None:
            return None
        logger.warning(
            "Provider unavailable, using ENV fallback",
            extra={"source": source_name, "env_var": env_var},
        )
        return SecretValue(data=env_value.encode("utf-8"), fetched_at=datetime.now(UTC), source="env")

    async def _get_by_source(self, name: str, key: str | None = None) -> SecretValue:
        """Get secret using configured source, with ENV fallback on failure."""
        source = self._sources[name]
        provider_name = str(source.provider)
        path = source.path or source.secret_id

        if not path:
            raise SecretsError(f"source '{name}' has no path or secret_id")

        try:
            options = options_key(f"secrets.sources.{name}", source)
            return await self._get_from_provider(provider_name, path, key or source.key, options)
        except ProviderError, ProviderNotConfiguredError, SecretNotFoundError:
            fallback = None if key and key != source.key else self._resolve_env_fallback(name, source)
            if fallback is not None:
                return fallback
            raise

    def _get_by_source_sync(self, name: str, key: str | None = None) -> SecretValue:
        """Get secret using configured source, with ENV fallback on failure (sync)."""
        source = self._sources[name]
        provider_name = str(source.provider)
        path = source.path or source.secret_id

        if not path:
            raise SecretsError(f"source '{name}' has no path or secret_id")

        try:
            options = options_key(f"secrets.sources.{name}", source)
            return self._get_from_provider_sync(provider_name, path, key or source.key, options)
        except ProviderError, ProviderNotConfiguredError, SecretNotFoundError:
            fallback = None if key and key != source.key else self._resolve_env_fallback(name, source)
            if fallback is not None:
                return fallback
            raise

    async def _get_from_provider(
        self,
        provider_name: str,
        path: str,
        key: str | None,
        options: str = "",
    ) -> SecretValue:
        """Fetch from provider with caching and fallback."""
        cache_key = _CacheKey(provider_name, path, key or "", options)
        generation = self._generation(provider_name, path)

        remembered = self._memory_get(cache_key)
        if remembered is not None and not remembered.is_expired(self._cache.config.ttl_secs):
            logger.debug("Memory cache hit", extra={"key": cache_key.label()})
            self._count_hit()
            return remembered

        # Check disk cache
        cached = self._disk_get(cache_key)
        if cached and not cached.is_expired(self._cache.config.ttl_secs):
            self._store(cache_key, cached, generation, fetched=False)
            logger.debug("Disk cache hit", extra={"key": cache_key.label()})
            self._count_hit()
            return cached

        if self._metrics is not None:
            self._metrics.record_cache_miss()
        try:
            value = await self._fetch(cache_key)
            logger.debug("Provider fetch", extra={"key": cache_key.label(), "provider": provider_name})
            return value

        except _AUTHORITATIVE:
            self._forget(provider_name, path, options)
            raise
        except ProviderError as e:
            stale = self._stale_fallback(cache_key)
            if stale is not None:
                logger.warning(
                    "Provider failed, using stale cache",
                    extra={"provider": provider_name, "error": str(e), "key": cache_key.label()},
                )
                return stale
            raise

    def _get_from_provider_sync(
        self,
        provider_name: str,
        path: str,
        key: str | None,
        options: str = "",
    ) -> SecretValue:
        """Fetch from provider with caching and fallback (sync)."""
        cache_key = _CacheKey(provider_name, path, key or "", options)
        generation = self._generation(provider_name, path)

        remembered = self._memory_get(cache_key)
        if remembered is not None and not remembered.is_expired(self._cache.config.ttl_secs):
            self._count_hit()
            return remembered

        # Check disk cache
        cached = self._disk_get(cache_key)
        if cached and not cached.is_expired(self._cache.config.ttl_secs):
            self._store(cache_key, cached, generation, fetched=False)
            self._count_hit()
            return cached

        if self._metrics is not None:
            self._metrics.record_cache_miss()
        provider = self._get_provider(provider_name)
        try:
            value = provider.get_sync(path, key or None, **_options(cache_key))
            if self._metrics is not None:
                self._metrics.record_fetch()
            self._store(cache_key, value, generation, fetched=True)
            return value

        except _AUTHORITATIVE:
            self._forget(provider_name, path, options)
            raise
        except ProviderError as e:
            stale = self._stale_fallback(cache_key)
            if stale is not None:
                logger.warning(
                    "Provider failed, using stale cache",
                    extra={"provider": provider_name, "error": str(e)},
                )
                return stale
            raise

    def on_rotation(
        self,
        callback: RotationCallback,
        names: builtins.list[str] | None = None,
    ) -> None:
        """Register rotation callback.

        Args:
            callback: Function to call when secret rotates.
            names: Optional list of secret names to watch. None = all secrets.
        """
        self._rotation_callbacks.append((callback, names))

    def _emit_rotation(self, name: str, old_version: str | None, new_version: str) -> None:
        """Emit rotation event to callbacks."""
        event = RotationEvent(
            name=name,
            old_version=old_version,
            new_version=new_version,
            rotated_at=datetime.now(UTC),
        )

        for callback, names in self._rotation_callbacks:
            if names is None or name in names:
                try:
                    callback(event)
                except Exception as e:
                    logger.error("Rotation callback failed", extra={"error": str(e)})

    async def start_refresh(self) -> None:
        """Start the background refresh task, unless it is running or ``refresh_interval_secs`` is 0."""
        if self._refresh_task is not None or not self._cache.config.refresh_interval_secs:
            return

        stop_event = asyncio.Event()
        self._refresh_stop_event = stop_event
        self._refresh_task = asyncio.create_task(self._refresh_loop(stop_event))
        logger.info("Background refresh started")

    async def stop_refresh(self) -> None:
        """Stop the background refresh, waiting up to ``_REFRESH_STOP_SECS`` for a read it has under way.

        A read still going then is cancelled, and gets as long again to clean up. A caller that is
        cancelled leaves the refresh stopping.
        """
        stopper = self._refresh_stopper
        # start_refresh sets the event and the task together.
        if self._refresh_task is not None and self._refresh_stop_event is not None:
            self._refresh_stop_event.set()
            task, self._refresh_task = self._refresh_task, None
            stopper = self._refresh_stopper = asyncio.create_task(self._end_refresh(task))
        elif stopper is None or stopper.done():
            return
        await asyncio.shield(stopper)

    async def _end_refresh(self, task: asyncio.Task) -> None:
        """Wait for ``task`` to end, cancelling it once, and raise what it raised."""
        # A finished task may belong to a loop that has closed, which can't be waited on.
        if not task.done():
            await asyncio.wait([task], timeout=_REFRESH_STOP_SECS)
        if not task.done():
            task.cancel()
            await asyncio.wait([task], timeout=_REFRESH_STOP_SECS)
        if not task.done():
            logger.warning("Background refresh abandoned, its provider did not answer")
            return
        if not task.cancelled() and (fault := task.exception()) is not None:
            raise fault
        logger.info("Background refresh stopped")

    async def _refresh_loop(self, stop_event: asyncio.Event) -> None:
        """Refresh every cached secret on a jittered interval until ``stop_event`` is set."""
        cfg = self._cache.config

        while not stop_event.is_set():
            # Add jitter
            jitter = random.uniform(0, cfg.refresh_jitter_secs)
            interval = cfg.refresh_interval_secs + jitter

            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=interval,
                )
                break  # Stop event was set
            except TimeoutError:
                pass  # Normal timeout, do refresh

            # Refresh all cached secrets
            await self._refresh_all(stop_event)

    async def _refresh_all(self, stop_event: asyncio.Event | None = None) -> None:
        """Re-fetch every secret in the memory cache, fresh entries included, until ``stop_event`` is set."""
        with self._memory_cache_lock:
            keys = list(self._memory_cache.keys())

        for cache_key in keys:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                await self._fetch(cache_key)
            except _AUTHORITATIVE:
                self._forget_gone(cache_key.provider, cache_key.path, cache_key.options)
            except Exception as e:
                logger.warning(
                    "Refresh failed",
                    extra={"key": cache_key.label(), "error": str(e)},
                )

    def _record_health(self, name: str, healthy: bool) -> None:
        """Forget a provider's earlier fault now its health check returns, and say so when it is healthy again."""
        if self._health_faults.pop(name, None) is not None and healthy:
            logger.info("Health check of provider %s passes again", name)

    def _is_new_fault(self, name: str, fault: Exception) -> bool:
        """Note the error type a provider's health check raised, and return whether it differs from the last one."""
        error_type = type(fault).__name__
        if self._health_faults.get(name) == error_type:
            return False
        self._health_faults[name] = error_type
        return True

    def _record_health_fault(self, name: str, fault: Exception) -> None:
        """Log why a provider's health check raised, masked, once per error type until it stops raising."""
        if self._is_new_fault(name, fault):
            logger.warning(_FAULT_LOG, name, type(fault).__name__, mask_fault(str(fault)))

    async def _arecord_health_fault(self, name: str, fault: Exception) -> None:
        """Do what ``_record_health_fault`` does, masking on a worker thread so the event loop never stalls."""
        if self._is_new_fault(name, fault):
            try:
                reason = await mask_fault_off_loop(str(fault))
            except BaseException:
                # A check cancelled while masking has written nothing, so its fault is still to be logged.
                self._health_faults.pop(name, None)
                raise
            logger.warning(_FAULT_LOG, name, type(fault).__name__, reason)

    async def health_check(self) -> dict[str, bool]:
        """Check health of all configured providers.

        A provider whose check raises is reported ``False``, and the reason is logged as a warning once per
        error type, with credentials masked. A provider that returns ``False`` itself is reported as it says,
        and the providers that catch their own errors log the reason themselves.

        Returns:
            Map of provider name to health status, without a provider that has no check.
        """
        results = {}
        for name, provider in self._providers.items():
            try:
                results[name] = await provider.health_check_async()
            except Exception as fault:
                if isinstance(fault, OperationNotSupportedError) and fault.operation == "check health":
                    continue
                await self._arecord_health_fault(name, fault)
                results[name] = False
            else:
                self._record_health(name, results[name])
        return results

    def health_check_sync(self) -> dict[str, bool]:
        """Check health of all configured providers (sync).

        Logs a raised check the way ``health_check`` does.

        Returns:
            Map of provider name to health status, without a provider that has no check.
        """
        results = {}
        for name, provider in self._providers.items():
            try:
                results[name] = provider.health_check_sync()
            except Exception as fault:
                if isinstance(fault, OperationNotSupportedError) and fault.operation == "check health":
                    continue
                self._record_health_fault(name, fault)
                results[name] = False
            else:
                self._record_health(name, results[name])
        return results

    def clear_cache(self) -> None:
        """Clear all cached secrets (memory and disk)."""
        with self._store_lock:
            self._clears += 1
            with self._memory_cache_lock:
                self._memory_cache.clear()
            self._cache.clear()
        logger.info("Cache cleared")

    async def close(self) -> None:
        """Close manager and release resources."""
        try:
            await self.stop_refresh()
        finally:
            # OpenBao's is held under its old name as well.
            for provider in {id(held): held for held in self._providers.values()}.values():
                await provider.close()


__all__ = ["SecretFilter", "SecretMetadata", "SecretsManager"]
