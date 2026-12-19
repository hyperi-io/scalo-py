#  Project:   scalo
#  File:      tests/unit/test_tls_exception.py
#  Purpose:   TLS exceptions: the IANA tables, the presets, and what each exception resolves to
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A TLS exception resolved against the profiles, with the presets checked against scalo-rs's vectors."""

import json

import pytest

from scalo.crypto import CryptoProfile, ExceptionAxis, TlsException, TlsExceptionError, catalogue, exception_from_config
from scalo.crypto import exception as tls_exception
from scalo.crypto.iana import Registry, data_text, recommended, table

PARITY = json.loads(data_text("crypto_profiles_parity.json"))
PRESETS = PARITY["exception"]["presets"]
CATALOGUE_CASES = PARITY["catalogue"]["cases"]
VERSIONS, CIPHERS, GROUPS, SIGNATURES = ExceptionAxis

# scalo-rs's built-in exceptions, as its parity fixture defines them under `exception.named`
SCALO_RS_NAMED = [
    {
        "name": "public-rest",
        "reason": "a public REST API's CA chain and its x25519 key exchange are outside cnsa2, so this widens cnsa2 "
        "with the public_pki signatures and the x25519 group",
        "axes": {"versions": [], "ciphers": [], "groups": ["x25519"], "signatures": ["public_pki"]},
    }
]
NAMED = PARITY["exception"].get("named", SCALO_RS_NAMED)
PUBLIC_REST_REASON = next(row["reason"] for row in NAMED if row["name"] == "public-rest")


@pytest.mark.parametrize(
    ("registry", "code", "name"),
    [
        (Registry.CIPHERS, 0x1302, "TLS_AES_256_GCM_SHA384"),
        (Registry.CIPHERS, 0xC02C, "TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384"),
        (Registry.GROUPS, 0x0018, "secp384r1"),
        (Registry.GROUPS, 0x0202, "MLKEM1024"),
        (Registry.GROUPS, 0x11ED, "SecP384r1MLKEM1024"),
        (Registry.SIGNATURES, 0x0503, "ecdsa_secp384r1_sha384"),
        (Registry.SIGNATURES, 0x0906, "mldsa87"),
    ],
)
def test_the_iana_tables_name_each_code_point(registry, code, name):
    assert table(registry)[code] == name


def test_the_fixture_axes_are_the_exception_axes():
    assert PARITY["exception"]["axes"] == [axis.value for axis in ExceptionAxis]
    assert PARITY["exception"]["name_max"] == tls_exception.NAME_MAX
    reserved = PARITY["exception"]["name_reserved_any_case"]
    if "named" not in PARITY["exception"]:
        reserved = [*reserved, *(row["name"] for row in NAMED)]
    assert reserved == list(tls_exception.RESERVED_NAMES)


@pytest.mark.parametrize("row", NAMED, ids=[row["name"] for row in NAMED])
def test_each_built_in_exception_is_scalo_rs_definition(row):
    """A built-in reads by its bare name and writes back as it."""
    built_in = TlsException.built_in(row["name"])
    assert (built_in.name, built_in.reason, built_in.extends) == (row["name"], row["reason"], ())
    assert {axis.value: list(built_in.names(axis)) for axis in ExceptionAxis} == row["axes"]
    assert built_in.to_config() == row["name"]
    assert exception_from_config(row["name"]) == built_in
    assert exception_from_config(built_in.to_config()) == built_in


@pytest.mark.parametrize(
    "exception",
    [
        TlsException("billing", "public CA", signatures="public_pki"),
        TlsException("s3", "r", extends="mozilla-intermediate", groups=["x25519", 23]),
    ],
    ids=["axes", "extends"],
)
def test_an_exception_spelt_out_writes_back_as_its_keys(exception):
    written = exception.to_config()
    assert isinstance(written, dict)
    assert exception_from_config(written) == exception


def test_the_built_in_exceptions_are_scalo_rs_ones():
    assert list(tls_exception._BUILT_IN) == [row["name"] for row in NAMED]


def test_the_catalogue_holds_the_fixture_entries_in_order():
    assert [entry.name for entry in catalogue.entries()] == [case["name"] for case in CATALOGUE_CASES]
    found = catalogue.find("MOZILLA_intermediate")
    assert found is not None
    assert found.name == "mozilla-intermediate"
    assert catalogue.find("mozilla-old") is None


@pytest.mark.parametrize("case", CATALOGUE_CASES, ids=[c["name"] for c in CATALOGUE_CASES])
def test_each_catalogue_entry_expands_to_its_fixture_case(case):
    entry = catalogue.find(case["name"])
    assert entry is not None
    for axis in ExceptionAxis:
        assert list(entry.names(axis)) == case[axis], axis
        assert case[axis], axis


def test_recommended_reads_each_registry_by_its_header():
    ciphers = recommended(Registry.CIPHERS)
    assert "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384" in ciphers
    assert "TLS_RSA_WITH_AES_128_CBC_SHA" not in ciphers
    assert recommended(Registry.GROUPS) == ("secp256r1", "secp384r1", "x25519", "x448", "X25519MLKEM768")
    assert "rsa_pkcs1_sha1" not in recommended(Registry.SIGNATURES)


@pytest.mark.parametrize("preset", PRESETS, ids=[p["name"] for p in PRESETS])
def test_each_preset_rule_picks_scalo_rs_vectors(preset):
    found = tls_exception._preset(ExceptionAxis(preset["axis"]), preset["name"])
    assert found is not None
    rule = found.rule
    assert rule.axis == preset["rule"]["axis"]
    assert [name for name in preset["vectors"]["in"] if not rule.matches(name)] == []
    assert [name for name in preset["vectors"]["out"] if rule.matches(name)] == []


# name, reason, axes, the error raised or None
DECLARE_CASES = [
    ("valid", "old-api", "TLS 1.2 only", {"versions": "tls12"}, None),
    ("63 characters", "a" * 63, "r", {"groups": "x25519"}, None),
    ("64 characters", "a" * 64, "r", {"groups": "x25519"}, "use at most 63 letters, digits"),
    ("a space", "old api", "r", {"groups": "x25519"}, "use at most 63 letters, digits"),
    ("no name", "", "r", {"groups": "x25519"}, "TLS exception: `name` is required"),
    ("none", "None", "r", {"groups": "x25519"}, "TLS exception name `None` is reserved"),
    ("a profile name", "public-web", "r", {"groups": "x25519"}, "`public-web` is reserved: it names a TLS profile"),
    ("a profile name in caps", "CNSA2", "r", {"groups": "x25519"}, "`CNSA2` is reserved: it names a TLS profile"),
    ("the strict profile", "Cnsa2-Strict", "r", {"groups": "x25519"}, "`Cnsa2-Strict` is reserved"),
    ("a profile name inside", "public-web-legacy", "r", {"groups": "x25519"}, None),
    (
        "a built-in's name in caps",
        "Public-Rest",
        "r",
        {"groups": "x25519"},
        "`Public-Rest` is reserved: it names a built-in",
    ),
    (
        "a built-in spelt out",
        "public-rest",
        PUBLIC_REST_REASON,
        {"groups": "x25519", "signatures": "public_pki"},
        None,
    ),
    (
        "a built-in's name with other axes",
        "public-rest",
        PUBLIC_REST_REASON,
        {"groups": "secp256r1"},
        "TLS exception name `public-rest` is reserved",
    ),
    (
        "a built-in's name with another reason",
        "public-rest",
        "mine",
        {"groups": "x25519", "signatures": "public_pki"},
        "TLS exception name `public-rest` is reserved",
    ),
    (
        "a built-in's name with extends",
        "public-rest",
        PUBLIC_REST_REASON,
        {"groups": "x25519", "signatures": "public_pki", "extends": "mozilla-modern"},
        "TLS exception name `public-rest` is reserved",
    ),
    ("no reason", "a", " ", {"groups": "x25519"}, "`reason` is required: say why this peer can't do profile cnsa2"),
    ("no axis", "a", "r", {}, "TLS exception `a` widens nothing: set extends, versions, ciphers, groups or signatures"),
    ("extends alone", "a", "r", {"extends": "mozilla-intermediate, iana-recommended"}, None),
    ("an empty extends", "a", "r", {"extends": " , "}, "widens nothing: set extends"),
    ("empty items", "a", "r", {"groups": " , "}, "widens nothing"),
]


@pytest.mark.parametrize(
    ("name", "reason", "axes", "error"), [c[1:] for c in DECLARE_CASES], ids=[c[0] for c in DECLARE_CASES]
)
def test_an_exception_checks_its_name_reason_and_axes(name, reason, axes, error):
    if error is None:
        assert TlsException(name, reason, **axes).name == name
        return
    with pytest.raises(TlsExceptionError, match=error):
        TlsException(name, reason, **axes)


@pytest.mark.parametrize(
    ("value", "names"),
    [
        ("x25519, secp256r1", ("x25519", "secp256r1")),
        (["x25519", 23], ("x25519", "0x0017")),
        (29, ("0x001d",)),
        (("tls12",), ("tls12",)),
    ],
)
def test_an_axis_takes_a_comma_list_a_list_or_a_code_point(value, names):
    assert TlsException("a", "r", groups=value).names(GROUPS) == names


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (
            {"name": "billing", "reason": "public CA", "signatures": "public_pki"},
            TlsException("billing", "public CA", signatures="public_pki"),
        ),
        ({"Name": "a", "Reason": "r", "Groups": [29]}, TlsException("a", "r", groups=29)),
        ("public-rest", TlsException("public-rest", PUBLIC_REST_REASON, groups="x25519", signatures="public_pki")),
        (
            {"name": "public-rest", "reason": PUBLIC_REST_REASON, "groups": ["x25519"], "signatures": "public_pki"},
            TlsException("public-rest", PUBLIC_REST_REASON, groups="x25519", signatures="public_pki"),
        ),
        ("tls12", "TLS exception `tls12` is not a built-in one: name `public-rest`, or spell the exception"),
        ("public_rest", "TLS exception `public_rest` is not a built-in one"),
        ("Public-Rest", "TLS exception `Public-Rest` is not a built-in one"),
        ("cnsa2", "TLS exception `cnsa2` is not a built-in one"),
        ("", "TLS exception `` is not a built-in one"),
        (["public-rest"], "TLS exception: `exception` is neither a built-in exception's name nor a mapping"),
        (
            {"name": "public-rest", "reason": "mine", "groups": "x25519", "signatures": "public_pki"},
            "TLS exception name `public-rest` is reserved",
        ),
        (
            {"name": "public-rest", "reason": PUBLIC_REST_REASON, "groups": "secp256r1"},
            "TLS exception name `public-rest` is reserved",
        ),
        ({"name": "a", "reason": "r", "curves": "x25519"}, "unknown field `curves`"),
        ({"name": "a", "groups": "x25519"}, "`reason` is required"),
        (
            {"name": "s3", "reason": "r", "extends": ["mozilla-intermediate", "iana-recommended"]},
            TlsException("s3", "r", extends="mozilla-intermediate, iana-recommended"),
        ),
        (TlsException("a", "r", groups=29), TlsException("a", "r", groups=29)),
    ],
    ids=[
        "none",
        "mapping",
        "any case",
        "a built-in by name",
        "a built-in spelt out",
        "not a built-in",
        "a built-in with an underscore",
        "a built-in in caps",
        "a profile name",
        "an empty name",
        "a list",
        "a built-in with another reason",
        "a built-in with other axes",
        "unknown field",
        "no reason",
        "extends",
        "instance",
    ],
)
def test_exception_from_config(raw, expected):
    if isinstance(expected, str):
        with pytest.raises(TlsExceptionError, match=expected):
            exception_from_config(raw)
    else:
        assert exception_from_config(raw) == expected


# public-web's signatures after cnsa2's, scalo-rs's order, with no rsa_pss_pss_* scheme
PUBLIC_PKI = (
    "ecdsa_secp256r1_sha256",
    "ecdsa_secp521r1_sha512",
    "rsa_pss_rsae_sha512",
    "rsa_pss_rsae_sha384",
    "rsa_pss_rsae_sha256",
    "rsa_pkcs1_sha512",
    "rsa_pkcs1_sha384",
    "rsa_pkcs1_sha256",
)
TLS12_SUITES = ("TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384", "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384")

# the exception's axes, what it adds per axis or the error raised
RESOLVE_CASES = [
    ("tls12 preset", {"versions": "tls12"}, {VERSIONS: ("TLSv1_2",), CIPHERS: TLS12_SUITES}),
    (
        "tls12 with a named suite",
        {"versions": "tls12", "ciphers": "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256"},
        {VERSIONS: ("TLSv1_2",), CIPHERS: ("TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256",)},
    ),
    (
        "a suite by OpenSSL name",
        {"versions": "TLS12", "ciphers": "ECDHE-RSA-AES128-GCM-SHA256"},
        {VERSIONS: ("TLSv1_2",), CIPHERS: ("TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256",)},
    ),
    (
        "TLS 1.2 by version name with a suite",
        {"versions": "TLSv1_2", "ciphers": "0xC02B"},
        {VERSIONS: ("TLSv1_2",), CIPHERS: ("TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256",)},
    ),
    ("a TLS 1.3 suite", {"ciphers": "TLS_AES_128_GCM_SHA256"}, {CIPHERS: ("TLS_AES_128_GCM_SHA256",)}),
    ("public_pki", {"signatures": "public_pki"}, {SIGNATURES: PUBLIC_PKI}),
    ("groups by name and code point", {"groups": ["X25519", 23]}, {GROUPS: ("x25519", "secp256r1")}),
    ("a repeated group", {"groups": "x25519, 0x001d"}, {GROUPS: ("x25519",)}),
    (
        "a TLS 1.2 suite without TLS 1.2",
        {"ciphers": "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256"},
        "TLS exception `edge` ciphers: `TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256` is a TLS 1.2 suite, and the "
        "exception doesn't enable TLS 1.2: add `versions: tls12`",
    ),
    (
        "TLS 1.2 without a suite",
        {"versions": "0x0303"},
        "TLS exception `edge` versions: TLS 1.2 needs a TLS 1.2 suite: name one in `ciphers`, or write "
        "`versions: tls12`",
    ),
    (
        "a group the profile has",
        {"groups": "secp384r1"},
        "TLS exception `edge` groups: `secp384r1` is already in profile cnsa2, and an exception only adds",
    ),
    ("a suite the profile has", {"ciphers": "TLS_AES_256_GCM_SHA384"}, "is already in profile cnsa2"),
    ("TLS 1.3", {"versions": "TLSv1_3"}, "`TLSv1_3` is already in profile cnsa2"),
    ("an unknown group", {"groups": "x448x"}, "TLS exception `edge` groups: `x448x` is not one this build has"),
    ("an unknown preset", {"signatures": "public-pki-2"}, "`public-pki-2` is not one this build has"),
    ("TLS 1.1", {"versions": "TLSv1_1"}, "`TLSv1_1` is not one this build has"),
    (
        "extends mozilla-modern",
        {"extends": "mozilla-modern"},
        {
            CIPHERS: ("TLS_AES_128_GCM_SHA256", "TLS_CHACHA20_POLY1305_SHA256"),
            GROUPS: ("X25519MLKEM768", "x25519", "secp256r1"),
            SIGNATURES: ("ecdsa_secp256r1_sha256",),
        },
    ),
    (
        "an unknown entry",
        {"extends": "mozilla-old"},
        "TLS exception `edge` extends `mozilla-old`: not a configuration scalo has: use `mozilla-modern`, "
        "`mozilla-intermediate`, `iana-recommended`",
    ),
    (
        "a named item the profile has, after extends",
        {"extends": "mozilla-modern", "groups": "secp384r1"},
        "`secp384r1` is already in profile cnsa2",
    ),
]


@pytest.mark.parametrize(("axes", "expected"), [c[1:] for c in RESOLVE_CASES], ids=[c[0] for c in RESOLVE_CASES])
def test_an_exception_resolves_against_cnsa2(axes, expected):
    """Each name resolves by IANA name, OpenSSL name or code point, and only adds to the profile."""
    exception = TlsException("edge", "a peer outside cnsa2", **axes)
    if isinstance(expected, str):
        with pytest.raises(TlsExceptionError, match=expected.replace("`", ".")):
            tls_exception.widen(CryptoProfile.CNSA2, exception)
        return
    widening = tls_exception.widen(CryptoProfile.CNSA2, exception)
    for axis in ExceptionAxis:
        if axis in expected:
            assert widening.labels(axis) == expected[axis], axis
    assert widening.tls12 is (VERSIONS in expected)


def test_a_tls13_suite_leaves_the_tls12_preset_its_suites():
    exception = TlsException("edge", "r", versions="tls12", ciphers="TLS_AES_128_GCM_SHA256")
    widening = tls_exception.widen(CryptoProfile.CNSA2, exception)
    assert widening.labels(CIPHERS) == ("TLS_AES_128_GCM_SHA256", *TLS12_SUITES)


def test_extends_keeps_a_named_item_it_added_once():
    exception = TlsException("edge", "r", extends="Mozilla_Intermediate", groups="x25519")
    additions = tls_exception.widen(CryptoProfile.CNSA2, exception).openssl()
    assert additions.tls12
    assert additions.tls12_ciphers == (
        "ECDHE-ECDSA-AES128-GCM-SHA256",
        "ECDHE-RSA-AES128-GCM-SHA256",
        "ECDHE-ECDSA-AES256-GCM-SHA384",
        "ECDHE-RSA-AES256-GCM-SHA384",
        "ECDHE-ECDSA-CHACHA20-POLY1305",
        "ECDHE-RSA-CHACHA20-POLY1305",
    )
    assert additions.groups == ("X25519MLKEM768", "x25519", "secp256r1")


def test_iana_recommended_drops_what_openssl_lacks():
    entry = catalogue.find("iana-recommended")
    assert entry is not None
    lacking = [name for axis in ExceptionAxis for name in entry.names(axis) if tls_exception.find(axis, name) is None]
    assert lacking == [
        "TLS_ECDHE_PSK_WITH_AES_128_GCM_SHA256",
        "TLS_ECDHE_PSK_WITH_AES_256_GCM_SHA384",
        "TLS_ECDHE_PSK_WITH_AES_128_CCM_SHA256",
    ]
    widening = tls_exception.widen(CryptoProfile.CNSA2, TlsException("edge", "r", extends="iana-recommended"))
    assert widening.tls12
    assert "TLS_ECDHE_PSK_WITH_AES_128_GCM_SHA256" not in widening.labels(CIPHERS)
    assert {"ecdsa_secp521r1_sha512", "ed25519"} <= set(widening.labels(SIGNATURES))


def test_an_entry_that_adds_nothing_is_refused():
    held = catalogue.Entry(
        "held",
        {
            "versions": (),
            "ciphers": ("TLS_AES_256_GCM_SHA384", "TLS_ECDHE_PSK_WITH_AES_128_GCM_SHA256"),
            "groups": (),
            "signatures": (),
        },
    )
    resolver = tls_exception._Resolver(CryptoProfile.CNSA2, TlsException("edge", "r", groups="x25519"))
    with pytest.raises(TlsExceptionError) as raised:
        resolver.entry(held)
    assert (
        str(raised.value) == "TLS exception `edge` extends `held`: it adds nothing to profile cnsa2 that this build has"
    )


def test_the_openssl_additions_split_the_suites_by_version():
    exception = TlsException(
        "edge", "r", versions="tls12", ciphers="TLS_AES_128_GCM_SHA256, 0xC02B", signatures="ed25519"
    )
    additions = tls_exception.widen(CryptoProfile.CNSA2, exception).openssl()
    assert additions == tls_exception.OpenSslAdditions(
        tls12=True,
        tls12_ciphers=("ECDHE-ECDSA-AES128-GCM-SHA256",),
        tls13_ciphers=("TLS_AES_128_GCM_SHA256",),
        groups=(),
        sigalgs=("ed25519",),
    )


# the exception's axes, what it adds to public-web or the error raised
PUBLIC_WEB_CASES = [
    (
        "a TLS 1.2 suite without versions",
        {"ciphers": "TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256"},
        {CIPHERS: ("TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256",)},
    ),
    ("ed25519", {"signatures": "ed25519"}, {SIGNATURES: ("ed25519",)}),
    ("public_pki", {"signatures": "public_pki"}, "preset `public_pki` adds nothing to profile public-web"),
    ("tls12", {"versions": "tls12"}, "is already in profile public-web, and an exception only adds"),
    ("extends mozilla-modern", {"extends": "mozilla-modern"}, {CIPHERS: ("TLS_CHACHA20_POLY1305_SHA256",)}),
]


@pytest.mark.parametrize(("axes", "expected"), [c[1:] for c in PUBLIC_WEB_CASES], ids=[c[0] for c in PUBLIC_WEB_CASES])
def test_an_exception_resolves_against_public_web(axes, expected):
    exception = TlsException("edge", "a public site outside public-web", **axes)
    if isinstance(expected, str):
        with pytest.raises(TlsExceptionError, match=expected.replace("`", ".")):
            tls_exception.widen(CryptoProfile.PUBLIC_WEB, exception)
        return
    widening = tls_exception.widen(CryptoProfile.PUBLIC_WEB, exception)
    for axis in ExceptionAxis:
        assert widening.labels(axis) == expected.get(axis, ()), axis


# the profile, what public-rest adds to it or the error raised
PUBLIC_REST_CASES = [
    (CryptoProfile.CNSA2, {GROUPS: ("x25519",), SIGNATURES: PUBLIC_PKI}),
    (
        CryptoProfile.PUBLIC_WEB,
        "TLS exception `public-rest` groups: `x25519` is already in profile public-web, and an exception only adds",
    ),
    (CryptoProfile.CNSA2_STRICT, "TLS exception `public-rest`: profile cnsa2-strict takes no exception"),
]


@pytest.mark.parametrize(("profile", "expected"), PUBLIC_REST_CASES, ids=[c[0].value for c in PUBLIC_REST_CASES])
def test_public_rest_resolves_against_each_profile(profile, expected):
    """It adds x25519 and the public_pki schemes to cnsa2, and fails where the profile has one or takes none."""
    public_rest = exception_from_config("public-rest")
    assert public_rest is not None
    if isinstance(expected, str):
        with pytest.raises(TlsExceptionError, match=expected.replace("`", ".")):
            tls_exception.widen(profile, public_rest)
        return
    widening = tls_exception.widen(profile, public_rest)
    for axis in ExceptionAxis:
        assert widening.labels(axis) == expected.get(axis, ()), axis
    assert widening.openssl() == tls_exception.OpenSslAdditions(groups=("x25519",), sigalgs=PUBLIC_PKI)


def test_cnsa2_strict_takes_no_exception():
    with pytest.raises(TlsExceptionError) as raised:
        tls_exception.widen(CryptoProfile.CNSA2_STRICT, TlsException("edge", "r", groups="x25519"))
    assert str(raised.value) == (
        "TLS exception `edge`: profile cnsa2-strict takes no exception: name cnsa2 for a connection that needs one"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"verify": True}, id="own-verify"),
        pytest.param({"crypto_profile": None}, id="profile-opted-out"),
        pytest.param({"crypto_profile": CryptoProfile.CNSA2_STRICT, "verify": True}, id="strict-with-own-verify"),
    ],
)
def test_an_http_client_refuses_an_exception_it_would_not_apply(kwargs):
    from scalo.http import HttpClient

    with pytest.raises(ValueError, match="tls_exception `edge` widens scalo's TLS context"):
        HttpClient(tls_exception=TlsException("edge", "r", groups="x25519"), **kwargs)


def test_an_http_client_on_cnsa2_strict_refuses_an_exception():
    from scalo.http import HttpClient

    with pytest.raises(TlsExceptionError, match="profile cnsa2-strict takes no exception"):
        HttpClient(crypto_profile=CryptoProfile.CNSA2_STRICT, tls_exception=TlsException("edge", "r", groups="x25519"))
