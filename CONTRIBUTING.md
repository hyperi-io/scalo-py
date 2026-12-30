# Contributing

This guide covers this repository, which is licensed Apache-2.0 or MIT as its LICENSE file says.

## Issues

- Pick the form that fits: bug report, feature request or task. A maintainer triages it, so leave labels alone.
- Search open and closed issues first. Add to an existing one rather than opening a duplicate.
- Security problems never go in a public issue. Follow the [security policy](https://github.com/hyperi-io/.github/blob/main/.github/SECURITY.md).

## Pull requests

1. Open or find the issue first. One issue, one pull request. No drive-by changes alongside it.
2. Fork and branch from `main`. Members of the organisation branch in the repository itself.
3. Name the issue it fixes, as in `Fixes #NNN`.
4. Title it as a Conventional Commit, such as `fix: handle an empty config file`. A squash merge uses the title as the commit subject.
5. The type sets the release. `fix:` ships a patch and `feat:` a minor, and most changes are `fix:`. Leave versions, tags and the changelog alone, because CI writes them.
6. Don't add a dependency unless the issue asked for one.
7. Run the repository's own checks before you push. Repositories with a `.hyperi-ci.yaml` use `hyperi-ci check`. Read the workflow files too, as some repos add their own steps.

In repositories that use hyperi-ci, a pull request from a fork runs the same checks on GitHub's free runners. A maintainer starts them for you until your first pull request is merged.

## Tests

Change the fewest tests that prove the fix, in this order.

1. Run the existing tests and find the one that should have caught it.
2. Amend that test, or add a case to its table.
3. Write a new test only when nothing existing covers the behaviour.

Test the failure cases, not only the happy path: bad input, empty input, the boundary. Test data is made up or scrubbed. No real hostnames, addresses, tokens, customer names or log lines.

## Using AI tools

You can use AI tools here. Most of us do. But a person opens the issue or pull request, and that person answers for every line of it. So leave AI attribution out: no co-author trailer and no tool named in the change. An agent never files, comments or pushes on its own.

Agents get the cause wrong far more often than they get the code wrong. They see a symptom, find something nearby that looks guilty, and fix that. So whether you are a person or an agent, the rules below are the same.

**Reproduce a bug first.** Run it on the latest release or `main`, and write down the version or commit you ran. If you can't reproduce it, say so.

**Write the root cause out step by step.** From the input to the wrong output, one step a line, each pointing at a file and line or a command you ran. "Probably a race in X" is a guess, not a cause.

**Keep facts and guesses apart.** Facts are things you ran or read, with the output. Guesses are labelled as guesses, with how confident you are and what result would prove them wrong.

**Review your own change before anyone else sees it.** Assume it is wrong. Re-read the diff and every caller of every function you changed, then run the checks again. With an agent, start a fresh session for this, so it isn't marking its own homework.

**Don't push straight away.** Open the pull request only once the cause is written out, the checks pass and the review is done. A draft pull request is fine for asking a question.

Pull requests that skip these get closed without review. Not personal. Reviewer time is the scarce part.

## Licence

Your contribution is licensed under this repository's LICENSE, the same terms everyone receives it under. Section D.6 of GitHub's Terms of Service says so for any licence, and section 5 of the Apache License 2.0 says it again for an Apache repository. There is no sign-off and no contributor agreement to sign.

## Context

### What this is

HyperI's shared Python library -- config cascade, logging, metrics, health,
secrets, Kafka and the deployment-contract generators -- published as `scalo` on
PyPI under Apache-2.0.

scalo-py and scalo-rs share conventions and have separate APIs and repositories, so check each API on its own. Where the two must agree, a shared corpus copied in from scalo-rs says so: credential masking is checked against `tests/fixtures/patterns/credential_masking_parity.json`, and the rules engine against `tests/fixtures/rules_corpus.json`.

### Where things live

| Path | What it holds |
|------|---------------|
| `src/scalo/<module>/` | One directory per module: `config`, `logger`, `metrics`, `health`, `http`, `kafka`, `secrets`, `deployment`, `cli` |
| `tests/{unit,integration,e2e,smoke}/` | Split by what each needs in order to run |
| `docs/architecture.md` | Layering, the module dependency graph, and what scalo-rs has that this does not |

### Adding a provider or a backend

A secrets provider, metrics backend, Kafka provider or log scrubber starts in your own project, where it works without us.

1. Write it as a [plug-in](docs/api/plugins.md). It imports only names those docs use, so it can move here as it is.
2. Run `<your app> plugins check`, and run the same check from a test that asserts your own values.
3. Open a feature request that says what it talks to, who runs one and what it depends on. Wait for a yes.
4. Send the file, its test and the check's output in one pull request, wired in as below.

| Part | The file goes in | What picks it |
|------|------------------|---------------|
| Secrets provider | `src/scalo/secrets/providers/` | A `ProviderType` member (`src/scalo/secrets/types.py`), and a builder in `_BUILT_IN` (`src/scalo/secrets/manager.py`) that imports the file when called |
| Metrics backend | `src/scalo/metrics/` | `BUILT_IN_BACKENDS`, `running_backend` and `_create_backend` in `src/scalo/metrics/manager.py` |
| Kafka provider | Nowhere: its facts join the tables | `DERIVATION` and `KnownProvider` in `src/scalo/kafka/providers.py` |
| Log scrubber | [grippo](https://github.com/hyperi-io/grippo-rs), as a rule | Every app gets it, with no name to pick |

Metrics and Kafka names are also listed in `src/scalo/plugins/__init__.py`, so nobody registers a second one. An extra is needed for each package that scalo doesn't have yet.

A source's extra keys, such as `dc` in the example, reach plug-ins alone. A secrets provider that takes any adds itself in two places in `src/scalo/secrets/manager.py`. Without the `options=` line of `read_source` it reads the wrong secret with no error. Without the `check_options` test in `from_config` a misspelt key fails at the first read and not at start-up.

[examples/plug-in](examples/plug-in/) is a whole project with one in it.

<details><summary>Agent</summary>

- DO: run the check against the real service before you open anything, and paste its output
- TRAP: an import from `scalo.secrets.manager` or a name with a `_` -> the names in [docs/api/plugins.md](docs/api/plugins.md) alone
- TRAP: a secret's value in an error's text -> the error's type and what was asked for
- SHORTCUT: a check that fails and is left out of the pull request -> fix it, or say which rule can't hold and why

</details>

### Commands that prove a change

```bash
make quality   # lint, type-check, security audit
make test      # the core test tier
make build     # the wheel
```

The core tier excludes tests marked `full`. [tests/TESTING.md](tests/TESTING.md)
has both tiers and what each needs on the box. Read the per-job CI result, never
a local summary. Coverage below 80% fails the check.

### What tends to bite

| Don't | Do | Why |
|-------|----|-----|
| Read a skip as a pass | Make a guard fail when what it guards is absent | A parity guard fails when its fixture file is missing, and an import guard names the symbols it imports so a renamed one fails rather than skips (`2ca8329`) |
| Copy an API name or an env var out of the docs | Check the `control_var` call sites and the module | The code is the source for names, and a doc can lag a rename (`da005a0`) |
| Assume a config key you added is read | Follow it to its reader | SIGHUP reload and polling are checked on their own, and a label key is unique in the OTel label map (`6a2b21b`) |

### Where this sits

Generated from `dfe-infra/suite.yaml` via `dfe-stack suite`. Nothing in the suite
feeds this repo -- it declares no inbound edges.

| Repo | Kind | Mechanism, outbound |
|------|------|---------------------|
| dfe-engine | `python-dep`, potential | Declares `scalo` by range in `pyproject.toml`, no upper bound |
| dfe-engine | `contract-guard`, lockstep | It overrides our runtime base image with its own literal, and its own test fails when its committed Dockerfile stops matching. The validator is ours, `scalo.deployment.validate_dockerfile` |
| culvert | `python-dep`, potential | Declares `scalo` by range. A second range, for the deployment-contract generators, is dev-only |
| vector-vrl | `python-dep`, potential | Build system only, not the published wheel |
