# TLS profiles

Every TLS client and listener scalo builds runs on a profile, `cnsa2` unless the config names `cnsa2-strict`, or `public-web` on a client. The exception is an OTLP exporter over gRPC, which runs on grpcio's TLS. A peer that can't do `cnsa2` gets a TLS exception on that one connection, with a reason that is logged. The profiles are scalo-rs's, by name and by content. The HTTP client, the OpenBao and Kubernetes secrets providers, the OpenAPI CLI transport, Kafka, the OTLP http exporters and the version check all mint their context here.

```python
from scalo.crypto import CryptoProfile, TlsException, ssl_context

ctx = ssl_context()                                   # cnsa2
ctx = ssl_context(cafile="/etc/ssl/internal-ca.pem")
ctx = ssl_context(exception=TlsException("billing", "public CA chain on RSA-2048", signatures="public_pki"))
```

## The profiles

What each profile offers:

| Setting | `cnsa2` (default) | `cnsa2-strict` | `public-web` (clients only) |
| --- | --- | --- | --- |
| Versions | TLS 1.3 | TLS 1.3 | TLS 1.3, TLS 1.2 |
| Cipher suites | `TLS_AES_256_GCM_SHA384` | `TLS_AES_256_GCM_SHA384` | two TLS 1.3 suites, then ECDHE |
| Groups, in order | `MLKEM1024`, `SecP384r1MLKEM1024`, `secp384r1` | `MLKEM1024` | `cnsa2`'s, then `X25519MLKEM768`, `x25519`, `secp256r1` |
| Signatures | `ecdsa_secp384r1_sha384`, `mldsa87` | `mldsa87` | `cnsa2`'s, then `public_pki` |
| Exceptions | yes | none: setting one raises `TlsExceptionError` | yes |

`public-web` offers `TLS_AES_256_GCM_SHA384` and `TLS_AES_128_GCM_SHA256`, then ECDHE-ECDSA and ECDHE-RSA with AES-256-GCM and AES-128-GCM.

`cnsa2` offers ML-KEM-1024 first and falls back to P-384 (`src/scalo/crypto/__init__.py`), so a connection is post-quantum only when the peer takes an ML-KEM group, and `cnsa2` takes P-384 certificates. Only `cnsa2-strict` is the CNSA 2.0 TLS profile, for hops where both ends hold ML-DSA-87 certificates. scalo-rs's [docs/tls-profiles.md](https://github.com/hyperi-io/scalo-rs/blob/main/docs/tls-profiles.md) lists who connects on each and what a handshake costs.

`public-web` is for a client reaching any public site, in place of the exception each one used to need. It still sends ML-KEM-1024 first, so a site on X25519MLKEM768 or a classical group costs one more round trip. `server_ssl_context`, the config emitters and a Kafka connection raise `ValueError` on it.

Python has no getter for the signature scheme a handshake used. `SSLSocket.group()` returns the agreed group, so a `cnsa2-strict` handshake shows `MLKEM1024` there. The scheme is inferred: a `cnsa2-strict` context offers `mldsa87` alone, so a handshake that completes used it. Python's `ssl` on OpenSSL 3.5 or later completes one between two `cnsa2-strict` ends on an ML-DSA-87 chain.

`CryptoProfile.parse(name)` and `CryptoProfile(name)` read a name from config. The retired names (`standard`, `strong`, `commercial`, `prod`, `devtest`, `highsec`) raise `ValueError` naming `cnsa2`. `fips` raises because no scalo build is a FIPS 140-3 build. Any other unknown name raises naming the three valid profiles. `CryptoProfile.DEFAULT` is `CNSA2`.

`profile.lists()` returns the four lists by IANA name, and `profile.openssl_lists()` in OpenSSL 3.5's names (`min_protocol`, `tls13_ciphersuites`, `tls12_ciphers`, `groups`, `sigalgs`). `src/scalo/crypto/data/crypto_profiles_parity.json`, copied from scalo-rs, holds the same lists and the presets, and the tests compare them.

The cascade's `tls.profiles` section is checked on every context: `allow_tls12: true` under any profile raises `ValueError`, and so does a retired or unknown profile name. TLS 1.2 is per connection, through `public-web` or an exception.

## Exceptions

An exception widens `cnsa2` or `public-web` for one connection or listener. It adds names after the profile's own and never removes one, so the connection still offers ML-KEM-1024 first.

| Key | Takes | Example |
| --- | --- | --- |
| `name` | required, see below | `old-billing-api` |
| `reason` | required: why this peer can't do `cnsa2` | `vendor appliance, TLS 1.2 only` |
| `extends` | published configurations, below | `mozilla-intermediate` |
| `versions` | TLS versions, or the preset `tls12` | `tls12` |
| `ciphers` | cipher suites | `TLS_AES_128_GCM_SHA256` |
| `groups` | key-exchange groups | `x25519`, `secp256r1` |
| `signatures` | signature schemes, or the preset `public_pki` | `public_pki`, `rsa_pss_rsae_sha256` |

`name` is letters, digits, `.`, `_` and `-`, at most 63, and not `none`, `cnsa2`, `cnsa2-strict`, `public-web` or `public-rest` in any case. An exception spelt out under `public-rest` loads only when its name, reason and axes match the built-in's.

A name matches the IANA name, the OpenSSL name or the code point (`0x1301`, or an int), with case ignored and `-` matching `_`. An axis takes one name, a comma-separated list or a list. The names accepted are the ones this build's `ssl` module and OpenSSL take, mapped to IANA names by code point through IANA's registries in `src/scalo/crypto/data/`.

- `versions: tls12` adds TLS 1.2 and `TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384` and `TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384`, unless `ciphers` names a TLS 1.2 suite of its own.
- `signatures: public_pki` adds ECDSA on P-256 and P-521, RSA-PSS and RSA PKCS#1 with SHA-256, SHA-384 or SHA-512, in scalo-rs's order: what a public CA chain is signed with. It leaves out the `rsa_pss_pss_*` schemes scalo-rs's verifier lacks.

### Built-in exceptions

`public-rest` is written as its name alone, `exception: public-rest`, with no `name` or `reason`. It adds `groups: x25519` and `signatures: public_pki` to `cnsa2`, for a client calling a public REST API that takes X25519 on a public CA chain. The name matches with its case, so `public_rest`, `Public-Rest`, an empty string or a list raises `TlsExceptionError`. It raises on `public-web` too, which already has `x25519`, and on `cnsa2-strict`. On Kafka it appends `x25519` to `ssl.curves.list` and the 8 `public_pki` schemes to `ssl.sigalgs.list`. `TlsException.built_in("public-rest")` builds it in code, and `to_config()` writes it back as `public-rest`.

## Published configurations

`extends` adds a published configuration in one name. Each entry adds every item the profile lacks and OpenSSL has, in the entry's order, before the exception's own names:

| Entry | Source |
| --- | --- |
| `mozilla-modern` | Mozilla's modern configuration |
| `mozilla-intermediate` | Mozilla's intermediate configuration |
| `iana-recommended` | IANA's Recommended rows, and TLS 1.2 |

The Mozilla entries come from the TLSRef server-side TLS guidelines 6.0, the same file. `iana-recommended` takes every row IANA marks Recommended in the TLS cipher suite, group and signature scheme registries. What each adds to `cnsa2`:

- `mozilla-modern` adds `TLS_AES_128_GCM_SHA256`, `TLS_CHACHA20_POLY1305_SHA256`, `X25519MLKEM768`, `x25519`, `secp256r1` and `ecdsa_secp256r1_sha256`.
- `mozilla-intermediate` adds modern's, then TLS 1.2, the six ECDHE AES-GCM and ChaCha20 suites, and RSA-PSS and RSA PKCS#1 with SHA-256, SHA-384 or SHA-512.
- `iana-recommended` adds intermediate's items, `TLS_AES_128_CCM_SHA256`, `TLS_ECDHE_PSK_WITH_CHACHA20_POLY1305_SHA256`, `x448`, `ecdsa_secp521r1_sha512`, `ed25519`, `ed448` and the three `rsa_pss_pss` schemes.

OpenSSL lacks the other three ECDHE-PSK suites, so `iana-recommended` drops them. scalo-rs drops the items rustls lacks as well, so it adds less than the list above. `src/scalo/crypto/data/tlsref-guidelines-6.0.json` is the TLSRef file as published (MPL-2.0), and `crypto_profiles_parity.json` holds each entry's items.

There is no group preset. `TlsExceptionError` (a `ValueError`) names the offending value when validation fails: an unknown name or one the profile has, an unknown `extends` entry or one that adds nothing, an exception that widens nothing, a missing name or reason, a TLS 1.2 suite without TLS 1.2 or the reverse, or any exception on `cnsa2-strict`.

`TlsException(name, reason, *, extends=(), versions=(), ciphers=(), groups=(), signatures=())` builds one in code, and `exception_from_config(value)` reads a config's `exception` value, a built-in's name or a mapping, through the same constructor. `ssl_context` and `server_ssl_context` take `exception=` and `connection=`, which names the connection in the log line. `HttpClient` and `AsyncHttpClient` take `tls_exception=`, and `from_cascade()` reads `http_client.tls.exception`. The version check reads `version_check.tls.exception`, and Kafka its `tls.exception` ([transport/kafka-security.md](../transport/kafka-security.md#tls)).

```yaml
version_check:
  tls:
    exception:
      name: releases
      reason: the releases endpoint has a public CA chain on P-256
      signatures: public_pki
```

Each exception logs one warning for each connection that names it, with the connection, its name, its reason and the four lists it gives.

## Contexts

Each `SSLContext` takes its lists on itself, through the `SSLContext` methods `set_ciphersuites`, `set_groups`, `set_client_sigalgs` and `set_server_sigalgs`, which `requires-python` guarantees, so two profiles live side by side in one process. OpenSSL before 3.5 refuses the ML-KEM groups, and there `ssl_context` raises `ProfileUnavailableError`.

Certificate verification is always on. No setting or argument turns it off or lowers the floor below the profile's. `cafile=` or `capath=` trusts a private CA.

A TLS listener takes a server context from `server_ssl_context`, with the names of scalo-rs's `ServerTlsConfig`:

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

`client_auth` is `none` by default. `optional` checks a client certificate when one is presented, `required` refuses a client without one, and both raise `ValueError` with no `ca_files`. A `cnsa2` end and a `cnsa2-strict` end agree ML-KEM-1024 in either direction.

`tls_parts(profile)` returns the settings as paths and strings (`min_version`, `curves`, `cipher_string`, `ca_paths`) for a consumer that sets them itself. The emitters `emit_envoy_client_traffic_policy`, `emit_terraform_tfvars` and `emit_aws_lb_ssl_policy` write them as infra config.

### Certificate reload

A renewed certificate, key or client CA is served without a restart, including one in a Kubernetes Secret volume. The context `server_ssl_context` returns looks at the files as a connection arrives, at most once every `reload_interval_secs` (30 by default, 0 loads them once). New connections get the new files and open ones carry on.

Files that don't load, such as a key that doesn't match or needs a passphrase, leave the old ones in service and are tried again. The error is logged once and again when it changes.

Pass a `MetricsManager` as `metrics=` to count reloads in `tls_certificate_reloads_total`, labelled `result`: `success` or `failure`. Alert on `failure`, because the old certificate stays in service until it expires.

These survive a reload:

- The client CAs, CRLs and certificates you load, the OS store included. A file you name is watched like the server's. The OS store isn't.
- ALPN protocols, `options`, `verify_mode`, `verify_flags`, the version limits, `num_tickets`, `post_handshake_auth` and `sni_callback`.

Anything else you set goes back to scalo's value, a cipher, group or signature list included. Keep the files you load in place: a reload that can't read one keeps the old context and counts a `failure`.

A scalo-rs `ServerTls` polls on a timer, so it reloads with no traffic. scalo-py reloads and counts only when a client connects.

## Certificate expiry

With `metrics=`, `tls_certificate_expiry_timestamp_seconds{listener, certificate}` is the Unix time the first of a listener's certificates expires, as in scalo-rs. `certificate` is `server` for the chain served and `client_ca` for the client CAs. OpenSSL reads a CA in a `capath` directory only when a client needs it, so give the file with `cafile` to have it counted. A client's own certificate trusted in place of a CA isn't counted. `listener` is the `connection=` you pass, so name each listener when a process has two. The gauge is set as the context is built, so an alert needs no traffic:

```promql
tls_certificate_expiry_timestamp_seconds - time() < 14 * 86400
```

From 30 days before its expiry each certificate has a warning a day, with its subject and the first 8 hex digits of its SHA-256. It is logged as the context is built, and after that as a client connects. A reload that brings in a certificate near its expiry warns about it at once.

Both need the `cryptography` package, which the `metrics` extra installs. Without it the listener logs that it can't report the expiry, and still takes connections.

Up: [README.md](../README.md).
