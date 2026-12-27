# NativeDepsContract

Runtime shared libraries the container needs beyond what the wheels
have. The contract drives the Dockerfile's APT block automatically --
consumers don't hand-write `RUN apt-get install` lines.

```python
from scalo.deployment import NativeDepsContract, AptRepoContract
```

No scalo-py extra installs a package beyond `ca-certificates`. The confluent-kafka wheel bundles a librdkafka with OpenSSL and zlib linked in, uv's Python in `/opt/python` holds its OpenSSL, and `ca-certificates` fills the CA store both read.

## `NativeDepsContract`

The fields, with the type and default of each:

| Field | Type | Default |
| --- | --- | --- |
| `apt_repos` | `list[AptRepoContract]` | `[]` |
| `apt_packages` | `list[str]` | `[]` |
| `distro` | `BaseDistro \| None` | `None`, left out when unset |
| `unresolved_base_image` | `str \| None` | `None`, left out when unset |
| `contradicted_base_image` | `str \| None` | `None`, left out when unset |
| `distro_codename` | `str` | `resolute` |

Three fields mirror scalo-rs's audit record. `distro` holds the release the package names were resolved for (`resolute`, `trixie`, `bookworm`, `noble`, `jammy` or `focal`). `unresolved_base_image` records an image whose release could not be derived, and `contradicted_base_image` one that names a different release from the one config stated. Both factories set `distro` from `distro_codename` when scalo knows that release. A contract that names `distro` but not `distro_codename` takes `distro_codename` from it.

- `is_empty()` -- shortcut the Dockerfile generator uses to emit a
  smaller APT block when there's nothing extra.
- `for_scalo_extras(extras, base_image, *, distro_codename=...)` --
  factory for the scalo-py extras an app uses.
- `for_scalo_features(features, base_image, *, distro_codename=...)`
  -- factory for polyglot apps that re-bind a scalo-rs core.

`distro_codename` names the base-image suite the package names were
selected for, and is recorded in the emitted contract so CI can audit
which suite an image targets. It defaults to `resolute` (Ubuntu 26.04),
the release of the default base image. Set it when `base_image` is on another release.

State it explicitly -- never sniff it out of the base-image string.
`debian:13-slim`, `debian:stable-slim` and any digest-pinned reference
all defeat substring matching, and getting it wrong produces a package
name that doesn't exist in the target suite (see
[`for_scalo_features`](#for_scalo_features-polyglot-apps)).

`for_scalo_extras(extras, base_image)` takes your `pyproject.toml` extras list, the same strings used in `pip install "scalo[...]"`. No extra, `kafka` included, maps to a package, so the contract records only the release (`distro_codename`) for CI to audit.

## `AptRepoContract`

A custom APT repository, for a package no distro suite has.

| Field | Required | Notes |
| --- | --- | --- |
| `key_url` | yes | GPG key URL -- fetched via `curl -fsSL` |
| `key_fingerprint` | no | OpenPGP fingerprint of the primary key |
| `keyring` | yes | Absolute path of the key file in the image, ending in `.gpg` |
| `url` | yes | Base URL after `deb` |
| `codename` | no | The repository's suite |
| `packages` | no | Packages installed from this specific repo |
| `install_env` | no | Environment for this repo's `apt-get install` |

`key_fingerprint` is the primary key's fingerprint, uppercase hex with no spaces. The build fails when the downloaded file doesn't hold that key, and trusts no other key in the file. An empty value skips the check and trusts them all. The basename of `keyring`, without the extension, names the sources-list file, so two repos can't share it. Each part of its path takes letters, digits, `.`, `_` and `-`, and can't start with a dot. The build makes its directory. `codename`, for example `noble`, falls back to the contract's `distro_codename` when empty. `install_env` applies to the `apt-get install` of this repo's packages only, never an image `ENV`, and is left out of the contract JSON when empty.

A package that refuses to install until a licence is accepted takes `install_env: {"ACCEPT_EULA": "Y"}`, and its repo gets its own install line, `&& ACCEPT_EULA='Y' apt-get install -y --no-install-recommends <packages>`. Keys are sorted and values single-quoted, as scalo-rs writes them.

`codename` is the suite the repository publishes, which is not always the base image's suite. Leave it empty to take the contract's release.

For distro-versioned package names (`libgit2-1.9` vs `libgit2-1.7`) use
`distro_codename` on the contract instead -- never this field.

## `for_scalo_features` (polyglot apps)

For a service with a Rust core re-bound to Python, `for_scalo_features(features, base_image)` takes scalo-rs Cargo feature names and maps them to runtime APT packages. The scalo-rs release build links librdkafka, OpenSSL, zlib and zstd statically, so only `directory-config-git` installs a package.

| Cargo feature | APT packages |
| --- | --- |
| `directory-config-git` | `libgit2-*`, by release |
| any other | - |

`directory-config-git` installs:

- `libgit2-1.9` on resolute and trixie
- `libgit2-1.5` on bookworm
- `libgit2-1.7` on noble
- `libgit2-1.1` on jammy
- `libgit2-28` on focal

The libgit2 name comes from `distro_codename` via `libgit2_runtime_package()`, which raises `ValueError` for a release outside `BaseDistro`. A soname-versioned package has no alias to fall back on, so the name must match the release.

scalo-rs's `NativeDepsContract::for_scalo_features` names the same packages. It derives the release from `base_image` and records `unresolved_base_image` or `contradicted_base_image`, where scalo-py takes `distro_codename` as given and ignores `base_image`.

Check a package name by building the image on the target base, never by reading a distribution's package pages or search UI. A name that resolves through a `Provides:` alias doesn't show on those pages, so a name that looks missing there can still install.

## No musl, no Alpine

Application images use a glibc base -- Ubuntu by default. `validate_base_image()` returns a mismatch for a base or builder image whose name contains `alpine` or `musl`.

`confluent-kafka`, scalo's C-linked dependency, publishes manylinux wheels and no musllinux ones. On Alpine, `uv` would build it from source, a much slower build that yields a slower runtime. The builder's `UV_NO_BUILD=1` on the dependency phase turns that into a build failure.

The Alpine references in this repo are test scaffolding only. `tests/e2e/test_contract_artefacts.py` builds a label-only mock, and `tests/unit/deployment/test_container_standard.py` feeds `python:<version>-alpine` to the guard.

## Dockerfile APT block behaviour

When the contract is empty (`is_empty()` is true), the Dockerfile
emits a single short `RUN apt-get install` line with just the base
packages (plus dev tools when `image_profile=ImageProfile.DEVELOPMENT`).

When non-empty, the block:

1. Copies each repository's signing key from the `apt-keys` stage to its `keyring` path, and installs the base packages.
2. For each `AptRepoContract`: writes a `deb [signed-by=<keyring>] <url> <codename> main` entry to `/etc/apt/sources.list.d/<keyring-stem>.list`.
3. Re-runs `apt-get update` and installs the packages of every repo without `install_env`, plus `apt_packages`, when there are any.
4. Installs each repo with `install_env` in its own command, the variables as its prefix.
5. Cleans `/var/lib/apt/lists/*`.

A contract with a custom repository also gets the `apt-keys` stage, ahead of the runtime stage. It downloads each key file with `curl` and writes the `keyring` with `gpg`. With a `key_fingerprint` the keyring holds that key and its subkeys alone, whatever else the file holds. The key fetch adds neither tool to the runtime image. List one the app calls in `apt_packages`.

The development profile also installs `curl netcat-openbsd iputils-ping bash strace tcpdump procps dnsutils net-tools less jq` in the base packages step.
