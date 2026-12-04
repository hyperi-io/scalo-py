# TLS profiles

Every TLS client scalo builds names a profile, and the profile sets the TLS versions, suites, key-exchange groups and signature algorithms. A client never assembles its own cipher or curve list. The profiles are scalo-rs's, by name and by content, and `standard` is the default. The HTTP client, the OpenBao and Kubernetes secrets providers, the OpenAPI CLI transport and the version check all mint their context here.

```python
from scalo.crypto import CryptoProfile, ssl_context

ctx = ssl_context()                                   # standard
ctx = ssl_context(CryptoProfile.CNSA2, cafile="/etc/ssl/internal-ca.pem")
```

## The profiles

| | `standard` (default) | `cnsa2` | `cnsa2-strict` |
| --- | --- | --- | --- |
| TLS | 1.3. 1.2 only with `allow_tls12` | 1.3 only | 1.3 only |
| TLS 1.3 suites | AES-256-GCM | AES-256-GCM | AES-256-GCM |
| TLS 1.2 suites | ECDHE-ECDSA and ECDHE-RSA with AES-256-GCM | none | none |
| Groups, in order | X25519MLKEM768, SecP256r1MLKEM768, ML-KEM-1024, P-384, P-256 | ML-KEM-1024, SecP384r1MLKEM1024, P-384 | ML-KEM-1024 |
| Signatures | ECDSA P-256, P-384, P-521, RSA-PSS, RSA PKCS#1, ML-DSA-44, -65, -87 | ECDSA P-384 with SHA-384, ML-DSA-87 | ML-DSA-87 |
| Default `allow_tls12` | false | refused | no setting |
| A refused handshake names (`wider()`) | none | `standard` | `cnsa2` |

`CryptoProfile.parse(name)` and `CryptoProfile(name)` read a name from config as scalo-rs does: `fips` fails because no scalo build is a FIPS 140-3 build, and any other unknown name fails naming the three. scalo-rs's [docs/tls-profiles.md](https://github.com/hyperi-io/scalo-rs/blob/main/docs/tls-profiles.md) says why `standard` is the default and what each profile connects to.

`profile.openssl_lists(allow_tls12)` returns the profile in OpenSSL 3.5's names (`min_protocol`, `tls13_ciphersuites`, `tls12_ciphers`, `groups`, `sigalgs`), for a tool that configures OpenSSL from a profile name. `tests/fixtures/crypto_profiles_parity.json`, copied from scalo-rs, holds the same lists, and the tests compare them.

TLS 1.2 is a profile setting, set once in the cascade for every client that names the profile:

```yaml
tls:
  profiles:
    standard:
      allow_tls12: true
```

A profile the section leaves out keeps its default. An unknown profile or key, a `cnsa2-strict` entry, a missing or non-bool `allow_tls12`, or `allow_tls12` on `cnsa2` raises `ValueError` when a context is minted.

Each `SSLContext` takes its profile's lists on itself, through Python 3.15's `set_ciphersuites`, `set_groups`, `set_client_sigalgs` and `set_server_sigalgs`, so two profiles live side by side in one process. Every profile sets the version floor, the TLS 1.3 and 1.2 suites, and its groups and signature algorithms. OpenSSL before 3.5 refuses the ML-KEM groups. There `cnsa2` and `cnsa2-strict` fail closed, and `ssl_context` raises `ProfileUnavailableError`, while `standard` takes OpenSSL's groups and signature algorithms with one warning. `apply_groups_and_sigalgs` in `openssl_lists` is about scalo-rs's Kafka clients, which leave `standard`'s lists to OpenSSL.

Certificate verification is always on. There is no setting or argument that turns it off or lowers the floor below the profile's. `cafile=` or `capath=` trusts a private CA.

A TLS listener takes a server context from `server_ssl_context`, with the names of scalo-rs's `ServerTlsConfig`. It sets the profile's floor, suites, groups and signature algorithms as `ssl_context` does, and a `cnsa2` profile fails closed the same way:

```python
from scalo.crypto import CryptoProfile, server_ssl_context

ctx = server_ssl_context(
    CryptoProfile.CNSA2,
    cert_file="/etc/tls/server.crt",
    key_file="/etc/tls/server.key",
    ca_files=["/etc/tls/clients-ca.pem"],  # one path or several
    client_auth="required",                 # none | optional | required
)
uvicorn.run(app, ssl_certfile="/etc/tls/server.crt", ssl_context_factory=lambda config, default: ctx)
```

`client_auth` is `none` by default. `optional` checks a client certificate when one is presented, and `required` refuses a client without one, and both raise `ValueError` with no `ca_files`. A `standard` end and a `cnsa2` end agree ML-KEM-1024 in either direction, as scalo-rs's do.

`tls_parts(profile)` returns the same settings as paths and strings (`min_version`, `curves`, `cipher_string`, `ca_paths`) for a consumer that can set them, such as librdkafka's `ssl.curves.list`. The emitters `emit_envoy_client_traffic_policy`, `emit_terraform_tfvars` and `emit_aws_lb_ssl_policy` write them as infra config.

Retired names load as their successors:

| Name | Loads as |
| --- | --- |
| `strong`, `commercial`, `prod`, `devtest` | `standard` |
| `highsec` | `cnsa2` |

Each loads with one warning per process naming what it loads as, and for `standard` the `tls.profiles.standard.allow_tls12` setting a TLS 1.2 peer needs. A `strong` or `commercial` entry under `tls.profiles` sets `standard`, with the same warning, and a `standard` entry wins over both.

Up: [README.md](../README.md).
