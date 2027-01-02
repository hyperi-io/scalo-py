# Project:   scalo
# File:      tests/unit/test_config_yaml12.py
# Purpose:   The settings-file parser reads every document as ruamel's YAML 1.2 does
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""scalo.config.yaml12 goes through libyaml, and ruamel is the reference for every value and error."""

import io
import random

import pytest
import yaml
from dynaconf.vendor.ruamel import yaml as ruamel
from dynaconf.vendor.ruamel.yaml.constructor import ConstructorError

from scalo.config import yaml12

_CONFIG = """
# service settings
service: {name: shop, ports: [8443, 9090]}
ratio: 0.25
debug: false
owner: null
base: &base
  hosts: [a.example.com, b.example.com]
copy: *base
text: |
  # kept
  line
folded: >-
  one
  two
quoted: "tab\\tand \\u00e9"
url: http://h.example.com:80/x?a=1&b=2#c
yes: on
"""

# Read by libyaml in another way than by ruamel, or refused by one of them.
_ODD = [
    "k: |#x\n  y",
    "k: [? :]",
    "k: ['':x]",
    'k: {"a":1}',
    "&1: \n",
    "k: [&x :.inf]",
    "k: !!str 5",
    "k: ! 5",
    "%YAML 1.1\n---\nk: yes",
    "\ufeffk: 1",
    "k: a\x85 b",
    "k: 'a\u2028 b'",
    "k:\t1",
    "k: 1\r\nj: 2\r\n",
    ">\n\n#x",
]
_SCALARS = [
    *("0", "-0", "+7", "010", "0o17", "0x1F", "0b11", "1_000", "1:30", "9" * 5000),
    *("1.5", "-0.0", "1.", ".5", "1e3", "1.5e3", "1_0.5", ".inf", "-.INF", ".nan"),
    *("true", "False", "TRUE", "tRue", "yes", "No", "on", "off", "y", "~", "null", "Null", "NULL", "nULL", ""),
    *("2026-01-02", "2026-01-02T03:04:05Z", "2026-01-02 03:04:05 +10:00", "=", "<<", "-", "a: b", "@x", "`x", "%x"),
]
_BROKEN = [
    "k: [1",
    "k: 1\nk: 2",
    "1: a\n1.0: b",
    "[a]: 1",
    "k: *none",
    "a: 1\n---\nb: 2",
    "k: 'x",
    "a: b: c",
    "- a\nb: 1",
]
_DOCUMENTS = [
    _CONFIG,
    *_ODD,
    *_BROKEN,
    *(f"k: {text}" for text in _SCALARS),
    *(f"{text}: v" for text in _SCALARS),
    "",
    "# only a comment\n",
    "- a\n- b\n",
    "plain",
    "base: &b {x: 1}\nk: {<<: *b, y: 2}",
    "a: &a [*a]",
    "k: " + "[" * 3000 + "]" * 3000,
]


def _outcome(load, text):
    """The value with its types, or the error's type and message."""
    try:
        return repr(load(text))
    except Exception as exc:
        return type(exc), getattr(exc, "problem", None) or str(exc)


def _reference(text):
    try:
        return ruamel.safe_load(io.StringIO(text))
    except ValueError:
        # An integer over 4,300 digits is the one value here that ruamel's tag can't read.
        raise ConstructorError(None, None, "a value can't be read as int", None) from None


@pytest.mark.parametrize("text", _DOCUMENTS, ids=lambda text: repr(text[:24]))
def test_a_document_reads_as_ruamel_reads_it(text):
    assert _outcome(yaml12.parse, text) == _outcome(_reference, text)


def test_edited_documents_read_as_ruamel_reads_them():
    pick = random.Random(12)
    lines = _CONFIG.splitlines(keepends=True)
    pieces = [*_SCALARS[:-10], *":-?,[]{}#&*!|>'\"%\\ \n", ": ", "- ", "? ", " #", "\n  ", "&a ", "*a "]
    for _ in range(1500):
        start = pick.randrange(len(lines))
        text = "".join(lines[start : start + pick.randint(1, 5)])
        for _ in range(pick.randint(1, 3)):
            at = pick.randint(0, len(text))
            text = text[:at] + pick.choice(pieces) + text[at + pick.randint(0, 2) :]
        assert _outcome(yaml12.parse, text) == _outcome(_reference, text), text


@pytest.mark.skipif(not hasattr(yaml, "CSafeLoader"), reason="PyYAML has no libyaml")
def test_an_ordinary_settings_file_does_not_need_ruamel(monkeypatch):
    monkeypatch.setattr(ruamel.SafeLoader, "__init__", lambda *_args, **_kwargs: pytest.fail("parsed by ruamel"))
    assert yaml12.parse(_CONFIG)["service"] == {"name": "shop", "ports": [8443, 9090]}


def test_a_pyyaml_without_libyaml_reads_the_same(monkeypatch):
    monkeypatch.setattr(yaml12, "_LOADER", None)
    assert repr(yaml12.parse(_CONFIG)) == repr(_reference(_CONFIG))
