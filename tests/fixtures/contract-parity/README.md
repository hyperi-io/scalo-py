# contract-parity golden fixtures

## deployment-contract.json

A deployment contract scalo-rs emitted, copied from `hyperi-io/scalo-rs:crates/scalo/tests/fixtures/contract-parity/deployment-contract.json` by the `vendor:` block in `.hyperi-ci.yaml`. scalo-rs pins it from its own serialiser in `crates/scalo/tests/integration/contract_parity.rs`, which sets every optional field so none is left out of the file. `tests/unit/deployment/test_contract_parity.py` parses it with scalo-py's models, re-emits it and checks nothing was dropped or changed.

## compose.json

The Compose fragment each library writes for that contract, with other `extra_ports` in some cases and the health check's `test:` line left out. `tests/unit/deployment/test_contract_parity.py` compares scalo-py's.

The files here come from scalo-rs at the `ref` that block pins. Never edit them by hand: move the ref and run `hyperi-ci vendor sync`.

## v1-output.txt

`v1-output.txt` is the cross-language byte-equivalence reference for the **Contract Identity Annotation Scheme v1** (`<namespace>.contract.*`), rendered under the default label namespace `io.scalo` (`DEFAULT_LABEL_NAMESPACE`).

It holds four sections, separated by `=== <section-name> ===` headers:

| Section | Source |
|---|---|
| `dockerfile-labels` | `ContractIdentity.as_dockerfile_labels("io.scalo")` |
| `yaml-annotations-indent-0` | `ContractIdentity.as_yaml_annotations("io.scalo", indent=0)` |
| `yaml-annotations-indent-2` | `ContractIdentity.as_yaml_annotations("io.scalo", indent=2)` |
| `yaml-annotations-indent-4` | `ContractIdentity.as_yaml_annotations("io.scalo", indent=4)` |

All sections use the canonical test inputs:

```text
source_commit = "0123456789abcdef0123456789abcdef01234567"
image_ref     = "ghcr.io/hyperi-io/dfe-loader:v2.7.3"
```

`tests/unit/deployment/test_contract_identity_parity.py` asserts that `ContractIdentity` produces byte-identical output to each section of this file, and scalo-rs's parity test reads the same bytes. Any divergence is a generator regression OR a deliberate spec change -- if deliberate, change the file in scalo-rs, sync it here, and bump `VERSION` in `contract_identity.py` when the scheme itself breaks. `tests/unit/test_vendor_freshness.py` (full tier) fails when the pinned ref falls behind scalo-rs's latest release.

### File format invariants

- LF line endings (`newline="\n"`).
- UTF-8 encoded.
- Trailing newline at end of file (POSIX-standard).
- Each section's content is terminated by the next `===` header OR EOF.
- No blank lines inside a section's content block.
