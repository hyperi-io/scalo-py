# Project:   scalo
# File:      tests/unit/test_yaml_loader.py
# Purpose:   scalo's YAML readers parse with libyaml and build the documents the pure-Python loader builds
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The safe loader every scalo reader goes through, against PyYAML's pure-Python one.

libyaml is only worth taking if nothing a reader gets back changes, so each case parses
the same text both ways and compares the documents.
"""

import importlib
import textwrap
from pathlib import Path

import pytest
import yaml
from common import hostile
from yaml.constructor import ConstructorError

import scalo._yaml as scalo_yaml
from scalo._yaml import safe_load
from scalo.config import DirectoryConfigStore

TESTS = Path(__file__).resolve().parents[1]

# Each YAML 1.1 shape a config or schema file carries, as PyYAML's safe loader reads it.
SHAPES = {
    "scalars": """
        int: 42
        octal: 0o17
        legacy_octal: 017
        hex: 0x1F
        float: 3.14
        exponent: 1e3
        infinity: .inf
        not_a_number: .nan
        booleans: [true, False, yes, No, on, OFF]
        nulls: [null, ~, ]
        date: 2026-10-22
        timestamp: 2026-10-22T11:04:25.283394Z
        version_string: "1.0"
        bare_version: 1.0.0
        """,
    "strings": """
        plain: hello world
        single: 'it''s quoted'
        double: "tab\\tand unicode \\u00e9 and emoji \\U0001F600"
        literal: |
          line one
            indented
          line three
        folded: >-
          folded onto
          one line
        colon_in_value: "http://example.com:8080/path"
        non_ascii: Zürich, 東京
        """,
    "structure": """
        defaults: &defaults
          retries: 3
          timeout: 30
        service:
          <<: *defaults
          timeout: 60
        alias_list: [*defaults, *defaults]
        nested:
          - name: a
            tags: [x, y]
          - name: b
            tags: {}
        empty_map: {}
        empty_list: []
        set_like: !!set {a: null, b: null}
        binary: !!binary aGVsbG8=
        """,
    "empty": "",
    "only_comment": "# nothing here\n",
    "top_level_list": "- a\n- b\n",
    "explicit_document": "---\nkey: value\n...\n",
}


def _both(text: str) -> tuple[object, object]:
    return safe_load(text), yaml.load(text, Loader=yaml.SafeLoader)


def _nan_safe(value: object) -> object:
    """``value`` with NaN replaced by a marker, since NaN never equals itself."""
    if isinstance(value, float) and value != value:
        return "<nan>"
    if isinstance(value, dict):
        return {k: _nan_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_nan_safe(v) for v in value]
    return value


_TOO_MANY = "expand past 1000000 nodes"


def _merges(*lines: str) -> bytes:
    """A 1,000-key block named ``a``, then ``lines``."""
    block = ", ".join(f"k{n}: v" for n in range(1000))
    return "\n".join([f"a: &a {{{block}}}", *lines, ""]).encode()


class TestLoader:
    def test_the_installed_pyyaml_parses_through_libyaml(self):
        # Without libyaml every reader falls back to the pure-Python loader, about nine times slower.
        assert yaml.__with_libyaml__
        assert issubclass(scalo_yaml.SafeLoader, yaml.CSafeLoader)

    @pytest.mark.parametrize("shape", sorted(SHAPES))
    def test_each_shape_reads_as_the_pure_python_loader_reads_it(self, shape):
        fast, pure = _both(textwrap.dedent(SHAPES[shape]))
        assert _nan_safe(fast) == _nan_safe(pure)

    def test_every_yaml_fixture_reads_as_the_pure_python_loader_reads_it(self):
        fixtures = sorted([*TESTS.rglob("*.yaml"), *TESTS.rglob("*.yml")])
        assert fixtures, "no YAML fixture to compare"
        for path in fixtures:
            fast, pure = _both(path.read_text(encoding="utf-8"))
            assert _nan_safe(fast) == _nan_safe(pure), path

    def test_a_file_object_reads_like_its_text(self, tmp_path):
        path = tmp_path / "doc.yaml"
        path.write_text(textwrap.dedent(SHAPES["structure"]), encoding="utf-8")
        with path.open(encoding="utf-8") as stream:
            assert safe_load(stream) == safe_load(path.read_text(encoding="utf-8"))

    @pytest.mark.parametrize("broken", ["a: [unclosed\n", "key: value\n  bad: indent\n", "\tkey: tab\n"])
    def test_broken_yaml_raises_a_yaml_error_both_ways(self, broken):
        with pytest.raises(yaml.YAMLError):
            safe_load(broken)
        with pytest.raises(yaml.YAMLError):
            yaml.load(broken, Loader=yaml.SafeLoader)

    @pytest.mark.parametrize(
        ("text", "refused"),
        [
            pytest.param(hostile.yaml_alias_bomb(4), None, id="bomb-4-levels"),
            pytest.param(hostile.yaml_alias_bomb(5), "expand past 1000000 nodes", id="bomb-5-levels"),
            pytest.param(hostile.yaml_alias_bomb(9), "expand past 1000000 nodes", id="bomb-9-levels"),
            pytest.param(b"a: &a [*a]\n", "recursive alias", id="recursive-list"),
            pytest.param(b"a: &a {b: *a}\n", "recursive alias", id="recursive-map"),
            pytest.param(b"a: &a !!pairs [{k: *a}]\n", "recursive alias", id="recursive-pairs"),
            pytest.param(b"a: &a {<<: {k: v}}\nb: !!pairs [*a]\n", None, id="a-merged-block-as-a-pair"),
            pytest.param(b"base: &b {k: v}\nx: {<<: *b}\ny: *b\n", None, id="merge-key"),
            pytest.param(_merges("b: {<<: [" + "*a, " * 998 + "]}"), None, id="merges-998-times"),
            pytest.param(_merges("b: {<<: [" + "*a, " * 1000 + "]}"), _TOO_MANY, id="merges-1000-times-in-a-list"),
            pytest.param(_merges(*(f"b{n}: {{<<: *a}}" for n in range(1000))), _TOO_MANY, id="merges-in-1000-blocks"),
            pytest.param(
                _merges("b: &b {<<: *a}", *(f"b{n}: {{<<: *b}}" for n in range(997))),
                None,
                id="nested-merges-in-997-blocks",
            ),
            pytest.param(
                _merges("b: {<<: &s [" + "{}, " * 1001 + "]}", *(f"b{n}: {{<<: *s}}" for n in range(1000))),
                _TOO_MANY,
                id="merges-of-empty-blocks",
            ),
        ],
    )
    def test_alias_replay_is_bounded(self, text, refused):
        for stream in (text, text.decode("utf-8")):
            if refused is None:
                assert safe_load(stream) == yaml.load(stream, Loader=yaml.SafeLoader)
            else:
                with pytest.raises(yaml.YAMLError, match=refused):
                    safe_load(stream)

    @pytest.mark.parametrize(
        ("block", "expected"),
        [
            pytest.param("<<: *a\n  k: 9", {"k": 9, "x": 1}, id="own-key-over-merged"),
            pytest.param("<<: *b", {"k": 2, "x": 1}, id="nested-merge"),
            pytest.param("<<: [*a, *c]", {"k": 1, "x": 1, "y": 3}, id="first-in-a-list"),
            pytest.param("<<: [*b, *a]", {"k": 2, "x": 1}, id="nested-merge-first-in-a-list"),
            pytest.param("<<: [*a, *b]", {"k": 1, "x": 1}, id="nested-merge-last-in-a-list"),
            pytest.param("<<: *a\n  <<: *c", {"k": 3, "x": 1, "y": 3}, id="two-merge-keys"),
            pytest.param("<<: *read\n  k: 9", {"k": 9}, id="itself"),
            pytest.param("k: 9\n  <<: *a", {"k": 9, "x": 1}, id="own-key-before-the-merge"),
        ],
    )
    def test_a_merge_keeps_the_nearest_value(self, block, expected):
        # PyYAML 6.0.4 gets the nested merges wrong, and 6.0.5 the one last in a list.
        text = f"a: &a {{k: 1, x: 1}}\nb: &b\n  <<: *a\n  k: 2\nc: &c {{k: 3, y: 3}}\nread: &read\n  {block}\n"
        assert safe_load(text)["read"] == expected

    def test_a_merged_key_keeps_its_first_place_and_form(self):
        # As PyYAML 6.0.3 builds it: a reader that takes the first entry, or writes JSON, sees the order and the key.
        text = "a: &a {1: first, x: 1}\nb: &b\n  <<: *a\n  true: second\n  y: 2\nread: {<<: [*a, *b]}\n"
        assert repr(safe_load(text)["read"]) == "{1: 'first', 'x': 1, 'y': 2}"

    @pytest.mark.parametrize("value", ["text", "[*a, text]", "[[*a]]"])
    def test_a_merge_of_something_other_than_mappings_is_an_error(self, value):
        with pytest.raises(ConstructorError, match="a mapping or a list of mappings"):
            safe_load(f"a: &a {{k: 1}}\nb: {{<<: {value}}}\n")

    def test_a_file_object_gets_the_alias_bound(self, tmp_path):
        path = tmp_path / "bomb.yaml"
        path.write_bytes(hostile.yaml_alias_bomb(9))
        with path.open("rb") as stream, pytest.raises(yaml.YAMLError, match="expand past"):
            safe_load(stream)

    def test_a_python_tag_is_refused_as_the_safe_loader_refuses_it(self):
        with pytest.raises(ConstructorError):
            safe_load("!!python/object/apply:os.system ['true']")


class TestFallback:
    def test_a_pyyaml_without_libyaml_reads_with_the_pure_python_loader(self, monkeypatch):
        monkeypatch.delattr(yaml, "CSafeLoader")
        try:
            reloaded = importlib.reload(scalo_yaml)
            assert not issubclass(reloaded.SafeLoader, yaml.cyaml.CParser)
            text = "a: &a {k: [1, 2]}\nb: &b {<<: *a, k: 2}\nc: {<<: [*a, *b]}\n"
            assert reloaded.safe_load(text)["c"] == {"k": [1, 2]}
            for stream in ("{k: !!bool maybe, password: hidden}", b"{k: !!bool maybe, password: hidden}"):
                with pytest.raises(ConstructorError, match="as bool") as caught:
                    reloaded.safe_load(stream)
                assert "hidden" not in str(caught.value)
        finally:
            monkeypatch.undo()
            importlib.reload(scalo_yaml)
        assert issubclass(scalo_yaml.SafeLoader, yaml.CSafeLoader)


class TestDirectoryStore:
    @pytest.mark.parametrize(
        "bad",
        [
            pytest.param(hostile.yaml_alias_bomb(9), id="alias-bomb"),
            pytest.param(b"enabled: !!bool maybe\n", id="bool"),
            pytest.param(b"limit: !!int ''\n", id="int"),
            pytest.param(b"ratio: !!float " + b"1:" * 174 + b"1.0\n", id="float"),
            pytest.param(b"since: !!timestamp soon\n", id="timestamp"),
        ],
    )
    def test_a_bad_table_is_skipped_and_the_rest_read(self, tmp_path, bad):
        """At the start and at a refresh, and nothing is written over it."""
        (tmp_path / "bad.yaml").write_bytes(bad)
        good = tmp_path / "good.yaml"
        good.write_text("k: v\n", encoding="utf-8")
        store = DirectoryConfigStore(tmp_path, refresh_interval=0, writable=True)
        store.start()
        try:
            assert store.get("bad") is None
            assert store.get("good") == {"k": "v"}
            good.write_text("k: w\n", encoding="utf-8")
            store.refresh()
            assert store.get("bad") is None
            assert store.get("good") == {"k": "w"}
            good.write_bytes(bad)
            store.refresh()
            assert store.get("good") == {"k": "w"}
            with pytest.raises(ValueError, match="bad.yaml is not valid YAML"):
                store.set("bad", "k", 1)
            assert (tmp_path / "bad.yaml").read_bytes() == bad
        finally:
            store.stop()

    def test_a_tree_of_files_reads_as_the_pure_python_loader_reads_it(self, tmp_path):
        expected: dict[str, object] = {}
        for index in range(300):
            shape = sorted(SHAPES)[index % len(SHAPES)]
            text = textwrap.dedent(SHAPES[shape])
            table = f"group-{index % 7}/doc-{index}"
            path = tmp_path / f"{table}.yaml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            pure = yaml.load(text, Loader=yaml.SafeLoader)
            # The store reads an empty file as an empty mapping and skips anything else that is not one.
            if pure is None:
                expected[table] = {}
            elif isinstance(pure, dict):
                expected[table] = pure
        store = DirectoryConfigStore(tmp_path, refresh_interval=0)
        store.start()
        try:
            read = {table: store.get(table) for table in store.list_tables()}
        finally:
            store.stop()

        assert {t: _nan_safe(v) for t, v in read.items() if v is not None} == {
            t: _nan_safe(v) for t, v in expected.items()
        }
