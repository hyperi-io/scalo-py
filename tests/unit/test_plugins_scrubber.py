#  Project:   scalo
#  File:      tests/unit/test_plugins_scrubber.py
#  Purpose:   An app's own log scrubber, registered, picked by config, run and checked
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A scrubber plug-in from registration to the check, with one that masks the names of staff."""

import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import fields

import pytest
import yaml
from common.fake_secrets import github_classic_pat
from common.log_capture import StreamDouble, adopt_logger_config, plain
from loguru import logger

from scalo.cli import ServiceApp, ServiceError, VersionInfo
from scalo.logger import setup, span
from scalo.logger.scrub import LogLevelsConfig, ScrubConfig, build_scrubber
from scalo.logger.scrub_resolver import parse_scrub_config, resolve_scrubber
from scalo.metrics import create_metrics
from scalo.plugins import _SCRUB_SETTINGS as SCRUB_SETTINGS
from scalo.plugins import Plugins, check

TOKEN = github_classic_pat()
SECTION = {"names": ["Jane Citizen", "Jane"]}


class StaffNames:
    def __init__(self, section):
        self._names = section["names"]

    def scrub(self, text):
        for name in self._names:
            text = text.replace(name, "[STAFF_REDACTED]")
        return text


class _Fixed:
    """A scrubber that needs no section."""

    def __init__(self, _section=None):
        pass


class Raises(_Fixed):
    def scrub(self, _text):
        raise ValueError("Jane is on the list")


class ReturnsNone(_Fixed):
    def scrub(self, text):
        return None if text else text


class MasksEverything(_Fixed):
    def scrub(self, text):
        return "[ALL_REDACTED]" if text else text


class GrowsEachTime(_Fixed):
    def scrub(self, text):
        return text.replace("[STAFF", "[[STAFF").replace("Jane", "[STAFF]")


class MasksHex(_Fixed):
    def scrub(self, text):
        return re.sub("[0-9a-f]{32}", "[ID_REDACTED]", text)


class ChokesOnControls(_Fixed):
    def scrub(self, text):
        if "\x00" in text:
            raise ValueError("Jane is on the list")
        return text


class Trims(_Fixed):
    def scrub(self, text):
        return text.strip()


class CantBeBuilt:
    def __init__(self, _section):
        raise ValueError("Jane is on the list")


class SharesItsWork(_Fixed):
    """Keeps the text it works on where every thread writes it."""

    def __init__(self):
        self._together = threading.Barrier(20, timeout=60)

    def scrub(self, text):
        self._text = text
        if threading.current_thread().name.startswith("scalo-check"):
            self._together.wait()
        return self._text


def _plugins(**scrubbers):
    plugins = Plugins()
    for name, constructor in scrubbers.items():
        plugins.register_scrubber(name, constructor)
    return plugins


@pytest.fixture(autouse=True)
def _isolate(own_logger, monkeypatch):
    monkeypatch.setenv("LOG_ENQUEUE", "0")
    monkeypatch.setenv("STAFFAPP_LOG_ENQUEUE", "0")


@pytest.fixture
def stderr(monkeypatch):
    """Swap ``sys.stderr`` when called, because pytest puts its own back between a fixture and the test."""

    def swap():
        stream = StreamDouble(tty=False)
        monkeypatch.setattr("sys.stderr", stream)
        return stream

    return swap


@pytest.mark.parametrize(
    ("scrub", "masked"),
    [
        pytest.param({}, True, id="after-scalos-own"),
        pytest.param({"pii": {"enabled": False}, "secrets": {"enabled": False}}, True, id="the-only-layer"),
        pytest.param({"enabled": False}, False, id="scrubbing-off"),
        pytest.param({"observe_only": True}, False, id="observing"),
        pytest.param({"log_levels": {"info": False}}, False, id="level-off"),
    ],
)
def test_it_masks_what_scalos_own_scrubber_leaves(stderr, scrub, masked):
    stream = stderr()
    config = parse_scrub_config({**scrub, "type": "staff_names", "staff_names": {"NAMES": ["Jane"]}})
    setup(scrub_config=config, plugins=_plugins(staff_names=StaffNames), log_format="json", otel_tracing=False)
    try:
        raise RuntimeError("Jane's traceback")
    except RuntimeError:
        logger.opt(exception=True).info("Jane pushed", who=["Jane"], Jane=1, password="Jane-hunter2")

    line = stream.getvalue()
    logged = json.loads(line)["fields"]
    shown = "[STAFF_REDACTED]" if masked else "Jane"
    assert ("Jane" in line, "[STAFF_REDACTED]" in line) == (not masked, masked)
    assert logged["message"] == f"{shown} pushed"
    assert (logged["who"], logged[shown]) == ([shown], 1)
    assert f"RuntimeError: {shown}'s traceback" in logged["exception"]
    assert logged["password"] == "[CREDENTIAL_FIELD_REDACTED]"


def _log(stderr, scrubber, *, metrics=None, **config):
    """Set the logger up with one scrubber of the app's own, and return the stream it writes to."""
    stream = stderr()
    setup(
        scrub_config=ScrubConfig(type="mine", settings=SECTION, **config),
        plugins=_plugins(mine=scrubber),
        metrics=metrics,
        log_format="json",
        otel_tracing=False,
    )
    return stream


def test_scalos_own_rules_run_first(stderr):
    class SplitsTheToken(_Fixed):
        def scrub(self, text):
            return text.replace(TOKEN[:12], "x")

    stream = _log(stderr, SplitsTheToken)
    logger.info(f"pushed with {TOKEN}")
    assert "pushed with [GITHUB_PAT_REDACTED]" in stream.getvalue()


@pytest.mark.parametrize("counted", [False, True])
def test_no_cut_shows_part_of_a_name(stderr, counted):
    metrics = create_metrics("staff", backend="prometheus", enable_auto_update=False) if counted else None
    stream = _log(stderr, lambda _section: StaffNames({"names": ["Jane Citizen"]}), metrics=metrics)
    for shift in range(len("Jane Citizen ")):
        logger.info("x" * shift + " " + "Jane Citizen " * 5_000)

    lines = stream.getvalue().splitlines()
    assert len(lines) == len("Jane Citizen ")
    for logged in (json.loads(line)["fields"] for line in lines):
        assert logged["truncated"] is True
        assert "[STAFF_REDACTED] [STAFF_REDACTED]" in logged["message"]
    assert "Jane" not in stream.getvalue()
    assert "Citizen" not in stream.getvalue()


@pytest.mark.parametrize("registered", [True, False])
def test_a_number_and_names_masked_alike_all_reach_the_log(stderr, registered):
    masks = StaffNames({"names": ["Jane", "Bob", "Kay", "48213", "6.25", "True"]})
    if registered:
        stream = _log(stderr, lambda _section: masks)
    else:
        stream = stderr()
        setup(scrubber=masks, log_format="json", otel_tracing=False)
    logger.info("done", Jane=1, Bob=2.5, Kay=[3], badge=48213, rate=6.25, on=True)

    line = stream.getvalue()
    for field in (
        '"[STAFF_REDACTED]":1,',
        '"[STAFF_REDACTED]_2":2.5,',
        '"[STAFF_REDACTED]_3":[3],',
        '"badge":"[STAFF_REDACTED]"',
        '"rate":"[STAFF_REDACTED]"',
        '"on":true',
    ):
        assert field in line


def test_a_field_scalo_leaves_alone_still_goes_through_it(stderr):
    stream = _log(stderr, StaffNames, except_fields=("audit.*",))
    logger.info("done", audit={"by": f"Jane with {TOKEN}"})
    assert json.loads(stream.getvalue())["fields"]["audit"] == {"by": f"[STAFF_REDACTED] with {TOKEN}"}


def test_a_match_is_counted_once_beside_a_scrubber_that_trims(stderr):
    metrics = create_metrics("staff", backend="prometheus", enable_auto_update=False)
    stream = _log(stderr, Trims, metrics=metrics)
    logger.info("from kay@example.com", who="kay")

    assert "from [EMAIL_REDACTED]" in stream.getvalue()
    counted = re.findall(rb"^\w*log_scrub_matches_total\{.*\} (\S+)$", metrics.metrics, re.MULTILINE)
    assert [float(count) for count in counted] == [1.0]


def test_setup_reads_the_name_from_the_apps_config(stderr, tmp_path):
    stream = stderr()
    adopt_logger_config(tmp_path, scrub={"type": " staff_names ", "staff_names": SECTION})
    setup(plugins=_plugins(staff_names=StaffNames), log_format="json", otel_tracing=False)
    with span("order for Jane", clerk="Jane"):
        logger.info("Jane pushed")

    logged = json.loads(stream.getvalue())
    assert logged["fields"]["message"] == "[STAFF_REDACTED] pushed"
    assert logged["span"] == {"clerk": "[STAFF_REDACTED]", "name": "order for [STAFF_REDACTED]"}


def test_build_scrubber_takes_one_in_code():
    scrubber = build_scrubber(ScrubConfig(), then=StaffNames(SECTION))
    assert scrubber.scrub(f"Jane pushed {TOKEN}") == "[STAFF_REDACTED] pushed [GITHUB_PAT_REDACTED]"


@pytest.mark.parametrize("broken", [Raises, ReturnsNone])
def test_a_scrubber_that_fails_withholds_the_line(stderr, broken):
    stream = stderr()
    setup(
        scrub_config=ScrubConfig(type="broken", log_levels=LogLevelsConfig()),
        plugins=_plugins(broken=broken),
        log_format="json",
        otel_tracing=False,
    )
    logger.info("Jane pushed", who="Jane")
    assert "Jane" not in stream.getvalue()
    assert "not logged" in stream.getvalue()


@pytest.mark.parametrize(
    ("scrub", "error", "says"),
    [
        ({"type": "staff_name", "staff_name": SECTION}, ValueError, "under that name: staff_names"),
        ({"type": "staff_names", "staff_names": "Jane"}, TypeError, "logger.scrub.staff_names must be a mapping"),
        ({"type": "staff_names"}, KeyError, "names"),
        ({"type": "not_one"}, TypeError, "'not_one' returned a dict"),
    ],
)
def test_a_scrubber_config_cannot_use_is_an_error(scrub, error, says):
    plugins = _plugins(staff_names=StaffNames)
    if scrub["type"] == "not_one":
        plugins = _plugins(not_one=dict)
    with pytest.raises(error, match=says):
        resolve_scrubber(config_dict={"scrub": scrub}, plugins=plugins)


def test_with_no_plugins_the_error_says_there_are_none():
    with pytest.raises(ValueError, match="there are none"):
        resolve_scrubber(config_dict={"scrub": {"type": "staff_names"}})


@pytest.mark.parametrize(
    ("name", "refused"),
    [("staff", None), ("staff__names", "lowercase letters"), ("pii", "is a setting"), ("held", "already registered")],
)
def test_a_name_is_well_formed_and_never_taken_by_accident(name, refused):
    plugins = _plugins(held=StaffNames)
    if refused is None:
        plugins.register_scrubber(name, StaffNames)
        assert set(plugins.scrubber) == {"held", name}
        return
    with pytest.raises(ValueError, match=refused):
        plugins.register_scrubber(name, StaffNames)


def test_no_setting_can_be_a_name():
    assert {field.name for field in fields(ScrubConfig)} == SCRUB_SETTINGS


@pytest.mark.parametrize("module", ["scalo.plugins", "scalo.plugins.check"])
def test_importing_plugins_loads_no_scrubber(module):
    script = f"import sys, {module}; print('grippo' in sys.modules)"
    env = {name: value for name, value in os.environ.items() if not name.endswith("LOGGER_CONFIG")}
    ran = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    assert ran.stdout.strip() == "False"


def test_a_logger_set_up_on_import_withholds_lines_until_the_app_registers_its_scrubber(tmp_path):
    (tmp_path / "settings.yaml").write_text("logger: {scrub: {type: masks_all}}\n", encoding="utf-8")
    script = (
        "from scalo.logger import logger, setup\n"
        "from scalo.plugins import Plugins\n"
        "class MasksAll:\n"
        "    def __init__(self, _section): pass\n"
        "    def scrub(self, text): return text.replace('Jane', '[STAFF]')\n"
        "logger.info('early Jane')\n"
        "plugins = Plugins()\n"
        "plugins.register_scrubber('masks_all', MasksAll)\n"
        "setup(plugins=plugins, otel_tracing=False)\n"
        "logger.info('late Jane')\n"
    )
    env = {name: value for name, value in os.environ.items() if not name.endswith("LOGGER_CONFIG")}
    ran = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env
        | {"AUTO_LOGGER_CONFIG": "1", "LOG_ENQUEUE": "0", "LOG_FORMAT": "json", "LOG_LEVEL": "INFO", "DEBUG": ""},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    early, late = [json.loads(line) for line in ran.stderr.splitlines()]
    assert "exception" not in str(early)
    assert "late [STAFF]" in str(late)
    assert "Jane" not in ran.stdout + ran.stderr


_REST = ["examples", "twice", "marks", "concurrent"]


@pytest.mark.parametrize(
    ("scrubber", "examples", "broken", "says", "skipped"),
    [
        pytest.param(StaffNames(SECTION), ["order for Jane"], [], "", [], id="sound"),
        pytest.param(StaffNames(SECTION), [], [], "", ["examples"], id="no-examples"),
        pytest.param(StaffNames({"names": ["service", "logged"]}), ["a service"], [], "", [], id="masks-plain-words"),
        pytest.param(StaffNames(SECTION), ["Jane", "Joan"], ["examples"], "example 2 came back", [], id="misses-one"),
        pytest.param(Raises(), ["Jane"], ["text"], "ValueError at test_plugins_scrubber.py:", _REST, id="raises"),
        pytest.param(ChokesOnControls(), ["Jane"], ["text"], "ValueError at", _REST, id="chokes-on-controls"),
        pytest.param(ReturnsNone(), ["Jane"], ["text"], "scrub returned a NoneType", _REST, id="no-text"),
        pytest.param(MasksEverything(), ["Jane"], ["marks"], "it changed '[EMAIL_REDACTED]'", [], id="masks-all"),
        pytest.param(MasksHex(), ["a" * 32], ["marks"], "it changed '[EMAIL_a3f5", [], id="masks-hex"),
        pytest.param(GrowsEachTime(), ["Jane"], ["twice"], "a second scrub changed it", [], id="grows"),
        pytest.param(
            SharesItsWork(), [], ["concurrent"], "of 20 got another answer", ["examples"], id="shares-its-work"
        ),
    ],
)
def test_the_check_names_the_rule_a_scrubber_breaks(scrubber, examples, broken, says, skipped):
    results = check.scrubber(scrubber, examples)
    assert [result.id for result in results if result.failed] == broken
    assert says in "".join(result.detail for result in results if result.failed)
    left_out = {result.id: result.detail for result in results if result.outcome is check.Outcome.SKIPPED}
    assert list(left_out) == skipped
    if skipped == _REST:
        assert set(left_out.values()) == {"it didn't take the text"}
    assert not [result for result in results for text in (*examples, "Jane") if text in str(result)]


@pytest.mark.parametrize(
    ("scrub", "says"),
    [
        ("staff_names", r"logger\.scrub must be a mapping"),
        ({"type": "staff_names", "staff_names": "Jane"}, r"logger\.scrub\.staff_names must be a mapping"),
    ],
)
def test_the_check_says_which_section_is_no_mapping(scrub, says):
    plugins = _plugins(staff_names=StaffNames)
    plugins.register_secrets("drawer", lambda _section: None)
    config = {"logger": {"scrub": scrub}, "secrets": {"drawer": {}}}
    with pytest.raises(TypeError, match=says):
        check.run(plugins, config)
    with pytest.raises(ValueError, match="no entry of secrets.sources"):
        check.run(plugins, config, "drawer")


@pytest.mark.parametrize(
    ("scrub", "says"),
    [({"TYPE": "fixed"}, []), ({"staff_names": "Jane"}, ["logger.scrub.staff_names must be a mapping of settings"])],
)
def test_the_check_finds_a_scrubber_whatever_the_case_of_its_key(scrub, says):
    results = check.run(_plugins(staff_names=StaffNames, fixed=Trims), {"logger": {"scrub": scrub}})
    assert len(results) == 5
    assert [result.detail for result in results if result.failed] == says


class _App(ServiceApp):
    name = "staff-app"
    env_prefix = "STAFFAPP"
    serve_observability = False

    def version_info(self):
        return VersionInfo(self.name, "1.0.0")

    def plugins(self):
        return _plugins(staff_names=StaffNames, broken=MasksEverything, unbuilt=CantBeBuilt)

    def run_service(self, config):
        logger.info("Jane started")
        raise ServiceError("Jane stopped it")


@pytest.mark.parametrize(
    ("command", "scrub", "code", "says"),
    [
        (["run"], {"type": "staff_names", "staff_names": SECTION}, 1, "[STAFF_REDACTED] stopped it"),
        (["run"], {"type": "staff_name"}, 1, "logger.scrub.type is 'staff_name'"),
        (["config-check"], {"type": "staff_names", "staff_names": SECTION}, 0, "configuration is valid"),
        (["config-check"], {"type": "staff_name"}, 1, "logger.scrub.type is 'staff_name'"),
        (["plugins", "check"], {"type": "staff_names", "staff_names": SECTION}, 0, "4 checks passed, 1 skipped"),
        (["plugins", "check"], {"staff_names": SECTION}, 0, "4 checks passed, 1 skipped"),
        (["plugins", "check", "broken"], {"broken": {}}, 1, "1 of 5 checks failed"),
        (["plugins", "check"], {"type": " broken "}, 1, "1 of 5 checks failed"),
        (["plugins", "check"], {"type": "unbuilt"}, 1, "FAILED: ValueError at test_plugins_scrubber.py:"),
        (["plugins", "check"], {"type": "unbuilt", "staff_names": SECTION}, 1, "1 of 10 checks failed"),
        (["plugins", "check", "staff_names"], {"type": "unbuilt", "staff_names": SECTION}, 0, "4 checks passed"),
        (["plugins", "check"], {}, 1, "no section for any registered plug-in"),
        (["plugins", "check", "broken"], {}, 1, "config has no logger.scrub.broken"),
        (["plugins", "check"], {"type": "staff_names"}, 1, "FAILED: KeyError at test_plugins_scrubber.py:"),
    ],
)
def test_a_service_logs_through_its_own_scrubber_and_checks_it(stderr, tmp_path, capsys, command, scrub, code, says):
    stream = stderr()
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump({"logger": {"scrub": scrub}}), encoding="utf-8")
    with pytest.raises(SystemExit) as ended:
        _App().cli([*command, "--config", str(settings)])

    output = " ".join(plain(capsys.readouterr().out + stream.getvalue()).split())
    assert ended.value.code == code, output
    assert says in output
    assert "Jane" not in output
    if command == ["run"] and scrub.get("staff_names"):
        assert "[STAFF_REDACTED] started" in output
        assert "init failed" not in output


class _OneScrubberApp(_App):
    """Takes its scrubber from a test."""

    def __init__(self, scrubber):
        super().__init__()
        self._scrubber = scrubber

    def plugins(self):
        return _plugins(mine=self._scrubber)


def _run(app, stream, tmp_path):
    settings = tmp_path / "settings.yaml"
    settings.write_text("logger: {scrub: {type: mine}}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as ended:
        app.cli(["run", "--config", str(settings)])
    assert ended.value.code == 1
    return " ".join(plain(stream.getvalue()).split())


@pytest.mark.parametrize(("scrubber", "logged"), [(StaffNames, "badge [STAFF_REDACTED]"), (CantBeBuilt, "not logged")])
def test_what_a_checked_plug_in_logs_is_masked_or_withheld(stderr, tmp_path, scrubber, logged):
    class _Talks(_OneScrubberApp):
        def plugins(self):
            from scalo.config import settings

            # Read here, because an app may build its plug-ins from its config.
            name = settings.get("badge")
            plugins = super().plugins()
            plugins.register_secrets("talker", lambda _section: logger.info(f"badge {name}"))
            return plugins

    stream = stderr()
    settings = tmp_path / "settings.yaml"
    config = {
        "badge": "Jane",
        "logger": {"scrub": {"type": "mine", "mine": SECTION}},
        "secrets": {"talker": {}, "sources": {"db": {"provider": "talker", "path": "db"}}},
    }
    settings.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(SystemExit):
        _Talks(scrubber).cli(["plugins", "check", "--config", str(settings)])
    assert logged in stream.getvalue()
    assert "Jane" not in stream.getvalue()


def test_an_error_its_scrubber_fails_on_is_withheld_from_stderr(stderr, tmp_path):
    printed = _run(_OneScrubberApp(Raises), stderr(), tmp_path)
    assert "(message withheld: the scrubber failed with ValueError)" in printed
    assert "Jane" not in printed


def test_a_logger_rebuilt_without_metrics_keeps_it(stderr, tmp_path):
    built = []

    def fails_the_second_time(_section):
        built.append(1)
        if len(built) == 2:
            raise ValueError("the staff file is locked")
        return StaffNames(SECTION)

    printed = _run(_OneScrubberApp(fails_the_second_time), stderr(), tmp_path)
    assert "scrub-metrics logger re-init failed: the staff file is locked" in printed
    assert "metrics initialisation failed" not in printed
    assert "[STAFF_REDACTED] started" in printed
    assert "Jane" not in printed


def test_env_vars_pick_it_and_set_its_section(stderr, monkeypatch, tmp_path):
    stream = stderr()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STAFFAPP_LOGGER__SCRUB__TYPE", "staff_names")
    monkeypatch.setenv("STAFFAPP_LOGGER__SCRUB__STAFF_NAMES__NAMES", '@json ["Jane"]')
    with pytest.raises(SystemExit):
        _App().cli(["run"])
    assert "[STAFF_REDACTED] started" in stream.getvalue()
    assert "Jane" not in stream.getvalue()
