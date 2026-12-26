"""scalo Runtime: container-aware path management.

One set of path names for containers and local development.

Quick Start
===========

    # Install
    pip install scalo

    from scalo import get_runtime_paths

    runtime = get_runtime_paths("myapp")

    config_file = runtime.config_dir / "app.yaml"       # /app/config/app.yaml (container)
                                                        # ~/.{app}/config/app.yaml (local)

    data_file = runtime.data_dir / "state.db"           # /app/data/state.db (container)
                                                        # ~/.{app}/data/state.db (local)

    temp_file = runtime.temp_dir / "cache.tmp"          # /app/tmp/cache.tmp (container)
                                                        # $TMPDIR/{app}-{uid}/cache.tmp (local)

**Automatic Environment Detection (7-indicator cascade):**

    1. K8s service account token (/var/run/secrets/.../token)
    2. KUBERNETES_SERVICE_HOST env var
    3. /.dockerenv file
    4. A container cgroup in /proc/1/cgroup or /proc/self/cgroup
    5. An overlay root mount built by docker/containerd/kubelet (/proc/self/mountinfo)
    6. Container env vars (container, DOCKER_CONTAINER, ECS_CONTAINER_METADATA_URI)
    7. PID 1 init-process name check
    Falls back to local mode if none match.

**Standard Path Semantics (six fields on RuntimePaths):**

    Field          Purpose                 Container default       Local non-root
    -----          -------                  -----------------       --------------
    config_dir     READ-ONLY config         /app/config             ~/.{app}/config
    data_dir       PERSISTENT data          /app/data               ~/.{app}/data
    temp_dir       EPHEMERAL scratch        /app/tmp                $TMPDIR/{app}-{uid}
    log_dir        Application logs         stdout (None)           ~/.{app}/logs
    cache_dir      Warm cache               /app/cache              ~/.{app}/cache
    run_dir        PID files, sockets       /run/{app}              None (non-root)

    Secrets are NOT a dedicated path -- they flow through SecretsManager
    (file/openbao/vault/aws/gcp/azure/kubernetes) or via env vars when
    K8s mounts a Secret as envFrom/env. There is no `secrets_dir` field.

**Container Base Path Customization:**

    # Default: /app
    CONTAINER_BASE_PATH=/mnt    # Use /mnt/config, /mnt/data, /mnt/tmp
    CONTAINER_BASE_PATH=/opt    # Use /opt/config, /opt/data, /opt/tmp

**Deployment Examples:**

    # A Kubernetes container
    volumeMounts:
      - name: config
        mountPath: /app/config          # -> runtime.config_dir
      - name: data
        mountPath: /app/data            # -> runtime.data_dir

    # Docker Compose
    volumes:
      - ./config:/app/config:ro         # -> runtime.config_dir
      - app-data:/app/data              # -> runtime.data_dir
"""

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..config.config import _is_container as _detect_container
from ..logger import logger


@dataclass
class RuntimePaths:
    """Unified path configuration for application resources.

    Supports both containerized and local deployment with same semantics:
    - config_dir: Read-only configuration (ConfigMap in K8s, ~/.{app}/config for a local user)
    - data_dir: Persistent data (PVC in K8s, ~/.{app}/data for a local user)
    - temp_dir: Ephemeral data (EmptyDir in K8s, $TMPDIR/{app}-{uid} for a local user)
    - log_dir: Log output (stdout in container, file locally)
    - cache_dir: Cache data (defaults to data_dir/cache if not set)
    - run_dir: Runtime state - PID files, sockets (optional)
    """

    config_dir: Path
    data_dir: Path
    temp_dir: Path
    log_dir: Path | None = None
    cache_dir: Path | None = None
    run_dir: Path | None = None

    # Runtime metadata
    is_container: bool = False
    detection_method: str = "unknown"

    @property
    def effective_cache_dir(self) -> Path:
        """Get cache directory, falling back to data_dir/cache if not explicitly set."""
        return self.cache_dir or (self.data_dir / "cache")


class RuntimeEnvironment:
    """Detect and configure runtime environment (container vs local).

    Provides unified path resolution for:
    - Configuration files (read-only)
    - Persistent data storage
    - Ephemeral/temporary files
    - Log output

    Automatically detects container environment and provides appropriate paths.
    """

    def __init__(self, app_name: str, force_mode: str | None = None):
        """Initialize runtime environment.

        Args:
            app_name: Application name (used for local paths)
            force_mode: Override detection ("container" or "local")
        """
        self.app_name = app_name
        self.force_mode = force_mode

    def detect_runtime(self) -> RuntimePaths:
        """Detect runtime environment and return appropriate paths.

        Detection order:
        1. force_mode override (if set)
        2. Container detection (see _is_container)
        3. Fallback to local mode
        """
        # Override detection if requested
        if self.force_mode == "container":
            return self._get_container_paths()
        elif self.force_mode == "local":
            return self._get_local_paths()

        # Auto-detect container environment
        is_container, method = self._is_container()

        if is_container:
            logger.info(f"Container environment detected ({method})")
            return self._get_container_paths(detection_method=method)
        else:
            logger.info("Local environment detected")
            return self._get_local_paths()

    def _is_container(self) -> tuple[bool, str]:
        """Detect if running inside a container.

        Runs the container-evidence checks ``get_mount_config()`` uses (see
        ``scalo.config.config._is_container``), then one low-confidence
        fallback: this process is PID 1 and its name is not a host init.

        Returns:
            (is_container, detection_method)
        """
        is_container, method = _detect_container()
        if is_container:
            return is_container, method

        if os.getpid() == 1:
            try:
                with open("/proc/1/comm", encoding="utf-8") as f:
                    init_name = f.read().strip()
                    if init_name not in ["systemd", "init", "launchd"]:
                        return True, f"pid1_{init_name}"
            except FileNotFoundError, PermissionError:
                return True, "pid1"

        # Default: local environment
        return False, "none"

    def _get_container_paths(self, detection_method: str = "forced") -> RuntimePaths:
        """Get container-standard paths.

        Base path can be overridden with CONTAINER_BASE_PATH environment variable.
        Default: /app

        Follows Kubernetes/Docker conventions:
        - {base}/config - ConfigMap (read-only configuration)
        - {base}/data   - PVC (persistent data)
        - {base}/tmp    - EmptyDir (ephemeral storage)
        - {base}/cache  - Cache data (can be EmptyDir or PVC)
        - /run/{app}    - Runtime state (PID files, sockets)
        - stdout/stderr for logs (captured by container runtime)

        Environment Variables:
            CONTAINER_BASE_PATH: Override base path (default: /app)
                Examples: /mnt, /srv, /opt/app

        Example:
            >>> # Default: /app
            >>> runtime = RuntimeEnvironment("myapp")
            >>> paths = runtime.detect_runtime()
            >>> paths.config_dir
            Path('/app/config')

            >>> # Custom base: /mnt
            >>> os.environ["CONTAINER_BASE_PATH"] = "/mnt"
            >>> paths = runtime.detect_runtime()
            >>> paths.config_dir
            Path('/mnt/config')
        """
        # Get base path from environment or use /app default
        base_path = Path(os.getenv("CONTAINER_BASE_PATH", "/app"))

        return RuntimePaths(
            config_dir=base_path / "config",
            data_dir=base_path / "data",
            temp_dir=base_path / "tmp",
            log_dir=None,  # Container logs go to stdout
            cache_dir=base_path / "cache",
            run_dir=Path(f"/run/{self.app_name}"),
            is_container=True,
            detection_method=detection_method,
        )

    def _get_local_paths(self) -> RuntimePaths:
        """Get local paths for CLI tools and daemons.

        Follows Unix daemon/CLI conventions:
        - /etc/appname or ~/.appname/config       - Configuration
        - /var/lib/appname or ~/.appname/data     - Persistent data
        - /tmp/appname                            - Ephemeral storage
        - /var/log/appname or ~/.appname/logs     - Log files
        - /var/cache/appname or data/cache        - Cache data
        - /run/appname or /var/run/appname        - Runtime state (PID files, sockets)

        For non-root users: Everything under ~/.appname/
        For root/system: Standard Unix paths (/etc, /var/lib, /var/log, /var/cache, /run)
        """
        home = Path.home()

        # Check if running as root/system user
        is_root = os.getuid() == 0 if hasattr(os, "getuid") else False

        if is_root:
            # System daemon paths (traditional Unix)
            config_dir = Path("/etc") / self.app_name
            data_dir = Path("/var/lib") / self.app_name
            temp_dir = Path(tempfile.gettempdir()) / self.app_name
            log_dir = Path("/var/log") / self.app_name
            cache_dir = Path("/var/cache") / self.app_name
            run_dir = Path("/run") / self.app_name
        else:
            # User daemon/CLI paths. os.getuid() is POSIX-only; on Windows
            # use os.getlogin() (or a stable fallback) so the temp_dir name
            # still avoids cross-account collisions without crashing.
            if hasattr(os, "getuid"):
                user_tag = str(os.getuid())
            else:
                try:
                    user_tag = os.getlogin()
                except OSError:
                    user_tag = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
            app_home = home / f".{self.app_name}"
            config_dir = app_home / "config"
            data_dir = app_home / "data"
            temp_dir = Path(tempfile.gettempdir()) / f"{self.app_name}-{user_tag}"
            log_dir = app_home / "logs"
            cache_dir = app_home / "cache"
            run_dir = None  # Non-root doesn't typically use /run

        return RuntimePaths(
            config_dir=config_dir,
            data_dir=data_dir,
            temp_dir=temp_dir,
            log_dir=log_dir,
            cache_dir=cache_dir,
            run_dir=run_dir,
            is_container=False,
            detection_method="local",
        )

    @staticmethod
    def _claim_shared_temp_dir(path: Path) -> None:
        """Make ``path`` owner-only, or raise when another user got to its name first.

        Every local user can write to the system temp directory, so a directory
        already there may be someone else's, or a link to one.

        Raises:
            PermissionError: ``path`` is a link or belongs to another user.
        """
        found = path.lstat()
        if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.geteuid():
            raise PermissionError("it is a link or belongs to another user")
        path.chmod(0o700)

    def ensure_directories(self, paths: RuntimePaths, create_config: bool = False):
        """Ensure required directories exist.

        Args:
            paths: RuntimePaths to create
            create_config: Create config_dir (normally read-only in containers)

        Raises:
            RuntimeError: ``data_dir`` or ``temp_dir`` can't be created, or a ``temp_dir``
                directly in the system temp directory belongs to another user. Windows and
                containers skip the owner check.
        """
        # A volume mounted in a container may belong to root and be writable through its group.
        in_shared_temp = (
            not paths.is_container and paths.temp_dir.parent.resolve() == Path(tempfile.gettempdir()).resolve()
        )
        private_temp = in_shared_temp and hasattr(os, "geteuid")

        # Create critical directories - fail fast if cannot create
        for dir_type, path, private in [("data", paths.data_dir, False), ("temp", paths.temp_dir, private_temp)]:
            try:
                path.mkdir(0o700 if private else 0o777, parents=True, exist_ok=True)
                if private:
                    self._claim_shared_temp_dir(path)
            except OSError as e:
                advice = ". Remove it or set TMPDIR to a directory of your own" if private else ""
                raise RuntimeError(f"Cannot create critical {dir_type} directory {path}: {e}{advice}") from e

        # Create optional directories - log warning and continue on failure
        for dir_type, path in [("log", paths.log_dir), ("cache", paths.effective_cache_dir), ("run", paths.run_dir)]:
            if path:
                try:
                    path.mkdir(parents=True, exist_ok=True)
                except (PermissionError, OSError) as e:
                    logger.warning(f"Could not create {dir_type} directory {path}: {e}")

        # Only create config in local mode (containers mount ConfigMaps)
        if create_config or not paths.is_container:
            paths.config_dir.mkdir(parents=True, exist_ok=True)

        logger.debug(f"Ensured directories for {self.app_name}")
        logger.debug(f"  Config: {paths.config_dir}")
        logger.debug(f"  Data: {paths.data_dir}")
        logger.debug(f"  Temp: {paths.temp_dir}")
        logger.debug(f"  Cache: {paths.effective_cache_dir}")
        if paths.log_dir:
            logger.debug(f"  Logs: {paths.log_dir}")
        if paths.run_dir:
            logger.debug(f"  Run: {paths.run_dir}")


# Convenience function
def get_runtime_paths(app_name: str, ensure_dirs: bool = True) -> RuntimePaths:
    """Get runtime paths for application (auto-detect environment).

    Args:
        app_name: Application name
        ensure_dirs: Create directories if they don't exist

    Returns:
        RuntimePaths with appropriate paths for current environment

    Example:
        paths = get_runtime_paths("my-app")
        config_file = paths.config_dir / "app.yaml"
        data_file = paths.data_dir / "state.db"
    """
    runtime = RuntimeEnvironment(app_name)
    paths = runtime.detect_runtime()

    if ensure_dirs:
        runtime.ensure_directories(paths)

    return paths
