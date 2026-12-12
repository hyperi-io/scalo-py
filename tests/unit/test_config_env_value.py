#  Project:   scalo
#  File:      tests/unit/test_config_env_value.py
#  Purpose:   env_value types env text as figment's Value::from_str does
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Cases from figment 0.10.19's own parse tests, plus the text it gives back unparsed."""

import json

import pytest

from scalo.config.env_value import env_value


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('"false"', "false"),
        ("  false  ", False),
        (" -0", 0),
        (" 123 ", 123),
        ("   a ", "a"),
        ('" a  "', " a  "),
        ("  1.2", 1.2),
        ("1.", 1.0),
        (".5", 0.5),
        ("+7", 7),
        ('"\\t"', "\t"),
        ('"abc\\td\\n"', "abc\td\n"),
        ('"\\""', '"'),
        ('"hi\\u1234there"', "hi\u1234there"),
        ('"\\U0001F600"', "\U0001f600"),
        ('"\\\\"', "\\"),
        ("'x'", "x"),
        ("[1,2,3]", [1, 2, 3]),
        ("[]", []),
        ("[ ]", [""]),
        ("[a,]", ["a"]),
        ("{}", {}),
        ('{"a.b.c"=b}', {"a.b.c": "b"}),
        ("{a=1,b=hi}", {"a": 1, "b": "hi"}),
        ("{a=1,a=2}", {"a": 2}),
        ("[1,[2],3]", [1, [2], 3]),
        ('{a=[[-2]],b=" hi"}', {"a": [[-2]], "b": " hi"}),
        ('[1,true,hi,"a "]', [1, True, "hi", "a "]),
        ("[[ -1], {a=[ b ]},  hi ]", [[-1], {"a": ["b"]}, "hi"]),
        ("18446744073709551615", 2**64 - 1),
        ("-9223372036854775808", -(2**63)),
        ("0" * 30 + "1", 1),
    ],
)
def test_parses_as_figment_does(text, expected):
    assert json.dumps(env_value(text)) == json.dumps(expected)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "trueish",
        "true false",
        "a,b",
        "1.2.3",
        "1_000.5",
        "18446744073709551616",
        "-9223372036854775809",
        '"\\"',
        '"unterminated',
        '"bad \\q escape"',
        '"\\u12G4"',
        '"\\uD800"',
        '"tab\tok"x',
        '"bell\x07"',
        "'ab'",
        "''",
        "{ }",
        "{a}",
        "{a=1",
        "[1,2",
        "[truex]",
        "{a b=1}",
        "9" * 21,
        "9" * 5_000,
        "[" * 5_000 + "]" * 5_000,
        "{a=" * 5_000 + "1" + "}" * 5_000,
    ],
)
def test_text_it_cannot_parse_stays_as_written(text):
    assert env_value(text) == text
