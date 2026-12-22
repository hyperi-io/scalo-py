"""scalo Config: enterprise configuration with an automatic cascade.

Provides zero-configuration, automatic cascade for Python applications.
Just import and use - no cascade implementation needed!

Configuration Cascade (7 Layers, highest wins)
====================================================

ALL configuration automatically follows this priority (highest to lowest):

    1. CLI args/switches  -> --host=X --port=Y (runtime, apps/CLIs only)
    2. ENV variables      -> MYAPP_DATABASE__HOST=prod.db.com (deployment)
    3. .env file          -> Local secrets (gitignored, never commit)
    4. settings.{env}.yaml -> Environment-specific (settings.production.yaml)
    5. settings.yaml      -> Project base config (team defaults)
    6. defaults.yaml      -> Safe fallback defaults (local dev)
    7. Hard-coded         -> Last resort in code (fallback values)

**.env Layer (loaded on request):**

    Importing scalo reads no .env file and leaves os.environ untouched.
    Layer 3 loads when the app asks for it: get_config() (load_dotenv=True
    by default) or ServiceApp.cli(). Either loads ./.env into os.environ,
    beneath every variable already set.

    Set DOTENV_CASCADE=true or use get_config(dotenv_cascade=True) to add
    ~/.env beneath ./.env (later overrides earlier):
        1. ~/.env          -> Home directory (global API keys, credentials)
        2. ./.env          -> Project directory (project-specific overrides)

**Real-World Example - database.host:**

    Priority    Source                      Value               When Used
    --------    ------                      -----               ---------
    1. CLI      --host prod.db.com          "prod.db.com"       CLI override
    2. ENV      MYAPP_DATABASE__HOST=test   "test.db"           CI/staging
    3. .env     MYAPP_DATABASE__HOST=local  "local.db"          Dev secrets
    4. {env}    settings.production.yaml    "prod-rw.db.com"    Prod deploy
    5. base     settings.yaml               "postgres.svc"      Team default
    6. defaults defaults.yaml               "localhost"         Safe default
    7. code     settings.get("db.host", "localhost")           Fallback

**Zero Configuration Required - Automatic Cascade:**

    # Just import and use - cascade is AUTOMATIC via Dynaconf!
    from scalo.config import settings

    # Direct attribute access (Pythonic)
    host = settings.database.host         # Cascade automatic!
    port = settings.database.port         # ENV > .env > files > defaults

    # Dict-style with fallback
    host = settings.get("database.host", "localhost")
    timeout = settings.get("api.timeout", 30)

**ENV Key Auto-Generation:**

    Config Path              Auto-Generated ENV Key
    -----------              ----------------------
    database.host         -> MYAPP_DATABASE__HOST
    api.timeout           -> MYAPP_API__TIMEOUT
    cache.disk.enabled    -> MYAPP_CACHE__DISK__ENABLED

    Prefix customizable via: ENV_PREFIX=MYAPP

**Multi-File Discovery:**

    For each config layer (defaults, settings, settings.{env}), files are
    searched across these locations (all merged, later overrides earlier):

    1. ./                          (current directory)
    2. ./config/                   (project config subdir)
    3. /config/                    (container ConfigMap mount)
    4. $XDG_CONFIG_HOME/{app_name}/, else ~/.config/{app_name}/ (user config)
    5. the mount config dir get_mount_config() resolves

    Both .yaml and .yml checked (.yaml first). All found files merged.

    **App name** resolved from: APP_NAME env -> <PREFIX>_APP_NAME -> the
    program name (``-m`` package or script stem) -> default "app".

    **App env** resolved from: APP_ENV -> ENVIRONMENT -> ENV -> the loaded
    settings' ``app_env`` key -> "development", as scalo-rs resolves it.
    Each candidate is trimmed, and a blank value is treated as unset. The
    settings files are picked from the three variables alone.

Quick Start
===========

    # Install
    pip install scalo

    # Use in your app (cascade automatic!)
    from scalo.config import settings

    db_host = settings.database.host    # No cascade logic needed!
    api_key = settings.api.key          # ENV > .env > yaml > defaults

Container-Aware Features
========================

Beyond configuration, this module provides:
- Auto-detection of container environments (K8s, Docker, bare metal)
- Smart defaults for mount paths based on detected environment
- Container deployment patterns (daemon, API, one-shot)
- Standard path discovery (/config, /secrets, /data, /logs)

See: get_mount_config(), detect_environment(), get_container_config()
"""

import logging
import os
import re
import sys
import tempfile
import warnings
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from dotenv import load_dotenv as dotenv_load
from dynaconf import Dynaconf

from scalo._bools import TRUE_WORDS, read_bool
from scalo._env_compat import control_flag, control_var, env_prefix
from scalo._loguru_guard import install as guard_loguru
from scalo.config.env_layer import EnvLayer, warn_no_prefix
from scalo.config.env_layer import loader_module as env_loader_module
from scalo.config.file_layer import FileLayer
from scalo.config.file_layer import loader_module as file_loader_module
from scalo.config.managed import ManagedSource, loader_module

guard_loguru()


def _debug_log(msg: str) -> None:
    """Log a debug message when DEBUG is set or LOG_LEVEL is DEBUG.

    Logs through the loguru singleton that scalo.logger wraps, because importing
    scalo.logger here runs its AUTO_LOGGER_CONFIG setup, which needs
    get_logging_config() from this module before it has finished importing.
    """
    if control_var("DEBUG") or (os.getenv("LOG_LEVEL") == "DEBUG"):
        from scalo._loguru import logger

        logger.debug(msg)


# cgroup path segments only a containerised process sits under; host daemons such as docker.service do not match.
_CONTAINER_CGROUP_MARKERS = ("/docker/", "/kubepods", "/lxc/", "/containerd/")
_DOCKER_SYSTEMD_SCOPE = re.compile(r"/docker-[0-9a-f]{64}\.scope")

# Runtime names found in the mount options of a container's own root filesystem.
_CONTAINER_ROOTFS_MARKERS = ("docker", "containerd", "kubelet")


def _cgroup_names_container(content: str) -> bool:
    """Return True when a /proc/<pid>/cgroup body places the process inside a container."""
    if any(marker in content for marker in _CONTAINER_CGROUP_MARKERS):
        return True
    return _DOCKER_SYSTEMD_SCOPE.search(content) is not None


def _rootfs_is_container_overlay(mountinfo: str) -> bool:
    """Return True when the mount at / is an overlay a container runtime built.

    Only the root mount counts: a host that runs containers lists their overlay mounts too.
    """
    for line in mountinfo.splitlines():
        fields = line.split(" ")
        if len(fields) < 5 or fields[4] != "/":
            continue
        _, separator, fs_part = line.partition(" - ")
        if not separator:
            continue
        fs_type = fs_part.split(" ", 1)[0]
        if "overlay" in fs_type and any(marker in fs_part for marker in _CONTAINER_ROOTFS_MARKERS):
            return True
    return False


def _is_container(root: Path = Path("/")) -> tuple[bool, str]:
    """Detect whether this process runs inside a container.

    Only container evidence counts, highest confidence first; the
    existence of a generic host path such as /data or /cache does not:

    1. K8s service account directory (``k8s_serviceaccount``)
    2. ``KUBERNETES_SERVICE_HOST`` env var (``kubernetes``)
    3. ``/.dockerenv`` (``dockerenv``)
    4. ``/proc/1/cgroup`` or ``/proc/self/cgroup`` under a container
       cgroup: ``/docker/``, ``/kubepods``, ``/lxc/``, ``/containerd/`` or a
       ``docker-<id>.scope`` (``cgroups_cgroup``)
    5. The mount at ``/`` in ``/proc/self/mountinfo`` is an overlay whose
       options name docker, containerd or kubelet (``mountinfo``)
    6. ``container``, ``DOCKER_CONTAINER`` or ``ECS_CONTAINER_METADATA_URI``
       env var (``env_<var>``)

    ``RuntimeEnvironment._is_container`` runs the same checks, then a PID 1 fallback.

    Args:
        root: Filesystem root the file checks read; tests pass a fake root.

    Returns:
        (is_container, detection_method)
    """
    if (root / "var/run/secrets/kubernetes.io/serviceaccount").exists():
        return True, "k8s_serviceaccount"

    if os.getenv("KUBERNETES_SERVICE_HOST"):
        return True, "kubernetes"

    if (root / ".dockerenv").exists():
        return True, "dockerenv"

    for cgroup_file in (root / "proc/1/cgroup", root / "proc/self/cgroup"):
        try:
            with open(str(cgroup_file), encoding="utf-8") as f:
                if _cgroup_names_container(f.read()):
                    return True, f"cgroups_{cgroup_file.name}"
        except FileNotFoundError, PermissionError:
            pass

    try:
        with open(str(root / "proc/self/mountinfo"), encoding="utf-8") as f:
            if _rootfs_is_container_overlay(f.read()):
                return True, "mountinfo"
    except FileNotFoundError, PermissionError:
        pass

    for var in ("container", "DOCKER_CONTAINER", "ECS_CONTAINER_METADATA_URI"):
        if os.getenv(var):
            return True, f"env_{var.lower()}"

    return False, "none"


def detect_environment() -> Literal["kubernetes", "docker", "container", "bare_metal"]:
    """Detect the current runtime environment.

    Returns:
        Environment type: "kubernetes", "docker", "container", or "bare_metal"
    """
    is_container, method = _is_container()

    _debug_log(f"Environment detected: {method}")

    if not is_container:
        return "bare_metal"

    # Map detection method to environment type
    if method in ("k8s_serviceaccount", "kubernetes"):
        return "kubernetes"
    elif method == "dockerenv":
        return "docker"
    else:
        return "container"


@dataclass
class MountConfig:
    """Container mount configuration for standard disk locations.

    Follows K8s/HELM/Docker/DevOps patterns:

    Core paths (always detected):
    - config_dir: READ-ONLY configuration (ConfigMap/configs)
    - secrets_dir: READ-ONLY secrets (K8s Secret/Docker secrets)
    - data_dir: PERSISTENT data (PVC/volumes)
    - temp_dir: EPHEMERAL temporary files (EmptyDir/tmpfs)
    - logs_dir: Application logs (PVC/EmptyDir/stdout)

    Additional DevOps paths (auto-detected if present):
    - cache_dir: Application cache (computed data)
    - run_dir: Runtime state (PID files, sockets)

    Constructing one creates no directories; create the ones you write to.
    """

    # Core paths
    config_dir: Path | None = None
    secrets_dir: Path | None = None
    data_dir: Path | None = None
    temp_dir: Path | None = None
    logs_dir: Path | None = None

    # Additional commonly used paths
    cache_dir: Path | None = None
    run_dir: Path | None = None

    def __post_init__(self):
        """Convert string paths to Path objects."""
        for name in ("config_dir", "secrets_dir", "data_dir", "temp_dir", "logs_dir", "cache_dir", "run_dir"):
            value = getattr(self, name)
            if isinstance(value, str):
                setattr(self, name, Path(value))


def detect_helm_deployment() -> bool:
    """Detect if running in a HELM-deployed pod.

    HELM deployments typically have:
    - Specific labels (app.kubernetes.io/managed-by=Helm)
    - HELM-specific environment variables
    - Standard mount patterns (/config, /secrets, /data)
    """
    # Check for HELM-specific environment variables
    if os.getenv("HELM_RELEASE_NAME"):
        return True

    # Check for standard HELM mount points
    helm_mounts = ["/config", "/secrets", "/data"]
    if sum(Path(mount).exists() for mount in helm_mounts) >= 2:
        return True

    # Check K8s downward API for HELM labels
    try:
        labels_file = Path("/etc/podinfo/labels")
        if labels_file.exists():
            labels = labels_file.read_text(encoding="utf-8")
            if "app.kubernetes.io/managed-by=Helm" in labels:
                return True
    except Exception:  # nosec B110 - Optional K8s label detection
        pass

    return False


def detect_standard_mounts() -> dict[str, Path]:
    """Auto-detect standard mount points based on what exists.

    Returns dict of detected mount points.
    """
    detected = {}

    # Standard paths to check in priority order
    # Use the globally detected app name (respects K8s APP_NAME, etc.)
    app_name = APP_NAME

    mount_checks = {
        "config_dir": [
            "/config",  # HELM standard
            "/app/config",  # Docker standard
            f"/etc/{app_name}",  # Linux standard with app name
            "/etc/config",  # Generic Linux
            f"/opt/{app_name}/config",  # Alternative app-specific
        ],
        "secrets_dir": [
            "/secrets",  # HELM standard
            "/run/secrets",  # Docker secrets standard
            "/app/secrets",  # Docker app-specific
            f"/etc/{app_name}/secrets",  # Linux app-specific
            "/var/run/secrets",  # Alternative runtime secrets
        ],
        "data_dir": [
            "/data",  # HELM standard
            "/app/data",  # Docker standard
            f"/var/lib/{app_name}",  # Linux standard with app name
            "/persistent",  # Generic PVC
            f"/opt/{app_name}/data",  # Alternative app-specific
        ],
        "logs_dir": [
            "/logs",  # HELM simple standard
            "/app/logs",  # Docker standard
            f"/var/log/{app_name}",  # Linux standard with app name
            "/data/logs",  # Persistent logs in data volume
            "/var/log",  # Fallback to general log dir
        ],
        "temp_dir": [
            tempfile.gettempdir(),  # Universal standard
            f"{tempfile.gettempdir()}/{app_name}",  # App-specific temp
            "/app/tmp",  # Docker app temp
            "/var/tmp",  # Alternative system temp (checked, not created)  # noqa: S108  # nosec B108
            "/run/tmp",  # Runtime temp (tmpfs)
        ],
        # Additional commonly used paths in DevOps
        "cache_dir": [
            "/cache",  # Simple cache volume
            "/app/cache",  # Docker app cache
            f"/var/cache/{app_name}",  # Linux standard cache
            "/data/cache",  # Persistent cache in data
        ],
        "run_dir": [
            f"/run/{app_name}",  # Runtime state (PIDs, sockets)
            f"/var/run/{app_name}",  # Alternative runtime
            "/app/run",  # Docker runtime
        ],
    }

    for mount_type, paths in mount_checks.items():
        for path_str in paths:
            path = Path(path_str)
            if path.exists():
                detected[mount_type] = path
                _debug_log(f"Detected {mount_type}: {path}")
                break

    return detected


def get_default_mounts(environment: str, app_name: str, auto_detect: bool = True) -> MountConfig:
    """Return sensible mount defaults based on detected environment.

    Priority:
    1. Auto-detected existing mounts
    2. HELM standard paths (if HELM detected)
    3. Environment-specific defaults
    4. Generic fallback

    Args:
        environment: Detected environment type
        app_name: Application name for path construction
        auto_detect: Whether to use auto-detected paths

    Returns:
        MountConfig with appropriate paths for the environment
    """
    if not auto_detect:
        # Use generic paths when auto-detection is disabled
        return MountConfig(
            config_dir=Path("/app/config"),
            secrets_dir=Path("/app/secrets"),
            data_dir=Path("/app/data"),
            temp_dir=Path(tempfile.gettempdir()),
            logs_dir=Path("/app/logs"),
        )

    # First, try to detect existing standard mounts
    detected = detect_standard_mounts()

    # Check if this is a HELM deployment
    is_helm = detect_helm_deployment()

    if environment == "kubernetes":
        if is_helm:
            # HELM standard paths
            config = MountConfig(
                config_dir=detected.get("config_dir", Path("/config")),
                secrets_dir=detected.get("secrets_dir", Path("/secrets")),
                data_dir=detected.get("data_dir", Path("/data")),
                temp_dir=detected.get("temp_dir", Path(tempfile.gettempdir())),
                logs_dir=detected.get("logs_dir", Path("/logs")),
                cache_dir=detected.get("cache_dir"),  # Optional
                run_dir=detected.get("run_dir"),  # Optional
            )
            _debug_log("HELM K8s mount paths detected")
        else:
            # Generic K8s paths
            config = MountConfig(
                config_dir=detected.get("config_dir", Path("/app/config")),
                secrets_dir=detected.get("secrets_dir", Path("/app/secrets")),
                data_dir=detected.get("data_dir", Path("/app/data")),
                temp_dir=detected.get("temp_dir", Path(tempfile.gettempdir())),
                logs_dir=detected.get("logs_dir", Path("/app/logs")),
                cache_dir=detected.get("cache_dir"),  # Optional
                run_dir=detected.get("run_dir"),  # Optional
            )
            _debug_log("K8s mount paths - using app namespace")

    elif environment in ["docker", "container"]:
        # Docker convention - /app namespace with detected overrides
        config = MountConfig(
            config_dir=detected.get("config_dir", Path("/app/config")),
            secrets_dir=detected.get("secrets_dir", Path("/run/secrets")),
            data_dir=detected.get("data_dir", Path("/app/data")),
            temp_dir=detected.get("temp_dir", Path(tempfile.gettempdir()) / app_name),
            logs_dir=detected.get("logs_dir", Path("/app/logs")),
            cache_dir=detected.get("cache_dir", Path("/app/cache")),
            run_dir=detected.get("run_dir", Path(f"/run/{app_name}")),
        )
        _debug_log("Docker mount paths - /app namespace")

    else:  # bare_metal
        # Local development - user home directory
        home = Path.home()
        config = MountConfig(
            config_dir=home / f".config/{app_name}",
            secrets_dir=home / f".{app_name}/secrets",
            data_dir=home / f".local/share/{app_name}",
            temp_dir=Path(tempfile.gettempdir()) / app_name,
            logs_dir=home / f".local/share/{app_name}/logs",
            cache_dir=home / f".cache/{app_name}",
            run_dir=Path(f"/run/user/{os.getuid()}/{app_name}") if hasattr(os, "getuid") else None,
        )
        _debug_log("Local mount paths - user home directory")

    return config


# Configurable environment-variable prefix for the whole cascade.
# Empty by default, so knobs read bare and the cascade reads no env var.
ENV_PREFIX = env_prefix()


_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value: Any) -> Any:
    """Return ``value`` with each ``${VAR}`` in its strings, at any depth, taken from the environment.

    Raises:
        ValueError: A variable it names is not set.
    """
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if not isinstance(value, str):
        return value

    def lookup(match: re.Match[str]) -> str:
        if (found := os.environ.get(match[1])) is None:
            raise ValueError(f"environment variable {match[1]!r} is not set")
        return found

    return _ENV_REFERENCE.sub(lookup, value)


# Program names that say nothing about the application being run.
_NON_APP_PROGRAM_NAMES = frozenset({"__main__", "pytest", "python"})


def _dash_m_module(argv: list[str]) -> str | None:
    """Return the module ``python -m`` is locating, while ``sys.argv[0]`` is still ``-m``.

    At that point ``sys.argv`` holds only the script arguments, so the module
    name is read from ``sys.orig_argv``: the token just before those arguments,
    either ``pkg`` after a separate ``-m`` or the tail of a joined ``-mpkg``.
    """
    orig_argv = getattr(sys, "orig_argv", [])
    index = len(orig_argv) - len(argv)
    if index < 1 or orig_argv[index + 1 :] != argv[1:]:
        return None
    token = orig_argv[index]
    if token.startswith("-"):
        return token.partition("m")[2] or None
    return token


def _app_name_from_argv() -> str | None:
    """Derive an app name from how the interpreter was started, importing nothing.

    ``python -m pkg[.mod]`` gives ``pkg``, a script or console entry point gives
    its stem. ``-c``, ``-`` and an empty ``argv[0]`` name no program, and
    ``__main__``, ``pytest`` and ``python`` are skipped. Underscores become hyphens.
    """
    argv = list(getattr(sys, "argv", None) or [""])
    argv0 = argv[0]

    candidates = []
    if argv0 == "-m":
        module = _dash_m_module(argv)
    else:
        main_spec = getattr(sys.modules.get("__main__"), "__spec__", None)
        module = getattr(main_spec, "name", None)
    if module:
        candidates.append(module.split(".")[0])
    if argv0 and not argv0.startswith("-"):
        candidates.append(Path(argv0).stem)

    for name in candidates:
        if name and name not in _NON_APP_PROGRAM_NAMES:
            return name.replace("_", "-")
    return None


def get_app_name() -> str:
    """Get the application name.

    Priority order (nothing is imported to guess a name):

    1. ``APP_NAME`` environment variable (K8s/Docker standard)
    2. ``<PREFIX>_APP_NAME`` when the app sets an env prefix
    3. The program name: the ``-m`` package, else the script stem
    4. ``"app"``
    """
    app_name = os.getenv("APP_NAME")
    if app_name:
        return app_name

    app_name = control_var("APP_NAME")
    if app_name:
        return app_name

    return _app_name_from_argv() or "app"


APP_NAME = get_app_name()


_log = logging.getLogger(__name__)

_APP_ENV_VARS = ("APP_ENV", "ENVIRONMENT", "ENV")
_DEFAULT_APP_ENV = "development"

# Process-wide, as scalo-rs's: the default posture is logged once, whoever asks first.
_default_app_env_warned = False


def _non_blank(value: object) -> str | None:
    """Return ``value`` trimmed when it is text with something left, else None."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _app_env_from_vars() -> str | None:
    """Return the first of APP_ENV, ENVIRONMENT and ENV that holds a value, trimmed."""
    for name in _APP_ENV_VARS:
        value = _non_blank(os.getenv(name))
        if value is not None:
            return value
    return None


def _app_env_from_cascade() -> str | None:
    """Return the loaded settings' ``app_env`` key, or None before this module has built them."""
    loaded = globals().get("settings")
    return None if loaded is None else _non_blank(loaded.get("app_env", None))


def get_app_env() -> str:
    """Return the application environment, resolved as scalo-rs resolves it.

    Priority order:
    1. APP_ENV environment variable
    2. ENVIRONMENT environment variable
    3. ENV environment variable
    4. The loaded settings' ``app_env`` key, so ``<PREFIX>_APP_ENV`` or
       ``app_env`` in a settings file names it
    5. Default to "development", with one warning per process

    Each candidate is stripped of surrounding whitespace before use, and a
    value that is empty or whitespace-only is treated as unset.
    """
    global _default_app_env_warned
    app_env = _app_env_from_vars() or _app_env_from_cascade()
    if app_env is not None:
        return app_env
    # Logged only where a handler records it, as scalo-rs logs only to a live subscriber.
    if not _default_app_env_warned and _log.hasHandlers():
        _default_app_env_warned = True
        _log.warning(
            "none of APP_ENV, ENVIRONMENT or ENV is set and the config has no app_env, so the app environment "
            "defaults to development and production-only safety checks are disabled -- set APP_ENV=production, "
            "or app_env: production in the config, on a production deployment"
        )
    return _DEFAULT_APP_ENV


def is_production() -> bool:
    """Return True when :func:`get_app_env` is ``production`` or ``prod`` in ASCII case, as scalo-rs decides.

    Settings that are insecure by design, such as OpenBao's ``skip_verify``, are refused when this holds.
    """
    app_env = get_app_env()
    return app_env.isascii() and app_env.lower() in ("production", "prod")


# The settings files are found before any settings exist, so the variables alone pick them.
APP_ENV = _app_env_from_vars() or _DEFAULT_APP_ENV

# Auto-detection settings (can be disabled via env var)
AUTO_DETECT = control_flag("AUTO_DETECT", default=True)
DETECTED_ENV = detect_environment() if AUTO_DETECT else "bare_metal"

# Get mount configuration based on environment
MOUNT_CONFIG = get_default_mounts(DETECTED_ENV, APP_NAME, AUTO_DETECT)

# Determine config directory based on environment
if DETECTED_ENV in ["kubernetes", "docker", "container"]:
    # Container environment - use mount config
    config_dir = MOUNT_CONFIG.config_dir
else:
    # Development environment - use local paths
    current_file = Path(__file__)
    if "/src/scalo/" in str(current_file):
        # Development: use project root
        project_root = current_file.parent.parent.parent
        config_dir = project_root / "config"
    else:
        # Installed package: use mount config
        config_dir = MOUNT_CONFIG.config_dir


def _user_config_home() -> Path | None:
    """Return ``$XDG_CONFIG_HOME`` when it holds an absolute path, else ``~/.config``, or None with no home."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg)
    try:
        return Path.home() / ".config"
    except RuntimeError:
        return None


def _find_config_files(base_name: str) -> list[str]:
    """Find config files across all search locations.

    Searches (in order, all merged -- later locations override earlier):
    1. Current directory (./)
    2. Project config subdir (./config/)
    3. Container mount (/config/) -- always checked, no-op if absent
    4. User config ($XDG_CONFIG_HOME/{app_name}/, else ~/.config/{app_name}/) --
       only when the app name is not the "app" fallback
    5. Mount config dir (from environment detection)

    Both .yaml and .yml extensions are checked (.yaml first).
    """
    found = []
    seen: set[Path] = set()
    search_dirs = [
        Path("."),
        Path("./config"),
        Path("/config"),
    ]

    user_config_home = _user_config_home()
    if APP_NAME and APP_NAME != "app" and user_config_home is not None:
        search_dirs.append(user_config_home / APP_NAME)

    # Mount config dir from environment detection
    if config_dir and config_dir not in search_dirs:
        search_dirs.append(config_dir)

    for search_dir in search_dirs:
        if not search_dir.is_dir():
            continue
        for ext in [".yaml", ".yml"]:
            candidate = search_dir / f"{base_name}{ext}"
            if candidate.exists():
                # Kept by the path searched, not its symlink target, so a reload follows a ConfigMap's ..data swap.
                target = candidate.resolve()
                if target not in seen:
                    seen.add(target)
                    found.append(str(candidate.absolute()))
                    _debug_log(f"Config file found: {candidate}")

    return found


def _discover_files(app_env: str) -> list[str]:
    """Return every defaults, settings and ``settings.{app_env}`` file found, lowest priority first."""
    return [
        *_find_config_files("defaults"),
        *_find_config_files("settings"),
        *_find_config_files(f"settings.{app_env}"),
    ]


# The module-level settings reads the files found at import, for the app env of that moment.
settings_files = _discover_files(APP_ENV)


def _default_dotenv_files(cascade: bool) -> list[str]:
    """Return the .env files layer 3 reads, lowest priority first.

    That is ./.env, with ~/.env beneath it when cascade is on. Dynaconf's own
    .env loader stays off because it walks up from the script and the working
    directory to the filesystem root and loads the first .env it finds.
    """
    files = [str(Path.cwd() / ".env")]
    if cascade:
        files.insert(0, str(Path.home() / ".env"))
    return files


def _load_dotenv_cascade(dotenv_files: list[str] | None = None) -> None:
    """Load multiple .env files in cascade order.

    Files are loaded in order, with later files overriding earlier ones.
    This allows home directory .env to provide defaults, with project
    .env providing overrides.

    Args:
        dotenv_files: List of .env file paths to load. If None, uses default
                     cascade: [~/.env, ./.env]
    """
    if dotenv_files is None:
        dotenv_files = _default_dotenv_files(cascade=True)

    # Lowest priority first, so a later file's ${NAME} reads the files before it. A name an
    # earlier file set makes way for this file's, and a name exported before the load never does.
    exported = set(os.environ)
    for env_file in dotenv_files:
        path = Path(env_file).expanduser()
        if path.exists():
            for name, value in dotenv_values(path, interpolate=False).items():
                if value is not None and name not in exported:
                    os.environ.pop(name, None)
            dotenv_load(path, override=False)
            _debug_log(f"Loaded .env file: {path}")


def _cascade(
    prefix: str, files: FileLayer, env: EnvLayer, managed: ManagedSource | None = None, merge_enabled: bool = False
) -> Dynaconf:
    """Build a settings object that reads ``files``, then the ``managed`` store, then ``env``.

    Each layer merges itself into the ones beneath, so ``merge_enabled`` decides only
    what an app's own ``set`` and ``update`` calls do.
    """
    loaders = [file_loader_module(files)]
    if managed:
        loaders.append(loader_module(managed))
    loaders.append(env_loader_module(env))
    built = Dynaconf(
        envvar_prefix=prefix or False,
        load_dotenv=False,  # layer 3 loads on request, in _load_dotenv_layer
        environments=False,
        merge_enabled=merge_enabled,
        loaders=loaders,
    )
    built._setup()
    # On the wrapped Settings, which adopt_config hands to the module-level settings.
    object.__setattr__(built._wrapped, "_scalo_file_layer", files)
    object.__setattr__(built._wrapped, "_scalo_env_layer", env)
    return built


def config_files(config: Any = None) -> list[str]:
    """Return the settings files ``config`` reads that exist, lowest priority first.

    ``config`` defaults to the module-level ``settings``. The file layer reads them
    itself, so Dynaconf's ``settings_module`` stays empty.
    """
    wrapped = getattr(settings if config is None else config, "_wrapped", None)
    layer = getattr(wrapped, "_scalo_file_layer", None)
    return layer.existing() if isinstance(layer, FileLayer) else []


def env_reads_empty(name: str, config: Any = None) -> bool:
    """Return True when the env var ``name`` set to the empty string holds a value.

    The rule is ``config``'s ``env_empty_as_unset`` and ``env_empty_as_set``, and
    ``config`` defaults to the module-level ``settings``, which ``ServiceApp`` adopts.
    Flat env lookups outside the cascade, such as the Kafka ones, read it too.
    """
    wrapped = getattr(settings if config is None else config, "_wrapped", None)
    layer = getattr(wrapped, "_scalo_env_layer", None)
    return (layer if isinstance(layer, EnvLayer) else EnvLayer()).reads_empty(name)


# No env var reaches it until ENV_PREFIX names a prefix, then <PREFIX>_<KEY> does.
settings = _cascade(ENV_PREFIX, FileLayer(tuple(settings_files), local_siblings=True), EnvLayer(ENV_PREFIX))


@dataclass(slots=True)
class _DotenvLayer:
    """What the .env layer has done to os.environ, held process-wide as os.environ is.

    Attributes:
        added: Each variable the layer added, and the value it set.
        off: A named config file turned the layer off, so ./.env and ~/.env stay unread.
    """

    added: dict[str, str] = field(default_factory=dict)
    off: bool = False


_DOTENV = _DotenvLayer()


def _load_dotenv_layer(cascade: bool = False, dotenv_files: list[str] | None = None) -> None:
    """Load layer 3 into os.environ, beneath every variable already set.

    Called from get_config() and ServiceApp.cli(), never at import, so a
    process that only imports scalo keeps the environment it started with.
    The DOTENV_CASCADE flag adds ~/.env exactly as ``cascade=True`` does.
    Once a named config file has turned the layer off, only ``dotenv_files``
    loads.

    Args:
        cascade: Put ~/.env beneath ./.env.
        dotenv_files: Files to load instead of the defaults, lowest priority first.
    """
    if _DOTENV.off and not dotenv_files:
        return
    before = dict(os.environ)
    if not dotenv_files:
        dotenv_files = _default_dotenv_files(cascade or control_flag("DOTENV_CASCADE"))
    _load_dotenv_cascade(dotenv_files)
    _DOTENV.added.update((name, value) for name, value in os.environ.items() if name not in before)
    # Dynaconf snapshots the environment on first access, so a settings object already read would miss the load.
    if settings.configured and dict(os.environ) != before:
        settings.reload()


def _set_by_dotenv(name: str) -> bool:
    """Return True when the variable ``name`` still holds the value the .env layer gave it."""
    value = _DOTENV.added.get(name)
    return value is not None and os.environ.get(name) == value


def _turn_off_dotenv_layer() -> None:
    """Take each variable the .env layer added back out of os.environ, and load no more.

    A variable whose value has changed since it loaded is kept. ``ServiceApp`` calls
    this when a config file is named, before it parses the flags, so neither the
    flags nor a later ``get_config()`` read ``.env``.
    """
    removed = [name for name, value in _DOTENV.added.items() if os.environ.get(name) == value]
    for name in removed:
        del os.environ[name]
    _DOTENV.added.clear()
    _DOTENV.off = True
    if removed and settings.configured:
        settings.reload()


# =============================================================================
# Configuration Cascade (7 layers, highest wins)
# =============================================================================
#
#   1. CLI args            -> Runtime override
#   2. ENV vars            -> Deployment/secrets
#   3. .env file           -> Local dev secrets
#   4. settings.{env}.yaml -> Environment-specific local file
#   5. settings.yaml       -> Project base
#   6. defaults.yaml       -> Safe defaults
#   7. Hard-coded          -> Last resort
# =============================================================================


def get_settings():
    """Get standard dynaconf settings object with automatic cascade.

    The cascade is AUTOMATIC - just access values:
        settings.database.host    # ENV > .env > yaml > defaults
        settings.get("api.timeout", 30)

    The .env layer is present once get_config() or ServiceApp.cli() has
    loaded it. Importing scalo loads none.

    Returns:
        Dynaconf settings object with 7-layer cascade built-in
    """
    return settings


def get_config(
    additional_files: list[str] | None = None,
    env_prefix: str | None = None,
    load_dotenv: bool = True,
    merge_existing: bool = True,
    dotenv_cascade: bool = False,
    dotenv_files: list[str] | None = None,
    managed: ManagedSource | None = None,
    env_map: Mapping[str, str] | None = None,
    env_raw: bool = False,
    env_empty_as_unset: bool = True,
    env_empty_as_set: Collection[str] = (),
):
    """Get configuration with optional additional file sources.

    Creates a NEW Dynaconf instance with custom file sources while
    preserving the automatic 7-layer cascade behavior.

    **Use Cases:**

        # Add plugin configs
        config = get_config(additional_files=["plugins/auth.yaml", "plugins/cache.yaml"])

        # Custom prefix for multi-tenant apps
        config = get_config(env_prefix="TENANT1")

        # Disable .env for security
        config = get_config(load_dotenv=False)

        # Fresh config (ignore default settings)
        config = get_config(merge_existing=False)

        # Enable .env cascade (home + project)
        config = get_config(dotenv_cascade=True)

        # Custom .env file list
        config = get_config(dotenv_files=["~/.env", "/etc/myapp/.env", ".env"])

    **Automatic Cascade Still Works:**

        config = get_config(additional_files=["custom.yaml"])
        value = config.database.host  # Still cascades: ENV > .env > custom.yaml > ...

    **.env Cascade (when dotenv_cascade=True):**

        Files loaded in order (later overrides earlier):
        1. ~/.env          - Home directory (global defaults, API keys)
        2. ./.env          - Project directory (project-specific overrides)

    Example:
            # ~/.env
            API_KEY=global-key
            DEBUG=false

            # ./project/.env
            DEBUG=true  # Overrides home

            # Result: API_KEY=global-key, DEBUG=true

    Args:
        additional_files: Additional config file paths to merge (list of str)
                         Files loaded in order, later files have higher priority
                         Paths can be absolute or relative to config_dir
        env_prefix: Environment variable prefix (default: ENV_PREFIX at import).
                   Example: "TENANT1" -> TENANT1_DATABASE__HOST. With none,
                   only env_map names are read, and with no env_map either
                   it logs one warning, as scalo-rs does.
        load_dotenv: Load ./.env from the working directory into os.environ
                    (default: True). Importing scalo loads none, so this or
                    ServiceApp.cli() is where layer 3 is read.
                    Set False for security-sensitive contexts
        merge_existing: Read the defaults, settings and settings.{env} files
                       the standard locations hold (default: True), found
                       after the .env load so its APP_ENV counts, and the
                       <name>.local.<ext> beside each file read.
                       Set False to read additional_files alone
        dotenv_cascade: Enable .env cascade loading (default: False, or the
                       DOTENV_CASCADE flag). When on, loads ~/.env then ./.env
                       (home as base, project as overlay). Implies load_dotenv=True.
        dotenv_files: Custom list of .env files to load in order (optional)
                     Later files override earlier ones. Implies load_dotenv=True.
                     Example: ["~/.env", "/etc/myapp/.env", ".env"]
        managed: The Windows registry key or macOS preference domain Group
                 Policy or MDM writes. Read on every load and reload, above
                 the settings files and below env vars. None reads nothing.
                 See docs/core-pillars/managed-config.md.
        env_map: Env var name to dotted config key, such as
                 ``{"MYAPP_HUNTS_DIR": "hunts.hunt_dir"}``. Read whatever the
                 prefix, and a mapped name is not also read by the prefix rule.
        env_raw: Keep env values as the strings the env holds, for the app's
                 model to convert. By default a value parses as TOML, so
                 ``2.2`` reads as a float.
        env_empty_as_unset: Skip an env var set to the empty string, so the
                 layers beneath it decide the key (default: True, as
                 scalo-rs reads it). False sets the key to "".
        env_empty_as_set: Env var names, prefixed or ``env_map`` ones, whose
                 empty value sets the key to "" while ``env_empty_as_unset``
                 skips every other empty var.

    Returns:
        Dynaconf settings object with cascade built-in

    Raises:
        ValueError: On first access, when the managed store sets a key
            holding a secret. At once, when an ``env_map`` key is not a dotted
            config key.

    Examples:
        # Add monitoring config
        config = get_config(additional_files=["monitoring.yaml"])
        metrics_port = config.metrics.port  # Cascade automatic!

        # Multi-tenant with custom prefix
        tenant_config = get_config(
            additional_files=["tenants/acme.yaml"],
            env_prefix="ACME"
        )
        db = tenant_config.database.host  # ACME_DATABASE__HOST > acme.yaml > ...

        # Plugin system
        plugin_config = get_config(
            additional_files=["plugins/auth.yaml", "plugins/cache.yaml"],
            merge_existing=True  # Merge with main settings
        )

        # Enable .env cascade (home defaults + project overrides)
        config = get_config(dotenv_cascade=True)
        # Loads: ~/.env (base) -> ./.env (overlay)

        # Custom .env file order
        config = get_config(dotenv_files=[
            "~/.config/myapp/.env",  # User config
            "/etc/myapp/.env",       # System config
            ".env",                  # Project config (highest priority)
        ])
    """
    # Use provided prefix or default
    prefix = env_prefix or ENV_PREFIX

    if load_dotenv or dotenv_cascade or dotenv_files:
        _load_dotenv_layer(dotenv_cascade, dotenv_files)

    # Found after the .env load, so an APP_ENV that .env sets picks its settings.{env} files.
    config_files = _discover_files(_app_env_from_vars() or _DEFAULT_APP_ENV) if merge_existing else []

    # Add additional files (higher priority than existing)
    if additional_files:
        for file_path in additional_files:
            path = Path(file_path)
            # Make relative paths relative to config_dir
            if not path.is_absolute() and config_dir:
                path = config_dir / file_path
            if path.exists():
                config_files.append(str(path))
            else:
                _debug_log(f"[WARN] Config file not found: {path}")

    files = FileLayer(tuple(config_files), local_siblings=merge_existing)
    env = EnvLayer(prefix or "", dict(env_map or {}), env_raw, env_empty_as_unset, frozenset(env_empty_as_set))
    if not env.prefix and not env.env_map:
        warn_no_prefix()
    return _cascade(prefix, files, env, managed, merge_enabled=True)


def adopt_config(config):
    """Make ``config`` the content of the module-level ``settings``.

    ``settings`` is built at import, with the ``ENV_PREFIX`` of that moment and
    none of the files an app names later. Code that reads it directly -- the
    version check, span export, the expression profile and the Kafka health
    thresholds among it -- would otherwise never see the app's own env prefix or
    its ``--config`` file. ``ServiceApp`` adopts the config it loads for that
    reason. A later reload, which swaps the content of ``settings`` the same way,
    then reloads the adopted config.

    Call it once per process, as ``ServiceApp`` does. The expression profile and the
    span exporter are kept for the life of the process, so a second adoption does
    not reach them.

    Args:
        config: A settings object from :func:`get_config`.

    Returns:
        The module-level ``settings``, now reading through ``config``'s content.
    """
    if not config.configured:
        config.configure()
    settings._wrapped = config._wrapped
    return settings


def setup():
    """Return the shared settings object, kept for compatibility."""
    return settings


def get_mount_config() -> MountConfig:
    """Get the detected or configured mount configuration.

    Returns:
        MountConfig with paths for config, data, and temp directories
    """
    return MOUNT_CONFIG


def get_environment() -> str:
    """Get the detected runtime environment.

    Returns:
        Environment string: "kubernetes", "docker", "container", or "bare_metal"
    """
    return DETECTED_ENV


def get_standard_env_vars() -> dict:
    """Get standard container environment variables.

    Detects and returns common environment variables used in
    HELM and Docker deployments.

    Returns:
        Dictionary of standard environment variables and their values
    """
    env_vars = {}

    # HELM standard environment variables
    helm_vars = {
        "HELM_RELEASE_NAME": os.getenv("HELM_RELEASE_NAME"),
        "HELM_NAMESPACE": os.getenv("HELM_NAMESPACE") or os.getenv("KUBERNETES_NAMESPACE"),
    }

    # Kubernetes standard environment variables
    k8s_vars = {
        "KUBERNETES_NAMESPACE": os.getenv("KUBERNETES_NAMESPACE") or os.getenv("NAMESPACE"),
        "POD_NAME": os.getenv("POD_NAME") or os.getenv("HOSTNAME"),
        "NODE_NAME": os.getenv("NODE_NAME"),
        "POD_IP": os.getenv("POD_IP"),
        "SERVICE_ACCOUNT": os.getenv("SERVICE_ACCOUNT"),
    }

    # Docker standard environment variables
    docker_vars = {
        "CONTAINER_ID": os.getenv("CONTAINER_ID"),
        "DOCKER_CONTAINER": os.getenv("DOCKER_CONTAINER"),
        "DOCKER_HOST": os.getenv("DOCKER_HOST"),
    }

    # Application standard environment variables
    app_vars = {
        "APP_NAME": os.getenv("APP_NAME") or APP_NAME,
        "APP_ENV": get_app_env(),
        "APP_VERSION": os.getenv("APP_VERSION") or os.getenv("VERSION"),
        "LOG_LEVEL": os.getenv("LOG_LEVEL"),
        "DEBUG": os.getenv("DEBUG"),
    }

    # Database standard environment variables
    db_vars = {}
    for prefix in ["POSTGRES", "MYSQL", "MONGO", "CLICKHOUSE"]:
        for suffix in ["HOST", "PORT", "USER", "PASSWORD", "DATABASE", "DB"]:
            key = f"{prefix}_{suffix}"
            value = os.getenv(key)
            if value:
                db_vars[key] = value

    # Combine all detected variables
    for var_dict in [helm_vars, k8s_vars, docker_vars, app_vars, db_vars]:
        for key, value in var_dict.items():
            if value is not None:
                env_vars[key] = value

    return env_vars


def get_container_config() -> dict:
    """Get container-aware configuration including mounts and environment.

    Returns:
        Dictionary with container configuration:
        - environment: Detected environment type
        - app_name: Application name
        - mounts: Mount paths (config, secrets, data, temp, logs)
        - auto_detect: Whether auto-detection is enabled
        - is_helm: Whether HELM deployment was detected
        - standard_env: Standard environment variables detected
    """
    return {
        "environment": DETECTED_ENV,
        "app_name": APP_NAME,
        "mounts": {
            "config_dir": str(MOUNT_CONFIG.config_dir) if MOUNT_CONFIG.config_dir else None,
            "secrets_dir": str(MOUNT_CONFIG.secrets_dir) if MOUNT_CONFIG.secrets_dir else None,
            "data_dir": str(MOUNT_CONFIG.data_dir) if MOUNT_CONFIG.data_dir else None,
            "temp_dir": str(MOUNT_CONFIG.temp_dir) if MOUNT_CONFIG.temp_dir else None,
            "logs_dir": str(MOUNT_CONFIG.logs_dir) if MOUNT_CONFIG.logs_dir else None,
        },
        "auto_detect": AUTO_DETECT,
        "env_prefix": ENV_PREFIX,
        "is_helm": detect_helm_deployment() if DETECTED_ENV == "kubernetes" else False,
        "standard_env": get_standard_env_vars(),
    }


# Standard configuration access functions
def get_api_config():
    """Return the API retry and timeout settings, with defaults."""
    api_config = settings.get("api", {})
    return {
        "max_retries": api_config.get("max_retries", 3),
        "retry_delay": api_config.get("retry_delay", 5),
        "timeout": api_config.get("timeout", 120),
    }


def get_logging_config():
    """Get container-aware logging configuration with K8s standard env vars.

    Reads standard K8s/cloud-native logging environment variables. The logger's
    ``setup()`` applies ``level``, ``format``, ``color``, ``console``, ``file``,
    ``intercept_stdlib`` (``logging.intercept_stdlib``, default true) and
    ``scrub`` (the ``logging.scrub`` section, present only when set), and the
    console writer's ``buffer``, ``queue_max_lines``, ``queue_max_bytes`` and
    ``max_line_bytes``, each present only when set. The remaining keys are
    resolved here and are not applied by it.

    ``logging.color``, ``caller`` and ``console`` read as true/false, 1/0, yes/no
    or on/off, and anything else raises ``ValueError``.

    - LOG_LEVEL: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
    - LOG_FORMAT: Output format (auto, json, text; console, pretty and human
      are aliases of text)
    - LOG_COLOR / NO_COLOR: Colour control; unset, ``logging.color`` decides,
      and with that unset too colour is on only when stderr is a TTY
    - LOG_OUTPUT: Destination (stdout, stderr, file)
    - LOG_TIMESTAMP_FORMAT: Timestamp format (iso8601, rfc3339, unix, epoch)
    - LOG_CALLER: Include source location (true/false)
    - LOG_STACKTRACE_LEVEL: Minimum level for stack traces (ERROR, CRITICAL)

    Environment Variable Prefix:
    - Default: none, so no LOGGING__* env var reaches the cascade
    - Set one via ENV_PREFIX (e.g. ENV_PREFIX=MYAPP -> MYAPP_LOGGING__LEVEL)

    Priority order (CLI -> ENV -> .env -> config -> default -> hardcoded):
    1. Standard environment variables (LOG_*)
    2. Dynaconf prefixed variables ({ENV_PREFIX}_LOGGING__*)
    3. Config file (logging.*)
    4. Hardcoded defaults
    """
    import os
    import sys

    from scalo._aliases import renamed_section

    logging_config = renamed_section(settings.get("logger"), settings.get("logging"), "logger", "logging")

    # LOG_LEVEL: Standard log level
    log_level = os.getenv("LOG_LEVEL")
    if not log_level:
        log_level = logging_config.get("level", "INFO")

    # Passed through as given; the logger's setup() resolves "auto".
    log_format = os.getenv("LOG_FORMAT")
    if not log_format:
        log_format = logging_config.get("format", "auto")

    # LOG_OUTPUT: Destination (stdout, stderr, file)
    log_output = os.getenv("LOG_OUTPUT")
    if not log_output:
        log_output = logging_config.get("output", "stderr")

    # LOG_COLOR, then NO_COLOR (https://no-color.org/), then logging.color, then the TTY check.
    log_color = os.getenv("LOG_COLOR")
    no_color = os.getenv("NO_COLOR")
    configured_color = logging_config.get("color")
    if log_color is not None:
        use_color = log_color.strip().lower() in TRUE_WORDS
    elif no_color is not None:
        use_color = False
    elif configured_color is not None:
        use_color = read_bool(configured_color, "logging.color")
    else:
        isatty = getattr(sys.stderr, "isatty", None)
        use_color = bool(isatty()) if callable(isatty) else False

    # LOG_TIMESTAMP_FORMAT: Timestamp format
    timestamp_format = os.getenv("LOG_TIMESTAMP_FORMAT")
    if not timestamp_format:
        timestamp_format = logging_config.get("timestamp_format", "rfc3339")

    # LOG_CALLER: Include source location
    log_caller = os.getenv("LOG_CALLER")
    if log_caller is not None:
        include_caller = log_caller.strip().lower() in TRUE_WORDS
    else:
        include_caller = read_bool(logging_config.get("caller"), "logging.caller", default=True)

    # LOG_STACKTRACE_LEVEL: Minimum level for stack traces
    stacktrace_level = os.getenv("LOG_STACKTRACE_LEVEL")
    if not stacktrace_level:
        stacktrace_level = logging_config.get("stacktrace_level", "ERROR")

    # Get container-aware log file path
    log_file = logging_config.get("file")
    if log_file and not log_file.startswith("/"):
        # Relative path - make it container-aware
        if MOUNT_CONFIG.data_dir:
            log_file = str(MOUNT_CONFIG.data_dir / "logs" / log_file)
        else:
            log_file = str(Path("/var/log") / APP_NAME / log_file)

    # Only an explicit off value removes the bridge, which is what scrubs stdlib records.
    intercept_stdlib = logging_config.get("intercept_stdlib", True)
    if isinstance(intercept_stdlib, str):
        word = intercept_stdlib.strip().lower()
        if word not in ("true", "1", "yes", "on", "false", "0", "no", "off"):
            warnings.warn(
                f"logging.intercept_stdlib={intercept_stdlib!r} is not a boolean; keeping the stdlib bridge on",
                UserWarning,
                stacklevel=2,
            )
        intercept_stdlib = word not in ("false", "0", "no", "off")

    resolved = {
        "level": log_level,
        "format": log_format,
        "output": log_output,
        "color": use_color,
        "timestamp_format": timestamp_format,
        "caller": include_caller,
        "stacktrace_level": stacktrace_level,
        "console": read_bool(logging_config.get("console"), "logging.console", default=True),
        "file": log_file,
        "intercept_stdlib": bool(intercept_stdlib),
    }
    # The logger's scrub resolver reads this section from the dict, so it is
    # carried through as the config holds it and left out when unset.
    scrub = logging_config.get("scrub")
    if scrub is not None:
        resolved["scrub"] = scrub
    # The console log writer's keys, read by scalo.logger.buffer.WriterConfig.
    for key in ("buffer", "queue_max_lines", "queue_max_bytes", "max_line_bytes"):
        value = logging_config.get(key)
        if value is not None:
            resolved[key] = value
    return resolved


def get_target_config(target: str | None = None, targets_file: str | None = None) -> dict:
    """Get target-specific configuration for multi-environment setups.

    Loads configuration from a targets file (YAML) with environment-specific
    settings. Each ``${VAR}`` in the chosen target's strings is read from the
    environment.

    Args:
        target: Target environment name (e.g., "production", "staging").
               If None, uses default_target from config or TARGET env var.
        targets_file: Path to targets YAML file.
                     Default: ~/.{APP_NAME}/targets.yaml or TARGETS_FILE env var

    Returns:
        Dictionary with target configuration

    Raises:
        FileNotFoundError: There is no targets file.
        ValueError: No target is named, the file has no such target, or the
            target names an unset environment variable.

    Example targets.yaml:
        default_target: development

        targets:
          production:
            database_url: postgresql://prod.example.com/db
            api_key: ${PROD_API_KEY}

          development:
            database_url: postgresql://localhost/db
            api_key: dev-key-123

    Usage:
        config = get_target_config("production")
        db_url = config["database_url"]

        # Or with env var: export TARGET=staging
        config = get_target_config()
    """
    from pathlib import Path

    from scalo._yaml import safe_load

    # Determine targets file path
    if targets_file is None:
        targets_file = os.getenv("TARGETS_FILE")

    if targets_file is None:
        # Default to ~/.{APP_NAME}/targets.yaml
        targets_path = Path.home() / f".{APP_NAME}" / "targets.yaml"
    else:
        targets_path = Path(targets_file)
    targets_path = targets_path.expanduser()

    if not targets_path.exists():
        raise FileNotFoundError(
            f"Targets configuration file not found: {targets_path}\nCreate it with your environment configurations."
        )

    # Load targets file
    with open(targets_path, encoding="utf-8") as f:
        targets_data = safe_load(f) or {}

    # Determine target name
    if target is None:
        target = os.getenv("TARGET") or targets_data.get("default_target")

    if not target:
        raise ValueError(
            "No target specified. Set TARGET env var, provide target parameter, "
            "or define default_target in targets file."
        )

    # Get target config
    targets = targets_data.get("targets", {})
    if target not in targets:
        available = ", ".join(targets.keys())
        raise ValueError(f"Target '{target}' not found in configuration.\nAvailable targets: {available}")

    target_config = _expand_env(targets[target])
    target_config["target_name"] = target

    return target_config


def init_config_directory(
    app_name: str | None = None,
    config_dir: str | None = None,
    create_subdir=True,
    config_subdir_name: str = "config",
    create_targets: bool = True,
    create_env: bool = True,
) -> Path:
    """Initialize configuration directory for CLI/daemon applications.

    Creates config directory structure and optional template files:
    - ~/.{app_name}/
    - ~/.{app_name}/config/       (config files)
    - ~/.{app_name}/targets.yaml  (multi-environment config)
    - ~/.{app_name}/.env          (environment variables)

    Args:
        app_name: Application name (default: APP_NAME from config)
        config_dir: Custom config directory (default: ~/.{app_name})
        create_subdir: Create subdirectory for config files
        config_subdir_name: Name of config subdirectory (default: config)
        create_targets: Create targets.yaml template
        create_env: Create .env template

    Returns:
        Path to config directory

    Example:
        from scalo.config import init_config_directory

        # Initialize with defaults
        config_dir = init_config_directory("my-cli")

        # Or custom location
        config_dir = init_config_directory(
            "my-cli",
            config_dir="/etc/my-cli",
            create_targets=True
        )
    """
    from pathlib import Path

    if app_name is None:
        app_name = APP_NAME

    # Determine config directory
    config_path = Path.home() / f".{app_name}" if config_dir is None else Path(config_dir)

    # Create directory structure
    config_path.mkdir(parents=True, exist_ok=True)

    # Create subdirectory if set
    if create_subdir:
        (config_path / config_subdir_name).mkdir(exist_ok=True)

    # Create targets.yaml template
    if create_targets:
        targets_file = config_path / "targets.yaml"
        if not targets_file.exists():
            targets_template = f"""# Multi-environment configuration for {app_name}
# Reference: https://docs.scalo.io/config/targets

default_target: development

targets:
  production:
    # Production environment settings
    # Use ${{ENV_VAR}} for environment variable substitution
    example_setting: value

  staging:
    # Staging environment settings
    example_setting: value

  development:
    # Development environment settings
    example_setting: value
"""
            targets_file.write_text(targets_template, encoding="utf-8")
            _debug_log(f"Created targets template: {targets_file}")

    # Create .env template
    if create_env:
        env_file = config_path / ".env"
        if not env_file.exists():
            env_template = f"""# Environment variables for {app_name}
# These override settings in targets.yaml

# Select target environment
# TARGET=production

# Application settings
# {ENV_PREFIX}_SETTING_NAME=value
"""
            env_file.touch(mode=0o600)
            env_file.write_text(env_template, encoding="utf-8")
            _debug_log(f"Created .env template: {env_file}")

    _debug_log(f"Config directory '{config_path}' initialized.")
    return config_path


# Export for direct access
__all__ = [
    "APP_NAME",
    "AUTO_DETECT",
    "DETECTED_ENV",
    # Constants
    "ENV_PREFIX",
    "MOUNT_CONFIG",
    "ManagedSource",
    # Container-aware exports
    "MountConfig",
    "adopt_config",
    "detect_environment",
    "detect_helm_deployment",
    "detect_standard_mounts",
    # Helper functions
    "get_api_config",
    "get_config",  # Get config with additional files (NEW!)
    "get_container_config",
    "get_default_mounts",
    "get_environment",
    "get_logging_config",
    "get_mount_config",
    "get_settings",  # Get default settings object
    "get_standard_env_vars",
    "get_target_config",
    "init_config_directory",
    # Primary config objects (use these!)
    "settings",  # Default settings object (automatic cascade)
    "setup",  # Setup function (compatibility)
]
