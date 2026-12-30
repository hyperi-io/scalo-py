#  Project:   scalo
#  File:      tests/unit/test_plugins_kafka.py
#  Purpose:   An app's own Kafka provider, registered, looked up and checked
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A Kafka provider plug-in from registration to the check. Nothing here connects to a broker."""

import dataclasses
import json
import os
import re
import subprocess
import sys
from contextlib import nullcontext

import pytest

from scalo.cli.app import ServiceApp
from scalo.cli.version_info import VersionInfo
from scalo.config import adopt_config, get_config
from scalo.kafka import KafkaProvider
from scalo.kafka.providers import (
    KNOWN_PROVIDERS,
    AuthKind,
    KafkaProviderError,
    KnownProvider,
    SchemaRegistry,
    provider_config,
)
from scalo.kafka.toolconfig import Connection, emit_kafbat_cluster, emit_kcat, emit_librdkafka_properties
from scalo.plugins import Plugins, check

CONN = Connection("b1:9092", "app", "made-up", schema_registry_url="http://registry:8081")


class AutoMq(KafkaProvider):
    """The least a plug-in needs, and an override."""

    called = "automq"
    login = ("SASL_SSL", "SCRAM-SHA-256")
    tuning = {"socket.keepalive.enable": "true"}
    facts = KnownProvider.STRIMZI.capabilities()

    def __init__(self, **changed):
        vars(self).update(changed)

    def name(self):
        return self.called

    def auth(self):
        return self.login

    def capabilities(self):
        return self.facts

    def transport_overrides(self):
        return self.tuning


class WithARegistry(AutoMq):
    def schema_registry(self):
        return SchemaRegistry.CONFLUENT


def _plugins(provider=None):
    plugins = Plugins()
    plugins.register_kafka("automq", provider or AutoMq())
    return plugins


def test_a_registered_name_builds_a_config():
    built = provider_config("automq", "b1:9092", "app", "made-up", plugins=_plugins())
    assert built == {
        "socket.keepalive.enable": "true",
        "bootstrap.servers": "b1:9092",
        "security.protocol": "SASL_SSL",
        "sasl.mechanisms": "SCRAM-SHA-256",
        "sasl.username": "app",
        "sasl.password": "made-up",
    }


USES = {
    "provider_config": lambda plugins: provider_config("automq", "b1:9092", "app", "made-up", plugins=plugins),
    "emit_kcat": lambda plugins: emit_kcat("automq", CONN, plugins=plugins),
    "emit_kafbat_cluster": lambda plugins: emit_kafbat_cluster("automq", CONN, plugins=plugins),
}


@pytest.mark.parametrize("use", USES.values(), ids=USES)
@pytest.mark.parametrize(
    ("tuning", "says"),
    [
        *(
            ({key: "x"}, f"'automq' overrides {re.escape(key)}, which")
            for key in (
                "bootstrap.servers",
                "metadata.broker.list",
                "security.protocol",
                "Security.Protocol",
                "sasl.mechanism",
                "sasl.mechanisms",
                "sasl.username",
                "sasl.password",
                "sasl.oauthbearer.client.secret",
                "enable.sasl.oauthbearer.unsecure.jwt",
                "enable.ssl.certificate.verification",
                "ssl.endpoint.identification.algorithm",
                "ssl.cipher.suites",
                "ssl_ca",
                "https.ca.location",
                "tls",
            )
        ),
        ({"client.id": "app\nmetadata.broker.list=other:9092"}, "one line of text"),
        ({"client.id=a\nclient.id": "app"}, "one line of text"),
        ({" client.id": "app"}, "a librdkafka name"),
        ({"socket.timeout.ms": 5000}, "a dict of strings"),
        ([("client.id", "app")], "a dict of strings"),
    ],
)
def test_an_override_only_tunes(use, tuning, says):
    with pytest.raises(KafkaProviderError, match=says):
        use(_plugins(AutoMq(tuning=tuning)))


def test_the_tool_configs_take_a_registered_name():
    plugins = _plugins(WithARegistry())
    properties = emit_librdkafka_properties("automq", CONN, plugins=plugins)
    assert "socket.keepalive.enable=true\n" in properties
    assert "sasl.mechanisms=SCRAM-SHA-256\n" in properties
    assert emit_kcat("automq", CONN, plugins=plugins) == properties
    cluster = emit_kafbat_cluster("automq", CONN, plugins=plugins)
    assert (cluster["name"], cluster["schemaRegistry"]) == ("automq", "http://registry:8081")
    assert cluster["properties"] == {
        "security.protocol": "SASL_SSL",
        "sasl.mechanism": "SCRAM-SHA-256",
        "sasl.jaas.config": 'org.apache.kafka.common.security.scram.ScramLoginModule required username="app" password="made-up";',
    }


@pytest.mark.parametrize(
    ("login", "module"),
    [
        (("sasl_ssl", "plain"), "PlainLoginModule"),
        (("Sasl_Ssl", "scram-sha-512"), "ScramLoginModule"),
        (("plaintext", ""), None),
    ],
)
def test_a_login_in_lower_case_reaches_every_client_in_upper_case(login, module):
    provider = AutoMq(login=login, facts=AutoMq.facts if module else KnownProvider.PLAINTEXT.capabilities())
    protocol, mechanism = login[0].upper(), login[1].upper()
    built = provider_config("automq", "b1:9092", "app", "made-up", plugins=_plugins(provider))
    assert (built["security.protocol"], built.get("sasl.mechanisms", "")) == (protocol, mechanism)
    properties = emit_librdkafka_properties("automq", CONN, plugins=_plugins(provider)).splitlines()
    assert f"security.protocol={protocol}" in properties
    java = emit_kafbat_cluster("automq", CONN, plugins=_plugins(provider))["properties"]
    if module is None:
        assert java == {}
    else:
        assert f"sasl.mechanisms={mechanism}" in properties
        assert (java["security.protocol"], java["sasl.mechanism"]) == (protocol, mechanism)
        assert module in java["sasl.jaas.config"]
    assert [str(result) for result in check.kafka(provider) if result.outcome is not check.Outcome.OK] == []


def test_the_check_reads_no_certificate_of_this_machine(monkeypatch, tmp_path):
    monkeypatch.setenv("SSL_CERT_FILE", "/no/such/bundle.pem")
    settings = tmp_path / "settings.yaml"
    tls = {"ca_paths": ["/no/such/ca.pem"], "client_cert_path": "/no/such/c.pem", "client_key_path": "/no/such/k.pem"}
    settings.write_text(json.dumps({"kafka": {"tls": tls}}), encoding="utf-8")
    adopt_config(get_config(additional_files=[str(settings)], merge_existing=False, load_dotenv=False))
    assert [str(result) for result in check.kafka(AutoMq()) if result.outcome is not check.Outcome.OK] == []


def test_a_replaced_built_in_is_the_one_found():
    plugins = Plugins()
    plugins.replace_kafka("redpanda-cloud", AutoMq(called="redpanda-cloud"))
    built = provider_config("redpanda-cloud", "b1:9092", "app", "made-up", plugins=plugins)
    assert built["sasl.mechanisms"] == "SCRAM-SHA-256"
    assert provider_config("redpanda-cloud", "b1:9092", "app", "made-up")["sasl.mechanisms"] == "SCRAM-SHA-512"


@pytest.mark.parametrize(
    "use",
    [
        lambda plugins: provider_config("autmq", "b1:9092", "app", "made-up", plugins=plugins),
        lambda plugins: emit_kcat("autmq", CONN, plugins=plugins),
        lambda plugins: emit_kafbat_cluster("autmq", CONN, plugins=plugins),
    ],
    ids=["provider_config", "emit_kcat", "emit_kafbat_cluster"],
)
def test_an_unknown_name_lists_yours(use):
    with pytest.raises(KafkaProviderError, match=r"unknown kafka provider 'autmq'.*'strimzi'.*'automq'"):
        use(_plugins())
    with pytest.raises(KafkaProviderError, match="'strimzi'"):
        use(None)


def test_a_replaced_name_is_listed_once():
    plugins = Plugins()
    plugins.replace_kafka("msk", AutoMq(called="msk"))
    with pytest.raises(KafkaProviderError) as raised:
        provider_config("mks", "b1:9092", plugins=plugins)
    assert str(raised.value).count("'msk'") == 1


@pytest.mark.parametrize("module", ["scalo.plugins", "scalo.plugins.check"])
def test_importing_plugins_loads_no_kafka(module):
    script = f"import sys, {module}; print({{'scalo.kafka', 'confluent_kafka'}} & sys.modules.keys())"
    ran = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True
    )
    assert ran.stdout == "set()\n"


@pytest.mark.parametrize("use", USES.values(), ids=USES)
@pytest.mark.parametrize(
    ("login", "says"),
    [
        (("SASL_PLAINTEXT", "PLAIN"), "SASL_SSL"),
        (("sasl_plaintext", "plain"), "SASL_SSL"),
        (("SASL_PLAINTEXT", "OAuthBearer"), "SASL_SSL"),
        (("SASL_PLAINTEXT", ""), "SASL_PLAINTEXT requires a sasl.mechanism"),
    ],
)
def test_a_password_never_goes_out_in_the_clear(use, login, says):
    with pytest.raises(KafkaProviderError, match=says):
        use(_plugins(AutoMq(login=login)))


def test_a_provider_with_tls_and_no_login_keeps_its_tls():
    cluster = emit_kafbat_cluster("automq", CONN, plugins=_plugins(AutoMq(login=("SSL", ""))))
    assert cluster["properties"] == {"security.protocol": "SSL"}


@pytest.mark.parametrize(
    ("method", "name", "called", "refused"),
    [
        ("register_kafka", "warpstream", "warpstream", None),
        ("register_kafka", "warp-stream", "warp-stream", "lowercase letters"),
        ("register_kafka", "warpstream", "automq", "calls itself 'automq'"),
        ("register_kafka", "strimzi", "strimzi", "replace_kafka"),
        ("register_kafka", "automq", "automq", "already registered"),
        ("replace_kafka", "redpanda-no-tls", "redpanda-no-tls", None),
        ("replace_kafka", "msk", "automq", "calls itself 'automq'"),
        ("replace_kafka", "automq", "automq", "no built-in"),
    ],
)
def test_a_name_is_well_formed_and_never_taken_by_accident(method, name, called, refused):
    plugins = _plugins()
    with pytest.raises(ValueError, match=refused) if refused else nullcontext():
        getattr(plugins, method)(name, AutoMq(called=called))
    assert (name in plugins.kafka) is (refused is None or name == "automq")


def test_every_built_in_can_be_replaced():
    plugins = Plugins()
    for name in KNOWN_PROVIDERS:
        plugins.replace_kafka(name, AutoMq(called=name))
    assert sorted(plugins.kafka) == sorted(provider.value for provider in KnownProvider)


@pytest.mark.parametrize("provider", list(KnownProvider), ids=lambda provider: provider.value)
def test_every_built_in_keeps_the_rules(provider):
    assert [str(result) for result in check.kafka(provider) if result.outcome is not check.Outcome.OK] == []


def test_the_check_leaves_a_later_tls_client_its_versions():
    script = (
        "from scalo.kafka import KafkaProducer, openssl_floor\n"
        "from scalo.kafka.providers import KnownProvider, provider_config\n"
        "from scalo.plugins import check\n"
        "openssl_floor._PROBE_SECONDS = 50\n"
        "assert [r.outcome for r in check.kafka(KnownProvider.PLAINTEXT)] == [check.Outcome.OK] * 4\n"
        "KafkaProducer(provider_config('strimzi', '127.0.0.1:1', 'app', 'made-up'))\n"
        "print('built')\n"
    )
    # The test is about the order of the clients, whatever TLS file the machine names.
    env = {name: value for name, value in os.environ.items() if name != "OPENSSL_CONF"}
    ran = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert ran.stdout == "built\n", ran.stderr


_FACTS = AutoMq.facts
_REST = {"facts", "overrides", "client"}


@pytest.mark.parametrize(
    ("changed", "broken", "says"),
    [
        ({}, set(), ""),
        ({"login": ("PLAINTEXT", ""), "facts": dataclasses.replace(_FACTS, auth_kind=AuthKind.NONE)}, set(), ""),
        # A producer's setting and a consumer's go to both.
        ({"tuning": {"linger.ms": "50", "fetch.wait.max.ms": "100"}}, set(), ""),
        ({"login": ("SASL_PLAINTEXT", "PLAIN")}, {"auth"}, "never send PLAIN"),
        ({"login": "SASL_SSL"}, {"auth"}, "both strings"),
        ({"login": ("SASL_SSL", None)}, {"auth"}, "both strings"),
        ({"login": ("SASL_SSL", "made-up")}, {"auth"}, "that Kafka has"),
        ({"login": ("SASL_TLS", "SCRAM-SHA-512")}, {"auth"}, "that Kafka has"),
        ({"facts": {"managed": True}}, {"facts"}, "a dict where ProviderCapabilities belongs"),
        ({"facts": dataclasses.replace(_FACTS, auth_kind="made-up")}, {"facts"}, "a str where AuthKind belongs"),
        ({"facts": dataclasses.replace(_FACTS, managed="false")}, {"facts"}, "managed is a str"),
        ({"metadata_mode": lambda: "kraft"}, {"facts"}, "a str where MetadataMode belongs"),
        ({"schema_registry": lambda: "none"}, {"facts"}, "a str where SchemaRegistry belongs"),
        ({"facts": dataclasses.replace(_FACTS, auth_kind=AuthKind.IAM)}, {"facts"}, "auth_kind is IAM"),
        (
            {"login": ("SASL_PLAINTEXT", "SCRAM-SHA-512"), "facts": dataclasses.replace(_FACTS, requires_tls=True)},
            {"facts"},
            "SASL_PLAINTEXT runs none",
        ),
        ({"tuning": {"socket.timeout.ms": 5000}}, {"overrides"}, "a dict of strings"),
        ({"tuning": {"sasl.mechanism": "PLAIN"}}, {"overrides"}, "overrides sasl.mechanism"),
        ({"tuning": {"ssl.curves.list": "X25519"}}, {"overrides"}, "overrides ssl.curves.list"),
        ({"tuning": {"bootstrap.servers": "127.0.0.1:1"}}, {"overrides"}, "overrides bootstrap.servers"),
        ({"tuning": {"socket.keepalive": "true"}}, {"client"}, "scalo's defaults doesn't take socket.keepalive"),
        ({"tuning": {"debug": "made-up"}}, {"client"}, "scalo's defaults doesn't take debug"),
        ({"tuning": {"log_level": "made-up"}}, {"client"}, "scalo's defaults doesn't take log_level"),
        (
            {"tuning": {"message.timeout.ms": "1", "linger.ms": "500"}},
            {"client"},
            "scalo's defaults doesn't take message.timeout.ms with linger.ms",
        ),
        ({"tuning": {"linger.ms": "130000"}}, {"client"}, "scalo's defaults doesn't take linger.ms"),
        ({"tuning": {"session.timeout.ms": "400000"}}, {"client"}, "scalo's defaults doesn't take session.timeout.ms"),
    ],
)
def test_the_check_names_the_rule_a_provider_breaks(changed, broken, says):
    results = check.kafka(AutoMq(**changed))
    assert {result.id for result in results if result.failed} == broken
    skipped = {result.id: result.detail for result in results if result.outcome is check.Outcome.SKIPPED}
    assert skipped == (
        dict.fromkeys(_REST, "its auth isn't sound")
        if broken == {"auth"}
        else dict.fromkeys(["client"] if broken == {"overrides"} else [], "its overrides broke a rule")
    )
    assert "made-up" not in " ".join(result.detail for result in results)
    assert says in " ".join(result.detail for result in results if result.failed)
    assert {(result.name, result.part) for result in results} == {("automq", "kafka")}


class _App(ServiceApp):
    name = "stream-app"
    env_prefix = "STREAMAPP"

    def version_info(self):
        return VersionInfo(self.name, "1.0.0")

    def plugins(self):
        plugins = _plugins()
        plugins.replace_kafka("msk", AutoMq(called="msk"))
        return plugins

    def run_service(self, config):
        """Do nothing."""


@pytest.mark.parametrize(
    ("method", "failing"), [("capabilities", "facts"), ("transport_overrides", "overrides"), ("auth", "auth")]
)
@pytest.mark.parametrize("error", [RuntimeError, KafkaProviderError])
def test_an_error_a_provider_raises_is_named_and_not_quoted(method, failing, error):
    def raises():
        raise error("the login is made-up")

    results = check.kafka(AutoMq(**{method: raises}), name="mine")
    [failed] = [result for result in results if result.id == failing]
    assert (failed.name, failed.outcome) == ("mine", check.Outcome.FAILED)
    assert re.fullmatch(rf"{error.__name__} at test_plugins_kafka\.py:\d+", failed.detail)
    assert "made-up" not in " ".join(map(str, results))


def test_a_provider_is_checked_beside_a_secrets_plug_in():
    plugins = _plugins()
    plugins.register_secrets("drawer", lambda _section: None)
    config = {"secrets": {"drawer": {}}}
    assert {(result.name, result.outcome) for result in check.run(plugins, config)} == {
        ("automq", check.Outcome.OK),
        ("drawer", check.Outcome.SKIPPED),
    }
    with pytest.raises(ValueError, match="no entry of secrets.sources"):
        check.run(plugins, config, "drawer")


class _BrokenApp(_App):
    def plugins(self):
        return _plugins(AutoMq(tuning={"debug": "made-up"}))


@pytest.mark.parametrize(
    ("app", "args", "code", "says"),
    [
        (_App, [], 0, "8 checks passed, 0 skipped"),
        (_App, ["automq"], 0, "4 checks passed, 0 skipped"),
        (_App, ["strimzi"], 1, "no plug-in is registered as 'strimzi': automq, msk"),
        (_BrokenApp, [], 1, "1 of 4 checks failed"),
    ],
)
def test_the_command_checks_every_provider(own_logger, tmp_path, capsys, app, args, code, says):
    settings = tmp_path / "settings.yaml"
    settings.write_text("{}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as ended:
        app().cli(["plugins", "check", *args, "--config", str(settings)])
    printed = capsys.readouterr()
    output = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", printed.out + printed.err).split())
    assert ended.value.code == code, output
    assert says in output
    assert "made-up" not in output
