# Scrubbing layers

What the Layer 2 field-name regex and the Layer 3 email layer mask, how authorization headers, double-colon keys and signed URLs are read, and what stays. The architecture, rule exclusions, grippo's options and the metrics are in [scrubbing.md](scrubbing.md).

## Layer 2 field-name regex

A key is masked when its last words spell a field in `SENSITIVE_FIELDS`, case-insensitively, as grippo reads names. Separators and camelCase split the words, so `CARGO_REGISTRY_TOKEN=...`, `x-api-key: ...`, `secretAccessKey=...` and `PGPASSWORD=...` all mask, and `TokenElevationType`, `token_count`, `max_tokens=4096`, `tokenizer`, `mapping`, `author` and `oauth` keep their values. A trailing `value`, `values`, `pem`, `hash`, `enc`, `encrypted`, `raw`, `data`, `primary` or `secondary` is read past (`api_token_value`). A trailing version or number word goes too (`api_key_v2`, `apiKey2`, `client_secret_01`), up to three trailing words in all. A field of six letters or more may end the last word part-way or take a plural `s` (`PGPASSWORD`, `passwords`).

A shorter one such as `pass` or `token` may not end a word part-way, and its plural (`tokens`, `max_tokens`) masks any value but a number: `tokens=FAKE` masks and `max_tokens=4096` stays. A number is an optional leading `-`, digits and one optional fraction, once outer spaces and one pair of double quotes are trimmed (in a text pair, spaces inside the quotes still mask). A name under which an object or array sits masks the whole of it. `auth` matches as a last word (`aws_auth`), and bare `session` and `private` are not fields.

One rule decides every case: grippo's, which `scalo.logger.filters.is_credential_name` calls with the fields `add_sensitive_fields` added. Record fields, dicts, message text and Kafka config reprs are all read by it. A bare `key`, `keys`, `value` or `values` is a credential when the name of the mapping or list holding it is one, and is otherwise read with that name in front of it, so `client_auth={"key": ...}` and `tls={"key": ...}` and `accepted_headers=[{"values": [...]}]` mask but `partitioner={"key": ...}` does not.

What Layer 2 does to each format:

| Format | Input | Output |
| --- | --- | --- |
| env, form data | `JFROG_TOKEN=abc` | `JFROG_TOKEN=[CREDENTIAL_FIELD_REDACTED]` |
| TOML, INI | `token = "abc def"` | `token = "[CREDENTIAL_FIELD_REDACTED]"` |
| JSON | `{"CARGO_REGISTRY_TOKEN": "abc"}` | `{"CARGO_REGISTRY_TOKEN": "[CREDENTIAL_FIELD_REDACTED]"}` |
| Python repr | `{'password': 'abc'}` | `{'password': '[CREDENTIAL_FIELD_REDACTED]'}` |
| YAML, HTTP header | `x-auth-token: abc` | `x-auth-token: [CREDENTIAL_FIELD_REDACTED]` |
| header value a client rejects | `Illegal header value b'SSWS abc\nX: 1'` | `Illegal header value b'[CREDENTIAL_FIELD_REDACTED]'` |

The header value case covers any auth scheme, in bytes or str form, as httpx, requests, Python's `http.client` and Go quote the value in an error.

A name matches in the letters it is written in. `"p\u0061ssword":` in JSON text reads as `password`, but `pa\x73sword=`, `%70assword=`, `api\_key=` and `password` spelled with a Cyrillic or accented letter keep their values. Mask a name in another script with `add_sensitive_fields`. The separator may be written `%3D`, `%3A`, `%253D` or `%253A`, and the quotes `\u0022`.

## Values Layer 2 masks whole

The password in `scheme://user:password@host` is masked up to the last `@` a host follows, so one holding `@`, `/`, `?` or `#` is masked whole. Nothing tells such a password from an `@` later in the path or query, so `https://u:p@host/x?to=ops@example.com` is masked through to `example.com`. `grippo.mask_url_userinfo(text, mask=grippo.MASK_VALUE, *, keep_user=True)` applies the same rule to any string, and `keep_user=False` masks the whole `user:password`. `grippo.url_passwords(text)` returns every non-empty password that call masks, in order, read by the same scanner, so code that checks or rejects a URL password needs no pattern of its own. `scalo.grippo` re-exports every public grippo name, so an app imports them from scalo and needs no grippo pin of its own.

A closed quoted value after `=` or `:` keeps its quotes, so JSON, TOML and Python repr stay valid. A quoted value runs to the first quote no backslash escapes, so `password="a\"b"` and `{"password": "a\"b"}` are masked whole. One with no such quote is masked to its next quote. One with no closing quote at all is masked to the end of its line, or, for a double-quoted value after `:`, which may cross lines, to the end of the text short of a line break that ends it. Whitespace around `=` never crosses a line. `==` is not read as an assignment, and `=>` is.

A `Name(...)` value, as a Rust `Debug` dump or a Python repr writes one, is masked whole up to its closing parenthesis, so `db_password: Some("a b")` and `token=Token(value='a b')` leave nothing of the value behind. The name is letters, digits and `_`. Parentheses nest, and a quoted string inside may hold `)` and span lines. It closes at its first quote no backslash escapes or, with none left in the text, at its next quote. A value that does not close within 4096 UTF-8 bytes is masked to the end of the text, short of a line break that ends it.

These rules are checked against scalo-rs's credential-masking corpus, copied as `tests/fixtures/patterns/credential_masking_parity.json`.

`SensitiveDataFilter` in `scalo.logger.filters` is a stdlib `logging.Filter` that masks a record's message and arguments the same way. Add custom fields for every masking path with `SensitiveDataFilter.add_sensitive_fields({"employee_id", "tax_id"})`. A name may be in any script and matches in any case. A Greek name ending in `ς` matches its capitals only with the `σ` spelling beside it. Add both `κωδικός` and `κωδικόσ`. A name with no letter or digit raises `ValueError`, because it could match nothing.

## Layer 3 email addresses

Layer 3 redacts an email address written literally or percent-encoded, the way a URL or an HTTP or IdP error writes it: `@` as `%40` or `%2540`, and `+` in the local part as `%2B` or `%252B`, hex in either case. The address alone is replaced, so an escape before it survives. Each input and what Layer 3 does with it:

- `userKey=sentinel.user%40example.com` -- `userKey=[EMAIL_REDACTED]`
- `filter=login%20eq%20%22sentinel.user%40example.com%22` -- `filter=login%20eq%20%22[EMAIL_REDACTED]%22`
- `next=%253Fuser%253Dsentinel.user%2540example.com` -- `next=%253Fuser%253D[EMAIL_REDACTED]`
- `discount=50%40off` -- unchanged, no dot in the domain
- `pkg@1.2.3`, `lodash%404.17.21` -- unchanged, no letter in the last domain label <!-- doclint-disable-line DOC-AGE-3 -->
- `user@10.0.0.1` -- unchanged, an IPv4 host is not an email domain <!-- doclint-disable-line DOC-AGE-3 -->

Both forms need a local part, a separator and a dotted domain with a letter in its last label. Package version pins and npm or pip specs therefore pass through, and so does `user@10.0.0.1`. <!-- doclint-disable-line DOC-AGE-3 -->

Layer 3 cannot detect an opaque provider user id such as Okta's `00u1sentinel2abc3`. Mask it by field name: `SensitiveDataFilter.add_sensitive_fields({"okta_user_id"})` masks a bound `okta_user_id` field and `okta_user_id=...` in message text.

## Authorization headers

Every value in a `headers` or `response_headers` mapping or pair list is masked, `content-type` included. Log one you need as a field of its own.

Layer 2 masks the scheme and credentials after a key holding `authorization`, such as `Proxy-Authorization` or `HTTP_AUTHORIZATION`, so `Authorization: SSWS abc` becomes `Authorization: [CREDENTIAL_FIELD_REDACTED]`. The credentials are comma-separated items, so a `Digest username="u", response="r"` list goes whole. An item runs to white space, `,`, `}` or `"`, takes a quoted string after `=` whole, and never crosses a line, so `Authorization: Basic abc status=401` keeps `status=401`.

After `=` an item ends at `&` as well, which separates form fields there, so `Authorization: SharedAccessSignature sr=x&sig=y` masks whole, but `authorization=Basic abc&page=2` keeps `&page=2`. Prose with no `:` or `=` after the word is left alone, and a non-credential key such as `authorization_url=https://idp/authorize next=1` stays in clear. After `authorization=`, `authorization=https://idp/authorize next=1` loses `next=1` as well.

After any other credential key, an unquoted value starting with an authentication scheme is read the same way, so `x-api-key: Token abc` and `header_value=Basic abc` mask whole. The schemes are the IANA registry's (`Basic`, `Bearer`, `Concealed`, `Digest`, `DPoP`, `GNAP`, `HOBA`, `Mutual`, `Negotiate`, `OAuth`, `PrivateToken`, `SCRAM-SHA-1`, `SCRAM-SHA-256`, `vapid`) and `ApiKey`, `AWS4-HMAC-SHA256`, `NTLM`, `SharedAccessSignature`, `SharedKey`, `SharedKeyLite`, `Splunk`, `SSWS` and `Token`, in any case. A value starting with any other word keeps the word after it, so `password: abc later` keeps `later`, but `auth=basic user=bob` loses `user=bob`.

## Double-colon keys and signed URLs

A key and its value may be joined by `::`, and Layer 2 reads the value after both colons, so `password::abc` becomes `password::[CREDENTIAL_FIELD_REDACTED]`.

Both scalo-py and scalo-rs leave a Hiera-style colon key such as `profile::db::password: x` in clear, because grippo can't tell it from a `module::path: value` log target. The `=` form (`profile::db::password=x`) still masks.

Layer 2 masks the value of `sig`, `X-Amz-Signature`, `X-Amz-Security-Token`, `X-Goog-Signature` and `Signature` (CloudFront), written in any case right after `?` or `&` and followed by `=`, up to the next `&`, white space, quote or the end of the text. So an Azure SAS URL keeps everything but its `sig=`, and S3 and GCS presigned URLs lose their signatures. A longer name holding `sig`, such as `signal=`, `design=` or `?signature_type=`, is left alone.
