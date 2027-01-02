"""Tests for DirectoryConfigStore."""

import http.server
import os
import shlex
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml
from dulwich import porcelain as git
from dulwich.repo import Repo

from scalo.config import DirectoryConfigStore
from scalo.logger import logger

_AUTHOR = b"t <t@example.invalid>"


@pytest.fixture
def config_dir(tmp_path):
    """Create a temp directory with sample YAML config files."""
    # dfe-loader.yaml
    loader_config = {
        "database": {
            "host": "localhost",
            "port": 5432,
            "name": "loader_db",
        },
        "batch_size": 1000,
        "enabled": True,
    }
    (tmp_path / "dfe-loader.yaml").write_text(yaml.safe_dump(loader_config))

    # dfe-engine.yaml
    engine_config = {
        "workers": 4,
        "timeout": 30,
        "features": {
            "anonymizer": True,
            "metrics": True,
        },
    }
    (tmp_path / "dfe-engine.yaml").write_text(yaml.safe_dump(engine_config))

    # empty.yaml
    (tmp_path / "empty.yaml").write_text("")

    return tmp_path


def _rewrite_keeping_size_and_mtime(path: Path, old: str, new: str) -> None:
    """Rewrite the file in place to the same size and inode, then put its mtime back to the nanosecond."""
    assert len(old) == len(new)
    before = path.stat()
    path.write_text(path.read_text().replace(old, new))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_ino, after.st_mtime_ns) == (before.st_size, before.st_ino, before.st_mtime_ns)


@pytest.fixture
def store(config_dir):
    """Create a DirectoryConfigStore with sample data."""
    s = DirectoryConfigStore(config_dir, refresh_interval=0)
    s.start()
    yield s
    s.stop()


class TestConstructor:
    """Test DirectoryConfigStore initialization."""

    def test_basic_init(self, config_dir):
        store = DirectoryConfigStore(config_dir)
        assert store._directory == config_dir
        assert store._refresh_interval == 30
        assert store._writable is True
        assert store._is_git is False

    def test_nonexistent_directory_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="does not exist"):
            DirectoryConfigStore(tmp_path / "nonexistent")

    def test_writable_auto_detect(self, config_dir):
        store = DirectoryConfigStore(config_dir)
        assert store._writable is True

    def test_writable_override(self, config_dir):
        store = DirectoryConfigStore(config_dir, writable=False)
        assert store._writable is False

    def test_custom_refresh_interval(self, config_dir):
        store = DirectoryConfigStore(config_dir, refresh_interval=10)
        assert store._refresh_interval == 10

    def test_git_branch_without_repo_raises(self, config_dir):
        with pytest.raises(ValueError, match="not a git repo"):
            DirectoryConfigStore(config_dir, git_branch="staging")


class TestRead:
    """Test read operations."""

    def test_get_full_table(self, store):
        data = store.get("dfe-loader")
        assert data["database"]["host"] == "localhost"
        assert data["database"]["port"] == 5432
        assert data["batch_size"] == 1000

    def test_get_dot_notation_key(self, store):
        assert store.get("dfe-loader", "database.host") == "localhost"
        assert store.get("dfe-loader", "database.port") == 5432

    def test_get_nested_key(self, store):
        assert store.get("dfe-engine", "features.anonymizer") is True

    def test_get_top_level_key(self, store):
        assert store.get("dfe-loader", "batch_size") == 1000

    def test_get_missing_key_returns_default(self, store):
        assert store.get("dfe-loader", "nonexistent") is None
        assert store.get("dfe-loader", "nonexistent", "fallback") == "fallback"

    def test_get_missing_table_returns_default(self, store):
        assert store.get("nonexistent") is None
        assert store.get("nonexistent", default={"key": "val"}) == {"key": "val"}

    def test_get_empty_yaml_returns_empty_dict(self, store):
        data = store.get("empty")
        assert data == {}

    def test_get_returns_copy(self, store):
        """Ensure get() returns a copy, not a reference to the cache."""
        data1 = store.get("dfe-loader")
        data1["mutated"] = True
        data2 = store.get("dfe-loader")
        assert "mutated" not in data2


class TestReadsAreCopies:
    """A caller cannot change the cache through anything the store hands out."""

    def test_a_nested_dict_from_a_whole_table_read_is_a_copy(self, store):
        store.get("dfe-loader")["database"]["host"] = "mutated"

        assert store.get("dfe-loader", "database.host") == "localhost"

    def test_a_dict_from_a_keyed_read_is_a_copy(self, store):
        store.get("dfe-loader", "database")["host"] = "mutated"

        assert store.get("dfe-loader", "database") == {"host": "localhost", "port": 5432, "name": "loader_db"}
        assert store.get("dfe-loader")["database"]["host"] == "localhost"

    def test_a_list_from_a_keyed_read_is_a_copy(self, store):
        store.set("dfe-loader", "tags", ["a", "b"])
        store.get("dfe-loader", "tags").append("c")

        assert store.get("dfe-loader", "tags") == ["a", "b"]

    def test_a_value_changed_after_set_does_not_reach_the_cache(self, store):
        tags = ["a", "b"]
        store.set("dfe-loader", "tags", tags)
        tags.append("c")

        assert store.get("dfe-loader", "tags") == ["a", "b"]

    def test_a_callback_changing_its_table_does_not_reach_the_cache(self, store):
        def vandal(table, data):
            data["database"]["host"] = "mutated"

        store.on_change("dfe-loader", vandal)
        store.set("dfe-loader", "batch_size", 2000)

        assert store.get("dfe-loader", "database.host") == "localhost"

    def test_a_default_is_returned_as_given(self, store):
        default = {"fallback": True}

        assert store.get("dfe-loader", "missing", default) is default
        assert store.get("missing-table", default=default) is default

    def test_a_missing_key_is_not_mistaken_for_a_none_default(self, store):
        assert store.get("dfe-loader", "database.nothing") is None


class TestListTables:
    """Test table listing."""

    def test_list_tables(self, store):
        tables = store.list_tables()
        assert "dfe-loader" in tables
        assert "dfe-engine" in tables
        assert "empty" in tables

    def test_list_tables_sorted(self, store):
        tables = store.list_tables()
        assert tables == sorted(tables)

    def test_list_tables_excludes_non_yaml(self, config_dir):
        (config_dir / "README.md").write_text("# not yaml")
        (config_dir / "notes.txt").write_text("just notes")
        store = DirectoryConfigStore(config_dir, refresh_interval=0)
        store.start()
        tables = store.list_tables()
        assert "README" not in tables
        assert "notes" not in tables
        store.stop()

    def test_list_tables_includes_yml(self, config_dir):
        (config_dir / "alt-config.yml").write_text(yaml.safe_dump({"key": "value"}))
        store = DirectoryConfigStore(config_dir, refresh_interval=0)
        store.start()
        assert "alt-config" in store.list_tables()
        store.stop()


class TestWrite:
    """Test write operations."""

    def test_set_new_key(self, store, config_dir):
        store.set("dfe-loader", "new_key", "new_value")
        assert store.get("dfe-loader", "new_key") == "new_value"

        # Verify persisted to disk
        data = yaml.safe_load((config_dir / "dfe-loader.yaml").read_text())
        assert data["new_key"] == "new_value"

    def test_set_nested_key(self, store, config_dir):
        store.set("dfe-loader", "database.host", "new-host.example.com")
        assert store.get("dfe-loader", "database.host") == "new-host.example.com"

        data = yaml.safe_load((config_dir / "dfe-loader.yaml").read_text())
        assert data["database"]["host"] == "new-host.example.com"

    def test_set_creates_new_table(self, store, config_dir):
        store.set("new-table", "key", "value")
        assert store.get("new-table", "key") == "value"
        assert (config_dir / "new-table.yaml").exists()

    def test_set_deep_nested_key(self, store):
        store.set("dfe-engine", "features.new.deep.key", "deep_value")
        assert store.get("dfe-engine", "features.new.deep.key") == "deep_value"

    def test_set_readonly_raises(self, config_dir):
        store = DirectoryConfigStore(config_dir, writable=False, refresh_interval=0)
        store.start()
        with pytest.raises(PermissionError, match="read-only"):
            store.set("dfe-loader", "key", "val")
        store.stop()

    def test_delete_key(self, store, config_dir):
        store.delete("dfe-loader", "batch_size")
        assert store.get("dfe-loader", "batch_size") is None

        data = yaml.safe_load((config_dir / "dfe-loader.yaml").read_text())
        assert "batch_size" not in data

    def test_delete_nested_key(self, store, config_dir):
        store.delete("dfe-engine", "features.anonymizer")
        assert store.get("dfe-engine", "features.anonymizer") is None

        data = yaml.safe_load((config_dir / "dfe-engine.yaml").read_text())
        assert "anonymizer" not in data["features"]

    def test_delete_missing_key_raises(self, store):
        with pytest.raises(KeyError, match="not found"):
            store.delete("dfe-loader", "nonexistent.key")

    def test_delete_missing_table_raises(self, store):
        with pytest.raises(KeyError, match="does not exist"):
            store.delete("nonexistent-table", "key")

    def test_delete_readonly_raises(self, config_dir):
        store = DirectoryConfigStore(config_dir, writable=False, refresh_interval=0)
        store.start()
        with pytest.raises(PermissionError, match="read-only"):
            store.delete("dfe-loader", "batch_size")
        store.stop()


class TestWholeTables:
    """put_table, delete_table and refresh, the whole-document writes."""

    def test_put_table_replaces_the_document(self, store, config_dir):
        changes = []
        store.on_change("dfe-loader", lambda _table, data: changes.append(data))
        document = {"batch_size": 5, "nested": {"a": [1, 2]}}
        store.put_table("dfe-loader", document)
        document["nested"]["a"].append(3)

        assert store.get("dfe-loader") == {"batch_size": 5, "nested": {"a": [1, 2]}}
        assert yaml.safe_load((config_dir / "dfe-loader.yaml").read_text()) == store.get("dfe-loader")
        assert changes == [{"batch_size": 5, "nested": {"a": [1, 2]}}]

    def test_put_table_creates_a_nested_table(self, store, config_dir):
        store.put_table("loaders/edge", {"k": "v"})
        assert store.get("loaders/edge") == {"k": "v"}
        assert (config_dir / "loaders" / "edge.yaml").is_file()

    @pytest.mark.parametrize(("data", "error"), [([1], TypeError), (None, TypeError), ("k: v", TypeError)])
    def test_put_table_refuses_a_non_mapping(self, store, data, error):
        with pytest.raises(error, match="needs a mapping"):
            store.put_table("dfe-loader", data)
        assert store.get("dfe-loader", "batch_size") == 1000

    def test_delete_table_removes_the_file_and_tells_watchers(self, store, config_dir):
        changes = []
        store.on_change("dfe-engine", lambda _table, data: changes.append(data))
        assert store.delete_table("dfe-engine") is True
        assert not (config_dir / "dfe-engine.yaml").exists()
        assert store.get("dfe-engine") is None
        assert changes == [{}]
        assert store.delete_table("dfe-engine") is False
        assert store.delete_table("no-such-dir/table") is False

    @pytest.mark.parametrize("write", [lambda s: s.put_table("t", {}), lambda s: s.delete_table("dfe-engine")])
    def test_a_read_only_store_refuses_whole_table_writes(self, config_dir, write):
        store = DirectoryConfigStore(config_dir, writable=False, refresh_interval=0)
        with pytest.raises(PermissionError, match="read-only"):
            write(store)
        assert (config_dir / "dfe-engine.yaml").exists()

    @pytest.mark.parametrize("write", [lambda s: s.put_table("../x", {}), lambda s: s.delete_table("../dfe-engine")])
    def test_a_table_name_outside_the_directory_is_refused(self, store, write):
        with pytest.raises(ValueError, match=r"\.\."):
            write(store)

    def test_refresh_drops_a_table_deleted_on_disk_and_reads_a_new_one(self, store, config_dir):
        changes = []
        store.on_change("dfe-engine", lambda _table, data: changes.append(data))
        (config_dir / "dfe-engine.yaml").unlink()
        (config_dir / "added.yaml").write_text("k: 1\n")
        store.refresh()

        assert store.get("dfe-engine") is None
        assert store.get("added") == {"k": 1}
        assert changes == [{}]
        assert store.directory == config_dir.resolve()

    def test_a_file_that_appears_after_the_first_read_tells_watchers(self, config_dir):
        changes = []
        store = DirectoryConfigStore(config_dir, refresh_interval=0)
        for table in ("dfe-engine", "added"):
            store.on_change(table, lambda table, data: changes.append((table, data)))
        store.start()
        assert changes == [], "the first read is not a change"

        added = config_dir / "added.yaml"
        for text in ("", "k: 1\n", None, "k: 1\n"):
            added.unlink() if text is None else added.write_text(text)
            store.refresh()
            store.refresh()
        assert changes == [("added", {"k": 1}), ("added", {}), ("added", {"k": 1})], "an empty new file is not a change"

    def test_a_first_file_in_an_empty_directory_tells_watchers(self, tmp_path):
        changes = []
        store = DirectoryConfigStore(tmp_path, refresh_interval=0)
        store.on_change("added", lambda _table, data: changes.append(data))
        store.start()
        (tmp_path / "added.yaml").write_text("k: 1\n")
        store.refresh()
        assert changes == [{"k": 1}]

    def test_a_push_prints_nothing_of_the_remote(self, tmp_path):
        """dulwich's success line has the remote's URL, which can hold a token, and it keeps the streams it found at import."""
        remote, work = tmp_path / "remote.git", tmp_path / "work"
        remote.mkdir()
        work.mkdir()
        git.init(str(remote), bare=True).close()
        with git.init(str(work)) as repo:
            config = repo.get_config()
            config.set((b"remote", b"origin"), b"url", str(remote).encode())
            config.write_to_path()
        push = (
            "import sys; from scalo.config import DirectoryConfigStore; "
            "DirectoryConfigStore(sys.argv[1], git_push=True).set('t', 'k', 1)"
        )
        done = subprocess.run(
            [sys.executable, "-c", push, str(work)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=True,
        )
        with Repo(str(remote)) as pushed:
            assert [ref for ref in pushed.get_refs() if ref.startswith(b"refs/heads/")]
        assert str(remote) not in done.stdout + done.stderr
        assert done.stdout == ""

    @pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("git") is None, reason="the remote's hook runs under git's receive-pack"
    )
    def test_a_push_the_remote_refuses_is_an_error(self, tmp_path, monkeypatch):
        """A protected branch answers a push with a status per ref, which dulwich raises nothing for."""
        remote, work = tmp_path / "remote.git", tmp_path / "work"
        remote.mkdir()
        work.mkdir()
        git.init(str(remote), bare=True).close()
        hook = remote / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        ssh = tmp_path / "ssh"
        ssh.write_text('#!/bin/sh\nfor last; do :; done\neval "$last"\n')
        ssh.chmod(0o755)
        monkeypatch.setenv("GIT_SSH_COMMAND", shlex.quote(str(ssh)))
        # A core.hooksPath of the host's own would skip the hook.
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        with git.init(str(work)) as repo:
            config = repo.get_config()
            config.set((b"remote", b"origin"), b"url", f"ssh://git@localhost{remote}".encode())
            config.write_to_path()

        lines = []
        sink = logger.add(lambda line: lines.append(str(line)), level="DEBUG", format="{level} {message}")
        try:
            DirectoryConfigStore(work, git_push=True).set("t", "k", 1)
        finally:
            logger.remove(sink)
        pushes = [line for line in lines if "Git push" in line]
        assert len(pushes) == 1
        assert pushes[0].startswith("ERROR ")
        assert "pre-receive hook declined" in pushes[0]


class TestCorruptYAML:
    """Test handling of corrupt/invalid YAML files."""

    def test_corrupt_yaml_keeps_last_good(self, store, config_dir):
        # Verify initial good state
        assert store.get("dfe-loader", "database.host") == "localhost"

        # Corrupt the file
        (config_dir / "dfe-loader.yaml").write_text("{{{{invalid yaml: [")

        # Trigger refresh
        store._refresh_all()

        # Should still have last good version
        assert store.get("dfe-loader", "database.host") == "localhost"

    def test_a_file_that_is_not_utf8_does_not_stop_the_store(self, config_dir):
        (config_dir / "utf16.yaml").write_text("k: 2\n", "utf-16")

        with DirectoryConfigStore(config_dir, refresh_interval=0) as store:
            assert store.get("dfe-loader", "database.host") == "localhost"
            assert store.get("dfe-engine", "workers") == 4

    @pytest.mark.parametrize(
        ("broken", "error"),
        [
            pytest.param("{{{{invalid yaml: [", ValueError, id="malformed"),
            pytest.param("- just\n- a\n- list\n", ValueError, id="not-a-mapping"),
            pytest.param(None, PermissionError, id="unreadable"),
        ],
    )
    @pytest.mark.parametrize("write", ["set", "delete"])
    def test_a_write_over_a_table_it_cannot_read_is_refused(self, store, config_dir, broken, error, write):
        path = config_dir / "dfe-loader.yaml"
        if broken is None:
            if os.geteuid() == 0:
                pytest.skip("root reads a file whatever its mode")
            path.chmod(0)
        else:
            path.write_text(broken)
        before = path.read_bytes() if broken is not None else None

        with pytest.raises(error):
            if write == "set":
                store.set("dfe-loader", "batch_size", 5)
            else:
                store.delete("dfe-loader", "batch_size")

        path.chmod(0o644)
        assert path.read_bytes() == before or broken is None, "the file was rewritten"
        if broken is None:
            assert yaml.safe_load(path.read_text())["database"]["host"] == "localhost"

    def test_non_dict_yaml_skipped(self, config_dir):
        (config_dir / "bad.yaml").write_text("- just\n- a\n- list\n")
        store = DirectoryConfigStore(config_dir, refresh_interval=0)
        store.start()
        assert store.get("bad") is None
        store.stop()


class TestRefresh:
    """Test background refresh and change detection."""

    def test_refresh_detects_a_rewrite_that_keeps_size_and_mtime(self, store, config_dir):
        assert store.get("dfe-loader", "batch_size") == 1000

        _rewrite_keeping_size_and_mtime(config_dir / "dfe-loader.yaml", "1000", "2000")
        store._refresh_all()

        assert store.get("dfe-loader", "batch_size") == 2000

    def test_refresh_detects_new_file(self, store, config_dir):
        assert "new-service" not in store.list_tables()

        (config_dir / "new-service.yaml").write_text(yaml.safe_dump({"port": 8080}))
        store._refresh_all()

        assert store.get("new-service", "port") == 8080


class TestWatchers:
    """Test change notification callbacks."""

    def test_on_change_called_on_set(self, store):
        changes = []
        store.on_change("dfe-loader", lambda table, data: changes.append((table, data)))

        store.set("dfe-loader", "batch_size", 2000)

        assert len(changes) == 1
        assert changes[0][0] == "dfe-loader"
        assert changes[0][1]["batch_size"] == 2000

    def test_on_change_called_on_external_change(self, store, config_dir):
        changes = []
        store.on_change("dfe-loader", lambda table, data: changes.append((table, data)))

        _rewrite_keeping_size_and_mtime(config_dir / "dfe-loader.yaml", "1000", "5000")
        store._refresh_all()

        assert len(changes) == 1
        assert changes[0][1]["batch_size"] == 5000

    def test_on_change_not_called_when_unchanged(self, store):
        changes = []
        store.on_change("dfe-loader", lambda _table, _data: changes.append(1))

        # Refresh without any changes
        store._refresh_all()

        assert len(changes) == 0

    def test_multiple_watchers(self, store):
        changes_a = []
        changes_b = []
        store.on_change("dfe-loader", lambda _t, _d: changes_a.append(1))
        store.on_change("dfe-loader", lambda _t, _d: changes_b.append(1))

        store.set("dfe-loader", "batch_size", 3000)

        assert len(changes_a) == 1
        assert len(changes_b) == 1

    def test_callback_error_does_not_break_others(self, store):
        changes = []

        def bad_callback(_t, _d):
            raise RuntimeError("callback error")

        store.on_change("dfe-loader", bad_callback)
        store.on_change("dfe-loader", lambda _t, _d: changes.append(1))

        store.set("dfe-loader", "batch_size", 4000)

        # Second callback should still be called
        assert len(changes) == 1


class TestNestedKeyAccess:
    """Test dot-notation key utilities."""

    def test_get_nested_simple(self):
        d = {"a": {"b": {"c": 42}}}
        assert DirectoryConfigStore._get_nested(d, "a.b.c") == 42

    def test_get_nested_missing(self):
        d = {"a": {"b": 1}}
        assert DirectoryConfigStore._get_nested(d, "a.c") is None
        assert DirectoryConfigStore._get_nested(d, "a.c", "default") == "default"

    def test_get_nested_non_dict_intermediate(self):
        d = {"a": "string"}
        assert DirectoryConfigStore._get_nested(d, "a.b") is None

    def test_set_nested_creates_path(self):
        d = {}
        DirectoryConfigStore._set_nested(d, "a.b.c", 42)
        assert d == {"a": {"b": {"c": 42}}}

    def test_set_nested_overwrites(self):
        d = {"a": {"b": {"c": 1}}}
        DirectoryConfigStore._set_nested(d, "a.b.c", 2)
        assert d["a"]["b"]["c"] == 2

    def test_delete_nested_simple(self):
        d = {"a": {"b": 1, "c": 2}}
        DirectoryConfigStore._delete_nested(d, "a.b")
        assert d == {"a": {"c": 2}}

    def test_delete_nested_missing_raises(self):
        d = {"a": 1}
        with pytest.raises(KeyError):
            DirectoryConfigStore._delete_nested(d, "b")

    def test_delete_nested_deep_missing_raises(self):
        d = {"a": {"b": 1}}
        with pytest.raises(KeyError):
            DirectoryConfigStore._delete_nested(d, "a.c")


class TestThreadSafety:
    """Test concurrent read access."""

    def test_concurrent_reads(self, store):
        errors = []
        results = []

        def read_config():
            try:
                for _ in range(100):
                    val = store.get("dfe-loader", "database.host")
                    results.append(val)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=read_config) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        assert all(r == "localhost" for r in results)

    def test_concurrent_writers_lose_no_update(self, config_dir):
        writer_a = DirectoryConfigStore(config_dir, refresh_interval=0, writable=True)
        writer_b = DirectoryConfigStore(config_dir, refresh_interval=0, writable=True)

        def write(store, prefix):
            for i in range(50):
                store.set("shared", f"{prefix}.k{i}", i)

        threads = [
            threading.Thread(target=write, args=(writer_a, "a")),
            threading.Thread(target=write, args=(writer_b, "b")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        on_disk = yaml.safe_load((config_dir / "shared.yaml").read_text())
        assert len(on_disk["a"]) == 50
        assert len(on_disk["b"]) == 50

    def test_refresh_racing_a_write_never_sees_a_partial_table(self, config_dir):
        big = {f"key{i:04d}": "x" * 64 for i in range(2000)}
        writer = DirectoryConfigStore(config_dir, refresh_interval=0, writable=True)
        writer.set("big", "data", big)
        reader = DirectoryConfigStore(config_dir, refresh_interval=0)
        reader.start()
        seen_sizes = []
        reader.on_change("big", lambda _t, data: seen_sizes.append(len(data.get("data", {}))))
        stop = threading.Event()

        def refresh():
            while not stop.is_set():
                reader._refresh_all()

        t = threading.Thread(target=refresh)
        t.start()
        for i in range(40):
            writer.set("big", "data", {**big, "key0000": f"v{i}"})
        stop.set()
        t.join()

        assert seen_sizes, "the refresh thread never observed a write"
        assert set(seen_sizes) == {len(big)}
        assert not list(config_dir.glob(".*.tmp")), "a temporary write file was left behind"

    @pytest.mark.parametrize(
        ("existing_mode", "want_mode"),
        [
            pytest.param(None, 0o600, id="new-table-honours-umask"),
            pytest.param(0o640, 0o640, id="existing-table-keeps-its-mode"),
        ],
    )
    def test_a_write_keeps_the_table_permissions(self, config_dir, existing_mode, want_mode):
        table_file = config_dir / "perm.yaml"
        if existing_mode is not None:
            table_file.write_text("a: 1\n")
            table_file.chmod(existing_mode)
        previous = os.umask(0o077)
        try:
            DirectoryConfigStore(config_dir, refresh_interval=0, writable=True).set("perm", "a", 2)
        finally:
            os.umask(previous)

        assert table_file.stat().st_mode & 0o777 == want_mode

    def test_a_write_keeps_the_table_group(self, config_dir):
        other = next((g for g in os.getgroups() if g != os.getegid()), None)
        if other is None:
            pytest.skip("needs a process with a second group")
        table_file = config_dir / "shared.yaml"
        table_file.write_text("a: 1\n")
        os.chown(table_file, -1, other)

        DirectoryConfigStore(config_dir, refresh_interval=0, writable=True).set("shared", "a", 2)

        assert table_file.stat().st_gid == other

    def test_a_write_syncs_the_directory_after_the_rename(self, config_dir, monkeypatch):
        synced_dirs = []
        real_fsync = os.fsync

        def recording_fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                synced_dirs.append(fd)
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", recording_fsync)
        DirectoryConfigStore(config_dir, refresh_interval=0, writable=True).set("durable", "a", 1)

        assert synced_dirs, "the table's directory was never synced, so a crash can lose the rename"


class TestContextManager:
    """Test context manager protocol."""

    def test_context_manager(self, config_dir):
        with DirectoryConfigStore(config_dir, refresh_interval=0) as store:
            assert store.get("dfe-loader", "database.host") == "localhost"


class TestGitDetection:
    """Test git repository detection (without a real git repo)."""

    def test_not_git_repo(self, config_dir):
        store = DirectoryConfigStore(config_dir)
        assert store.is_git is False
        assert store.current_branch is None

    def test_list_branches_not_git_raises(self, config_dir):
        store = DirectoryConfigStore(config_dir)
        with pytest.raises(RuntimeError, match="not a git repository"):
            store.list_branches()

    def test_switch_branch_not_git_raises(self, config_dir):
        store = DirectoryConfigStore(config_dir)
        with pytest.raises(RuntimeError, match="not a git repository"):
            store.switch_branch("feature-branch")

    def test_a_repo_above_the_directory_is_not_its_repo(self, tmp_path):
        from dulwich.repo import Repo

        parent = Repo.init(str(tmp_path))
        config_dir = tmp_path / "cfg"
        config_dir.mkdir()
        (config_dir / "app.yaml").write_text("k: 1\n")

        with DirectoryConfigStore(config_dir, refresh_interval=0) as store:
            assert store.is_git is False
            store.set("app", "k", 2)
            assert store.get("app", "k") == 2

        with pytest.raises(KeyError):
            parent.head()

    def test_a_repo_at_the_directory_records_writes(self, tmp_path):
        from dulwich.objects import Commit
        from dulwich.repo import Repo

        repo = Repo.init(str(tmp_path))
        (tmp_path / "app.yaml").write_text("k: 1\n")

        with DirectoryConfigStore(tmp_path, refresh_interval=0) as store:
            assert store.is_git is True
            store.set("app", "k", 2)

        commit = repo[repo.head()]
        assert isinstance(commit, Commit)
        assert commit.message == b"config: set app.k"

    def test_whole_table_writes_are_committed(self, tmp_path):
        from dulwich.objects import Commit, Tree
        from dulwich.repo import Repo

        repo = Repo.init(str(tmp_path))
        with DirectoryConfigStore(tmp_path, refresh_interval=0) as store:
            store.put_table("app", {"k": 1}, author="Ops <ops@example.com>")
            put = repo[repo.head()]
            assert isinstance(put, Commit)
            assert (put.message, put.author) == (b"config: put app", b"Ops <ops@example.com>")
            assert store.delete_table("app") is True

        deleted = repo[repo.head()]
        assert isinstance(deleted, Commit)
        assert deleted.message == b"config: delete table app"
        tree = repo[deleted.tree]
        assert isinstance(tree, Tree)
        assert b"app.yaml" not in tree


# ── Subdirectory Support ────────────────────────────────────────────


@pytest.fixture
def nested_config_dir(tmp_path):
    """Create a temp directory with YAML configs in subdirectories."""
    # Root-level config
    (tmp_path / "globals.yaml").write_text(yaml.safe_dump({"version": "1.0", "env": "prod"}))

    # Subdirectory configs
    (tmp_path / "loaders").mkdir()
    (tmp_path / "loaders" / "dfe-loader.yaml").write_text(
        yaml.safe_dump({"database": {"host": "localhost", "port": 5432}, "batch_size": 1000})
    )
    (tmp_path / "loaders" / "csv-loader.yaml").write_text(yaml.safe_dump({"delimiter": ",", "encoding": "utf-8"}))

    (tmp_path / "engines").mkdir()
    (tmp_path / "engines" / "dfe-engine.yaml").write_text(yaml.safe_dump({"workers": 4, "timeout": 30}))

    # Deep nesting
    (tmp_path / "monitoring" / "alerts").mkdir(parents=True)
    (tmp_path / "monitoring" / "alerts" / "thresholds.yaml").write_text(yaml.safe_dump({"cpu": 90, "memory": 85}))

    return tmp_path


@pytest.fixture
def nested_store(nested_config_dir):
    """Create a DirectoryConfigStore with nested subdirectories."""
    s = DirectoryConfigStore(nested_config_dir, refresh_interval=0)
    s.start()
    yield s
    s.stop()


class TestSubdirectoryListTables:
    """Test table listing with subdirectories."""

    def test_list_tables_with_subdirectories(self, nested_store):
        tables = nested_store.list_tables()
        assert "globals" in tables
        assert "loaders/dfe-loader" in tables
        assert "loaders/csv-loader" in tables
        assert "engines/dfe-engine" in tables
        assert "monitoring/alerts/thresholds" in tables

    def test_list_tables_sorted(self, nested_store):
        tables = nested_store.list_tables()
        assert tables == sorted(tables)

    def test_root_and_subdir_tables_coexist(self, nested_store):
        tables = nested_store.list_tables()
        # Root tables have no separator
        root_tables = [t for t in tables if "/" not in t]
        subdir_tables = [t for t in tables if "/" in t]
        assert len(root_tables) >= 1
        assert len(subdir_tables) >= 3

    def test_list_tables_includes_yml_in_subdirs(self, nested_config_dir):
        (nested_config_dir / "engines" / "alt.yml").write_text(yaml.safe_dump({"key": "val"}))
        store = DirectoryConfigStore(nested_config_dir, refresh_interval=0)
        store.start()
        assert "engines/alt" in store.list_tables()
        store.stop()


class TestSubdirectoryRead:
    """Test reading from subdirectory tables."""

    def test_get_subdirectory_table(self, nested_store):
        data = nested_store.get("loaders/dfe-loader")
        assert data["database"]["host"] == "localhost"
        assert data["batch_size"] == 1000

    def test_get_subdirectory_dot_notation_key(self, nested_store):
        assert nested_store.get("loaders/dfe-loader", "database.host") == "localhost"
        assert nested_store.get("loaders/dfe-loader", "database.port") == 5432

    def test_get_deep_nested_table(self, nested_store):
        assert nested_store.get("monitoring/alerts/thresholds", "cpu") == 90

    def test_get_root_table_still_works(self, nested_store):
        assert nested_store.get("globals", "version") == "1.0"

    def test_get_missing_subdirectory_table(self, nested_store):
        assert nested_store.get("loaders/nonexistent") is None
        assert nested_store.get("loaders/nonexistent", default={"x": 1}) == {"x": 1}


class TestSubdirectoryWrite:
    """Test writing to subdirectory tables."""

    def test_set_subdirectory_table(self, nested_store, nested_config_dir):
        nested_store.set("loaders/dfe-loader", "database.host", "new-host.example.com")
        assert nested_store.get("loaders/dfe-loader", "database.host") == "new-host.example.com"

        # Verify persisted to disk
        data = yaml.safe_load((nested_config_dir / "loaders" / "dfe-loader.yaml").read_text())
        assert data["database"]["host"] == "new-host.example.com"

    def test_set_creates_new_subdirectory(self, nested_store, nested_config_dir):
        nested_store.set("new-category/new-service", "key", "value")
        assert nested_store.get("new-category/new-service", "key") == "value"
        assert (nested_config_dir / "new-category" / "new-service.yaml").exists()

    def test_set_deep_nested_table(self, nested_store, nested_config_dir):
        nested_store.set("a/b/c", "key", "deep_value")
        assert nested_store.get("a/b/c", "key") == "deep_value"
        assert (nested_config_dir / "a" / "b" / "c.yaml").exists()

    def test_delete_subdirectory_table_key(self, nested_store, nested_config_dir):
        nested_store.delete("loaders/dfe-loader", "batch_size")
        assert nested_store.get("loaders/dfe-loader", "batch_size") is None

        data = yaml.safe_load((nested_config_dir / "loaders" / "dfe-loader.yaml").read_text())
        assert "batch_size" not in data


class TestSubdirectoryValidation:
    """Test table name validation rules."""

    def test_rejects_path_traversal(self, nested_store):
        with pytest.raises(ValueError, match="must not contain"):
            nested_store.get("loaders/../secrets")

    def test_rejects_path_traversal_standalone(self, nested_store):
        with pytest.raises(ValueError, match="must not contain"):
            nested_store.get("../etc/passwd")

    def test_strips_absolute_path_prefix(self, nested_store):
        """Leading slashes are stripped, so '/etc/passwd' becomes 'etc/passwd' (not rejected)."""
        # Should not raise -- returns None because table doesn't exist
        assert nested_store.get("/etc/passwd") is None

    def test_rejects_empty_name(self, nested_store):
        with pytest.raises(ValueError, match="must not be empty"):
            nested_store.get("")

    def test_normalises_backslash(self, nested_store):
        """Backslashes in table names are normalised to forward slashes."""
        # "loaders\dfe-loader" should resolve to "loaders/dfe-loader"
        result = nested_store.get("loaders\\dfe-loader", "database.host")
        assert result == "localhost"

    def test_strips_leading_trailing_slashes(self, nested_store):
        result = nested_store.get("/loaders/dfe-loader/", "database.host")
        assert result == "localhost"

    def test_validation_on_set(self, nested_store):
        with pytest.raises(ValueError, match="must not contain"):
            nested_store.set("loaders/../hack", "key", "val")

    def test_validation_on_delete(self, nested_store):
        with pytest.raises(ValueError, match="must not contain"):
            nested_store.delete("../hack", "key")

    def test_validation_on_on_change(self, nested_store):
        with pytest.raises(ValueError, match="must not contain"):
            nested_store.on_change("loaders/../../etc", lambda _t, _d: None)


class TestSubdirectoryWatchers:
    """Test change notifications for subdirectory tables."""

    def test_on_change_subdirectory_table(self, nested_store):
        changes = []
        nested_store.on_change("loaders/dfe-loader", lambda table, data: changes.append((table, data)))

        nested_store.set("loaders/dfe-loader", "batch_size", 9999)

        assert len(changes) == 1
        assert changes[0][0] == "loaders/dfe-loader"
        assert changes[0][1]["batch_size"] == 9999

    def test_on_change_deep_nested_table(self, nested_store):
        changes = []
        nested_store.on_change("monitoring/alerts/thresholds", lambda table, data: changes.append((table, data)))

        nested_store.set("monitoring/alerts/thresholds", "cpu", 95)

        assert len(changes) == 1
        assert changes[0][1]["cpu"] == 95


class TestSubdirectoryRefresh:
    """Test background refresh with subdirectory files."""

    def test_refresh_detects_subdirectory_changes(self, nested_store, nested_config_dir):
        assert nested_store.get("loaders/dfe-loader", "batch_size") == 1000

        # Modify file externally
        data = yaml.safe_load((nested_config_dir / "loaders" / "dfe-loader.yaml").read_text())
        data["batch_size"] = 5000
        path = nested_config_dir / "loaders" / "dfe-loader.yaml"
        path.write_text(yaml.safe_dump(data))

        # Bump mtime for fast filesystems
        import os

        mtime = path.stat().st_mtime + 1
        os.utime(str(path), (mtime, mtime))

        nested_store._refresh_all()

        assert nested_store.get("loaders/dfe-loader", "batch_size") == 5000

    def test_refresh_detects_new_file_in_subdirectory(self, nested_store, nested_config_dir):
        assert "loaders/new-loader" not in nested_store.list_tables()

        (nested_config_dir / "loaders" / "new-loader.yaml").write_text(yaml.safe_dump({"port": 9090}))
        nested_store._refresh_all()

        assert nested_store.get("loaders/new-loader", "port") == 9090

    def test_refresh_detects_new_subdirectory(self, nested_store, nested_config_dir):
        (nested_config_dir / "services").mkdir()
        (nested_config_dir / "services" / "auth.yaml").write_text(yaml.safe_dump({"provider": "oauth2"}))
        nested_store._refresh_all()

        assert nested_store.get("services/auth", "provider") == "oauth2"


def test_the_generated_env_file_is_readable_by_its_owner_alone(tmp_path):
    """The template is where secrets go next."""
    from scalo.config import init_config_directory

    path = init_config_directory("demo", config_dir=str(tmp_path / "cfg"))

    assert stat.S_IMODE((path / ".env").stat().st_mode) == 0o600


@pytest.mark.parametrize("new", [False, True], ids=["changed-file", "new-file"])
def test_a_refresh_does_not_undo_a_write_made_while_it_read(tmp_path, new):
    if not new:
        (tmp_path / "t.yaml").write_text("v: 1\n", encoding="utf-8")
    seen: list[int] = []
    waited: list[bool] = []

    class Racing(DirectoryConfigStore):
        race = False
        writer = threading.Thread(target=lambda: store.set("t", "v", 3))

        def _parse_yaml(self, path, raw):
            parsed = DirectoryConfigStore._parse_yaml(path, raw)
            if self.race:
                self.race = False
                self.writer.start()
                self.writer.join(timeout=0.2)
                waited.append(self.writer.is_alive())
            return parsed

    store = Racing(tmp_path, refresh_interval=0)
    store.start()
    store.on_change("t", lambda _table, data: seen.append(data["v"]))
    (tmp_path / "t.yaml").write_text("v: 2\n", encoding="utf-8")
    store.race = True

    store.refresh()
    store.writer.join()

    assert waited == [True]
    assert store.get("t", "v") == 3
    assert seen[-1] == 3


def test_every_watcher_of_a_table_ends_on_the_newest_data(tmp_path):
    """The first watcher told writes, while the second has still to be called."""
    (tmp_path / "t.yaml").write_text("v: 1\n", encoding="utf-8")
    store = DirectoryConfigStore(tmp_path, refresh_interval=0)
    store.start()
    seen: dict[str, list[int]] = {"first": [], "second": []}

    def first(_table, data):
        if data["v"] == 2:
            store.set("t", "v", 3)
        seen["first"].append(data["v"])

    store.on_change("t", first)
    store.on_change("t", lambda _table, data: seen["second"].append(data["v"]))
    (tmp_path / "t.yaml").write_text("v: 2\n", encoding="utf-8")
    store.refresh()
    assert (seen["first"][-1], seen["second"][-1]) == (3, 3)


def test_a_file_rewritten_with_the_same_data_keeps_its_change_coming(tmp_path):
    for table in ("a", "b"):
        (tmp_path / f"{table}.yaml").write_text("v: 1\n", encoding="utf-8")
    store = DirectoryConfigStore(tmp_path, refresh_interval=0)
    store.start()
    seen: list[tuple[str, dict]] = []

    def changed(table, data):
        seen.append((table, data))
        if len(seen) == 1:
            other = "ab"[table == "a"]
            (tmp_path / f"{other}.yaml").write_text("v: 2 # the same\n", encoding="utf-8")
            store.refresh()

    for table in ("a", "b"):
        store.on_change(table, changed)
        (tmp_path / f"{table}.yaml").write_text("v: 2\n", encoding="utf-8")
    store.refresh()
    assert sorted(seen, key=str) == [("a", {"v": 2}), ("b", {"v": 2})]


class _Fails(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_error(500)

    def log_message(self, format, *args):
        """Print nothing for a request."""


def test_a_failed_push_logs_no_login(tmp_path):
    """The server answers 500, the one error dulwich quotes the remote's URL in."""
    server = http.server.HTTPServer(("127.0.0.1", 0), _Fails)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with git.init(str(tmp_path)) as repo:
        config = repo.get_config()
        url = f"http://app:made-up-token@127.0.0.1:{server.server_port}/x.git"
        config.set((b"remote", b"origin"), b"url", url.encode())
        config.write_to_path()
    lines: list[str] = []
    sink = logger.add(lambda line: lines.append(str(line)), level="ERROR", format="{message}")
    try:
        DirectoryConfigStore(tmp_path, git_push=True).set("t", "k", 1)
    finally:
        logger.remove(sink)
        server.shutdown()
        server.server_close()
    assert "Git push failed" in "".join(lines)
    assert "/x.git" in "".join(lines)
    assert "made-up" not in "".join(lines)


@pytest.mark.parametrize(
    ("write", "last"),
    [
        (lambda store, table: store.set(table, "v", 3), {"v": 3}),
        (lambda store, table: store.delete_table(table), {}),
        (lambda store, table: store.put_table(table, {}), {}),
    ],
    ids=["set", "delete", "emptied"],
)
def test_a_callback_that_writes_leaves_the_newest_data_last(tmp_path, write, last):
    """The writes come from another thread, which a callback run under the store's lock would block."""
    for table in ("a", "b"):
        (tmp_path / f"{table}.yaml").write_text("v: 1\n", encoding="utf-8")
    store = DirectoryConfigStore(tmp_path, refresh_interval=0)
    store.start()
    seen: dict[str, list[dict]] = {"a": [], "b": []}
    writers: list[threading.Thread] = []

    def changed(table, data):
        seen[table].append(data)
        if not writers:  # The first table told of writes the other, whichever the refresh came to first.
            writers.append(threading.Thread(target=write, args=(store, "ab"[table == "a"]), daemon=True))
            writers[0].start()
            writers[0].join(timeout=10)

    for table in ("a", "b"):
        store.on_change(table, changed)
        (tmp_path / f"{table}.yaml").write_text("v: 2\n", encoding="utf-8")
    store.refresh()

    assert not writers[0].is_alive()
    assert sorted(seen.values(), key=str) == sorted([[{"v": 2}], [last]], key=str)


def test_an_empty_file_that_goes_is_not_a_change(tmp_path):
    changes: list[dict] = []
    store = DirectoryConfigStore(tmp_path, refresh_interval=0)
    store.on_change("t", lambda _table, data: changes.append(data))
    store.start()
    (tmp_path / "t.yaml").touch()
    store.refresh()
    (tmp_path / "t.yaml").unlink()
    store.refresh()
    assert changes == []


def test_a_table_with_both_suffixes_reads_the_file_it_writes(tmp_path):
    (tmp_path / "x.yaml").write_text("v: yaml\n", encoding="utf-8")
    (tmp_path / "x.yml").write_text("v: yml\n", encoding="utf-8")
    store = DirectoryConfigStore(tmp_path, refresh_interval=0)
    store.start()
    seen: list[str] = []
    store.on_change("x", lambda _table, data: seen.append(data["v"]))

    store.refresh()
    assert (store.get("x", "v"), seen) == ("yaml", [])

    store.set("x", "v", "written")
    store.refresh()
    assert store.get("x", "v") == "written"

    assert store.delete_table("x") is True
    store.refresh()
    assert store.list_tables() == []


@pytest.mark.parametrize("before", ["database:\n", "database: null\n", ""])
def test_set_fills_an_empty_section(tmp_path, before):
    (tmp_path / "t.yaml").write_text(before, encoding="utf-8")
    store = DirectoryConfigStore(tmp_path, refresh_interval=0)
    store.start()

    store.set("t", "database.host", "h")

    assert store.get("t") == {"database": {"host": "h"}}


def test_writers_in_different_directories_all_commit(tmp_path):
    """Two stores on one repository, as two components of one process would open."""
    from dulwich import porcelain
    from dulwich.repo import Repo

    porcelain.init(str(tmp_path))
    (tmp_path / "base.yaml").write_text("v: 1\n", encoding="utf-8")
    porcelain.add(str(tmp_path), [str(tmp_path / "base.yaml")])
    porcelain.commit(str(tmp_path), b"init", author=_AUTHOR, committer=_AUTHOR)
    stores = [DirectoryConfigStore(tmp_path, refresh_interval=0) for _ in range(2)]

    def write(number: int) -> None:
        for count in range(8):
            stores[number % 2].put_table(f"dir{number}/t{count}", {"v": count}, author=_AUTHOR.decode())

    writers = [threading.Thread(target=write, args=(number,)) for number in range(8)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(60)

    messages = [entry.commit.message for entry in Repo(str(tmp_path)).get_walker()]
    written = {f"config: put dir{number}/t{count}".encode() for number in range(8) for count in range(8)}
    assert sorted(messages) == sorted([b"init", *written]), "every write has its own commit"


def _repository(directory: Path) -> DirectoryConfigStore:
    """A store on a repository whose ``staging`` branch holds a table the first branch does not."""
    from dulwich import porcelain

    porcelain.init(str(directory))
    (directory / "base.yaml").write_text("v: main\n", encoding="utf-8")
    porcelain.add(str(directory), [str(directory / "base.yaml")])
    porcelain.commit(str(directory), b"init", author=_AUTHOR, committer=_AUTHOR)
    store = DirectoryConfigStore(directory, refresh_interval=0)
    store.start()
    main = store.current_branch
    assert main is not None
    store.switch_branch("staging", create=True)
    store.put_table("extra/only-staging", {"v": 1}, author=_AUTHOR.decode())
    store.set("base", "v", "staging", author=_AUTHOR.decode())
    store.switch_branch(main)
    return store


def test_a_switched_branch_leaves_exactly_its_own_files(tmp_path):
    store = _repository(tmp_path)

    assert store.list_tables() == ["base"]
    assert (store.get("base", "v"), store.get("extra/only-staging")) == ("main", None)
    changes = []
    for table in ("base", "extra/only-staging"):
        store.on_change(table, lambda table, data: changes.append((table, data)))
    store.switch_branch("staging")
    assert store.list_tables() == ["base", "extra/only-staging"]
    assert sorted(changes) == [("base", {"v": "staging"}), ("extra/only-staging", {"v": 1})]
    assert store.get("base", "v") == "staging"


@pytest.mark.parametrize("broken", ["v: [unclosed", "- a list\n"])
def test_a_table_that_does_not_parse_is_gone_after_a_switch(tmp_path, broken):
    """A refresh keeps the last good version, and so does a switch that changes no file."""
    store = _repository(tmp_path)
    main = store.current_branch
    assert main is not None
    other = DirectoryConfigStore(tmp_path, refresh_interval=0)
    other.start()
    changes, heard = [], []
    store.on_change("base", lambda _table, data: changes.append(data))
    other.on_change("base", lambda _table, data: heard.append(data))
    for name in ("base.yaml", "never-good.yaml"):
        (tmp_path / name).write_text(broken, encoding="utf-8")
        git.add(str(tmp_path), [str(tmp_path / name)])
    git.commit(str(tmp_path), b"break it", author=_AUTHOR, committer=_AUTHOR)
    store.refresh()
    store.switch_branch(main)
    store.switch_branch("copy", create=True)
    assert store.get("base") == {"v": "main"}
    assert changes == []

    store.switch_branch("staging", create=True)
    other.refresh()
    store.switch_branch(main)
    assert store.get("base") is None
    assert other.get("base") == {"v": "staging"}
    other.refresh()
    assert other.get("base") is None
    store.refresh()
    store.switch_branch("staging")
    other.refresh()
    assert changes == heard == [{"v": "staging"}, {}, {"v": "staging"}]


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError])
def test_a_table_that_cannot_be_read_is_gone_after_a_switch(tmp_path, monkeypatch, error):
    store = _repository(tmp_path)
    changes = []
    store.on_change("base", lambda _table, data: changes.append(data))
    read_bytes = Path.read_bytes

    def refuse(path: Path) -> bytes:
        if path.name == "base.yaml":
            raise error(path)
        return read_bytes(path)

    with monkeypatch.context() as broken:
        broken.setattr(Path, "read_bytes", refuse)
        store.refresh()
        assert store.get("base") == {"v": "main"}
        store.switch_branch("staging")
        assert store.get("base") is None
    store.refresh()
    assert changes == [{}, {"v": "staging"}]


@pytest.mark.parametrize("edit", ["modified", "untracked", "deleted"])
@pytest.mark.parametrize(("branch", "create"), [("staging", False), ("brand-new", True)])
def test_a_switch_over_uncommitted_edits_is_refused_and_names_the_file(tmp_path, edit, branch, create):
    store = _repository(tmp_path)
    before = store.current_branch
    assert before is not None
    name = "new.yaml" if edit == "untracked" else "base.yaml"
    if edit == "deleted":
        (tmp_path / name).unlink()
    else:
        (tmp_path / name).write_text("v: operator\n", encoding="utf-8")

    with pytest.raises(ValueError, match=name):
        store.switch_branch(branch, create=create)

    assert store.current_branch == before
    assert (tmp_path / name).exists() is (edit != "deleted")
    store.switch_branch(before)


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("${TARGET_KEY}", "made-up-key"),
        ("a-${TARGET_KEY}-${TARGET_EMPTY}b", "a-made-up-key-b"),
        ("$TARGET_KEY and ${}", "$TARGET_KEY and ${}"),
    ],
)
def test_a_target_takes_each_reference_from_the_environment(tmp_path, monkeypatch, written, read):
    from scalo.config import get_target_config

    monkeypatch.setenv("TARGET_KEY", "made-up-key")
    monkeypatch.setenv("TARGET_EMPTY", "")
    monkeypatch.delenv("TARGET_UNSET", raising=False)
    targets = tmp_path / "targets.yaml"
    targets.write_text(
        yaml.safe_dump({"targets": {"a": {"deep": [{"key": written}], "n": 1}, "b": {"key": "${TARGET_UNSET}"}}}),
        encoding="utf-8",
    )

    assert get_target_config("a", str(targets)) == {"deep": [{"key": read}], "n": 1, "target_name": "a"}
    with pytest.raises(ValueError, match="TARGET_UNSET"):
        get_target_config("b", str(targets))
