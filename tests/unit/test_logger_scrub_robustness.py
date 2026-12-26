#  Project:   scalo
#  File:      tests/unit/test_logger_scrub_robustness.py
#  Purpose:   The scrub filter never raises, bounds its work, and scrubs tracebacks, keys and pairs
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A field the filter cannot handle still yields one scrubbed line, and nothing reaches stderr raw."""

import datetime
import decimal
import io
import json
import logging
import math
import re
import subprocess
import sys
import threading

import grippo
import pytest
from common.fake_secrets import github_classic_pat, opaque_secret, slack_bot_token
from common.grippo_panics import PanicError, PanicsOnBuild, RulesPanicOnScrub, clear_credential_caches
from common.log_capture import LOGGER_ENV_VARS, StreamDouble, preserved_stdlib_logging
from loguru import logger

from scalo.config import config as config_module
from scalo.logger.filters import SensitiveDataFilter, credential_scrubber
from scalo.logger.logger import (
    _add_emoji_to_record,
    _get_log_format,
    _unrecognised_format,
    flush,
    setup,
)
from scalo.logger.record_cap import MAX_FIELD_DEPTH, MAX_FIELD_STRINGS
from scalo.logger.scrub import NoOpScrubber, ScrubConfig, build_scrubber
from scalo.logger.scrub.chain import LayeredScrubber
from scalo.metrics import create_metrics

LOGURU_ERROR = "Logging error in Loguru"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    for name in LOGGER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    with preserved_stdlib_logging():
        yield
        logger.remove()


def _setup(monkeypatch, log_format: str | None = "json", **kwargs) -> StreamDouble:
    stream = StreamDouble(False)
    monkeypatch.setattr(sys, "stderr", stream)
    setup(otel_tracing=False, log_format=log_format, **kwargs)
    return stream


def _only_json(stream: StreamDouble) -> dict:
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1, lines
    return json.loads(lines[0])


class _UnprintableRow:
    """An object whose str() raises, as a detached ORM row does."""

    def __str__(self) -> str:
        raise RuntimeError("detached instance")


class _CountingScrubber:
    """A real scrubber that counts its calls."""

    def __init__(self) -> None:
        self._inner = build_scrubber()
        self.calls = 0

    def scrub(self, text: str) -> str:
        self.calls += 1
        return self._inner.scrub(text)


class _BrokenScrubber:
    """A scrubber whose every call fails."""

    def scrub(self, text: str) -> str:
        raise RuntimeError("scrubber down")


class _PanickingGrippo:
    """Stands in for a grippo.Scrubber whose Rust code panics."""

    def __getattr__(self, name: str):
        def panic(*args, **kwargs):
            raise PanicError("index out of bounds")

        return panic


class _PanickingScrubber(LayeredScrubber):
    """The scalo scrub chain over a grippo that panics on every call."""

    def _scrubbers(self):
        return _PanickingGrippo(), _PanickingGrippo()


class _AuthError(Exception):
    """An exception whose str() is built from an attribute, not from args."""

    def __init__(self, token: str) -> None:
        super().__init__("auth failed")
        self.token = token

    def __str__(self) -> str:
        return f"auth failed token={self.token}"


# ---------------------------------------------------------------------------
# a field the filter cannot handle still gives one scrubbed line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_cyclic_field_is_logged_and_a_later_secret_stays_masked(monkeypatch, log_format):
    stream = _setup(monkeypatch, log_format)
    secret = opaque_secret("aftercycle")
    ctx = {"name": "job-1"}
    ctx["self"] = ctx

    logger.warning("cyclic", ctx=ctx, password=secret)

    output = stream.getvalue()
    assert LOGURU_ERROR not in output
    assert secret not in output
    assert len(output.splitlines()) == 1
    assert "<cycle>" in output


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_field_nested_past_the_depth_limit_is_logged(monkeypatch, log_format):
    stream = _setup(monkeypatch, log_format)
    node: list = []
    for _ in range(3000):
        node = [node]

    logger.warning("deep", tree=node, sigma_id="abc123")

    output = stream.getvalue()
    assert LOGURU_ERROR not in output
    assert "sigma_id" in output
    assert "<depth limit>" in output


def test_the_depth_limit_keeps_the_levels_above_it(monkeypatch):
    stream = _setup(monkeypatch)
    node: list = ["leaf"]
    for _ in range(MAX_FIELD_DEPTH + 5):
        node = [node]

    logger.warning("deep", tree=node)

    tree = _only_json(stream)["fields"]["tree"]
    for _ in range(MAX_FIELD_DEPTH):
        assert isinstance(tree, list)
        (tree,) = tree
    assert tree == "<depth limit>"


def test_the_stdlib_filter_bounds_depth_on_a_one_megabyte_stack():
    """SensitiveDataFilter lifts the string budget but keeps grippo's depth limit, on Windows' default stack."""
    root = node = {}
    for _ in range(5000):
        node["k"] = node = {}
    node["password"] = "hunter2"
    record = logging.LogRecord("deep", logging.WARNING, __file__, 1, "%s", (root,), None)
    raised: list[BaseException] = []

    def run() -> None:
        try:
            SensitiveDataFilter().filter(record)
        except BaseException as exc:
            raised.append(exc)

    previous = threading.stack_size(1 << 20)
    try:
        worker = threading.Thread(target=run)
        worker.start()
    finally:
        threading.stack_size(previous)
    worker.join(timeout=30)

    assert not worker.is_alive()
    assert not raised
    assert "hunter2" not in repr(record.args)
    assert "<depth limit>" in repr(record.args)


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_field_whose_str_raises_is_a_placeholder_and_the_traceback_stays_scrubbed(monkeypatch, log_format):
    stream = _setup(monkeypatch, log_format)
    secret = opaque_secret("excinrecord")

    try:
        raise ValueError(f"password={secret}")
    except ValueError:
        logger.exception("row save failed", row=_UnprintableRow(), sigma_id="abc123")

    output = stream.getvalue()
    assert LOGURU_ERROR not in output
    assert secret not in output
    assert "<unprintable _UnprintableRow>" in output
    assert "sigma_id" in output
    assert "ValueError" in output


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_failing_scrubber_never_lets_the_record_out_raw(monkeypatch, log_format):
    stream = _setup(monkeypatch, log_format, scrubber=_BrokenScrubber())
    secret = opaque_secret("brokenscrubber")

    try:
        raise ValueError(f"password={secret}")
    except ValueError:
        logger.exception(f"login password={secret}", url=f"https://h/?token={secret}", password=secret)

    output = stream.getvalue()
    assert LOGURU_ERROR not in output
    assert secret not in output
    assert "<message not logged: RuntimeError while scrubbing it>" in output
    assert "<traceback not logged: RuntimeError while rendering it>" in output


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_grippo_panic_is_withheld_like_any_scrub_failure(monkeypatch, log_format):
    stream = _setup(monkeypatch, log_format, scrubber=_PanickingScrubber(ScrubConfig()))
    secret = opaque_secret("panickingscrubber")

    logger.info(f"login password={secret}", password=secret)

    output = stream.getvalue()
    assert LOGURU_ERROR not in output
    assert secret not in output
    assert "<message not logged: PanicError while scrubbing it>" in output


@pytest.mark.parametrize(
    ("scrubber", "name", "stand_in"),
    [
        pytest.param("layered", "ScrubRules", PanicsOnBuild, id="layered-build"),
        pytest.param("layered", "ScrubRules", RulesPanicOnScrub, id="layered-scrub"),
        pytest.param("custom", "ScrubRules", PanicsOnBuild, id="custom-build"),
        pytest.param("custom", "ScrubRules", RulesPanicOnScrub, id="custom-scrub"),
    ],
)
def test_a_grippo_panic_outside_the_scrub_chain_is_withheld(monkeypatch, scrubber, name, stand_in):
    built = LayeredScrubber(ScrubConfig()) if scrubber == "layered" else _CountingScrubber()
    stream = _setup(monkeypatch, "json", scrubber=built)
    monkeypatch.setattr(grippo, name, stand_in)
    clear_credential_caches()
    secret = opaque_secret("panicsonbuild")
    try:
        logger.info("login", password=secret)
    finally:
        clear_credential_caches()

    output = stream.getvalue()
    assert LOGURU_ERROR not in output
    assert secret not in output
    assert "PanicError" in output


def test_a_grippo_panic_in_the_stdlib_filter_withholds_the_record(monkeypatch):
    record = logging.LogRecord("app", logging.INFO, __file__, 1, "token=%s", ("abc",), None)
    monkeypatch.setattr(SensitiveDataFilter, "_scrubber", lambda _self: _PanickingGrippo())
    assert SensitiveDataFilter().filter(record) is True
    assert record.msg == "<message not logged: PanicError while scrubbing it>"
    assert record.args == ()


# ---------------------------------------------------------------------------
# tracebacks are scrubbed in every format
# ---------------------------------------------------------------------------


def _raise_auth_error(token: str) -> None:
    raise _AuthError(token)


def _raise_group(token: str) -> None:
    raise ExceptionGroup("batch", [ValueError(f"password={token}")])


def _raise_with_note(token: str) -> None:
    err = ValueError("bad")
    err.add_note(f"token={token}")
    raise err


_RAISERS = {
    "str-from-attribute": _raise_auth_error,
    "exception-group": _raise_group,
    "notes": _raise_with_note,
}

_TRACEBACK_FORMATS = {
    "json": ({}, "json"),
    "text": ({}, "text"),
    "ci": ({"CI": "true"}, None),
    "github-actions": ({"GITHUB_ACTIONS": "true"}, None),
}


@pytest.mark.parametrize("raiser", _RAISERS.values(), ids=_RAISERS.keys())
@pytest.mark.parametrize(("env", "log_format"), _TRACEBACK_FORMATS.values(), ids=_TRACEBACK_FORMATS.keys())
def test_traceback_text_is_scrubbed(monkeypatch, raiser, env, log_format):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    stream = _setup(monkeypatch, log_format)
    secret = opaque_secret("traceback")

    try:
        raiser(secret)
    except Exception:
        logger.exception("failed")

    output = stream.getvalue()
    assert secret not in output
    assert "Traceback" in output
    assert "REDACTED" in output


def test_traceback_text_is_scrubbed_in_the_file_format():
    buffer = io.StringIO()
    flt = _add_emoji_to_record(False, convert_to_text=True, mask_sensitive=True, masking_level="simple")
    logger.add(buffer, format=_get_log_format(is_file=True), filter=flt, enqueue=False, colorize=False)
    secret = opaque_secret("filetraceback")

    try:
        _raise_auth_error(secret)
    except _AuthError:
        logger.exception("failed")

    output = buffer.getvalue()
    assert secret not in output
    assert "_AuthError" in output


def test_a_stdlib_traceback_is_scrubbed(monkeypatch):
    stream = _setup(monkeypatch)
    secret = opaque_secret("stdlibtraceback")

    try:
        _raise_auth_error(secret)
    except _AuthError:
        logging.getLogger("lib").exception("library caught it")

    record = _only_json(stream)
    assert secret not in stream.getvalue()
    assert "_AuthError" in record["fields"]["exception"]


def test_an_enqueued_record_keeps_its_scrubbed_traceback(monkeypatch):
    monkeypatch.setenv("LOG_ENQUEUE", "1")
    stream = _setup(monkeypatch)
    secret = opaque_secret("enqueuedtraceback")

    try:
        _raise_auth_error(secret)
    except _AuthError:
        logger.exception("failed")
    flush()

    record = _only_json(stream)
    assert secret not in stream.getvalue()
    assert "_AuthError" in record["fields"]["exception"]


# ---------------------------------------------------------------------------
# field scrubbing work is bounded
# ---------------------------------------------------------------------------


def test_a_large_field_scrubs_at_most_the_budget_and_says_what_it_elided(monkeypatch):
    scrubber = _CountingScrubber()
    stream = _setup(monkeypatch, scrubber=scrubber)

    logger.info("probe", data=[f"value-{i}" for i in range(10_000)], sigma_id="abc123")

    fields = _only_json(stream)["fields"]
    # The budget's strings, then the message, both keys, the top-level value and the elided marker.
    assert scrubber.calls <= MAX_FIELD_STRINGS + 5
    # A list the budget cuts partway goes out whole as its marker, so no value leaves without the keys beside it.
    assert fields["data"] == ["<elided: 10000 more items>"]
    assert fields["sigma_id"] == "abc123"


def test_a_large_mapping_elides_its_remaining_entries(monkeypatch):
    stream = _setup(monkeypatch)

    logger.info("probe", data={f"k{i}": f"value-{i}" for i in range(10_000)})

    data = _only_json(stream)["fields"]["data"]
    assert data["<elided>"].endswith("more entries")
    assert len(data) < 100


def test_a_small_field_is_logged_whole(monkeypatch):
    stream = _setup(monkeypatch)
    hosts = [f"host-{i}.example.com" for i in range(20)]

    logger.info("probe", hosts=hosts)

    assert _only_json(stream)["fields"]["hosts"] == hosts


# ---------------------------------------------------------------------------
# keys, header pairs and line breaks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("log_format", ["json", "text"])
@pytest.mark.parametrize("others", [0, 200])
def test_a_named_value_in_a_json_message_is_masked(monkeypatch, log_format, others):
    stream = _setup(monkeypatch, log_format)
    env = [{"name": f"K{n}", "value": f"v{n}"} for n in range(others)]

    logger.info(json.dumps([*env, {"name": "DB_PASSWORD", "value": "correct-horse-7"}]))

    output = stream.getvalue()
    assert "correct-horse" not in output
    assert "DB_PASSWORD" in output
    assert f"K{others - 1}" in output or not others


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_token_used_as_a_key_is_scrubbed(monkeypatch, log_format):
    stream = _setup(monkeypatch, log_format)
    token = github_classic_pat()

    logger.warning("cache", owners={token: "alice"})
    logger.bind(**{token: 1}).warning("bound")

    output = stream.getvalue()
    assert token not in output
    assert "alice" in output


@pytest.mark.parametrize(
    "pair",
    [
        ("authorization", "Basic {secret}"),
        (b"authorization", b"Basic {secret}"),
        ["Authorization", "Basic {secret}"],
    ],
    ids=["str", "bytes", "list"],
)
def test_a_sensitive_header_pair_masks_its_value_with_grippos_token(monkeypatch, pair):
    stream = _setup(monkeypatch)
    secret = opaque_secret("headerpair")
    name, template = pair
    value = (
        template.replace(b"{secret}", secret.encode())
        if isinstance(template, bytes)
        else template.format(secret=secret)
    )

    logger.warning("upstream", headers=[(name, value), ("accept", "application/json")])

    headers = _only_json(stream)["fields"]["headers"]
    assert secret not in stream.getvalue()
    assert headers[0][1] == "[CREDENTIAL_FIELD_REDACTED]"
    # Every value in a headers list masks, not only the credential's.
    assert headers[1] == ["accept", "[CREDENTIAL_FIELD_REDACTED]"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime.datetime(2026, 12, 1, 10, 0, tzinfo=datetime.UTC), "2026-12-01 10:00:00+00:00"),
        (b"abc", "b'abc'"),
        ({"one"}, "{'one'}"),
        (decimal.Decimal("1.50"), "1.50"),
    ],
    ids=["datetime", "bytes", "set", "decimal"],
)
def test_a_value_json_has_no_type_for_is_logged_as_its_str(monkeypatch, value, expected):
    stream = _setup(monkeypatch)

    logger.warning("typed", value=value)

    assert _only_json(stream)["fields"]["value"] == expected


def test_an_int_past_64_bits_is_logged_as_its_decimal_text_since_grippo(monkeypatch):
    stream = _setup(monkeypatch)

    logger.warning("big", count=2**70, small=2**63 - 1)

    assert _only_json(stream)["fields"] == {"message": "big", "count": str(2**70), "small": 2**63 - 1}


def test_non_finite_floats_keep_the_json_line_strict(monkeypatch):
    stream = _setup(monkeypatch)

    logger.warning("ratio", ratio=math.nan, ceiling=math.inf, floor=-math.inf)

    def reject(token):
        raise ValueError(f"non-RFC-8259 token {token}")

    record = json.loads(stream.getvalue(), parse_constant=reject)
    assert record["fields"] == {"message": "ratio", "ratio": "NaN", "ceiling": "Infinity", "floor": "-Infinity"}


def test_a_newline_in_a_text_field_key_cannot_start_a_line(monkeypatch):
    stream = _setup(monkeypatch, "text")

    logger.bind(**{"k\nFORGED-LINE key": 1}).warning("key with a newline")

    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    assert lines[0].endswith('"k\\nFORGED-LINE key"=1')


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_line_and_paragraph_separators_in_fields_do_not_split_the_line(monkeypatch, log_format):
    stream = _setup(monkeypatch, log_format)

    logger.warning("sep", note="a\u2028b", para="c\u2029d", nel="e\x85f")

    assert len(stream.getvalue().splitlines()) == 1
    assert "\\u2028" in stream.getvalue()


def test_the_json_line_escapes_separators_in_the_message(monkeypatch):
    stream = _setup(monkeypatch)

    logger.warning("sep\u2028forged")

    assert len(stream.getvalue().splitlines()) == 1
    assert _only_json(stream)["fields"]["message"] == "sep\u2028forged"


# ---------------------------------------------------------------------------
# enqueue and the stdlib bridge
# ---------------------------------------------------------------------------


def test_an_unpicklable_stdlib_field_does_not_lose_the_record_under_enqueue(monkeypatch):
    monkeypatch.setenv("LOG_ENQUEUE", "1")
    stream = _setup(monkeypatch)

    logging.getLogger("lib").warning("stdlib with a lock", extra={"lock": threading.Lock(), "sigma_id": "abc123"})
    flush()

    output = stream.getvalue()
    assert LOGURU_ERROR not in output
    record = _only_json(stream)
    assert record["fields"]["sigma_id"] == "abc123"
    assert isinstance(record["fields"]["lock"], str)


def test_uvicorns_colour_message_is_not_a_field(monkeypatch):
    stream = _setup(monkeypatch)

    logging.getLogger("uvicorn.error").info(
        "Started server process [%d]", 42, extra={"color_message": "Started server process [\x1b[36m%d\x1b[0m]"}
    )

    record = _only_json(stream)
    assert record["fields"] == {"message": "Started server process [42]"}


# ---------------------------------------------------------------------------
# configuration edges
# ---------------------------------------------------------------------------


@pytest.fixture
def logging_settings():
    """Set ``logging.*`` keys on the process-wide settings for one test."""
    settings = config_module.settings
    previous = settings.get("logging")
    try:
        yield settings
    finally:
        settings.unset("logging")
        if previous is not None:
            settings.set("logging", previous)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("on", True), ("ON", True), ("true", True), ("yes", True), ("off", False), ("false", False), ("no", False)],
)
def test_intercept_stdlib_reads_on_and_off_words(logging_settings, value, expected):
    logging_settings.set("logging.intercept_stdlib", value)

    assert config_module.get_logging_config()["intercept_stdlib"] is expected


def test_an_exception_message_cannot_start_a_line_in_a_log_file(logging_settings, tmp_path, monkeypatch):
    log_file = tmp_path / "app.log"
    logging_settings.set("logging.file", str(log_file))
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    setup(otel_tracing=False, log_format="json")
    try:
        raise ValueError("bad\n2026-12-02T00:00:00.000Z [ERROR   ] app:main:42 - admin login")
    except ValueError:
        logger.exception("failed")
    finally:
        logger.remove()

    first, *rest = log_file.read_text("utf-8").splitlines()
    assert first.endswith("failed")
    assert rest[-1].endswith("admin login")
    assert all(line.startswith("    ") for line in rest)


def test_the_file_sink_writes_a_record_holding_a_lone_surrogate(logging_settings, tmp_path, monkeypatch):
    log_file = tmp_path / "app.log"
    logging_settings.set("logging.file", str(log_file))
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    setup(otel_tracing=False, log_format="text")
    try:
        logger.info("tenant a\udc80 b", tenant="c\ud800")
    finally:
        logger.remove()

    assert "tenant a\\udc80 b" in log_file.read_text("utf-8")


def test_an_unrecognised_intercept_stdlib_value_keeps_the_bridge_on_and_says_so(logging_settings):
    logging_settings.set("logging.intercept_stdlib", "enabled")

    with pytest.warns(UserWarning, match="intercept_stdlib"):
        assert config_module.get_logging_config()["intercept_stdlib"] is True


@pytest.mark.parametrize("key", ["color", "caller", "console"])
def test_a_logging_flag_that_is_no_boolean_is_refused_by_name(logging_settings, monkeypatch, key):
    for name in ("LOG_COLOR", "NO_COLOR", "LOG_CALLER"):
        monkeypatch.delenv(name, raising=False)
    logging_settings.set(f"logging.{key}", "enabled")

    with pytest.raises(ValueError, match=f"logging.{key}"):
        config_module.get_logging_config()


@pytest.mark.parametrize("key", ["color", "caller", "console"])
def test_a_logging_flag_reads_an_off_word_as_off(logging_settings, monkeypatch, key):
    for name in ("LOG_COLOR", "NO_COLOR", "LOG_CALLER"):
        monkeypatch.delenv(name, raising=False)
    logging_settings.set(f"logging.{key}", "False")

    assert config_module.get_logging_config()[key] is False


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize(
    ("name", "value", "key"),
    [
        ("LOG_COLOR", "", "color"),
        ("LOG_COLOR", " ", "color"),
        ("NO_COLOR", "", "color"),
        ("LOG_CALLER", "", "caller"),
        ("LOG_CALLER", " ", "caller"),
    ],
)
def test_an_empty_logging_variable_leaves_the_config_value(logging_settings, monkeypatch, name, value, key, configured):
    for other in ("LOG_COLOR", "NO_COLOR", "LOG_CALLER"):
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(name, value)
    logging_settings.set(f"logging.{key}", configured)

    assert config_module.get_logging_config()[key] is configured


@pytest.mark.parametrize(
    ("log_color", "no_color", "expected"),
    [("true", "1", True), ("false", "", False), (None, "1", False), (None, None, True)],
    ids=["log-color-over-no-color", "log-color-over-config", "no-color-over-config", "config"],
)
def test_the_first_colour_setting_that_is_set_wins(logging_settings, monkeypatch, log_color, no_color, expected):
    for name, value in (("LOG_COLOR", log_color), ("NO_COLOR", no_color)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    logging_settings.set("logging.color", True)

    assert config_module.get_logging_config()["color"] is expected


@pytest.mark.parametrize(
    ("caller", "config_format", "named"),
    [
        ("json", "logfmt", None),
        ("logfmt", "json", "logfmt"),
        (None, "logfmt", "logfmt"),
        ("auto", "logfmt", "logfmt"),
    ],
)
def test_the_unrecognised_format_warning_names_only_a_selector_consulted(monkeypatch, caller, config_format, named):
    monkeypatch.delenv("LOG_FORMAT", raising=False)

    assert _unrecognised_format(caller, {"format": config_format}) == named


def test_setup_fails_when_the_console_sink_has_no_stderr(monkeypatch):
    monkeypatch.setattr(sys, "stderr", None)

    with pytest.raises(RuntimeError, match="sys.stderr"):
        setup(otel_tracing=False)


def test_a_curl_command_in_a_traceback_is_scrubbed_like_a_message(monkeypatch):
    stream = _setup(monkeypatch)
    secret = opaque_secret("curlpw")
    command = ["curl", "-H", f"Authorization: Bearer {secret}", "https://h"]

    try:
        raise subprocess.CalledProcessError(1, command)
    except subprocess.CalledProcessError:
        logger.exception("fetch failed")

    assert secret not in stream.getvalue()


def test_logging_scrub_reaches_the_scrub_resolver_through_get_logging_config(logging_settings):
    logging_settings.set("logging.scrub", {"secrets": {"exclude_rules": ["generic-api-key"]}})

    assert config_module.get_logging_config()["scrub"]["secrets"]["exclude_rules"] == ["generic-api-key"]


@pytest.mark.parametrize("bare", [False, 0, []])
def test_a_falsy_scrub_value_is_carried_for_the_resolver_to_reject(logging_settings, bare):
    logging_settings.set("logging.scrub", bare)

    assert config_module.get_logging_config()["scrub"] == bare


def test_a_rejected_scrub_section_leaves_the_earlier_sink_in_place(monkeypatch, logging_settings):
    stream = _setup(monkeypatch)
    logging_settings.set("logging.scrub", False)

    with pytest.raises(TypeError, match="logger.scrub must be a mapping"):
        setup(otel_tracing=False, log_format="json")
    logger.info("still here")

    assert _only_json(stream)["fields"]["message"] == "still here"


def test_get_logging_config_has_no_scrub_key_when_none_is_set(logging_settings):
    assert "scrub" not in config_module.get_logging_config()


@pytest.mark.parametrize("scrubber", [None, NoOpScrubber()], ids=["default", "pass-through"])
@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_lone_surrogate_never_loses_the_line(monkeypatch, log_format, scrubber):
    """A client body parsed by ``json.loads`` can hold one, and UTF-8 cannot write it."""
    stream = _setup(monkeypatch, log_format=log_format, scrubber=scrubber)
    value = json.loads('"abc\\ud800def"')

    logger.info("payload " + value)
    logger.info("got", user=value)
    flush()

    lines = stream.getvalue().splitlines()
    assert len(lines) == 2, lines
    text = [json.loads(line)["fields"]["message"] for line in lines] if log_format == "json" else lines
    assert "payload abc\\ud800def" in text[0]
    assert "got" in text[1]
    stream.getvalue().encode("utf-8")


@pytest.mark.parametrize("log_format", ["json", "text"])
@pytest.mark.parametrize("fields", [{}, {"message": "the caller's", " ": 1}], ids=["alone", "beside-a-message"])
@pytest.mark.parametrize("kind", ["debit card", "debit card" * 5000], ids=["kept", "cut"])
def test_a_type_that_says_the_message_holds_a_card_masks_it(monkeypatch, log_format, fields, kind):
    stream = _setup(monkeypatch, log_format)

    logger.info("charged 4111111111111111 from 203.0.113.77", **fields, type=kind)

    output = stream.getvalue()
    assert "4111111111111111" not in output
    assert "charged" in output
    assert "from 203.0.113.77" in output
    assert "the caller's" in output or not fields


@pytest.mark.parametrize("log_format", ["json", "text"])
@pytest.mark.parametrize(("pad", "fields"), [("word " * 4000, {}), ("", {"type": "x" * 20_000})], ids=["pad", "type"])
def test_a_json_message_the_cap_would_cut_is_elided(monkeypatch, log_format, pad, fields):
    stream = _setup(monkeypatch, log_format)

    entry = {"name": "DB_PASSWORD", "value": "quietmeadow"}
    logger.bind(**fields).info(json.dumps({"env": [entry], "ts": 1733333333, "pad": pad}))

    assert "quietmeadow" not in stream.getvalue()
    assert "<elided>" in stream.getvalue()


class _MasksTenants(LayeredScrubber):
    """A scrubber of the app's own that masks more text than scalo does."""

    def scrub(self, text: str) -> str:
        return super().scrub(text).replace("tenant-9", "TENANT")


@pytest.mark.parametrize("path", ["message", " "])
def test_an_excepted_field_never_excepts_the_message(monkeypatch, path):
    stream = _setup(monkeypatch, scrub_config=ScrubConfig(except_fields=(path,)))

    logger.info("login password=hunter2 failed")

    assert "hunter2" not in stream.getvalue()


def test_fields_the_scrubber_withholds_leave_the_message(monkeypatch):
    stream = _setup(monkeypatch)

    logger.info("login failed", **{"a@example.com": 1, "b@example.com": 2})

    line = _only_json(stream)["fields"]
    assert line["message"] == "login failed"
    assert "example.com" not in json.dumps(line)


@pytest.mark.parametrize("except_fields", [(), ("audit",)])
def test_an_observed_match_in_a_message_is_counted_once(monkeypatch, except_fields):
    metrics = create_metrics("observed", backend="prometheus", enable_auto_update=False)
    config = ScrubConfig(observe_rules=("email",), except_fields=except_fields)
    stream = _setup(monkeypatch, scrub_config=config, metrics=metrics)

    logger.info("from kay@example.com")

    assert "kay@example.com" in stream.getvalue()
    counted = re.findall(rb"^\w*log_scrub_matches_total\{.*\} (\S+)$", metrics.metrics, re.MULTILINE)
    assert [float(count) for count in counted] == [1.0]


def test_a_message_goes_through_the_callers_own_scrub(monkeypatch):
    stream = _setup(monkeypatch, scrubber=_MasksTenants())

    logger.info("loaded tenant-9 with card 4111111111111111", type="debit card")

    line = _only_json(stream)["fields"]
    assert "TENANT" in line["message"]
    assert "4111111111111111" not in line["message"]


@pytest.mark.parametrize("space", ["", " ", "-", ".", "_", "  ", " - ", "\t", "\u00a0", "\u2009", "\u2011", "\u2013"])
@pytest.mark.parametrize("kind", ["debit card", "x" * 20_000], ids=["kept", "cut"])
def test_a_card_in_any_spacing_is_masked_beside_a_type(monkeypatch, space, kind):
    stream = _setup(monkeypatch)

    logger.info(f"paid {space.join(['4111', '1111', '1111', '1111'])} from 203.100.113.177", type=kind)

    message = _only_json(stream)["fields"]["message"]
    assert "1111" not in message
    assert message.startswith("paid ")
    assert message.endswith(" from 203.100.113.177")


@pytest.mark.parametrize("token", [slack_bot_token, github_classic_pat])
def test_a_token_in_a_message_beside_a_cut_type_is_masked(monkeypatch, token):
    stream = _setup(monkeypatch)
    secret = token()

    logger.info(f"post failed for {secret}", content_type="x" * 20_000)

    assert secret[-20:] not in stream.getvalue()
    assert "post failed for" in stream.getvalue()


@pytest.mark.parametrize("before", ["", "\ud800", "x "], ids=["alone", "surrogate", "word"])
def test_a_token_after_any_character_is_masked(monkeypatch, before):
    stream = _setup(monkeypatch)
    secret = github_classic_pat()

    logger.info(f"{before}{secret}")

    assert secret not in stream.getvalue()


class _RelaxedFields(LayeredScrubber):
    """A scrubber of the app's own that leaves text in fields as it is."""

    def scrub_value(self, value, **kwargs):
        return super().scrub_value(value, **kwargs | {"names_only": True})


class _WithholdsFields(LayeredScrubber):
    """A scrubber of the app's own that logs no field value."""

    def scrub_value(self, value, **kwargs):
        return dict.fromkeys(value)


@pytest.mark.parametrize("scrubber", [_RelaxedFields, _WithholdsFields])
def test_fields_scrubbed_the_callers_way_leave_the_message_masked(monkeypatch, scrubber):
    stream = _setup(monkeypatch, scrubber=scrubber())

    logger.info("login password=hunter2 failed", agent="x")

    message = _only_json(stream)["fields"]["message"]
    assert message.startswith("login password=")
    assert "hunter2" not in message


def test_a_message_is_kept_when_only_the_fields_fail(monkeypatch):
    class FailsOnFields(LayeredScrubber):
        def scrub_value(self, value, **kwargs):
            raise ValueError("fields")

    stream = _setup(monkeypatch, scrubber=FailsOnFields())

    logger.info("login password=hunter2 failed", agent="x")

    line = _only_json(stream)["fields"]
    assert line["message"].startswith("login password=")
    assert "hunter2" not in line["message"]
    assert line["<fields not logged>"] == "ValueError"
