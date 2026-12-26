#  Project:   scalo
#  File:      tests/unit/test_logger_record_cap.py
#  Purpose:   Tests for the cap on the text one log record sends to the scrubber
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A record's text is cut to ``max_line_bytes`` before the scrub, and no part of a secret survives the cut."""

import base64
import functools
import hashlib
import io
import itertools
import json
import re
import sys
import threading
import time
import traceback

import pytest
from common.log_capture import LOGGER_ENV_VARS, adopt_logger_config, preserved_stdlib_logging

from scalo.logger import logger, setup, span
from scalo.logger.buffer import escape_surrogates, flush, written_length
from scalo.logger.filters import SensitiveDataFilter
from scalo.logger.logger import _exception_parts, _scrubbed_fields
from scalo.logger.record_cap import ELIDED, Cutter, cap_record
from scalo.logger.scrub import LayeredScrubber, ScrubConfig, ScrubMetrics, build_scrubber
from scalo.logger.scrub_resolver import parse_scrub_config

CAP = 16_000
# The text after a cut that is scrubbed with it, and how many strings of a record get that.
WINDOW = 4096
WINDOWS = 16
MIB = 1 << 20
WORDS = "lorem ipsum "
LOGGER_MODULE = sys.modules[setup.__module__]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    for name in LOGGER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    # setup() replaces both for span(), and monkeypatch puts them back.
    monkeypatch.setattr(LOGGER_MODULE, "_span_scrubber", None)
    monkeypatch.setattr(LOGGER_MODULE, "_span_max_bytes", CAP)
    with preserved_stdlib_logging():
        yield
        logger.remove()


def _same(text: str) -> str:
    return text


class _Recorder:
    """A scrubber that masks nothing and keeps the size of each text it is given."""

    def __init__(self) -> None:
        self.sizes: list[int] = []

    def scrub(self, text: str) -> str:
        self.sizes.append(len(text.encode("utf-8", "surrogatepass")))
        return text


class _Long:
    def __str__(self) -> str:
        return WORDS * (MIB // len(WORDS))


def _log_exception(text):
    try:
        raise ValueError(text)
    except ValueError:
        logger.exception("failed")


def _log_in_span(text):
    with span("work", q=text):
        logger.info("m")


@pytest.fixture
def log_json(monkeypatch):
    """Return a function that logs through ``setup()`` and returns the one JSON line's ``fields``."""
    stream = io.StringIO()

    def run(call, scrubber=None, **options):
        # pytest puts its own stderr back after the fixtures run.
        monkeypatch.setattr(sys, "stderr", stream)
        setup(level="TRACE", log_format="json", scrubber=scrubber, otel_tracing=False, **options)
        stream.seek(0)
        stream.truncate()
        call()
        (line,) = stream.getvalue().splitlines()
        assert len(line.encode("utf-8")) < CAP
        return json.loads(line)["fields"]

    run.line = stream.getvalue  # ty: ignore[missing-attribute]
    return run


@pytest.mark.parametrize(
    "call",
    [
        lambda text: logger.info(text),
        lambda text: logger.info("m", q=text),
        lambda text: logger.info("m", q={"a": [text, text]}),
        lambda _text: logger.info("m", q=_Long()),
        lambda text: logger.info("m", **{f"f{number}": text[:1000] for number in range(1000)}),
        lambda text: logger.info("m", **{text: 1}),
        _log_exception,
        _log_in_span,
        lambda text: logger.info(text[:CAP].replace(" ", "\n")),
        lambda _text: logger.info("m", q={f"k{number}": "\x01" * 300 for number in range(30)}),
        lambda _text: logger.info("m", q=[10**40] * 1000),
        lambda _text: logger.info("m", **{f"f{number}": number for number in range(5000)}),
        lambda text: logger.patch(lambda record: record.update(name="a.module." * 100)).info(text),
    ],
    ids=[
        *("message", "field", "nested", "object", "many-fields", "key", "exception", "span"),
        *("escapes", "nested-escapes", "numbers", "many-names", "long-module"),
    ],
)
def test_the_scrubber_never_sees_more_than_the_cap(log_json, call):
    scrubber = _Recorder()

    fields = log_json(lambda: call(WORDS * (MIB // len(WORDS))), scrubber)

    assert fields["truncated"] is True
    assert max(scrubber.sizes) <= CAP + WINDOW
    # A cut string is scrubbed twice for the cut and again with its record, and so is an exception's argument.
    assert sum(scrubber.sizes) <= 5 * CAP + WINDOWS * WINDOW


@pytest.mark.parametrize("cap", [CAP, 4_000], ids=["default", "configured"])
@pytest.mark.parametrize("sink", ["json", "text", "ci", "github", "file"])
def test_every_sink_caps_what_it_scrubs(monkeypatch, capsys, tmp_path, sink, cap):
    scrubber, stream, file = _Recorder(), io.StringIO(), tmp_path / "app.log"
    if sink == "github":
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    section = {"max_line_bytes": cap}
    if sink == "file":
        section |= {"console": False, "file": str(file)}
    adopt_logger_config(tmp_path, **section)
    # The config load can log, and pytest then puts its own stderr back.
    monkeypatch.setattr(sys, "stderr", stream)
    log_format = "json" if sink == "json" else "text"
    setup(level="TRACE", log_format=log_format, scrubber=scrubber, otel_tracing=False, ci_mode=sink in ("ci", "github"))
    scrubber.sizes.clear()

    logger.info(WORDS * 5000)
    logger.remove()
    written = file.read_text("utf-8") if sink == "file" else stream.getvalue() + capsys.readouterr().out
    assert 0 < max(scrubber.sizes) <= cap + WINDOW
    # The file and GitHub Actions sinks count the text alone, so their lines run over by what is around it.
    around = written.index("lorem") + len(" truncated=true\n") if sink in ("file", "github") else 0
    assert cap * 0.8 < len(written.encode("utf-8")) <= cap + around
    assert WORDS * 20 in written


def test_the_strings_an_exception_holds_share_the_cap(log_json):
    scrubber = _Recorder()

    def log():
        try:
            raise ValueError(*[WORDS * 5000] * 20)
        except ValueError:
            logger.exception("failed")

    log_json(log, scrubber)
    # The exception's arguments and the record it is logged in each have their windows.
    assert sum(scrubber.sizes) <= 5 * CAP + 2 * WINDOWS * WINDOW


def test_a_record_with_more_long_strings_than_windows_elides_the_rest():
    text = WORDS * 90
    fields = {f"f{number}": text for number in range(30)}

    kept = list(cap_record(CAP, _same, message="m", fields=fields).fields.values())
    cut = [value for value in kept if value != text]

    assert all(value.startswith("lorem ipsum") for value in cut[:WINDOWS])
    assert len(cut) > WINDOWS
    assert set(cut[WINDOWS:]) == {ELIDED}


AROUND = {"password": ('password="', '"'), "url-password": ("postgres://svc:", "@db.internal/app")}
SECRETS = {
    "aws-key-id": "AK" + "IAQ3EGRJ7MZK5TW2XB",
    "github-token": "gh" + "p_R7kQ2mX9vB4nT6yL1wZ8cF3hJ5dG0sA2eUoP",
    "jwt": "ey" + "JhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "Qm9ndXNTaWduYXR1cmVWYWx1ZUhlcmUx",
    "card": "4111 1111 1111 1111",
    "iban": "DE89 3704 0044 0532 0130 00",
    "phone": "+61 412 345 678",
    "email": "jo.citizen@example.com",
    "password": "correct horse battery staple",
    "url-password": "hunter2secretpw",
    "private-key": "-----BEGIN RSA "
    + "PRIVATE KEY-----\n"
    + "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo\n4lgOEePzNm0tRgeLezV6ffAt0gunVTLw7onL\n"
    + "-----END RSA "
    + "PRIVATE KEY-----",
}


@pytest.mark.parametrize("name", SECRETS)
def test_a_cut_at_any_point_shows_no_part_of_a_secret(name):
    scrub = build_scrubber().scrub
    secret = SECRETS[name]
    before, after = AROUND.get(name, ("", ""))
    lead = "0#0# " * 40 + before
    text = lead + secret + after + " 0#" * 100
    parts = {secret[at : at + 5] for at in range(len(secret) - 4)}

    for room in range(len(lead), len(lead) + len(secret) + 100):
        shown = re.sub(r"\[[A-Z0-9_]+\]", "", Cutter(scrub).cut(text, room))

        assert not [part for part in parts if part in shown], (room, shown)


KEY = SECRETS["private-key"] + "\n"
KEY_LINES = [base64.b64encode(hashlib.sha512(bytes([at])).digest()[:48]).decode() for at in range(110)]


@pytest.mark.parametrize("prefix", ["", "    ", "    | ", "> ", "2026-12-25 INFO ", r"\t"])
@pytest.mark.parametrize("kind", ["RSA PRIVATE KEY", "OPENSSH PRIVATE KEY", "PGP PRIVATE KEY BLOCK"])
def test_a_cut_far_from_the_end_of_a_private_key_shows_none_of_it(kind, prefix):
    scrub = build_scrubber().scrub
    lines = [f"-----BEGIN {kind}-----", *KEY_LINES, f"-----END {kind}-----"]
    key = "\n".join(prefix + line for line in lines)
    text = f"{WORDS * 20}{key} {WORDS * 900}"

    for room in range(240, 240 + len(key), 311):
        shown = scrub(Cutter(scrub).cut(text, room))

        assert shown.startswith("lorem ipsum")
        assert not [line for line in KEY_LINES if line[:12] in shown or line[-12:] in shown], room


KIND = "PRIVATE KEY"
HEADER = f"-----BEGIN {KIND}-----\n"


@pytest.mark.parametrize(
    "headers",
    [HEADER * 10_000, f"{HEADER}-----END " * 10_000, f"{HEADER * 10_000}-----END {KIND}-----\n"],
    ids=["no-end", "broken-ends", "one-end"],
)
def test_many_private_key_headers_are_read_once(headers):
    text = WORDS + headers
    started = time.thread_time()
    kept = Cutter(_same).cut(text + WORDS * 100, written_length(text) + 100)

    # Reading the text once a header takes far longer than this.
    assert time.thread_time() - started < 10
    assert kept.startswith(WORDS.strip())


@pytest.mark.parametrize("char", ["\ud800", "\u5bc6", "\U0001f511"], ids=["surrogate", "cjk", "emoji"])
def test_a_cut_never_splits_a_character(char):
    text = f"{char * 3} " * 50

    for room in range(100, 140):
        kept = Cutter(_same).cut(text, room)

        assert written_length(kept) <= room
        assert set(kept.split(" ")) == {escape_surrogates(char * 3)}


ITEMS = [f"corvidlantern{number}" for number in range(3)]
LISTED = ",\n ".join(f'"{item}"' for item in ITEMS)
MAILS = "".join(f',\n "a{number}@b.co"' for number in range(200))


@pytest.mark.parametrize(
    ("before", "text", "step"),
    [
        ("", f"secrets: [{LISTED}]", 1),
        ("", f'value="{ITEMS[0]}"; name="{"x" * 60}_PASSWORD"', 1),
        # Each mask here changes the length, the keys to less and the addresses to more.
        (KEY * 20, f"secrets: [{LISTED}{MAILS}]", 23),
    ],
    ids=["list", "value-before-its-name", "keys-then-a-list"],
)
def test_a_cut_hides_what_only_the_text_after_it_masks(before, text, step):
    scrub = build_scrubber().scrub
    lead = before + WORDS * 20
    whole = f"{lead}{text} {WORDS * 500}"
    assert not [item for item in ITEMS if item in scrub(whole)]

    for room in range(len(lead), len(lead) + len(text) + 200, step):
        shown = scrub(Cutter(scrub).cut(whole, room))

        assert not [item for item in ITEMS if item in shown], (room, shown[-200:])


SECRET = "corvidlanternninety"
ENV = {
    "env": [{"name": "DB_PASSWORD", "value": SECRET}],
    "headers": [["Authorization", SECRET]],
    "note": "ab cd " * 4000,
}


@pytest.mark.parametrize(
    "body",
    [
        json.dumps(ENV),
        json.dumps(ENV, indent=2) + "\n",
        f"\n {json.dumps([ENV])}",
        {"inner": [json.dumps(ENV)]},
    ],
    ids=["object", "indented", "array", "inside-a-field"],
)
def test_json_text_that_is_cut_shows_no_value_its_structure_masked(log_json, body):
    fields = log_json(lambda: logger.info("m", body=body, note="kept"))

    assert SECRET not in json.dumps(fields)
    assert ELIDED in json.dumps(fields["body"])
    assert fields["note"] == "kept"


def test_text_that_only_opens_like_json_is_cut_as_text(log_json):
    fields = log_json(lambda: logger.info("m", body="[INFO] " + WORDS * 5000))

    assert fields["body"].startswith("[INFO] lorem ipsum")


NAME_KEYS = [
    *("name", "key", "field", "header", "type", "Name", "KEY", "secret_name", "keyName", "field_name", "headerName"),
    *(
        "id",
        "label",
        "title",
        "property",
        "variable",
        "param",
        "cs1Label",
        "cs1_label",
        "cs1-label",
        "cs1.label",
        "flexString1Label",
        "deviceCustomString1Label",
    ),
]
VALUE_KEYS = [
    *("value", "val", "values", "Value", "VAL", "key_value", "keyValue", "field_value", "fieldValue", "header_value"),
    *("v", "data", "content", "default", "cs1", "flexString1", "deviceCustomString1"),
]


def _losing(name, value, text):
    """Return records that each lose ``name``, which says ``value`` is a secret: elided, cut, and cut in a dict."""
    long = f"{WORDS * 2000}{text}"
    return [
        {**value, name: f"{'x' * 90} {text}", **{f"k{number}": "ab cd " * 10 for number in range(300)}},
        {**value, name: long},
        {"spec": {**value, name: long}},
    ]


def test_a_value_the_scrubber_masks_by_its_name_stays_hidden_when_the_name_is_cut():
    """Every pair the scrubber masks whole."""
    masks = SensitiveDataFilter()._mask
    pairs = [
        (name, value)
        for name in NAME_KEYS
        for value in VALUE_KEYS
        if SECRET not in json.dumps(masks({value: SECRET, name: "postgres-admin-password"}))
    ]
    assert {("name", "value"), ("keyName", "field_value"), ("cs1Label", "cs1")} <= set(pairs)

    for name, value in pairs:
        for fields in _losing(name, {value: SECRET}, "postgres-admin-password"):
            capped = cap_record(CAP, _same, message="m", fields=fields, spans=[("s", fields)])
            for kept in (capped.fields, capped.spans[0][1]):
                assert kept.get("spec", kept).get(name) != fields.get("spec", fields)[name]
                assert SECRET not in json.dumps(masks(kept)), (name, value)


def test_a_value_shorter_than_the_placeholder_goes_with_a_name_left_out():
    fields = {"value": "hunter2", **dict.fromkeys(map(str, range(3000)), 1), "name": "password"}

    kept = cap_record(CAP, _same, message="m", fields=fields).fields

    assert "name" not in kept
    # The placeholder is the longer of the two, and can be left out in turn.
    assert kept.get("value", ELIDED) == ELIDED


CARD = "4111111111111111"
TYPE_KEYS = [
    *("type", "kind", "scheme", "category", "method", "brand", "object", "class", "payment_type", "cardType"),
    *("name", "key", "field", "header", "label", "network", "issuer", "product", "format", "source"),
]


@pytest.mark.parametrize("beside", [int(CARD), CARD, {"a": [int(CARD)]}], ids=["integer", "string", "nested"])
def test_a_number_its_type_says_is_a_card_stays_hidden_when_the_type_is_cut(beside):
    masks = functools.partial(build_scrubber().scrub_value, max_depth=33, max_strings=128)
    names = [name for name in TYPE_KEYS if CARD not in json.dumps(masks({"id": beside, name: "debit card"}))]
    assert {"type", "class", "payment_type"} <= set(names)

    for name in names:
        for fields in _losing(name, {"id": beside}, "debit card"):
            kept = cap_record(CAP, _same, message="m", fields=fields).fields
            assert kept.get("spec", kept).get(name) != fields.get("spec", fields)[name]
            assert CARD not in json.dumps(masks(kept)), name


@pytest.mark.parametrize("value", [SECRET, [SECRET], {"v": SECRET}], ids=["string", "list", "dict"])
def test_the_value_of_a_pair_stays_hidden_when_its_name_is_cut(value):
    masks = functools.partial(build_scrubber().scrub_value, max_depth=33, max_strings=128)
    name = f"{WORDS * 2000}Authorization"
    for fields in ({"a": [[name, value]]}, {"a": ((name, value),)}):
        assert SECRET not in json.dumps(masks(fields))

        assert SECRET not in json.dumps(masks(cap_record(CAP, _same, message="m", fields=fields).fields))


def test_values_that_grow_when_elided_keep_to_the_line(log_json):
    values = {f"a{number:03}val": 1 for number in range(950)} | {"name": "word " * 1000}

    assert log_json(lambda: logger.info("m", **values))["truncated"] is True


# From 32 values the placeholders pass the strings the scrubber reads.
@pytest.mark.parametrize("count", [30, 32, 40])
def test_nested_values_that_grow_when_elided_keep_to_the_cap(count):
    values = {f"a{number:02}val": 1 for number in range(count)} | {"name": "word " * 400}

    capped = cap_record(700, _same, message="m", fields={"d": values})

    assert capped.truncated
    assert capped.fields == {"d": ELIDED}
    assert capped.containers_elided == 0


def test_a_placeholder_for_a_container_keeps_its_count_in_a_cut_record():
    capped = cap_record(500, _same, message="m", fields={"a": ["x"] * 64, "b": ["y"] * 100, "c": "word " * 200})

    assert capped.truncated
    assert capped.fields["a"] == ["x"] * 64
    assert capped.fields["b"] == ["<elided: 100 more items>"]
    assert capped.containers_elided == 1


def test_the_arguments_of_an_exception_past_the_cap_are_not_scrubbed(log_json):
    scrubber = _Recorder()

    def log():
        try:
            raise ValueError(*["x"] * 100_000)
        except ValueError:
            logger.exception("failed")

    log_json(log, scrubber)
    assert len(scrubber.sizes) < CAP


def test_a_value_goes_with_a_name_that_is_an_object():
    fields = {"value": SECRET, "port": 5432, "name": _Long()}

    assert cap_record(CAP, _same, message="m", fields=fields).fields["value"] == ELIDED


def test_a_value_stays_when_the_text_cut_is_not_a_name(log_json):
    fields = log_json(lambda: logger.info("m", value=42, body=WORDS * 5000))

    assert fields["value"] == 42


@pytest.mark.parametrize("kind", ["last", "cause", "group member"])
def test_a_cut_traceback_never_splits_a_note(log_json, kind):
    """A private key in a note loses its first line to a cut between lines, and nothing masks the rest."""
    key_lines = [f"{number:02}" + "QmFzZTY0" * 7 for number in range(40)]
    dashes = "-----"
    key = "\n".join([f"{dashes}BEGIN PRIVATE KEY{dashes}", *key_lines, f"{dashes}END PRIVATE KEY{dashes}"])

    def fail(after):
        error = ValueError("bad bundle")
        error.add_note(f"{key}\n" + "0# 0#\n" * after)
        if kind == "cause":
            raise KeyError("x") from error
        raise ExceptionGroup("many", [error]) if kind == "group member" else error

    def log(after):
        try:
            fail(after)
        except Exception:
            logger.exception("failed")

    for after in range(0, 3000, 150):
        shown = log_json(lambda after=after: log(after))["exception"]
        assert not [line for line in key_lines if line in shown], after


def test_the_parts_of_a_traceback_join_to_what_the_stdlib_prints():
    try:
        try:
            raise ValueError("one\ntwo")
        except ValueError as error:
            error.add_note("a\nb")
            raise ExceptionGroup("many", [SyntaxError("bad", ("f.py", 1, 2, "x y")), KeyError("k")]) from error
    except ExceptionGroup as error:
        parts = _exception_parts(type(error), error, error.__traceback__)

        assert "".join(parts) == "".join(traceback.format_exception(error)).rstrip("\n")


def test_a_long_span_name_is_cut(log_json):
    scrubber = _Recorder()

    def log():
        with span(WORDS * 2000), span("inner"):
            logger.info("m")

    fields = log_json(log, scrubber)
    line = json.loads(log_json.line())
    assert fields["truncated"] is True
    assert max(scrubber.sizes) <= CAP + WINDOW
    outer, inner = (entry["name"] for entry in line["spans"])
    assert inner == "inner"
    assert (WORDS * 2000).startswith(outer)
    assert 128 <= len(outer) <= CAP // 4


def test_names_that_mask_to_the_same_text_show_no_password(log_json):
    fields = {f"https://u:{SECRET}{end}@db.internal/": 1 for end in "ab"}

    def log():
        with span("work", **fields):
            logger.info("m", **fields, nested=fields)

    log_json(log)
    assert SECRET not in log_json.line()


def test_a_span_name_is_scrubbed_in_the_line(log_json):
    def log():
        with span(f"GET postgres://svc:{SECRET}@db.internal/app"):
            logger.info("m")

    assert log_json(log)["message"] == "m"
    line = log_json.line()
    assert "GET " in line
    assert SECRET not in line


@pytest.mark.parametrize(
    ("fields", "limit", "want"),
    [
        ({"a": "x", "n": 1}, 100, {"a": "x", "n": 1}),
        ({"a": "ab " * 100, "b": "cd " * 200}, 700, {"a": "ab " * 100, "b": ("cd " * 128).rstrip()}),
        ({"a": "ab" * 200}, 200, {"a": ELIDED}),
        ({"a": "x" * 50, "b": "y" * 50, "c": "z" * 50}, 130, {"a": "x" * 50, "b": "y" * 50, "c": ELIDED}),
        ({"a": "x" * 50, "b": "y" * 50, "c": 1}, 36, {"a": ELIDED, "b": ELIDED}),
        ({"a": [10] * 50, "b": "y" * 50, "c": "z" * 50}, 200, {"a": ELIDED, "b": "y" * 50, "c": "z" * 50}),
        ({"who": "u" * 50, "k" * 500: 1, "ip": "i" * 50}, 200, {"who": "u" * 50, "ip": "i" * 50}),
        ({"a": [0.5, None, True, 7] * 160}, 2900, {"a": [0.5, None, True, 7] * 160}),
        ({"a": list(range(500))}, 200, {"a": ELIDED}),
        ({"a": ["s"] * 65, "b": "xy " * 200}, 500, {"a": ["<elided: 65 more items>"], "b": ("xy " * 153).rstrip()}),
    ],
    ids=[
        *("fits", "longest-first", "one-long-word", "last-of-a-tie-first", "then-keys", "largest-first", "long-name"),
        *("numbers-that-fit", "numbers", "past-the-scrubber"),
    ],
)
def test_what_is_cut_and_in_what_order(fields, limit, want):
    capped = cap_record(limit, _same, message="m", fields=fields)

    assert capped.message == "m"
    assert dict(capped.fields) == want
    assert capped.truncated is (dict(capped.fields) != fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"a": {f"k{at}": "ab cd " * 50 for at in range(33)}},
        {"a": ["ab cd " * 50] * 33, "b": ["ab cd " * 50] * 33, "c": ["x"]},
        {"a": ["x"] * 64, "b": ["ab cd " * 1000, 1]},
        {"a": ["x"] * 64, "b": [*range(1500)]},
    ],
    ids=["dict-keys", "two-lists", "none-left", "none-left-for-a-number"],
)
def test_a_field_the_scrubber_elides_takes_no_room_from_the_message(fields):
    scrubber = build_scrubber()
    message = "word " * 1000

    capped = cap_record(CAP, scrubber.scrub, message=message, fields=fields)

    assert capped.message == message
    shown = _scrubbed_fields(scrubber, capped.fields, names_only=False)
    assert shown["a"] == _scrubbed_fields(scrubber, fields, names_only=False)["a"]


@pytest.mark.parametrize("number", [True, False, None, -5, 2**63, 0.1 + 0.2, 1e300, float("nan"), float("-inf")])
def test_a_number_counts_as_the_line_writes_it(number):
    scrubber = build_scrubber()
    fields = {"a": [number] * 50}
    written = _scrubbed_fields(scrubber, fields, names_only=False)
    size = len(json.dumps({"message": "m", **written}, separators=(",", ":")))

    assert not cap_record(size + 100, _same, message="m", fields=fields).truncated
    assert cap_record(size - 30, _same, message="m", fields=fields).truncated


# A name is read again, to see if the cap cut or dropped it.
@pytest.mark.parametrize(("ending", "most"), [("", CAP // 5), ("_name", CAP // 4)])
def test_a_record_of_many_fields_reads_only_those_that_can_fit(ending, most):
    read = []

    class Value:
        def __str__(self) -> str:
            read.append(1)
            return "v"

    capped = cap_record(CAP, _same, message="m", fields={f"f{at}{ending}": Value() for at in range(50_000)})

    assert len(read) < most
    assert 1000 < len(capped.fields) < len(read)
    assert capped.truncated


def test_a_container_past_the_room_a_traceback_leaves_is_elided():
    numbers = {f"k{at}": at for at in range(21)}

    capped = cap_record(320, _same, message="", exception=["frame\n", "e " * 200 + "\n"], fields={"nums": numbers})

    assert capped.fields == {"nums": ELIDED}


def test_a_long_traceback_keeps_its_error_and_the_frames_nearest_it():
    parts = ["Traceback (most recent call last):\n", *(f"  frame {number}\n" for number in range(100)), "KeyError: 'x'"]

    text = cap_record(200, _same, message="m", exception=parts, fields={}).exception

    assert text.startswith(f"{ELIDED}\n  frame ")
    assert text.endswith("  frame 99\nKeyError: 'x'")
    assert len(text) < 220


def test_each_long_error_in_a_group_keeps_its_start(log_json):
    def log():
        try:
            raise ExceptionGroup("many", [ValueError(f"error {n} " + WORDS * 2000) for n in range(3)])
        except ExceptionGroup:
            logger.exception("failed")

    shown = log_json(log)["exception"]
    assert [n for n in range(3) if f"ValueError: error {n} " in shown] == [0, 1, 2]


def test_a_long_error_leaves_its_cause_some_text(log_json):
    def log():
        try:
            try:
                raise ValueError("the cause")
            except ValueError as error:
                raise RuntimeError("the error " + WORDS * 5000) from error
        except RuntimeError:
            logger.exception("failed")

    shown = log_json(log)["exception"]
    assert "ValueError: the cause" in shown
    assert "RuntimeError: the error " in shown


@pytest.mark.parametrize("ci", [False, True], ids=["console", "ci"])
@pytest.mark.parametrize(
    "message", ["short", "line\n" * 3000, "\u202e word" * 3000], ids=["frames", "lines", "escapes"]
)
def test_a_cut_text_line_keeps_the_error(monkeypatch, message, ci):
    """The text line has a prefix, colour codes and an indent that a JSON line doesn't."""
    stream = io.StringIO()
    monkeypatch.setenv("LOG_COLOR", "1")
    monkeypatch.setattr(sys, "stderr", stream)

    def fail(depth):
        if depth:
            (fail if depth % 2 else lambda left: fail(left))(depth - 1)
        raise KeyError("the reason")

    setup(level="TRACE", log_format="text", ci_mode=ci, otel_tracing=False)
    try:
        fail(200)
    except KeyError:
        logger.exception(message)
    written = stream.getvalue()
    assert "KeyError: 'the reason'" in written
    assert len(written.encode("utf-8")) <= 16_000


def test_an_ordinary_traceback_is_logged_whole(log_json):
    def fail(depth):
        if depth:
            fail(depth - 1)
        json.loads("{bad")

    def log():
        try:
            fail(20)
        except ValueError as exc:
            expected.append("".join(traceback.format_exception(exc)).rstrip("\n"))
            logger.exception("failed")

    expected: list[str] = []
    fields = log_json(log, _Recorder())

    assert fields["exception"] == expected[0]
    assert "truncated" not in fields


@pytest.mark.parametrize(
    ("words", "spans", "reserved", "truncated"),
    [
        (1, [("a", {"q": "w " * 110}), ("b", {})], 0, False),
        (1, [("a", {}), ("b", {"q": "w " * 110})], 0, True),
        (70, [("n" * 100, {}), ("b", {})], 0, False),
        (70, [("a", {}), ("n" * 100, {})], 0, True),
        (80, [], 10_000, True),
    ],
    ids=[
        *("an-outer-span-counts-once", "the-innermost-span-counts-twice"),
        *("an-outer-name-counts-once", "the-innermost-name-counts-twice"),
        "half-the-cap-is-kept-for-text",
    ],
)
def test_what_else_the_line_holds_counts(words, spans, reserved, truncated):
    capped = cap_record(400, _same, message="ab " * words, fields={}, spans=spans, reserved=reserved)

    assert capped.truncated is truncated
    assert capped.message.startswith("ab ")


def test_a_level_whose_scrubbing_is_off_is_not_cut_before_the_scrub(monkeypatch):
    kept: list[dict] = []
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    scrubber = build_scrubber(parse_scrub_config({"log_levels": {"info": False}}))
    setup(level="TRACE", log_format="json", scrubber=scrubber)
    logger.add(lambda line: kept.append(dict(line.record["extra"])), format="{message}")

    for level in ("INFO", "WARNING"):
        logger.log(level, "m", note="w " * 10_000, password=SECRET)
    info, warning = kept
    assert info["note"] == "w " * 10_000
    assert len(warning["note"]) < CAP
    assert SECRET not in info["password"] + warning["password"]


def test_a_scrubber_that_fails_once_on_a_long_record_marks_what_is_left_out(log_json):
    class FailsOnce(_Recorder):
        failed = False

        def scrub(self, text: str) -> str:
            super().scrub(text)
            if len(text) > CAP // 2 and not self.failed:
                self.failed = True
                raise RuntimeError(text)
            return text

    def log():
        with span("work", q="v"):
            try:
                raise ValueError("the error")
            except ValueError:
                logger.exception(WORDS * 5000, q="v")

    scrubber = FailsOnce()
    fields = log_json(log, scrubber)

    assert "lorem" not in log_json.line()
    assert (fields["message"], fields["<fields not logged>"]) == (ELIDED, "RuntimeError")
    assert fields["exception"] == "<traceback not logged: RuntimeError while rendering it>"
    assert "<spans not logged>" in log_json.line()
    assert scrubber.failed
    assert max(scrubber.sizes) <= CAP + WINDOW


class _Name:
    def __init__(self, text: str) -> None:
        self._text = text

    def __str__(self) -> str:
        return self._text


def test_a_long_key_that_is_not_a_string_counts_at_its_length():
    fields = {"a": {_Name("k" * 900): 1}, "b": {(1, 2): "x"}}

    assert dict(cap_record(500, _same, message="m", fields=fields).fields) == {"a": ELIDED, "b": {(1, 2): "x"}}


def test_values_with_no_text_count_as_the_placeholder_they_read():
    class Bad:
        def __str__(self) -> str:
            raise ValueError("no")

    capped = cap_record(300, _same, message="m", fields={"a": [Bad() for _ in range(50)]})
    assert dict(capped.fields) == {"a": ELIDED}


def test_a_nested_key_with_no_text_costs_the_record_nothing_else(log_json):
    class Bad:
        def __str__(self) -> str:
            raise ValueError("no")

    fields = log_json(lambda: logger.info("m", data={Bad(): "word " * 5000, "k": "v"}))

    assert fields["message"] == "m"
    assert fields["data"]["k"] == "v"


class _Metric:
    def __init__(self, name: str, counted: list) -> None:
        self.name, self.counted, self.own = name, counted, {}

    def labels(self, **labels: str) -> _Metric:
        self.own = labels
        return self

    def inc(self, amount: float = 1) -> None:
        self.counted.append((self.name, self.own.get("kind"), amount))

    def observe(self, _value: float) -> None:
        pass

    set = observe


class _Backend:
    def __init__(self) -> None:
        self.counted: list = []

    def counter(self, name: str, _description: str, **_options: object) -> _Metric:
        return _Metric(name, self.counted)

    gauge = histogram = counter

    def total(self, name: str, kind: str | None = None) -> float:
        return sum(amount for counted, own, amount in self.counted if (counted, own) == (name, kind))


@pytest.mark.parametrize("observe", [False, True], ids=["masked", "observed"])
def test_a_match_counts_once_and_one_past_the_cut_not_at_all(log_json, observe):
    backend = _Backend()
    scrubber = build_scrubber(ScrubConfig(observe_only=observe), metrics=ScrubMetrics.from_manager(backend))
    # The second is in the text scrubbed past the cut.
    text = "mail ann.near@corvid.net " + "word " * 3300 + "bob.past@corvid.net " + "word " * 4000

    fields = log_json(lambda: logger.info(text), scrubber)

    assert fields["message"].startswith("mail ann" if observe else "mail [")
    assert backend.total("log_scrub_matches_total") == 1


def test_a_match_beside_a_cut_type_counts_once(log_json):
    backend = _Backend()
    scrubber = build_scrubber(metrics=ScrubMetrics.from_manager(backend))
    fields = {"note": "ann.near@corvid.net ref 1733333333", "content_type": "the long type " * 3000}

    log_json(lambda: logger.info("sent", **fields), scrubber)

    assert backend.total("log_scrub_matches_total") == 1


@pytest.mark.parametrize("items", [100, 5000], ids=["under-the-cap", "over-the-cap"])
def test_a_list_too_long_to_scrub_counts_as_dropped(log_json, items):
    backend = _Backend()
    scrubber = build_scrubber(metrics=ScrubMetrics.from_manager(backend))

    fields = log_json(lambda: logger.info("m", data=["value"] * items), scrubber)

    assert fields["data"] == [f"<elided: {items} more items>"]
    assert backend.total("log_scrub_dropped_total", "max_strings") == 1


def test_a_dict_another_thread_is_filling_still_logs(log_json):
    shared = dict.fromkeys(range(2000), "x")
    done = threading.Event()
    interval = sys.getswitchinterval()

    def fill():
        for number in itertools.count(2000):
            if done.is_set():
                return
            shared[number] = "y"
            shared.pop(number - 2000)

    thread = threading.Thread(target=fill)
    thread.start()
    # Threads swap often enough to land inside the walk.
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(20):
            fields = log_json(lambda: logger.info("m", shared=shared, body=WORDS * 5000))
            assert "<fields not logged>" not in fields
    finally:
        sys.setswitchinterval(interval)
        done.set()
        thread.join()


def test_a_scrub_of_the_callers_own_sees_the_text_past_the_cut(log_json):
    class Own(LayeredScrubber):
        def scrub(self, text: str) -> str:
            return re.sub(r"\w+(?=( pad)* END)", "[OWN]", super().scrub(text))

    at = CAP - 400
    text = "word " * (at // 5) + "corvidlantern" + " pad" * 300 + " END " + "word " * 4000

    fields = log_json(lambda: logger.info(text), Own(config=ScrubConfig()))

    assert fields["truncated"] is True
    assert "corvid" not in fields["message"]


def test_an_audit_line_whose_field_the_cap_left_out_is_kept_on_a_full_queue(monkeypatch, tmp_path):
    class Held(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.writing, self.release = threading.Event(), threading.Event()

        def write(self, text: str) -> int:
            self.writing.set()
            self.release.wait()
            return super().write(text)

    stream = Held()
    monkeypatch.setenv("LOG_ENQUEUE", "1")
    adopt_logger_config(tmp_path, queue_max_lines=5)
    monkeypatch.setattr(sys, "stderr", stream)
    setup(level="TRACE", log_format="json", otel_tracing=False)
    many = {f"k{number:04}" * 3: number for number in range(3000)}
    logger.info("in flight")
    try:
        assert stream.writing.wait(5)
        for number in range(5):
            logger.info(f"info {number}")
        logger.info("audited", **many, audit=True)
        logger.info("not audited", **many)
    finally:
        stream.release.set()
        assert flush(30)
        logger.remove()

    lines = [json.loads(line)["fields"] for line in stream.getvalue().splitlines()]
    messages = [fields["message"] for fields in lines]
    assert "audit" not in lines[messages.index("audited")]
    assert "not audited" not in messages


def test_odd_values_over_the_cap_still_log(log_json):
    class Bad:
        def __str__(self) -> str:
            raise ValueError("no")

    loop: dict = {}
    loop["self"] = loop
    deep: list = []
    for _ in range(100):
        deep = [deep]

    fields = log_json(lambda: logger.info(WORDS * 5000, bad=Bad(), loop=loop, deep=deep, pair=("password", "hunter2")))

    assert fields["bad"] == "<unprintable Bad>"
    assert fields["loop"] == {"self": "<cycle>"}
    assert "<depth limit>" in json.dumps(fields["deep"])
    assert "hunter2" not in json.dumps(fields)
    assert fields["message"].startswith(WORDS)
