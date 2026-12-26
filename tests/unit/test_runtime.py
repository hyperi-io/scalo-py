"""Unit tests for scalo.runtime module."""

import os
import platform
import re
import stat
import tempfile
from pathlib import Path
from unittest import mock

import pytest

from scalo.config.config import get_default_mounts
from scalo.runtime import RuntimeEnvironment, RuntimePaths, get_runtime_paths


class TestRuntimeEnvironment:
    """Test RuntimeEnvironment class."""

    def test_init(self):
        """Test RuntimeEnvironment initialization."""
        runtime = RuntimeEnvironment("test-app")
        assert runtime.app_name == "test-app"
        assert runtime.force_mode is None

    def test_init_with_force_mode(self):
        """Test RuntimeEnvironment with forced mode."""
        runtime = RuntimeEnvironment("test-app", force_mode="container")
        assert runtime.force_mode == "container"

    def test_force_container_mode(self):
        """Test forced container mode."""
        runtime = RuntimeEnvironment("test-app", force_mode="container")
        paths = runtime.detect_runtime()

        assert paths.is_container is True
        assert paths.config_dir == Path("/app/config")
        assert paths.data_dir == Path("/app/data")
        assert paths.temp_dir == Path("/app/tmp")
        assert paths.log_dir is None  # Container logs to stdout
        assert paths.cache_dir == Path("/app/cache")
        assert paths.run_dir == Path("/run/test-app")

    def test_force_local_mode(self):
        """Test forced local mode."""
        runtime = RuntimeEnvironment("test-app", force_mode="local")
        paths = runtime.detect_runtime()

        assert paths.is_container is False
        assert "test-app" in str(paths.config_dir)
        assert "test-app" in str(paths.data_dir)
        assert "test-app" in str(paths.temp_dir)
        assert paths.log_dir is not None
        assert paths.cache_dir is not None
        assert "test-app" in str(paths.cache_dir)

    def test_container_paths_structure(self):
        """Test container paths follow K8s conventions."""
        runtime = RuntimeEnvironment("my-service", force_mode="container")
        paths = runtime.detect_runtime()

        # Standard K8s mount points
        assert paths.config_dir == Path("/app/config")
        assert paths.data_dir == Path("/app/data")
        assert paths.temp_dir == Path("/app/tmp")
        assert paths.log_dir is None
        assert paths.detection_method == "forced"

    @pytest.mark.skipif(platform.system() == "Windows", reason="Unix-specific test")
    @pytest.mark.skipif(platform.system() != "Linux", reason="Linux-specific test")
    @pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root has paths of its own")
    def test_local_paths_linux(self):
        """Test local paths on Linux (daemon/CLI conventions)."""
        runtime = RuntimeEnvironment("my-app", force_mode="local")
        paths = runtime.detect_runtime()

        home = Path.home()
        # Non-root user: ~/.my-app/* structure
        assert paths.config_dir == home / ".my-app/config"
        assert paths.data_dir == home / ".my-app/data"
        assert paths.temp_dir == Path(tempfile.gettempdir()) / f"my-app-{os.getuid()}"
        assert paths.log_dir == home / ".my-app/logs"

    @pytest.mark.skipif(platform.system() != "Darwin", reason="macOS-specific test")
    def test_local_paths_macos(self):
        """Test local paths on macOS (daemon/CLI conventions)."""
        runtime = RuntimeEnvironment("my-app", force_mode="local")
        paths = runtime.detect_runtime()

        home = Path.home()
        # Non-root user: ~/.my-app/* structure (same as Linux)
        assert paths.config_dir == home / ".my-app/config"
        assert paths.data_dir == home / ".my-app/data"

    def test_container_detection_k8s_serviceaccount(self):
        """Test container detection via K8s service account (highest priority)."""
        runtime = RuntimeEnvironment("test-app")

        def mock_exists_k8s(self):
            return str(self) == "/var/run/secrets/kubernetes.io/serviceaccount"

        with mock.patch.object(Path, "exists", mock_exists_k8s):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "k8s_serviceaccount"

    def test_container_detection_kubernetes(self):
        """Test container detection via Kubernetes env."""
        runtime = RuntimeEnvironment("test-app")

        with (
            mock.patch.dict(os.environ, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}),
            mock.patch("pathlib.Path.exists", return_value=False),
        ):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "kubernetes"

    def test_container_detection_dockerenv(self):
        """Test container detection via /.dockerenv."""
        runtime = RuntimeEnvironment("test-app")

        def mock_exists_docker(self):
            return str(self) == "/.dockerenv"

        with mock.patch.object(Path, "exists", mock_exists_docker), mock.patch.dict(os.environ, {}, clear=True):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "dockerenv"

    def test_container_detection_cgroups_proc1(self):
        """Test container detection via /proc/1/cgroup."""
        runtime = RuntimeEnvironment("test-app")

        mock_open = mock.mock_open(read_data="12:memory:/kubepods/pod123")
        with (
            mock.patch("builtins.open", mock_open),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "cgroups_cgroup"

    def test_container_detection_cgroups_docker(self):
        """Test container detection via cgroups with docker pattern."""
        runtime = RuntimeEnvironment("test-app")

        mock_open = mock.mock_open(read_data="12:memory:/docker/abc123")
        with (
            mock.patch("builtins.open", mock_open),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "cgroups_cgroup"

    def test_container_detection_cgroups_docker_systemd_scope(self):
        """A docker container under the systemd cgroup driver is detected."""
        runtime = RuntimeEnvironment("test-app")

        mock_open = mock.mock_open(read_data=f"0::/system.slice/docker-{'a' * 64}.scope")
        with (
            mock.patch("builtins.open", mock_open),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "cgroups_cgroup"

    def test_host_containerd_service_cgroup_is_not_a_container(self):
        """The container daemon's own cgroup on a host is not container evidence."""
        runtime = RuntimeEnvironment("test-app")

        mock_open = mock.mock_open(read_data="0::/system.slice/containerd.service")
        with (
            mock.patch("builtins.open", mock_open),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("os.getpid", return_value=1234),
        ):
            is_container, method = runtime._is_container()

            assert is_container is False
            assert method == "none"

    def test_container_detection_mountinfo(self):
        """An overlay root mount built by docker is detected via /proc/self/mountinfo."""
        runtime = RuntimeEnvironment("test-app")

        root_line = (
            "612 540 0:61 / / rw,relatime master:220 - overlay overlay "
            "rw,lowerdir=/var/lib/docker/overlay2/l/ABC,upperdir=/var/lib/docker/overlay2/1/diff\n"
        )

        def mock_open_mountinfo(path, *args, **kwargs):
            if "cgroup" in path:
                return mock.mock_open(read_data="0::/")(path, *args, **kwargs)
            elif "mountinfo" in path:
                return mock.mock_open(read_data=root_line)(path, *args, **kwargs)
            else:
                raise FileNotFoundError

        with (
            mock.patch("builtins.open", side_effect=mock_open_mountinfo),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "mountinfo"

    def test_docker_host_mountinfo_is_not_a_container(self):
        """A host that runs containers lists their overlays, but its own root is not one."""
        runtime = RuntimeEnvironment("test-app")

        host_mountinfo = (
            "27 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
            "423 176 0:65 / /var/lib/docker/overlay2/1/merged rw,relatime - overlay overlay "
            "rw,lowerdir=/var/lib/docker/overlay2/l/ABC\n"
            "439 34 0:5 net:[4026533674] /run/docker/netns/026949dfeea6 rw - nsfs nsfs rw\n"
        )

        def mock_open_mountinfo(path, *args, **kwargs):
            if "cgroup" in path:
                return mock.mock_open(read_data="0::/init.scope")(path, *args, **kwargs)
            elif "mountinfo" in path:
                return mock.mock_open(read_data=host_mountinfo)(path, *args, **kwargs)
            else:
                raise FileNotFoundError

        with (
            mock.patch("builtins.open", side_effect=mock_open_mountinfo),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("os.getpid", return_value=1234),
        ):
            is_container, method = runtime._is_container()

            assert is_container is False
            assert method == "none"

    def test_container_detection_env_vars(self):
        """Test container detection via container-specific env vars."""
        runtime = RuntimeEnvironment("test-app")

        # Test various container env vars
        for env_var in ["container", "DOCKER_CONTAINER", "ECS_CONTAINER_METADATA_URI"]:
            with (
                mock.patch("pathlib.Path.exists", return_value=False),
                mock.patch.dict(os.environ, {env_var: "true"}, clear=True),
                mock.patch("builtins.open", side_effect=FileNotFoundError),
            ):
                is_container, method = runtime._is_container()

                assert is_container is True
                assert method == f"env_{env_var.lower()}"

    def test_container_detection_pid1_with_init_name(self):
        """Test container detection via PID 1 with init process name."""
        runtime = RuntimeEnvironment("test-app")

        # Mock PID 1 with non-systemd init (e.g., tini, sh, python)
        mock_open = mock.mock_open(read_data="tini")
        with (
            mock.patch("os.getpid", return_value=1),
            mock.patch("builtins.open", mock_open),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            is_container, method = runtime._is_container()

            assert is_container is True
            assert method == "pid1_tini"

    def test_container_detection_pid1_systemd_not_container(self):
        """Test PID 1 with systemd is NOT detected as container."""
        runtime = RuntimeEnvironment("test-app")

        # Mock PID 1 with systemd (not a container)
        mock_open = mock.mock_open(read_data="systemd")
        with (
            mock.patch("os.getpid", return_value=1),
            mock.patch("builtins.open", mock_open),
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            is_container, method = runtime._is_container()

            # Should NOT detect as container (systemd is normal init)
            assert is_container is False
            assert method == "none"

    def test_container_detection_none(self):
        """Test no container detection (local mode)."""
        runtime = RuntimeEnvironment("test-app")

        with (
            mock.patch("pathlib.Path.exists", return_value=False),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("os.getpid", return_value=1234),
            mock.patch("builtins.open", side_effect=FileNotFoundError),
        ):
            is_container, method = runtime._is_container()

            assert is_container is False
            assert method == "none"

    def test_container_detection_priority_order(self):
        """Test detection priority: K8s serviceaccount > K8s env > dockerenv."""
        runtime = RuntimeEnvironment("test-app")

        # Mock all detection methods returning true, verify K8s serviceaccount wins
        def mock_exists_all(self):
            return str(self) in ["/var/run/secrets/kubernetes.io/serviceaccount", "/.dockerenv"]

        with (
            mock.patch.object(Path, "exists", mock_exists_all),
            mock.patch.dict(os.environ, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}),
        ):
            is_container, method = runtime._is_container()

            # K8s serviceaccount should be detected first (highest priority)
            assert is_container is True
            assert method == "k8s_serviceaccount"

    def test_ensure_directories_local(self, tmp_path):
        """Test directory creation in local mode."""
        runtime = RuntimeEnvironment("test-app", force_mode="local")

        # Create custom paths using tmp_path
        paths = RuntimePaths(
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            temp_dir=tmp_path / "tmp",
            log_dir=tmp_path / "logs",
            is_container=False,
            detection_method="test",
        )
        paths.temp_dir.mkdir()
        paths.temp_dir.chmod(0o755)
        mode = paths.temp_dir.stat().st_mode

        runtime.ensure_directories(paths)

        assert paths.temp_dir.stat().st_mode == mode
        assert paths.config_dir.exists()
        assert paths.data_dir.exists()
        assert paths.temp_dir.exists()
        assert paths.effective_cache_dir.exists()
        assert paths.log_dir is not None
        assert paths.log_dir.exists()

    @pytest.mark.skipif(not hasattr(os, "geteuid"), reason="needs POSIX file owners")
    @pytest.mark.parametrize("taken", ["free", "ours-and-open", "link", "dangling-link", "file", "another-users"])
    def test_a_temp_dir_in_the_shared_temp_directory_is_ours_alone(self, tmp_path, monkeypatch, taken):
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        runtime = RuntimeEnvironment("test-app", force_mode="local")
        temp_dir = runtime.detect_runtime().temp_dir
        # Root's other directories are system ones.
        paths = RuntimePaths(
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            temp_dir=temp_dir,
            is_container=False,
            detection_method="test",
        )
        target = tmp_path / "elsewhere"
        if taken.endswith("link"):
            temp_dir.symlink_to(target)
        elif taken == "file":
            temp_dir.touch()
        elif taken != "free":
            temp_dir.mkdir()
            temp_dir.chmod(0o777)
        if taken == "link":
            target.mkdir()
            target.chmod(0o755)
        if taken == "another-users":
            uid = os.geteuid()
            monkeypatch.setattr(os, "geteuid", lambda: uid + 1)

        if taken in ("free", "ours-and-open"):
            runtime.ensure_directories(paths)
            assert stat.S_IMODE(temp_dir.stat().st_mode) == 0o700
        else:
            before = [path.lstat().st_mode for path in (temp_dir, target) if path.exists(follow_symlinks=False)]
            reason = "File exists" if taken in ("dangling-link", "file") else "a link or belongs to another user"
            with pytest.raises(RuntimeError, match=f"{reason}.*set TMPDIR to a directory of your own"):
                runtime.ensure_directories(paths)
            assert [path.lstat().st_mode for path in (temp_dir, target) if path.exists(follow_symlinks=False)] == before

    def test_a_shared_temp_directory_works_with_no_user_ids(self, tmp_path, monkeypatch):
        # Windows has neither.
        monkeypatch.delattr(os, "geteuid", raising=False)
        monkeypatch.delattr(os, "getuid", raising=False)
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        runtime = RuntimeEnvironment("test-app", force_mode="local")
        temp_dir = runtime.detect_runtime().temp_dir
        paths = RuntimePaths(config_dir=tmp_path / "config", data_dir=tmp_path / "data", temp_dir=temp_dir)

        runtime.ensure_directories(paths)

        assert temp_dir.is_dir()

    def test_a_host_with_no_temp_directory_still_has_paths(self, tmp_path, monkeypatch):
        def none() -> str:
            raise FileNotFoundError("No usable temporary directory found")

        monkeypatch.setattr(tempfile, "gettempdir", none)
        runtime = RuntimeEnvironment("test-app", force_mode="local")

        assert runtime.detect_runtime().temp_dir.parent == Path("/tmp")
        assert get_default_mounts("bare_metal", "test-app").temp_dir == Path("/tmp/test-app")
        assert get_default_mounts("kubernetes", "test-app", auto_detect=False).temp_dir == Path("/tmp")

        paths = RuntimePaths(config_dir=tmp_path / "config", data_dir=tmp_path / "data", temp_dir=tmp_path / "tmp")
        runtime.ensure_directories(paths)
        assert paths.temp_dir.is_dir()

    def test_a_data_directory_that_cant_be_made_names_no_temp_setting(self, tmp_path):
        (tmp_path / "data").touch()
        paths = RuntimePaths(config_dir=tmp_path / "config", data_dir=tmp_path / "data", temp_dir=tmp_path / "tmp")

        with pytest.raises(RuntimeError, match="critical data directory") as raised:
            RuntimeEnvironment("test-app", force_mode="local").ensure_directories(paths)

        assert "TMPDIR" not in str(raised.value)

    @pytest.mark.skipif(not hasattr(os, "geteuid"), reason="needs POSIX file owners")
    @pytest.mark.parametrize("name", ["real", "tmp"])
    def test_a_linked_system_temp_directory_is_shared_by_either_name(self, tmp_path, monkeypatch, name):
        (tmp_path / "real").mkdir()
        (tmp_path / "tmp").symlink_to(tmp_path / "real")
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / ({"real", "tmp"} - {name}).pop()))
        paths = RuntimePaths(
            config_dir=tmp_path / "config", data_dir=tmp_path / "data", temp_dir=tmp_path / name / "test-app"
        )
        paths.temp_dir.mkdir()
        paths.temp_dir.chmod(0o777)

        RuntimeEnvironment("test-app", force_mode="local").ensure_directories(paths)

        assert stat.S_IMODE(paths.temp_dir.stat().st_mode) == 0o700

    @pytest.mark.skipif(not hasattr(os, "geteuid"), reason="needs POSIX file owners")
    def test_a_container_uses_a_temp_volume_root_owns(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setenv("CONTAINER_BASE_PATH", str(tmp_path))
        runtime = RuntimeEnvironment("test-app", force_mode="container")
        paths = runtime.detect_runtime()
        # It is under /run whatever the base path is.
        paths.run_dir = None
        paths.temp_dir.mkdir()
        paths.temp_dir.chmod(0o775)
        uid = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: uid + 1)

        runtime.ensure_directories(paths)

        assert paths.temp_dir.parent == tmp_path
        assert stat.S_IMODE(paths.temp_dir.stat().st_mode) == 0o775

    def test_ensure_directories_container(self, tmp_path):
        """Test directory creation in container mode."""
        runtime = RuntimeEnvironment("test-app", force_mode="container")

        # Create custom paths using tmp_path
        paths = RuntimePaths(
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            temp_dir=tmp_path / "tmp",
            log_dir=None,
            is_container=True,
            detection_method="test",
        )

        # Without create_config, config_dir should NOT be created in container mode
        runtime.ensure_directories(paths, create_config=False)

        assert not paths.config_dir.exists()  # Not created in container mode
        assert paths.data_dir.exists()
        assert paths.temp_dir.exists()

        # With create_config, config_dir should be created
        runtime.ensure_directories(paths, create_config=True)
        assert paths.config_dir.exists()


class TestRuntimePaths:
    """Test RuntimePaths dataclass."""

    def test_runtime_paths_creation(self):
        """Test RuntimePaths creation."""
        paths = RuntimePaths(
            config_dir=Path("/app/config"),
            data_dir=Path("/app/data"),
            temp_dir=Path("/app/tmp"),
            is_container=True,
            detection_method="kubernetes",
        )

        assert paths.config_dir == Path("/app/config")
        assert paths.data_dir == Path("/app/data")
        assert paths.temp_dir == Path("/app/tmp")
        assert paths.log_dir is None
        assert paths.cache_dir is None
        assert paths.run_dir is None
        assert paths.is_container is True
        assert paths.detection_method == "kubernetes"

    def test_runtime_paths_with_logs(self):
        """Test RuntimePaths with log directory."""
        paths = RuntimePaths(
            config_dir=Path("/home/user/.config/app"),
            data_dir=Path("/home/user/.local/share/app"),
            temp_dir=Path("/tmp/app"),
            log_dir=Path("/home/user/.local/share/app/logs"),
            is_container=False,
            detection_method="local",
        )

        assert paths.log_dir == Path("/home/user/.local/share/app/logs")
        assert paths.is_container is False

    def test_runtime_paths_with_cache_and_run(self):
        """Test RuntimePaths with cache and run directories."""
        paths = RuntimePaths(
            config_dir=Path("/app/config"),
            data_dir=Path("/app/data"),
            temp_dir=Path("/app/tmp"),
            cache_dir=Path("/app/cache"),
            run_dir=Path("/run/myapp"),
            is_container=True,
            detection_method="kubernetes",
        )

        assert paths.cache_dir == Path("/app/cache")
        assert paths.run_dir == Path("/run/myapp")
        assert paths.effective_cache_dir == Path("/app/cache")

    def test_effective_cache_dir_with_explicit_cache(self):
        """Test effective_cache_dir returns explicit cache_dir when set."""
        paths = RuntimePaths(
            config_dir=Path("/app/config"),
            data_dir=Path("/app/data"),
            temp_dir=Path("/app/tmp"),
            cache_dir=Path("/app/cache"),
            is_container=True,
            detection_method="test",
        )

        assert paths.effective_cache_dir == Path("/app/cache")

    def test_effective_cache_dir_fallback_to_data(self):
        """Test effective_cache_dir falls back to data_dir/cache when cache_dir is None."""
        paths = RuntimePaths(
            config_dir=Path("/app/config"),
            data_dir=Path("/app/data"),
            temp_dir=Path("/app/tmp"),
            cache_dir=None,
            is_container=True,
            detection_method="test",
        )

        assert paths.effective_cache_dir == Path("/app/data/cache")


class TestConvenienceFunction:
    """Test get_runtime_paths convenience function."""

    def test_get_runtime_paths_local(self, tmp_path):
        """Test convenience function in local mode."""
        with (
            mock.patch("scalo.runtime.RuntimeEnvironment.detect_runtime") as mock_detect,
            mock.patch("scalo.runtime.RuntimeEnvironment.ensure_directories"),
        ):
            mock_paths = RuntimePaths(
                config_dir=tmp_path / "config",
                data_dir=tmp_path / "data",
                temp_dir=tmp_path / "tmp",
                log_dir=tmp_path / "logs",
                is_container=False,
                detection_method="local",
            )
            mock_detect.return_value = mock_paths

            paths = get_runtime_paths("test-app")

            assert paths.config_dir == tmp_path / "config"
            assert paths.data_dir == tmp_path / "data"
            assert paths.is_container is False

    def test_get_runtime_paths_container(self):
        """Test convenience function in container mode."""
        with (
            mock.patch("scalo.runtime.RuntimeEnvironment.detect_runtime") as mock_detect,
            mock.patch("scalo.runtime.RuntimeEnvironment.ensure_directories"),
        ):
            mock_paths = RuntimePaths(
                config_dir=Path("/app/config"),
                data_dir=Path("/app/data"),
                temp_dir=Path("/app/tmp"),
                log_dir=None,
                is_container=True,
                detection_method="kubernetes",
            )
            mock_detect.return_value = mock_paths

            paths = get_runtime_paths("test-app")

            assert paths.config_dir == Path("/app/config")
            assert paths.is_container is True

    def test_get_runtime_paths_no_ensure(self):
        """Test convenience function without directory creation."""
        with (
            mock.patch("scalo.runtime.RuntimeEnvironment.detect_runtime") as mock_detect,
            mock.patch("scalo.runtime.RuntimeEnvironment.ensure_directories") as mock_ensure,
        ):
            mock_paths = RuntimePaths(
                config_dir=Path("/app/config"),
                data_dir=Path("/app/data"),
                temp_dir=Path("/app/tmp"),
                is_container=True,
                detection_method="test",
            )
            mock_detect.return_value = mock_paths

            get_runtime_paths("test-app", ensure_dirs=False)

            # ensure_directories should NOT be called
            mock_ensure.assert_not_called()


class TestIntegration:
    """Integration tests for runtime environment."""

    def test_full_workflow_local(self, tmp_path, monkeypatch):
        """Test full workflow in local mode."""
        # Force HOME to tmp_path for testing (daemon paths use ~/.appname)
        monkeypatch.setenv("HOME", str(tmp_path))

        runtime = RuntimeEnvironment("my-test-app", force_mode="local")
        paths = runtime.detect_runtime()
        runtime.ensure_directories(paths)

        # Verify directories were created
        assert paths.config_dir.exists()
        assert paths.data_dir.exists()
        assert paths.temp_dir.exists()

        # Test writing files
        config_file = paths.config_dir / "settings.yaml"
        config_file.write_text("test: true")
        assert config_file.exists()

        data_file = paths.data_dir / "state.db"
        data_file.write_text("data")
        assert data_file.exists()

    def test_app_name_in_paths(self):
        """Test app name appears in local paths."""
        runtime = RuntimeEnvironment("my-special-app", force_mode="local")
        paths = runtime.detect_runtime()

        # Daemon paths: ~/.my-special-app/*
        assert ".my-special-app" in str(paths.config_dir)
        assert ".my-special-app" in str(paths.data_dir)
        assert "my-special-app" in str(paths.temp_dir)


class TestModuleDocs:
    def test_the_secrets_note_names_every_provider(self):
        import scalo.runtime.runtime as runtime_module
        from scalo.secrets import ProviderType

        listed = re.search(r"SecretsManager\s*\(([^)]*)\)", runtime_module.__doc__ or "")
        assert listed is not None
        named = {name.strip().replace("-", "_") for name in listed.group(1).split("/")}
        assert {provider.value for provider in ProviderType} <= named
