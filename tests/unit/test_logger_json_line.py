#  Project:   scalo
#  File:      tests/unit/test_logger_json_line.py
#  Purpose:   The JSON log line is scalo-rs's, byte for byte, spans included
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""scalo-py prints scalo-rs's JSON log line, pinned by tests/fixtures/json_log_line_parity.json."""

import json
import re
import sys
from pathlib import Path

import pytest
from common.grippo_panics import PanicError
from common.log_capture import LOGGER_ENV_VARS, StreamDouble, adopt_logger_config, preserved_stdlib_logging
from loguru import logger

from scalo.logger.logger import _pod_fields, flush, log, setup, span
from scalo.logger.scrub import LayeredScrubber, ScrubConfig

LOGGER_MODULE = sys.modules["scalo.logger.logger"]
FIXTURES = Path(__file__).parents[1] / "fixtures"
FIXTURE = json.loads((FIXTURES / "json_log_line_parity.json").read_text("utf-8"))
FIELDS = json.loads((FIXTURES / "json_log_fields_parity.json").read_text("utf-8"))
LINE_CAP = json.loads((FIXTURES / "json_log_line_cap.json").read_text("utf-8"))["rows"]

# The fixture's tracing level names, as loguru names them.
_LOGURU_LEVEL = {"WARN": "WARNING"}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    for name in LOGGER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    # setup() replaces both for span(), and monkeypatch puts them back.
    monkeypatch.setattr(LOGGER_MODULE, "_span_scrubber", None)
    monkeypatch.setattr(LOGGER_MODULE, "_span_max_bytes", 16_000)
    with preserved_stdlib_logging():
        yield
        logger.remove()


@pytest.fixture
def exported(monkeypatch):
    """Return a function that returns the OpenTelemetry spans ended so far."""
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *_args, **_kwargs: provider.get_tracer(name))
    return exporter.get_finished_spans


def _setup(monkeypatch, **kwargs) -> StreamDouble:
    stream = StreamDouble(False)
    monkeypatch.setattr(sys, "stderr", stream)
    setup(log_format="json", level="TRACE", otel_tracing=False, intercept_stdlib=False, **kwargs)
    return stream


def _lines(stream: StreamDouble) -> list[dict]:
    flush()
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_the_line_is_scalo_rs_line_byte_for_byte(monkeypatch):
    stream = _setup(monkeypatch, service_name=FIXTURE["service"], service_version=FIXTURE["version"])
    event, outer = FIXTURE["event"], FIXTURE["span"]
    at_target = logger.patch(lambda record: record.update(name=event["target"]))
    level = _LOGURU_LEVEL.get(event["level"], event["level"])

    with span(outer["name"], **outer["fields"]):
        line_number = sys._getframe().f_lineno + 1
        at_target.log(level, event["message"], **event["fields"])

    flush()
    (line,) = stream.getvalue().splitlines()
    expected = (
        FIXTURE["line"]
        .replace("{timestamp}", json.loads(line)["timestamp"])
        .replace("{filename}", json.dumps(__file__)[1:-1])
        .replace("{line_number}", str(line_number))
    )
    pod = "".join(f',"{key}":{json.dumps(value)}' for key, value in _pod_fields().items())
    assert line == f"{expected[:-1]}{pod}}}"
    assert json.loads(line)["timestamp"].endswith("Z")


@pytest.mark.parametrize("row", FIXTURE["messages"], ids=[row["name"] for row in FIXTURE["messages"]])
def test_a_message_prints_with_scalo_rs_escapes(monkeypatch, row):
    stream = _setup(monkeypatch)
    logger.info(row["message"])

    flush()
    (line,) = stream.getvalue().splitlines()
    assert f'"message":{row["json"]}' in line


def test_each_loguru_level_prints_under_tracing_name(monkeypatch):
    stream = _setup(monkeypatch)
    for level in ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"):
        logger.log(level, level)

    printed = {line["fields"]["message"]: line["level"] for line in _lines(stream)}
    assert [printed[name] for name in ("TRACE", "DEBUG", "INFO", "WARNING", "ERROR")] == FIXTURE["levels"]
    assert printed["SUCCESS"] == "INFO"
    assert printed["CRITICAL"] == "ERROR"


@pytest.mark.parametrize("enqueue", ["0", "1"], ids=["direct", "enqueued"])
def test_nested_spans_print_innermost_and_every_open_span(monkeypatch, enqueue):
    monkeypatch.setenv("LOG_ENQUEUE", enqueue)
    stream = _setup(monkeypatch)

    logger.info("before")
    with span("request", request_id="r-1"), span("batch", batch_id="b-7", password="hunter2"):
        logger.info("inside")
    logger.info("after")

    before, inside, after = _lines(stream)
    batch = {"batch_id": "b-7", "password": "[CREDENTIAL_FIELD_REDACTED]", "name": "batch"}
    assert inside["span"] == batch
    assert inside["spans"] == [{"request_id": "r-1", "name": "request"}, batch]
    assert not {"span", "spans"} & set(before)
    assert not {"span", "spans"} & set(after)
    assert "hunter2" not in json.dumps(inside)


def test_no_service_and_no_pod_leaves_the_root_keys_out(monkeypatch):
    for name in ("POD_NAME", "POD_NAMESPACE", "NODE_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(LOGGER_MODULE, "_pod_fields", dict)
    stream = _setup(monkeypatch)

    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("failed")

    (line,) = _lines(stream)
    assert list(line) == ["timestamp", "level", "fields", "target", "filename", "line_number"]
    assert list(line["fields"]) == ["message", "exception"]
    assert "ValueError: boom" in line["fields"]["exception"]


@pytest.mark.parametrize(
    ("env", "container", "namespace_file", "expected"),
    [
        pytest.param(
            {"POD_NAME": "p", "POD_NAMESPACE": "ns", "NODE_NAME": "n"},
            True,
            None,
            {"pod_name": "p", "namespace": "ns", "node_name": "n"},
            id="all-set",
        ),
        pytest.param({"HOSTNAME": "h"}, True, "from-sa\n", {"pod_name": "h", "namespace": "from-sa"}, id="container"),
        pytest.param({"HOSTNAME": "h"}, False, None, {}, id="bare-metal-ignores-hostname"),
        pytest.param({"POD_NAME": ""}, False, None, {"pod_name": ""}, id="empty-is-still-set"),
    ],
)
def test_pod_keys_follow_scalo_rs_runtime_context(monkeypatch, tmp_path, env, container, namespace_file, expected):
    module = LOGGER_MODULE

    for name in ("POD_NAME", "POD_NAMESPACE", "NODE_NAME", "HOSTNAME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("scalo.config.config.detect_environment", lambda: "kubernetes" if container else "bare_metal")
    sa_file = tmp_path / "namespace"
    if namespace_file is not None:
        sa_file.write_text(namespace_file, "utf-8")
    monkeypatch.setattr(module, "_SERVICE_ACCOUNT_NAMESPACE", str(sa_file))
    assert module._pod_fields() == expected


def test_a_span_opens_an_otel_span_scrubbed_as_a_log_line_is(monkeypatch, exported):

    url = "postgres://app:hunter2@db/x"
    with span(f"load {url}", batch_id="b-7", password="hunter2", rows=[1, 2], count=3, url=url, nested={"to": url}):
        pass

    (finished,) = exported()
    masked = "postgres://app:[CREDENTIAL_FIELD_REDACTED]@db/x"
    assert finished.name == f"load {masked}"
    assert dict(finished.attributes or {}) == {
        "batch_id": "b-7",
        "password": "[CREDENTIAL_FIELD_REDACTED]",
        "rows": "[1, 2]",
        "count": 3,
        "url": masked,
        "nested": json.dumps({"to": masked}),
    }


@pytest.mark.parametrize("fault", [RuntimeError, PanicError])
def test_a_span_whose_fields_cannot_be_scrubbed_runs_its_block_and_exports_none(monkeypatch, exported, fault):
    class Broken:
        def scrub(self, text: str) -> str:
            raise fault(text)

    # The package exports a `logger` object over its `logger` module.
    monkeypatch.setattr(sys.modules["scalo.logger.logger"], "_span_scrubber", Broken())
    ran = False
    with span("load postgres://app:hunter2@db/x", url="postgres://app:hunter2@db/x"):
        ran = True

    assert ran
    (finished,) = exported()
    assert finished.name == f"<not recorded: {fault.__name__} while scrubbing it>"
    assert dict(finished.attributes or {}) == {"fields": f"<not recorded: {fault.__name__} while scrubbing them>"}


@pytest.mark.parametrize("row", FIELDS["message_field"], ids=[row["name"] for row in FIELDS["message_field"]])
def test_a_field_named_message_is_renamed_as_scalo_rs_does(monkeypatch, row):
    stream = _setup(monkeypatch)
    (_, text), *own = row["fields"]

    logger.info(text, **dict(own))

    (line,) = _lines(stream)
    assert [[name, value] for name, value in line["fields"].items()] == row["want"]


@pytest.mark.parametrize("message", ["server replied <html> {x}", "</fg red> <level>"])
def test_log_with_a_colour_takes_any_message(monkeypatch, message):
    stream = _setup(monkeypatch)

    log(message, color="red")
    flush()

    (line,) = stream.getvalue().splitlines()
    assert json.loads(line)["fields"]["message"] == message


@pytest.mark.parametrize("rest", ["", " word" * 20_000], ids=["short", "over-the-cap"])
def test_a_span_records_an_escaping_exception_scrubbed(monkeypatch, exported, rest):
    _setup(monkeypatch)
    password = "FAKEPASSWORD"

    with pytest.raises(ConnectionError), span("db"):
        raise ConnectionError(f"cannot connect to postgres://app:{password}@db/x{rest}")

    (finished,) = exported()
    (event,) = finished.events
    attributes = dict(event.attributes or {})
    assert event.name == "exception"
    assert attributes["exception.type"] == "ConnectionError"
    masked = "cannot connect to postgres://app:[CREDENTIAL_FIELD_REDACTED]@db/x"
    message = str(attributes["exception.message"])
    assert message.startswith(masked) if rest else message == masked
    assert finished.status.status_code.name == "ERROR"
    assert finished.status.description == f"ConnectionError: {message}"
    # Cut before the scrub, whose mask is longer than the password.
    assert max(len(str(attributes[key])) for key in ("exception.message", "exception.stacktrace")) <= 16_100
    assert password not in message + str(attributes["exception.stacktrace"])


def test_a_long_span_is_cut_to_the_configured_line_and_marked(monkeypatch, exported, tmp_path):
    adopt_logger_config(tmp_path, max_line_bytes=4000)
    _setup(monkeypatch)

    with span("short", q="v"):
        pass
    with span("long", sql="word " * 2000):
        pass
    with span("name " * 2000):
        pass
    with pytest.raises(ValueError, match="word"), span("raises"):
        raise ValueError("word " * 2000)

    short, long, named, raises = exported()
    assert dict(short.attributes) == {"q": "v"}
    assert long.attributes["truncated"] is True
    assert 3000 < len(long.attributes["sql"]) <= 4000
    assert named.attributes["truncated"] is True
    assert 3000 < len(named.name) <= 4000
    assert raises.events[0].attributes["truncated"] is True
    assert "truncated" not in raises.attributes


def _cap_value(value):
    if not isinstance(value, dict):
        return value
    return "".join(map(_cap_value, value["parts"])) if "parts" in value else value["text"] * value["times"]


def _cap_fields(row) -> dict:
    fields = {}
    for name, value, *count in row["fields"]:
        whole = _cap_value(value)
        fields.update({f"{name}{at}": whole for at in range(count[0])} if count else {name: whole})
    return fields


def test_truncated_ends_the_fields_of_a_cut_record_with_a_traceback(monkeypatch):
    stream = _setup(monkeypatch)
    try:
        raise ValueError("bad")
    except ValueError:
        logger.bind(user="ann").exception("word " * 8000)

    flush()
    fields = json.loads(stream.getvalue())["fields"]
    assert list(fields) == ["message", "user", "exception", "truncated"]


@pytest.mark.parametrize("row", LINE_CAP, ids=[row["name"] for row in LINE_CAP])
def test_a_long_record_is_cut_as_scalo_rs_cuts_it(monkeypatch, row):
    stream = _setup(monkeypatch, service_name="a-service-with-a-long-name", service_version="12.34.56-rc.1")
    logged = _cap_fields(row)
    message = logged.pop("message")
    logger.bind(**logged).info(message)

    flush()
    line = stream.getvalue()
    fields = json.loads(line)["fields"]
    assert len(line.encode("utf-8")) <= 16_000
    assert fields["truncated"] is True
    assert not [text for text in row.get("never", ()) if text in line]
    for name, want in row["want"].items():
        whole = {"message": message, **logged}[name]
        if want == "whole":
            assert fields[name] == whole
        elif want == "cut":
            assert whole.startswith(fields[name])
            assert whole[len(fields[name])].isspace()
            assert len(fields[name]) > 64
        elif want == "gone":
            assert name not in fields
        else:
            assert fields[name] == want


def test_a_hash_token_beside_a_cut_type_keeps_its_digits(monkeypatch):
    monkeypatch.setenv("LOG_SCRUB_HASH_KEY", "a-key-of-over-sixteen-bytes")
    config = ScrubConfig(hash_redaction=True)
    scrubber = LayeredScrubber(config)
    tokens = {address: scrubber.scrub(address) for address in (f"user{at}@example.com" for at in range(200))}
    address, token = next(item for item in tokens.items() if re.search(r"\d{8}", item[1]))
    stream = _setup(monkeypatch, scrub_config=config)

    logger.bind(note=f"{address} ref 1733333333", content_type="the long type " * 3000).info("sent")

    assert _lines(stream)[0]["fields"]["note"] == f"{token} ref <elided>"


@pytest.mark.parametrize("where", ["dict", "span"])
def test_a_token_beside_a_cut_type_in_a_dict_or_span_is_scrubbed_before_its_digits_go(monkeypatch, where):
    token = "".join(["xo", "xb-12345678901-234567890123-", "AbCdEfGhIjKlMnOpQrStUvWx"])
    fields = {"why": f"post failed for {token}", "content_type": "the long type " * 3000}
    stream = _setup(monkeypatch)

    if where == "dict":
        logger.bind(spec=fields).info("sent")
        got = _lines(stream)[0]["fields"]["spec"]
    else:
        with span("load", **fields):
            logger.info("sent")
        got = _lines(stream)[0]["span"]

    assert got["why"] == "post failed for [SLACK_BOT_TOKEN_REDACTED]"
    assert got["content_type"] != fields["content_type"]
