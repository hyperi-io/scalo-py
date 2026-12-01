# TLS profiles

Every TLS client scalo builds names a profile, and the profile sets the TLS versions and the TLS 1.2 suites. A client never assembles its own cipher or curve list. The profiles are scalo-rs's, by name and by content, and `strong` is the default. The HTTP client, the OpenBao and Kubernetes secrets providers, the OpenAPI CLI transport and the version check all mint their context here.

```python
from scalo.crypto import CryptoProfile, ssl_context

ctx = ssl_context()                                   # strong
ctx = ssl_context(CryptoProfile.COMMERCIAL, cafile="/etc/ssl/internal-ca.pem")
```

## The profiles

| | `strong` (default) | `commercial` | `cnsa2` |
| --- | --- | --- | --- |
| TLS | 1.3 and 1.2. 1.3 only with `allow_tls12: false` | 1.3 and 1.2 | 1.3 only |
| TLS 1.2 suites | ECDHE-ECDSA and ECDHE-RSA with AES-256-GCM | the six ECDHE AEAD suites | none |
| Groups, in order (`TlsParts.curves`) | X25519MLKEM768, SecP256r1MLKEM768, P-384, X25519, P-256 | X25519MLKEM768, X25519, P-256, P-384 | MLKEM1024, P-384 |
| Default `allow_tls12` | true (false next release, as scalo-rs) | true | refused |

`CryptoProfile.parse(name)` reads a name from config as scalo-rs does: `fips` fails because no scalo build is a FIPS 140-3 build, and any other unknown name fails naming the three. scalo-rs's [docs/tls-profiles.md](https://github.com/hyperi-io/scalo-rs/blob/main/docs/tls-profiles.md) says why `strong` is the default and what each profile connects to.

TLS 1.2 is a profile setting, set once in the cascade for every client that names the profile:

```yaml
tls:
  profiles:
    strong:
      allow_tls12: false
```

A profile the section leaves out keeps its default. An unknown profile or key, a missing or non-bool `allow_tls12`, or `allow_tls12` on `cnsa2` raises `ValueError` when a context is minted. `strong` takes a TLS 1.2-only peer by default in this release. From the next release it doesn't, as in scalo-rs, so set `allow_tls12: true` on `strong` now for a peer you know has no TLS 1.3, or name `commercial`.

CPython's `ssl` sets the version floor, the TLS 1.2 suites and certificate checks. It has no API for the TLS 1.3 suites, the key-exchange groups or the signature algorithms, so the `SSLContext` takes OpenSSL's defaults for those:

- On OpenSSL 3.5 the TLS 1.3 suites are `strong`'s in `strong`'s order (AES-256-GCM, ChaCha20-Poly1305, AES-128-GCM), and X25519MLKEM768 is offered first.
- `cnsa2`'s AES-256-GCM-only TLS 1.3 list, its MLKEM1024 group and its P-384 signatures can't be forced. A `cnsa2` context offers OpenSSL's default TLS 1.3 suites and groups.
- Below OpenSSL 3.5 there is no post-quantum group, and the first context logs one warning saying so.

`tls_parts(profile)` returns the same settings as paths and strings (`min_version`, `curves`, `cipher_string`, `ca_paths`, `verify`) for a consumer that can set them, such as librdkafka's `ssl.curves.list`. The emitters `emit_envoy_client_traffic_policy`, `emit_terraform_tfvars` and `emit_aws_lb_ssl_policy` write them as infra config.

## Escape valves and old names

Two cascade keys change the context scalo builds, for every client in the process that lets scalo build its context. Each logs one warning per process when it takes effect, and an explicit `verify=` or `allow_weak=` argument to `ssl_context` or `tls_parts` wins per client.

| Key | Default | Effect |
|---|---|---|
| `tls.verify` | true | `false` stops checking the peer certificate and hostname. The profile's floor and suites stay. |
| `tls.allow_weak` | false | `true` drops the minimum to TLS 1.0 and opens the cipher list at OpenSSL security level 0, which admits SHA-1, short keys and CBC. `cnsa2` ignores it. |

Set them in a config file or through the env layer (`<PREFIX>_TLS__VERIFY=false`). `tls.verify: false` is for a dev or test endpoint with a self-signed certificate, and `cafile=` pointing at the issuing CA is the better fix. `tls.allow_weak: true` is for a legacy endpoint until it is upgraded, and `verify=scalo.crypto.ssl_context(allow_weak=True)` confines it to one client. scalo-rs has neither key: rustls goes no lower than TLS 1.2 and always checks the certificate.

`SCALO_TLS_VERIFY` and `SCALO_TLS_ALLOW_WEAK` still work for one release when the cascade key is unset, each logging a deprecation warning once.

The profile names `PROD`, `HIGHSEC` and `DEVTEST` still work for one release, each logging a deprecation warning the first time a context is minted from it:

| Old | Now | What changes |
| --- | --- | --- |
| `prod` | `strong` | The same TLS 1.2 suites, and TLS 1.2 stays on unless `tls.profiles.strong.allow_tls12` is false |
| `devtest` | `strong` | As `prod`. It still logs no downgrade or post-quantum warning while the alias lasts |
| `highsec` | `cnsa2` | The same TLS 1.3-only floor. `TlsParts.curves` is MLKEM1024 and P-384 where it was X25519MLKEM768 |

Up: [README.md](../README.md).
