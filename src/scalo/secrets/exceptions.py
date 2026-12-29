"""Exception hierarchy for scalo secrets module."""


class SecretsError(Exception):
    """Base exception for all secrets-related errors."""


class SecretNotFoundError(SecretsError):
    """Secret does not exist at the specified path."""

    def __init__(self, name: str, provider: str) -> None:
        self.name = name
        self.provider = provider
        super().__init__(f"secret '{name}' not found in provider '{provider}'")


class ProviderError(SecretsError):
    """Provider communication or operation failed."""

    def __init__(self, provider: str, message: str) -> None:
        self.provider = provider
        self.message = message
        super().__init__(f"provider '{provider}' error: {message}")


class ProviderNotConfiguredError(SecretsError):
    """Requested provider is not configured."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(f"provider '{provider}' not configured")


class ProviderNotAvailableError(SecretsError):
    """Provider dependencies not installed."""

    def __init__(self, provider: str, package: str, install_hint: str) -> None:
        self.provider = provider
        self.package = package
        self.install_hint = install_hint
        super().__init__(f"provider '{provider}' requires '{package}': {install_hint}")


class CacheError(SecretsError):
    """Cache operation failed."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"cache error: {reason}")


class AuthenticationError(ProviderError):
    """Provider authentication failed."""

    def __init__(self, provider: str, message: str) -> None:
        super().__init__(provider, message)


class SecretAlreadyExistsError(SecretsError):
    """Secret already exists at the specified path (create conflict)."""

    def __init__(self, name: str, provider: str) -> None:
        self.name = name
        self.provider = provider
        super().__init__(f"secret '{name}' already exists in provider '{provider}'")


class SecretPermissionError(ProviderError):
    """Caller lacks permission for the requested operation.

    Common in read-only service accounts attempting write operations.
    Message includes the operation attempted and hints at what role/policy is needed.
    """

    def __init__(self, provider: str, operation: str, path: str, hint: str | None = None) -> None:
        self.operation = operation
        self.path = path
        self.hint = hint
        message = f"permission denied: cannot {operation} '{path}'"
        if hint:
            message += f" -- {hint}"
        super().__init__(provider, message)


class SecretPendingDeletionError(ProviderError):
    """Secret is scheduled for deletion, so its name can be neither read nor reused.

    The name stays taken until the recovery window ends or the secret is restored.
    """

    def __init__(self, provider: str, operation: str, path: str) -> None:
        self.operation = operation
        self.path = path
        super().__init__(
            provider,
            f"cannot {operation} '{path}': the secret is scheduled for deletion and its name stays "
            "taken until the recovery window ends or the secret is restored",
        )


class SecretVersionNotFoundError(SecretNotFoundError):
    """Requested version does not exist."""

    def __init__(self, name: str, version: str, provider: str) -> None:
        self.version = version
        super().__init__(f"{name}@{version}", provider)


class VersioningNotSupportedError(ProviderError):
    """Provider does not support versioned access."""

    def __init__(self, provider: str) -> None:
        super().__init__(provider, "versioned access is not supported by this provider")


class OperationNotSupportedError(ProviderError):
    """Provider does not implement the operation."""

    def __init__(self, provider: str, operation: str) -> None:
        self.operation = operation
        super().__init__(provider, f"this provider can't {operation}")


class CredentialError(SecretsError):
    """A credential spec could not be resolved. Each subclass is one of scalo-rs's ``CredentialError`` variants."""


class MissingEnvVarError(CredentialError):
    """An ``env:`` spec named a variable that is not set."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"environment variable '{name}' is not set")


class VaultCredentialError(CredentialError):
    """A ``vault:``, ``bao:`` or ``openbao:`` lookup failed. ``__cause__`` holds the provider's error, if any."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(f"vault resolution failed: {message}")


class FileCredentialError(CredentialError):
    """A ``file:`` read failed."""

    def __init__(self, path: str, message: str) -> None:
        self.path = path
        self.message = message
        super().__init__(f"file credential '{path}' could not be read: {message}")


class AwsCredentialError(CredentialError):
    """An ``aws:`` lookup failed. ``__cause__`` holds the provider's error, if any."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(f"aws resolution failed: {message}")


class BadSpecError(CredentialError):
    """A credential spec was malformed."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(f"invalid credential spec: {message}")


class VaultUnsupportedError(CredentialError):
    """A ``vault:`` spec was used without the ``secrets-vault`` extra installed."""

    def __init__(self) -> None:
        super().__init__("vault: spec requires the `secrets-vault` extra to be installed")


class AwsUnsupportedError(CredentialError):
    """An ``aws:`` spec was used without the ``secrets-aws`` extra installed."""

    def __init__(self) -> None:
        super().__init__("aws: spec requires the `secrets-aws` extra to be installed")


__all__ = [
    "AuthenticationError",
    "AwsCredentialError",
    "AwsUnsupportedError",
    "BadSpecError",
    "CacheError",
    "CredentialError",
    "FileCredentialError",
    "MissingEnvVarError",
    "OperationNotSupportedError",
    "ProviderError",
    "ProviderNotAvailableError",
    "ProviderNotConfiguredError",
    "SecretAlreadyExistsError",
    "SecretNotFoundError",
    "SecretPendingDeletionError",
    "SecretPermissionError",
    "SecretVersionNotFoundError",
    "SecretsError",
    "VaultCredentialError",
    "VaultUnsupportedError",
    "VersioningNotSupportedError",
]
