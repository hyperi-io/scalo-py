# Kafka TLS and broker ACLs

This page covers the TLS options `scalo.kafka` sets from the `tls` config section, the floor file for the settings librdkafka lacks, and the consumer group ids its read clients use under broker group ACLs. Clients, defaults and loading are in [kafka.md](kafka.md).

## TLS

The `tls` section is scalo-rs's, with its keys and refusals. It sits under `tls` in the config a client takes, else under `kafka.tls` in the config cascade, so `<PREFIX>_KAFKA__TLS__PROFILE` sets it from the environment.

```python
producer = KafkaProducer({
    "bootstrap.servers": "kafka.internal:9093",
    "security.protocol": "SSL",
    "tls": {"profile": "cnsa2", "trust": "bundle", "ca_paths": ["/etc/tls/kafka-ca.pem"]},
})
```

The keys, and the librdkafka settings each sets:

- `profile` -- `cnsa2` (default) or `cnsa2-strict`. `public-web` raises `ValueError`, being for clients only. Over `ssl` or `sasl_ssl` it sets `ssl.cipher.suites`, `ssl.curves.list` and `ssl.sigalgs.list`
- `exception` -- A TLS exception ([api/crypto.md](../api/crypto.md#exceptions)). It appends to `ssl.curves.list` and `ssl.sigalgs.list`, and its TLS 1.2 suites replace `ssl.cipher.suites`
- `trust` -- `native` (default) trusts the OS store and `ca_paths`, `bundle` trusts `ca_paths` alone, and `platform` is Windows only
- `ca_paths` -- One path or a list. One `bundle` file is `ssl.ca.location`, and any other set is one `ssl.ca.pem`. An unreadable file goes to `ssl.ca.location`, so librdkafka names it
- `client_cert_path`, `client_key_path` -- `ssl.certificate.location` and `ssl.key.location`, both or neither

With TLS on and no CA named, `ssl.ca.location` is `SSL_CERT_FILE`, else `SSL_CERT_DIR`, else `probe`. Another raw `ssl.*` key wins over the section's. `pin_sha256`, `server_name`, a `classical` `key_share`, `bundle` with no CA file and half an identity raise `ValueError`, and so do the keys scalo-rs removed, naming their replacement.

The profile owns the three TLS lists, so a config or a client's defaults that set `ssl.cipher.suites`, `ssl.curves.list` or `ssl.sigalgs.list` raise `ValueError` naming the exception axis to use. An exception with a TLS 1.3 suite raises too, because librdkafka takes those only from the floor file. So does `extends`, since every entry adds one. Name the entry's TLS 1.2 suites, groups and signatures instead. A broker on a public CA chain, Amazon MSK among them, takes `public_pki`:

```python
"tls": {
    "exception": {"name": "msk-public-ca", "reason": "the brokers serve an Amazon RSA chain", "signatures": "public_pki"},
}
```

`scalo.kafka.config.librdkafka_tls_settings(profile, exception=None)` returns the three lists, scalo-rs's byte for byte, for an app that configures librdkafka itself.

## TLS floor

librdkafka has no setting for the version floor or the TLS 1.3 suites, so they reach its OpenSSL through a floor file, scalo-rs's text byte for byte. The confluent-kafka wheel bundles its own OpenSSL, which reads `OPENSSL_CONF` once, at the process's first librdkafka client. So before the first `ssl` or `sasl_ssl` client, scalo starts Python's OpenSSL, writes the file and points `OPENSSL_CONF` at it. Once librdkafka has read it, scalo unsets it, so Python's own TLS and child processes never see it. An `OPENSSL_CONF` already set is handled as in scalo-rs, by what it names:

- `OPENSSL_CONF` unset -- writes a temporary file, unset and deleted again after the first client
- `OPENSSL_CONF` names a missing file, or one starting with scalo's marker line -- rewrites it for the first client's profile
- `OPENSSL_CONF` names an operator's file, owned by this user or root and closed to others -- leaves it alone and logs once that the floor is the operator's. It probes it as below and warns a later client that needs more
- `OPENSSL_CONF` names a file scalo can't read, can't write, or that another user owns or can write, or that sits in such a directory -- raises `ProfileUnavailableError` for every Kafka TLS client. The error names the path and why

A probe then reads what librdkafka offers, once per process: one producer connects to a loopback listener, which reads its ClientHello and hangs up. No ClientHello inside 5 s, or a TLS 1.3 suite outside the profile, raises `ProfileUnavailableError` for every Kafka TLS client. TLS 1.2 on offer raises it for a client with no exception enabling TLS 1.2.

A floor file there when the process starts holds Python's own OpenSSL too, which reads `OPENSSL_CONF` at its first context. Its default contexts then take `cnsa2`'s lists and refuse an RSA server.

## TLS 1.2 exceptions

The file holds TLS 1.3, so a client whose exception enables TLS 1.2 loads only under an operator's file. That file sets the TLS 1.3 suites for every Kafka client in the process. By `OPENSSL_CONF`:

- `OPENSSL_CONF` unset -- a TLS 1.2 exception raises `ProfileUnavailableError`, naming the TLS 1.3 suites OpenSSL would add, `TLS_CHACHA20_POLY1305_SHA256` and `TLS_AES_128_GCM_SHA256`
- `OPENSSL_CONF` names an operator's file -- a TLS 1.2 exception builds, logging an info line when librdkafka offers TLS 1.2 and a warning when it doesn't
- `OPENSSL_CONF` names a file scalo writes -- a TLS 1.2 exception raises `ProfileUnavailableError`, naming an operator's file as the way through

A TLS 1.2 broker needs `openssl_conf` in the deployment contract, or `extraEnv.OPENSSL_CONF`, pointed at an OpenSSL config of your own mounted into the pod. scalo-rs refuses a client with `OPENSSL_CONF` unset whatever its exception, where scalo-py writes a floor file of its own.

OpenSSL takes one floor per process. Where scalo holds it, a later client raises when its floor would change the TLS 1.3 `Ciphersuites`. Otherwise it keeps the first floor, with a warning when its own differs. Groups and signature algorithms don't count, because each client's `ssl.curves.list` and `ssl.sigalgs.list` override the file's, so a `cnsa2` client after a `cnsa2-strict` one still offers `cnsa2`'s groups. Any Kafka client built before the first TLS one, a plaintext one included, starts librdkafka's OpenSSL without the floor, so the TLS client then fails closed: build TLS clients first. A config from `merge_config` passed to confluent-kafka directly gets no floor.

## Internal consumer groups and broker ACLs

librdkafka will not build a consumer without a `group.id`, and a consumer asks the broker for its group's coordinator as soon as it connects, whether or not it ever subscribes. A broker that grants groups by prefix rejects that lookup for any group outside the prefix, and logs it as `GroupAuthorizationFailed`. Each read client therefore derives the group id of its offset-query consumer from the config you pass.

The offset-query consumer is built by `describe_topic`, `get_watermark_offsets` and `get_topic_message_count` on `KafkaClient`, `AsyncKafkaClient` and `ReadOnlyKafkaClient`, and by `get_offsets_for_times` on `KafkaClient`. All three clients use the group id `<group.id>-admin`, or `<client.id>-admin` when `group.id` is unset or empty, and none ever joins or commits.

A client given `group.id: orders-api` gets `orders-api-admin`, and one given `client.id: orders-api` alone gets the same, both inside an `orders-` grant. With neither set the anchor is `scalo`. `scalo-admin` sits outside any app prefix, so set one of the two on a client that talks to a broker enforcing group ACLs. The anchor order and the `-admin` suffix match scalo-rs's `KafkaAdmin`.

The group you pass to `get_consumer_lag` or a `KafkaAdmin` offset reset is used as given, so the grant has to cover it as well. The lag read fetches that group's committed offsets, and the resets commit to it. librdkafka keeps retrying a refused coordinator lookup, so a group outside the grant ends a lag read in `KafkaTimeoutError`. A topic the credentials may not describe raises `KafkaException` with `TOPIC_AUTHORIZATION_FAILED`.
