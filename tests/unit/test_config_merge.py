"""
Unit tests for scalo.config.merge, and for the cascade's merge and file reader in scalo.config.file_layer.

Tests config file merging with:
- Valid data for all supported file types
- Invalid data and error handling
- Auto-detection logic
- Multiple merge strategies
"""

import copy
import errno
import json
import os
import re
import resource
import signal
import stat
import tomllib
import traceback
from pathlib import Path

import pytest
import yaml
from dynaconf.utils.parse_conf import parse_conf_data

from scalo._yaml import safe_load
from scalo.config import file_layer
from scalo.config.file_layer import overlay, read_file
from scalo.config.merge import (
    detect_file_type,
    merge_files,
    merge_gitignore,
    merge_json,
    merge_toml,
    merge_yaml,
)


class TestFileTypeDetection:
    """Test file type auto-detection."""

    def test_detect_json_by_extension(self):
        """Test JSON detection by .json extension."""
        assert detect_file_type(Path("config.json")) == "json"

    def test_detect_yaml_by_extension(self):
        """Test YAML detection by .yaml/.yml extension."""
        assert detect_file_type(Path("config.yaml")) == "yaml"
        assert detect_file_type(Path("config.yml")) == "yaml"

    def test_detect_toml_by_extension(self):
        """Test TOML detection by .toml extension."""
        assert detect_file_type(Path("pyproject.toml")) == "toml"

    def test_detect_gitignore_by_name(self):
        """Test .gitignore detection by filename."""
        assert detect_file_type(Path(".gitignore")) == "gitignore"
        assert detect_file_type(Path(".dockerignore")) == "gitignore"

    def test_detect_env_by_name(self):
        """Test .env detection by filename."""
        for name in (".env", ".env.local", ".env.production", ".ENV.test", ".env.yaml"):
            assert detect_file_type(Path(name)) == "env", name

    def test_detect_json_by_content(self, tmp_path):
        """Test JSON detection by content (no extension)."""
        file = tmp_path / "noext"
        file.write_text('{"key": "value"}')
        assert detect_file_type(file) == "json"

    def test_detect_yaml_by_content(self, tmp_path):
        """Test YAML detection by content."""
        file = tmp_path / "noext"
        file.write_text("---\nkey: value")
        assert detect_file_type(file) == "yaml"


class TestMergeJSON:
    """Test JSON file merging."""

    def test_merge_json_deep_nested(self, tmp_path):
        """Test deep merge of nested JSON structures."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text(json.dumps({"a": {"b": 2}, "c": 3}))
        target.write_text(json.dumps({"a": {"x": 1}, "d": 4}))

        result = merge_json(source, target)

        assert result == {"a": {"x": 1, "b": 2}, "c": 3, "d": 4}

    def test_merge_json_arrays(self, tmp_path):
        """Test JSON array merging (concatenates)."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text(json.dumps({"items": [3, 4]}))
        target.write_text(json.dumps({"items": [1, 2]}))

        result = merge_json(source, target)

        assert result["items"] == [1, 2, 3, 4]

    def test_merge_json_target_missing(self, tmp_path):
        """Test JSON merge when target doesn't exist."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text(json.dumps({"key": "value"}))

        result = merge_json(source, target)

        assert result == {"key": "value"}

    def test_merge_json_invalid_syntax(self, tmp_path):
        """Test error handling for invalid JSON."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text("{invalid json}")
        target.write_text("{}")

        with pytest.raises(json.JSONDecodeError):
            merge_json(source, target)


class TestMergeYAML:
    """Test YAML file merging."""

    def test_merge_yaml_deep_nested(self, tmp_path):
        """Test deep merge of nested YAML structures."""
        source = tmp_path / "source.yaml"
        target = tmp_path / "target.yaml"

        source.write_text("a:\n  b: 2\nc: 3")
        target.write_text("a:\n  x: 1\nd: 4")

        result = merge_yaml(source, target)

        assert result == {"a": {"x": 1, "b": 2}, "c": 3, "d": 4}

    def test_merge_yaml_lists(self, tmp_path):
        """Test YAML list merging."""
        source = tmp_path / "source.yaml"
        target = tmp_path / "target.yaml"

        source.write_text("items:\n  - three\n  - four")
        target.write_text("items:\n  - one\n  - two")

        result = merge_yaml(source, target)

        assert result["items"] == ["one", "two", "three", "four"]

    def test_merge_yaml_invalid_syntax(self, tmp_path):
        """Test error handling for invalid YAML."""
        source = tmp_path / "source.yaml"
        target = tmp_path / "target.yaml"

        source.write_text("invalid: yaml:\n  - [unclosed")
        target.write_text("key: value")

        with pytest.raises(yaml.YAMLError):
            merge_yaml(source, target)


class TestMergeTOML:
    """Test TOML file merging."""

    def test_merge_toml_tables(self, tmp_path):
        """Test TOML table merging."""
        source = tmp_path / "source.toml"
        target = tmp_path / "target.toml"

        source.write_text("[section]\nb = 2\nc = 3")
        target.write_text("[section]\na = 1\n[other]\nx = 10")

        result = merge_toml(source, target)

        assert result == {"section": {"a": 1, "b": 2, "c": 3}, "other": {"x": 10}}

    def test_merge_toml_arrays(self, tmp_path):
        """Test TOML array merging."""
        source = tmp_path / "source.toml"
        target = tmp_path / "target.toml"

        source.write_text("items = [3, 4]")
        target.write_text("items = [1, 2]")

        result = merge_toml(source, target)

        assert result["items"] == [1, 2, 3, 4]

    def test_merge_toml_invalid_syntax(self, tmp_path):
        """Test error handling for invalid TOML."""
        source = tmp_path / "source.toml"
        target = tmp_path / "target.toml"

        source.write_text("[unclosed\nkey = value")
        target.write_text("key = 'value'")

        with pytest.raises(tomllib.TOMLDecodeError):
            merge_toml(source, target)


class TestMergeGitignore:
    """Test gitignore-style file merging."""

    def test_merge_gitignore_deduplicates(self, tmp_path):
        """Test gitignore merge deduplicates patterns."""
        source = tmp_path / ".gitignore"
        target = tmp_path / "target"

        source.write_text("*.log\n*.tmp\n.venv/\n")
        target.write_text("*.pyc\n*.log\n__pycache__/\n")

        result = merge_gitignore(source, target)

        assert "*.log" in result
        assert result.count("*.log") == 1  # Deduplicated
        assert "*.tmp" in result
        assert "*.pyc" in result

    def test_merge_gitignore_preserves_order(self, tmp_path):
        """Test gitignore merge preserves target order."""
        source = tmp_path / "source"
        target = tmp_path / "target"

        source.write_text("new1\nnew2\n")
        target.write_text("old1\nold2\n")

        result = merge_gitignore(source, target)

        assert result[0] == "old1"
        assert result[1] == "old2"
        assert "new1" in result[2:]
        assert "new2" in result[2:]

    def test_merge_gitignore_target_missing(self, tmp_path):
        """Test gitignore merge when target doesn't exist."""
        source = tmp_path / "source"
        target = tmp_path / "target"

        source.write_text("*.log\n*.tmp\n")

        result = merge_gitignore(source, target)

        assert result == ["*.log", "*.tmp"]


class TestMergeFilesHighLevel:
    """Test high-level merge_files() function."""

    def test_merge_files_json_auto(self, tmp_path):
        """Test auto-detect JSON merge."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text('{"new": "value"}')
        target.write_text('{"old": "value"}')

        merge_files(source, target)

        result = json.loads(target.read_text())
        assert result == {"old": "value", "new": "value"}

    def test_merge_files_yaml_auto(self, tmp_path):
        """Test auto-detect YAML merge."""
        source = tmp_path / "source.yaml"
        target = tmp_path / "target.yaml"

        source.write_text("new: value")
        target.write_text("old: value")

        merge_files(source, target)

        result = yaml.safe_load(target.read_text())
        assert result == {"old": "value", "new": "value"}

    def test_merge_files_toml_auto(self, tmp_path):
        """Test auto-detect TOML merge."""
        source = tmp_path / "source.toml"
        target = tmp_path / "target.toml"

        source.write_text("new = 'value'")
        target.write_text("old = 'value'")

        merge_files(source, target)

        import tomllib

        with open(target, "rb") as f:
            result = tomllib.load(f)

        assert result == {"old": "value", "new": "value"}

    def test_merge_files_gitignore_auto(self, tmp_path):
        """Test auto-detect gitignore merge."""
        source = tmp_path / "source"
        target = tmp_path / ".gitignore"

        source.write_text("*.new")
        target.write_text("*.old")

        merge_files(source, target)

        result = target.read_text().splitlines()
        assert "*.old" in result
        assert "*.new" in result

    def test_merge_files_dry_run(self, tmp_path):
        """Test dry-run returns content without writing."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text('{"new": "value"}')
        target.write_text('{"old": "value"}')

        content = merge_files(source, target, dry_run=True)

        # Target should not be modified
        assert json.loads(target.read_text()) == {"old": "value"}

        # Content should be merged
        result = json.loads(content)
        assert result == {"old": "value", "new": "value"}

    def test_merge_files_batch(self, tmp_path):
        """Test batch merge multiple sources."""
        base = tmp_path / "base.yaml"
        env = tmp_path / "env.yaml"
        local = tmp_path / "local.yaml"
        target = tmp_path / "merged.yaml"

        base.write_text("a: 1\nb: 2")
        env.write_text("b: 20\nc: 3")
        local.write_text("c: 30\nd: 4")

        merge_files([base, env, local], target)

        result = yaml.safe_load(target.read_text())
        assert result == {"a": 1, "b": 20, "c": 30, "d": 4}

    @pytest.mark.parametrize("existing", [True, False], ids=["target-exists", "no-target"])
    def test_a_batch_dry_run_returns_the_merge_and_writes_nothing(self, tmp_path, existing):
        base, env, target = tmp_path / "base.yaml", tmp_path / "env.yaml", tmp_path / "merged.yaml"
        base.write_text("a: 1\nb: 2")
        env.write_text("b: 20")
        if existing:
            target.write_text("z: 0")

        content = merge_files([base, env], target, dry_run=True)

        want = {"a": 1, "b": 20, **({"z": 0} if existing else {})}
        assert yaml.safe_load(content) == want
        assert target.read_text() == "z: 0" if existing else not target.exists()
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            ["base.yaml", "env.yaml", *(["merged.yaml"] if existing else [])]
        )

    def test_a_batch_that_fails_partway_leaves_the_target_untouched(self, tmp_path):
        good, broken, target = tmp_path / "good.yaml", tmp_path / "broken.yaml", tmp_path / "merged.yaml"
        good.write_text("a: 1")
        broken.write_text("{{{{ not yaml")
        target.write_text("z: 0")

        with pytest.raises(ValueError, match="^" + re.escape(f"Invalid YAML in {broken}")):
            merge_files([good, broken], target)

        assert target.read_text() == "z: 0"

    def test_merge_files_source_missing(self, tmp_path):
        """Test error when source file doesn't exist."""
        source = tmp_path / "missing.json"
        target = tmp_path / "target.json"

        with pytest.raises(FileNotFoundError):
            merge_files(source, target)

    def test_merge_files_invalid_strategy(self, tmp_path):
        """Test error for invalid merge strategy."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text("{}")
        target.write_text("{}")

        with pytest.raises(ValueError, match="Unknown strategy"):
            merge_files(source, target, strategy="invalid")  # type: ignore

    def test_merge_files_creates_parent_dirs(self, tmp_path):
        """Test merge creates parent directories if needed."""
        source = tmp_path / "source.json"
        target = tmp_path / "subdir" / "nested" / "target.json"

        source.write_text('{"key": "value"}')

        merge_files(source, target)

        assert target.exists()
        assert target.parent.exists()


class TestErrorHandling:
    """Test error handling for invalid data and I/O errors."""

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    @pytest.mark.parametrize("side", ["source", "target"])
    def test_a_file_we_may_not_read_is_named(self, tmp_path, side):
        files = {name: tmp_path / f"{name}.json" for name in ("source", "target")}
        for path in files.values():
            path.write_text("{}", encoding="utf-8")
        files[side].chmod(0o000)

        with pytest.raises(PermissionError, match=re.escape(f"Cannot read {side} file {files[side]}")):
            merge_files(files["source"], files["target"])

    @pytest.mark.parametrize("side", ["source", "target"])
    @pytest.mark.parametrize("kind", ["json", "yaml", "toml"])
    def test_a_file_that_is_not_utf_8_is_named(self, tmp_path, side, kind):
        files = {name: tmp_path / f"{name}.{kind}" for name in ("source", "target")}
        for path in files.values():
            path.write_text({"json": "{}", "yaml": "a: 1", "toml": "a = 1"}[kind], encoding="utf-8")
        files[side].write_bytes(b"\xff")

        with pytest.raises(UnicodeDecodeError, match=re.escape(f"Encoding error in {files[side]}")):
            merge_files(files["source"], files["target"])

    @pytest.mark.skipif(os.geteuid() == 0, reason="root writes to any directory")
    def test_permission_error_on_target_write(self, tmp_path):
        """Test PermissionError when cannot write to target."""
        source = tmp_path / "source.json"
        target_dir = tmp_path / "readonly"
        target = target_dir / "target.json"

        source.write_text('{"key": "value"}')
        target_dir.mkdir()

        # Make directory read-only
        target_dir.chmod(0o555)

        try:
            with pytest.raises((PermissionError, OSError), match="Cannot write to|Cannot create"):
                merge_files(source, target)
        finally:
            # Restore permissions for cleanup
            target_dir.chmod(0o755)

    def test_deep_merge_on_unsupported_type(self, tmp_path):
        """Test error for deep merge on unsupported file type."""
        source = tmp_path / "source.txt"
        target = tmp_path / "target.txt"

        source.write_text("content")
        target.write_text("content")

        with pytest.raises(ValueError, match="Deep merge not supported"):
            merge_files(source, target, strategy="deep")


class TestMergeStrategies:
    """Test different merge strategies."""

    def test_strategy_deep_json(self, tmp_path):
        """Test explicit deep strategy on JSON."""
        source = tmp_path / "source.json"
        target = tmp_path / "target.json"

        source.write_text('{"a": {"b": 2}}')
        target.write_text('{"a": {"x": 1}}')

        merge_files(source, target, strategy="deep")

        result = json.loads(target.read_text())
        assert result == {"a": {"x": 1, "b": 2}}

    def test_strategy_append_gitignore(self, tmp_path):
        """Test explicit append strategy."""
        source = tmp_path / "source"
        target = tmp_path / "target"

        source.write_text("*.new")
        target.write_text("*.old")

        merge_files(source, target, strategy="append")

        lines = target.read_text().splitlines()
        assert "*.old" in lines
        assert "*.new" in lines

    def test_strategy_overwrite(self, tmp_path):
        """Test overwrite strategy (no merge)."""
        source = tmp_path / "source.txt"
        target = tmp_path / "target.txt"

        source.write_text("new content")
        target.write_text("old content")

        merge_files(source, target, strategy="overwrite")

        assert target.read_text() == "new content"


def _token(text):
    """Parse a Dynaconf ``@`` token the way the env layer does."""
    return parse_conf_data(text, tomlfy=True, box_settings={})


@pytest.mark.parametrize(
    ("base", "top", "expected"),
    [
        pytest.param([1, 2], [3], [3], id="list-replaces-list"),
        pytest.param([1, 2], [], [], id="empty-list-replaces"),
        pytest.param({"a": [1], "b": 1}, {"a": [2]}, {"a": [2], "b": 1}, id="nested-list-replaces"),
        pytest.param({"a": {"x": 1, "y": 2}}, {"a": {"y": 3}}, {"a": {"x": 1, "y": 3}}, id="mapping-merges"),
        pytest.param({"Host": "a", "port": 1}, {"HOST": "b"}, {"Host": "b", "port": 1}, id="names-match-ascii-case"),
        pytest.param({"\u01c4": 1}, {"\u01c5": 2}, {"\u01c4": 1, "\u01c5": 2}, id="non-ascii-case-stays-apart"),
        pytest.param({"k": 1}, {"\u212a": 2}, {"k": 1, "\u212a": 2}, id="kelvin-sign-is-not-k"),
        pytest.param({"Stra\u00dfe": 1}, {"STRA\u00dfE": 2}, {"Stra\u00dfe": 2}, id="ascii-case-around-non-ascii"),
        pytest.param({"a": 1}, {"a": {"b": 2}}, {"a": {"b": 2}}, id="mapping-replaces-scalar"),
        pytest.param({"a": {"b": 2}}, {"a": 1}, {"a": 1}, id="scalar-replaces-mapping"),
        pytest.param({"a": {"b": 2}}, {"a": None}, {"a": None}, id="none-replaces"),
        pytest.param(None, {"a": 1}, {"a": 1}, id="nothing-beneath"),
        pytest.param({1: "x"}, {1: "y", 2: "z"}, {1: "y", 2: "z"}, id="non-text-names"),
        pytest.param({"a": [1, 2]}, {"a": _token("@merge [3]")}, {"a": [1, 2, 3]}, id="merge-token-appends"),
        pytest.param({"a": 1, "b": 2}, {"a": _token("@del")}, {"b": 2}, id="del-token-removes"),
        pytest.param({"a": [1, 3]}, {"a": _token("@insert 1 2")}, {"a": [1, 2, 3]}, id="insert-token"),
        pytest.param({"a": {"b": 1}}, {"c": {"d": _token("@del")}}, {"a": {"b": 1}, "c": {}}, id="del-beneath-nothing"),
        pytest.param({"a": [1, 2]}, {"a": ["dynaconf_merge", 3]}, {"a": [1, 2, 3]}, id="merge-mark-appends"),
        pytest.param([1, 2], ["dynaconf_merge_unique", 2, 3], [1, 2, 3], id="merge-unique-mark-skips-held-items"),
        pytest.param([1, 1], ["dynaconf_merge_unique", 2], [1, 2], id="merge-unique-mark-collapses-beneath"),
        pytest.param(None, ["dynaconf_merge", 3], [3], id="merge-mark-over-nothing"),
        pytest.param("x", ["dynaconf_merge", 3], [3], id="merge-mark-over-scalar"),
        pytest.param([1], ["a", "dynaconf_merge"], [1, "a"], id="merge-mark-anywhere-in-the-list"),
        pytest.param(
            {"a": {"x": 1}},
            {"a": {"dynaconf_merge": True, "y": 2}},
            {"a": {"x": 1, "y": 2}},
            id="mapping-mark-true-merges",
        ),
        pytest.param(
            {"a": {"x": 1}}, {"a": {"dynaconf_merge": False, "y": 2}}, {"a": {"y": 2}}, id="mapping-mark-false-replaces"
        ),
        pytest.param({"a": [1]}, {"a": {"dynaconf_merge": [2]}}, {"a": [1, 2]}, id="mapping-mark-holding-a-list"),
        pytest.param(
            {"a": {"x": 1}},
            {"a": {"dynaconf_merge": {"y": 2}}},
            {"a": {"x": 1, "y": 2}},
            id="mapping-mark-holding-a-mapping",
        ),
        pytest.param({"a": [{"x": 1}]}, {"a": [{"y": 2}]}, {"a": [{"y": 2}]}, id="unmarked-list-of-mappings-replaces"),
    ],
)
def test_overlay(base, top, expected):
    """A mapping merges, anything else replaces, and neither input changes."""
    base_before = copy.deepcopy(base)

    assert overlay(base, top) == expected
    assert base == base_before


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        pytest.param(
            "a.yaml", "flag: yes\nn: 0123\nlst: [1, 2]\n", {"flag": "yes", "n": 123, "lst": [1, 2]}, id="yaml"
        ),
        pytest.param("a.yml", "", {}, id="empty-yaml"),
        pytest.param("a.toml", 'lst = [1]\n[db]\nhost = "h"\n', {"lst": [1], "db": {"host": "h"}}, id="toml"),
        pytest.param("a.json", '{"lst": [1]}', {"lst": [1]}, id="json"),
        pytest.param("a.conf", "a: 1\n", {"a": 1}, id="other-name-is-yaml"),
    ],
)
def test_read_file(tmp_path, name, text, expected):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")

    assert read_file(str(path)) == expected


@pytest.mark.parametrize(
    ("name", "text", "error"),
    [
        pytest.param("a.yaml", "- 1\n- 2\n", "holds a list, not a mapping", id="yaml-list"),
        pytest.param("a.yaml", "a: 1\na: 2\n", "does not parse", id="yaml-duplicate-key"),
        pytest.param("a.yaml", "a: 1\n---\nb: 2\n", "does not parse", id="yaml-two-documents"),
        pytest.param("a.toml", "a = \n", "does not parse", id="bad-toml"),
        pytest.param("a.json", "[1]", "holds a list, not a mapping", id="json-list"),
        pytest.param("a.json", "{", "does not parse", id="bad-json"),
    ],
)
def test_read_file_refuses(tmp_path, name, text, error):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match=error):
        read_file(str(path))


@pytest.mark.parametrize(
    "text",
    [
        "password: 'Zq9xSECRETv7\n",
        "password: Zq9xSECRETv7: x\n",
        "k: [Zq9xSECRETv7\n",
        "password: !Zq9xSECRETv7\n",
        "password: !!Zq9xSECRETv7 x\n",
        "password: *Zq9xSECRETv7\n",
        "password: Zq9xSECRETv7\npassword: Zq9xSECRETv7\n",
        'password: |\n  a "\n  Zq9xSECRETv7\npassword: b\n',
    ],
)
def test_a_yaml_error_does_not_quote_a_value(tmp_path, text):
    path = tmp_path / "a.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="(?s)does not parse.*line") as caught:
        read_file(str(path))
    assert "Zq9xSECRETv7" not in "".join(traceback.format_exception(caught.value))
    assert "Zq9xSECRETv7" not in repr(caught.value.__cause__)

    try:
        safe_load(text)
    except yaml.YAMLError as error:
        assert "Zq9xSECRETv7" not in f"{error} {error!r}"


def _chain(error: BaseException | None) -> str:
    """Every error ``error`` came from, as a log of the whole chain shows them."""
    seen = []
    while error is not None:
        seen.append(f"{error} {error!r}")
        error = error.__cause__ or error.__context__
    return " ".join(seen).lower()


@pytest.mark.parametrize("directive", ["", "%YAML 1.1\n---\n"])
@pytest.mark.parametrize(
    ("value", "tag"),
    [
        ("!!bool hunt2", "bool"),
        ("!!int hunt2", "int"),
        ("!!int '1:hunt2'", "int"),
        ("!!int ''", "int"),
        ("!!float hunt2", "float"),
        ("!!float ''", "float"),
        ("!!timestamp hunt2", "timestamp"),
        ("!!timestamp {=: hunt2}", "timestamp"),
        ("2026-13-45", "timestamp"),
    ],
)
def test_a_value_its_tag_cannot_read_is_named_by_line_and_column(tmp_path, directive, value, tag):
    """PyYAML and ruamel raise seven kinds of error between them, and some repeat the value."""
    path = tmp_path / "a.yaml"
    path.write_text(f"{directive}ok: 1\nbad: {value}\n", encoding="utf-8")
    line = 2 + directive.count("\n")
    place = rf"(?s){tag}.*line {line}, column 6\b"

    with pytest.raises(ValueError, match=place) as caught:
        read_file(str(path))
    assert str(path) in str(caught.value)
    assert "hunt2" not in _chain(caught.value)
    for stream in (path.read_text(encoding="utf-8"), path.read_bytes()):
        with pytest.raises(yaml.YAMLError, match=place) as raised:
            safe_load(stream)
        assert "hunt2" not in _chain(raised.value)


def test_a_list_under_a_scalars_tag_keeps_the_parsers_own_error(tmp_path):
    path = tmp_path / "a.yaml"
    path.write_text("a: !!int [1]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected a scalar node, but found sequence"):
        read_file(str(path))
    with pytest.raises(yaml.YAMLError, match="expected a scalar node, but found sequence"):
        safe_load("a: !!int [1]")


@pytest.mark.parametrize("value", ["!!omap [{k: 1}, {k: 2}]", "0001-01-01T00:00:00+01:00"])
def test_a_value_only_ruamel_rejects_names_the_file(tmp_path, value):
    path = tmp_path / "a.yaml"
    path.write_text(f"a: {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="a.yaml does not parse"):
        read_file(str(path))


def test_read_file_parses_the_same_yaml_once(tmp_path, monkeypatch):
    """Each caller gets a copy of its own, and a changed file is parsed again."""
    parsed = []
    parse = file_layer.parse_yaml
    monkeypatch.setattr(file_layer, "parse_yaml", lambda text: parsed.append(1) or parse(text))
    path = tmp_path / "once.yaml"
    path.write_text("once: {hosts: [a]}\n", encoding="utf-8")

    first = read_file(str(path))
    first["once"]["hosts"].append("b")

    assert read_file(str(path)) == {"once": {"hosts": ["a"]}}
    assert len(parsed) == 1

    path.write_text("once: {hosts: [c]}\n", encoding="utf-8")
    assert read_file(str(path)) == {"once": {"hosts": ["c"]}}


@pytest.mark.parametrize("sources", ["one", "list"])
@pytest.mark.parametrize(
    ("name", "target", "source", "merged"),
    [
        pytest.param(
            ".env",
            '# database\nDB_PASSWORD=made-up\n\nexport LOG_LEVEL=info # tune\nMULTI="a\nb"\n',
            'LOG_LEVEL=debug\nNEW="x y"\n# not carried\n',
            '# database\nDB_PASSWORD=made-up\n\nLOG_LEVEL=debug\nMULTI="a\nb"\nNEW="x y"\n',
            id="env",
        ),
        pytest.param(".env", "A=1", "B=2", "A=1\nB=2\n", id="env without a last newline"),
        pytest.param(".env.local", "A=1\nB=2\n", "B=3\n", "A=1\nB=3\n", id="env with a suffix"),
        pytest.param(".env", "", "B=2\n", "B=2\n", id="empty env"),
        pytest.param(
            "app.ini",
            "; top\n[a]\nKeep = 1\nchange: 2\n  and more\n\n# about b\n[b]\ny=2\n",
            "[a]\nCHANGE = 3\nadded = 4\n[c]\nz=5\n",
            "; top\n[a]\nKeep = 1\nCHANGE = 3\nadded = 4\n\n# about b\n[b]\ny=2\n[c]\nz=5\n",
            id="ini",
        ),
        pytest.param("flat.cfg", "x=1\n", "y=2\n", "x=1\ny=2\n", id="cfg with no section"),
        pytest.param(
            "app.ini",
            "[a]\nx = 1\n[b] ; note\nx = 2\n",
            "[b]\nx = 3\n",
            "[a]\nx = 1\n[b] ; note\nx = 3\n",
            id="ini section with a trailing comment",
        ),
        pytest.param(
            "app.ini",
            "[a]\nlist = one\n\n  [two]\n  three\nx = 1\n",
            "[a]\nlist = four\n",
            "[a]\nlist = four\nx = 1\n",
            id="ini value across a blank line",
        ),
    ],
)
def test_a_key_value_file_is_merged_by_key(tmp_path, sources, name, target, source, merged):
    """The other keys of a ``.env`` may be its only copy of a password."""
    into, other = tmp_path / name, tmp_path / f"new-{name.lstrip('.')}.{name.rpartition('.')[2]}"
    into.write_text(target, encoding="utf-8")
    other.write_text(source, encoding="utf-8")

    merge_files([other] if sources == "list" else other, into)

    assert into.read_text(encoding="utf-8") == merged


def test_a_source_that_is_no_env_file_leaves_the_env_target_alone(tmp_path):
    target, source = tmp_path / ".env", tmp_path / "other.yaml"
    target.write_text("KEEP=1\n", encoding="utf-8")
    source.write_text("a: 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="line 1"):
        merge_files(source, target)

    assert target.read_text(encoding="utf-8") == "KEEP=1\n"


@pytest.mark.parametrize(
    ("name", "existing", "source_name", "source", "parse"),
    [
        ("c.json", '{"a": 1}', "o.yaml", "b: 2\n", json.loads),
        ("c.json", '{"a": 1}', "o.toml", "b = 2\n", json.loads),
        ("c.yaml", "a: 1\n", "o.json", '{"b": 2}', yaml.safe_load),
        ("c.toml", "a = 1\n", "o.yaml", "b: 2\n", tomllib.loads),
    ],
)
def test_a_merge_is_written_in_the_targets_format(tmp_path, name, existing, source_name, source, parse):
    target, other = tmp_path / name, tmp_path / source_name
    target.write_text(existing, encoding="utf-8")
    other.write_text(source, encoding="utf-8")

    merge_files(other, target)

    assert parse(target.read_text(encoding="utf-8")) == {"a": 1, "b": 2}


@pytest.mark.parametrize("empty", ["", "# only a comment\n"])
def test_an_empty_yaml_target_merges(tmp_path, empty):
    target, source = tmp_path / "t.yaml", tmp_path / "s.yaml"
    target.write_text(empty, encoding="utf-8")
    source.write_text("a: 1\n", encoding="utf-8")

    merge_files(source, target)

    assert yaml.safe_load(target.read_text(encoding="utf-8")) == {"a": 1}


def test_a_write_that_fails_leaves_the_target_as_it_was(tmp_path):
    """A full disk, stood in for by a file size limit, must not truncate what was there."""
    target, source = tmp_path / "w.json", tmp_path / "u.json"
    target.write_text('{"keep": "me"}', encoding="utf-8")
    source.write_text(json.dumps({"x": "y" * 4096}), encoding="utf-8")
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (64, hard))
    try:
        with pytest.raises(OSError):
            merge_files(source, target)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, handler)

    assert target.read_text(encoding="utf-8") == '{"keep": "me"}'
    assert sorted(path.name for path in tmp_path.iterdir()) == ["u.json", "w.json"]


def test_a_merge_keeps_the_targets_mode_and_symlink(tmp_path):
    real, link, source = tmp_path / "real.env", tmp_path / ".env", tmp_path / "n.env"
    real.write_text("A=1\n", encoding="utf-8")
    real.chmod(0o600)
    link.symlink_to(real)
    source.write_text("B=2\n", encoding="utf-8")

    merge_files(source, link)

    assert link.is_symlink()
    assert stat.S_IMODE(real.stat().st_mode) == 0o600
    assert real.read_text(encoding="utf-8") == "A=1\nB=2\n"


@pytest.mark.parametrize(
    ("target", "source", "expected"),
    [
        ("t: {a: &x [1], b: *x}\n", "t: {a: [2]}\n", {"t": {"a": [1, 2], "b": [1]}}),
        ("t: {a: &x {k: 1}, b: *x}\n", "t: {a: {n: 2}}\n", {"t": {"a": {"k": 1, "n": 2}, "b": {"k": 1}}}),
        ("t: {a: &x !!set {x}, b: *x}\n", "t: {a: !!set {y}}\n", {"t": {"a": {"x", "y"}, "b": {"x"}}}),
        ("a: [1]\n", "a: {b: 1}\n", {"a": {"b": 1}}),
        ("a: {b: 1}\n", "a: [1]\n", {"a": [1]}),
        ("a: !!set {x}\n", "a: [1]\n", {"a": [1]}),
        ("a: {b: 1}\n", "a: null\n", {"a": None}),
        ("a: 1\nb: 2\n", "c: 3\na: 4\n", {"a": 4, "b": 2, "c": 3}),
        ("", "a: 1\n", {"a": 1}),
        ("a: 1\n", "", {"a": 1}),
    ],
    ids=[
        "anchored-list",
        "anchored-mapping",
        "anchored-set",
        "list-to-mapping",
        "mapping-to-list",
        "set-to-list",
        "null",
        "key-order",
        "empty-target",
        "empty-source",
    ],
)
def test_a_yaml_merge_changes_only_the_keys_the_source_sets(tmp_path, target, source, expected):
    ours, theirs = tmp_path / "target.yaml", tmp_path / "source.yaml"
    ours.write_text(target, encoding="utf-8")
    theirs.write_text(source, encoding="utf-8")

    merged = merge_yaml(theirs, ours)

    assert merged == expected
    assert list(merged) == list(expected)


@pytest.mark.parametrize(
    ("ours", "theirs", "expected"),
    [
        ("a: &x [1]\nb: *x\n", "c: 2\n", {"a": [1], "b": [1], "c": 2}),
        ("t: {z: 1}\n", "t: {a: &x [1], b: *x}\n", {"t": {"z": 1, "a": [1], "b": [1]}}),
        ("t: {a: [0], b: [0]}\n", "t: {a: &x [{k: 1}], b: *x}\n", {"t": {"a": [0, {"k": 1}], "b": [0, {"k": 1}]}}),
        ("", "a: &x [1]\nb: *x\n", {"a": [1], "b": [1]}),
    ],
    ids=["target", "nested-source", "joined-lists", "empty-target"],
)
def test_keys_that_shared_an_anchor_are_written_out_apart(tmp_path, ours, theirs, expected):
    target, source = tmp_path / "target.yaml", tmp_path / "source.yaml"
    target.write_text(ours, encoding="utf-8")
    source.write_text(theirs, encoding="utf-8")

    merge_files(source, target)

    text = target.read_text(encoding="utf-8")
    assert yaml.safe_load(text) == expected
    assert "&" not in text


@pytest.mark.parametrize("batch", [False, True], ids=["one-source", "batch"])
@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("other", ["json", "yaml", "toml"])
@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("list.json", "[1]"),
        ("empty-list.json", "[]"),
        ("null.json", "null"),
        ("broken.json", "{broken"),
        ("list.yaml", "- 1\n"),
        ("empty-list.yaml", "[]\n"),
        ("false.yaml", "false\n"),
        ("text.yaml", "words\n"),
        ("broken.yaml", "key: [unclosed"),
        ("bad-tag.yaml", "a: !!bool maybe\n"),
        ("broken.toml", "[unclosed"),
        ("lone-cr.toml", "a = 1\rb = 2"),
    ],
)
def test_a_file_that_is_broken_or_no_mapping_is_an_error_naming_it(tmp_path, name, text, other, side, batch):
    odd, good = tmp_path / name, tmp_path / f"good.{other}"
    odd.write_text(text, encoding="utf-8", newline="")
    good.write_text("a = 1" if other == "toml" else '{"a": 1}', encoding="utf-8")
    source, target = (odd, good) if side == "source" else (good, odd)
    before = target.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match=re.escape(str(odd))):
        merge_files([source] if batch else source, target)

    assert target.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("merge", [merge_json, merge_yaml])
@pytest.mark.parametrize("side", ["source", "target"])
def test_a_direct_merge_rejects_a_file_with_no_mapping_at_the_top(tmp_path, merge, side):
    odd, good = tmp_path / "odd", tmp_path / "good"
    odd.write_text("[]", encoding="utf-8")
    good.write_text('{"a": 1}', encoding="utf-8")

    with pytest.raises(ValueError, match=re.escape(f"{odd} holds a list at its top level")):
        merge(*((odd, good) if side == "source" else (good, odd)))


def test_a_batch_into_a_new_file_with_no_extension_keeps_the_first_format(tmp_path):
    first, second, target = tmp_path / "a.yaml", tmp_path / "b.json", tmp_path / "settings"
    first.write_text("a:\n- 1\n", encoding="utf-8")
    second.write_text('{"a": [2]}', encoding="utf-8")

    merge_files([first, second], target)

    text = target.read_text(encoding="utf-8")
    assert yaml.safe_load(text) == {"a": [1, 2]}
    assert not text.startswith("{")


@pytest.mark.parametrize(
    ("name", "existing", "sources", "strategy", "expected"),
    [
        (".gitignore", None, {".gitignore.tmpl": "*.a\n", "python.ignore": "*.b\n"}, "auto", "*.a\n*.b\n"),
        ("requirements.txt", None, {"base.txt": "a\n", "dev.txt": "b\n"}, "auto", "a\nb\n"),
        (".env", None, {"env.base": "A=1\n", "env.prod": "B=2\n"}, "auto", "A=1\nB=2\n"),
        ("settings", "", {"a.json": '{"a": 1}', "b.json": '{"b": 2}'}, "auto", {"a": 1, "b": 2}),
        ("settings", "", {"a.yaml": "a:\n- 1\n", "b.yaml": "a:\n- 2\n"}, "auto", {"a": [1, 2]}),
        ("settings", "old", {"a.json": '{"a": 1}', "b.json": '{"b": 2}'}, "auto", {"a": 1, "b": 2}),
        ("settings", "", {"a.yaml": "a: 1\n", "b.json": '{"b": 2}'}, "deep", {"a": 1, "b": 2}),
        ("t.yaml", None, {"a.json": '{"a": 1}', "b.json": '{"b": 2}'}, "auto", "a: 1\nb: 2\n"),
    ],
    ids=["gitignore", "requirements", "env", "empty", "empty-list", "other-text", "deep-mixed", "json-into-yaml"],
)
def test_a_batch_keeps_every_source(tmp_path, name, existing, sources, strategy, expected):
    target = tmp_path / name
    if existing is not None:
        target.write_text(existing, encoding="utf-8")
    for source, text in sources.items():
        (tmp_path / source).write_text(text, encoding="utf-8")

    merge_files([tmp_path / source for source in sources], target, strategy=strategy)

    merged = target.read_text(encoding="utf-8")
    assert (merged if isinstance(expected, str) else yaml.safe_load(merged)) == expected


def test_a_batch_error_names_the_target_and_not_the_scratch_copy(tmp_path):
    first, second, target = tmp_path / "a.json", tmp_path / "b.yaml", tmp_path / "t.toml"
    first.write_text('{"a": 1}', encoding="utf-8")
    second.write_text("b: 2\n", encoding="utf-8")

    with pytest.raises(ValueError, match="^" + re.escape(f"Invalid TOML in {target}: ")):
        merge_files([first, second], target)

    assert not target.exists()


@pytest.mark.parametrize(("dry_run", "returned"), [(True, "a: 1\n"), (False, None)])
def test_a_batch_of_no_sources_leaves_the_target_as_it_was(tmp_path, dry_run, returned):
    target = tmp_path / "target.yaml"
    assert merge_files([], target, dry_run=dry_run) is None
    assert not target.exists()

    target.write_text("a: 1\n", encoding="utf-8")
    before = target.stat()

    assert merge_files([], target, dry_run=dry_run) == returned
    assert (target.stat().st_ino, target.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to any directory")
def test_a_writable_target_in_a_read_only_directory_is_still_merged(tmp_path):
    held, source = tmp_path / "held", tmp_path / "n.env"
    held.mkdir()
    target = held / ".env"
    target.write_text("A=1\n", encoding="utf-8")
    source.write_text("B=2\n", encoding="utf-8")
    held.chmod(0o555)
    try:
        merge_files(source, target)
    finally:
        held.chmod(0o755)

    assert target.read_text(encoding="utf-8") == "A=1\nB=2\n"


@pytest.mark.parametrize(("code", "merged"), [(errno.EBUSY, True), (errno.EIO, False)])
def test_a_target_the_kernel_will_not_replace_is_written_in_place(tmp_path, monkeypatch, code, merged):
    """Renaming over a mount point answers EBUSY, and making one here needs root."""
    target, source = tmp_path / ".env", tmp_path / "n.env"
    target.write_text("A=1\n", encoding="utf-8")
    source.write_text("B=2\n", encoding="utf-8")

    def refuse(*_paths: object) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "replace", refuse)
    if merged:
        merge_files(source, target)
    else:
        with pytest.raises(OSError):
            merge_files(source, target)

    assert target.read_text(encoding="utf-8") == ("A=1\nB=2\n" if merged else "A=1\n")
    assert sorted(path.name for path in tmp_path.iterdir()) == [".env", "n.env"]
