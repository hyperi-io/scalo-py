"""scalo Logger Module - Re-exports from logger.py for backward compatibility.

The names load on first access (PEP 562), so importing ``scalo.logger.scrub``
alone does not pull in loguru.
"""

import importlib
import sys
import types
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .logger import (
        ThrottleConfig,
        debug,
        emojis_to_text,
        error,
        flush,
        info,
        log,
        logger,
        parse_level,
        setup,
        span,
        strip_emojis,
        success,
        warning,
    )
    from .logger import _is_ci_environment as is_ci_environment
    from .logger import _is_github_actions as is_github_actions

# Public name -> its name in scalo.logger.logger.
_EXPORTS = {
    "ThrottleConfig": "ThrottleConfig",
    "_is_ci_environment": "_is_ci_environment",
    "_is_github_actions": "_is_github_actions",
    "debug": "debug",
    "emojis_to_text": "emojis_to_text",
    "error": "error",
    "flush": "flush",
    "info": "info",
    "is_ci_environment": "_is_ci_environment",
    "is_github_actions": "_is_github_actions",
    "log": "log",
    "logger": "logger",
    "parse_level": "parse_level",
    "setup": "setup",
    "span": "span",
    "strip_emojis": "strip_emojis",
    "success": "success",
    "warning": "warning",
}


class _Package(types.ModuleType):
    """This package, keeping ``scalo.logger.logger`` the loguru logger once the submodule of that name loads."""

    def __setattr__(self, name: str, value: Any) -> None:
        # The import system binds each loaded submodule onto its package, which would shadow the logger.
        if name == "logger" and isinstance(value, types.ModuleType):
            return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _Package


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module("scalo.logger.logger"), _EXPORTS[name])
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "ThrottleConfig",
    "debug",
    "emojis_to_text",
    "error",
    "flush",
    "info",
    "is_ci_environment",
    "is_github_actions",
    "log",
    "logger",
    "parse_level",
    "setup",
    "span",
    "strip_emojis",
    "success",
    "warning",
]
