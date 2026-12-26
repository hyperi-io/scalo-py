"""scalo Config Module - Re-exports from config.py for backward compatibility."""

import importlib
from typing import TYPE_CHECKING, Any

from .config import (
    ManagedSource,
    MountConfig,
    adopt_config,
    detect_environment,
    detect_helm_deployment,
    detect_standard_mounts,
    get_api_config,
    get_app_env,
    get_app_name,
    get_config,
    get_container_config,
    get_default_mounts,
    get_environment,
    get_logging_config,
    get_mount_config,
    get_settings,
    get_standard_env_vars,
    get_target_config,
    init_config_directory,
    settings,
    setup,
)
from .merge import (
    detect_file_type,
    merge_files,
    merge_gitignore,
    merge_json,
    merge_toml,
    merge_yaml,
)
from .typed import load_typed

if TYPE_CHECKING:
    from . import directory_store as directory_store
    from . import reloader as reloader
    from .directory_store import DirectoryConfigStore
    from .reloader import ConfigReloader, ReloaderConfig

# Loaded on first access: the store brings in dulwich and the logger, the reloader asyncio.
_LAZY = {
    "ConfigReloader": "reloader",
    "DirectoryConfigStore": "directory_store",
    "ReloaderConfig": "reloader",
    "directory_store": "directory_store",
    "reloader": "reloader",
}


def __getattr__(name: str) -> Any:
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # The module name comes from the fixed table above, never from the caller's input.
    # nosemgrep: python.lang.security.audit.non-literal-import.non-literal-import
    module = importlib.import_module(f".{_LAZY[name]}", __name__)
    value = module if name == _LAZY[name] else getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    # Config reloader
    "ConfigReloader",
    # Directory config store
    "DirectoryConfigStore",
    # Config classes and functions
    "ManagedSource",
    "MountConfig",
    "ReloaderConfig",
    "adopt_config",
    "detect_environment",
    # Merge functions
    "detect_file_type",
    "detect_helm_deployment",
    "detect_standard_mounts",
    "get_api_config",
    "get_app_env",
    "get_app_name",
    "get_config",
    "get_container_config",
    "get_default_mounts",
    "get_environment",
    "get_logging_config",
    "get_mount_config",
    "get_settings",
    "get_standard_env_vars",
    "get_target_config",
    "init_config_directory",
    "load_typed",
    "merge_files",
    "merge_gitignore",
    "merge_json",
    "merge_toml",
    "merge_yaml",
    "settings",
    "setup",
]
