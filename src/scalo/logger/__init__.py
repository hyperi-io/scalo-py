"""scalo Logger Module - Re-exports from logger.py for backward compatibility."""

from .logger import (
    ThrottleConfig,
    _is_ci_environment,
    _is_github_actions,
    debug,
    emojis_to_text,
    error,
    info,
    log,
    logger,
    parse_level,
    setup,
    strip_emojis,
    success,
    warning,
)

# Public API names (without underscore prefix)
is_ci_environment = _is_ci_environment
is_github_actions = _is_github_actions

__all__ = [
    "ThrottleConfig",
    "debug",
    "emojis_to_text",
    "error",
    "info",
    "is_ci_environment",
    "is_github_actions",
    "log",
    "logger",
    "parse_level",
    "setup",
    "strip_emojis",
    "success",
    "warning",
]
