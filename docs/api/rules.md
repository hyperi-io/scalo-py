# Rules

`scalo.rules` sets target fields on a record from an ordered rule set. For each target in the order the set lists them, the first row in declared order that matches the record and resolves a value sets it. A row tests the record with a native test or a [CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md) Fast condition, and takes its value as a literal, a copy of a field, or a field mapped through a bounded lookup table.

The format, the findings and the outcomes are scalo-rs's `scalo::rules`, checked against the same corpus (`tests/fixtures/rules_corpus.json`, copied from scalo-rs). Every corpus case gives the same findings and outcomes in both, and both read CEL literals and comments the same way when they scan a `when` condition for restricted calls ([scalo-rs 2.14.19 and later](https://github.com/hyperi-io/scalo-rs/releases/tag/v2.14.19)). <!-- doclint-disable-line DOC-AGE-2 -->

A number reads as serde_json prints it, in both. An integer in the i64 or u64 range is written as is. Any other number is an f64 in its shortest digits, fixed from `0.00001` to below `1e16` (`1.50` reads `1.5`, `1e2` reads `100.0`), and in exponent form outside that (`1e-7`, `1.8446744073709552e+19`).

`equals` compares a number field with its value read the same way, so `"1.50"` matches `1.5`, and compares a string field with the value as written.

One difference is known. Python's `json` reads `-0` as the integer `0`, so a record holding `-0` reads `0` here and `-0.0` in scalo-rs.

Each target takes the value of its first matching row, in the order the set lists the targets, and a per-call clamp can then replace a value outside its allowed set.

```mermaid
flowchart LR
    accTitle: L4 Detail -- Rule set evaluation
    accDescr: A record goes through the rows for target 1, then the rows for target 2, in order. The first row that matches sets each target. A per-call clamp then checks the value against its allowed set. An allowed value is the outcome, and any other is replaced by the default and counted.

    record(["Record"])
    t1["Target 1 rows,<br/>in order"]
    t2["Target 2 rows,<br/>in order"]
    clamp{"Value in the<br/>allowed set?"}
    outcome(["Table<br/>outcome"])
    fallback(["Default,<br/>counted"])

    record --> t1
    t1 --> t2
    t2 --> clamp
    clamp -->|yes| outcome
    clamp -.->|no| fallback

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef decision fill:#FCF1D6,stroke:#9A6700,stroke-width:1px,color:#3D2A00
    class clamp decision
```

*Figure 1. L4 Detail -- Rule set evaluation.* Up: [scalo docs](../README.md).

The default replaces the value and becomes the outcome. A call with no clamp takes the targets' values as they are.

## A rule set

```yaml
name: ingest                   # the rule_set metric label, default "rules"
targets: [_source, _org_id]    # evaluation order
lookups:
  aliases: { logs_syslog: syslog, logs_beats_winlog: windows }
rules:
  - id: category
    set: { _source: { lookup: aliases, from: tags.event.category } }
  - id: web
    match: { field: host, op: starts_with, value: web- }
    set: { _source: { value: web } }
  - id: main
    set: { _source: { value: main } }
  - id: org-tags
    match: { field: tags.event.org_id, op: exists }
    set: { _org_id: { from: tags.event.org_id } }
  - id: windows-org
    when: '_source == "windows" && has(tags.event)'
    set: { _org_id: { value: win-ops } }
```

Each key and what it holds:

- `name` -- The `rule_set` metric label: 1 to 128 letters, digits and `._:/@-`, starting with a letter or digit
- `targets` -- The fields the set assigns, in evaluation order, at most `MAX_TARGETS` (8)
- `lookups.<table>` -- A map of text to text. At most `max_lookup_entries` entries (100,000 by default), no empty key or value
- `rules[].id` -- Stable, unique id: the `rule` metric label and how an editor names the row. Same characters as `name`
- `rules[].match` -- A native test. With neither `match` nor `when` the row always matches
- `rules[].when` -- A CEL Fast condition, in place of `match`
- `rules[].set` -- Exactly one entry: the target field and its action

The config is the parsed YAML or JSON mapping. A key the format does not have, or a value of the wrong type, is an error at its location, so a misspelt key never drops a test silently. Field paths are dotted (`tags.event.category`) and traverse nested objects only.

### Native tests

Every test but `exists` reads the field's text: a string as written, a boolean as its JSON text, a number as serde_json prints it (`1.5`, `100.0`, `1e-7`). A missing field, null, an object or an array fails every test, and so passes a negated one.

| `op` | Operands | Field text |
| --- | --- | --- |
| `equals` | `value` | is `value` |
| `starts_with` | `value` | starts with `value` |
| `ends_with` | `value` | ends with `value` |
| `contains` | `value` | contains `value` |
| `prefix_and_suffix` | `prefix`, `suffix` | starts with `prefix` and ends with `suffix` |
| `length` | `min`, `max`, either open | is `min` to `max` characters long |
| `exists` | - | is present and not empty, or the field is an object or array |
| `regex` | `value` | matches the pattern |

`regex` is refused unless the profile sets `allow_regex`.

`negate: true` inverts any test. `all: [...]` holds when every part does, takes `negate` as well, and nests at most 16 deep. A test given an operand it does not take is refused.

A `regex` pattern compiles once, when the set compiles, into grippo's `StrMatcher`, which reads it as Rust's `regex` crate does and runs the cheapest check that gives the same answer. scalo-rs runs grippo's matcher too, so both accept and refuse the same patterns. Lookaround and backreferences are refused, an empty pattern is refused, and `$` matches at the end of the text and nowhere else.

### CEL Fast conditions

`when` compiles under the expression profile ([expression.md](expression.md#the-expression-profile)): the options' `profile`, or `expression.*` from the config cascade when no options are given. Each top-level name the condition reads comes from the value an earlier target set, else the record. A condition that is not `true`, or fails to evaluate, does not match.

As in scalo-rs, grippo lowers a `when` to checks it runs on the record's JSON wherever it can, and its cel-rust fallback runs the rest (`bool()`, for one), on the same JSON. A lowered `has(a.b)` reads false when `a` is absent, so `!has(event.message)` holds on `{"x": 1}`, where cel would fail and the row would not match. grippo lowers `matches()` only when the profile sets `allow_regex`.

### Actions

The action, with its value and when it finds nothing:

| Action | Value | If nothing found |
| --- | --- | --- |
| `{ value: text }` | the literal | never, so a literal row shadows the rows its test covers |
| `{ from: field }` | the field's text | no match, the next row runs |
| `{ lookup: table, from: field }` | the table's entry for the field's text | no match, the next row runs |

Empty text reads as no value everywhere: `from` an empty field does not match, and an empty `value` or table entry is refused.

### Targets in order

A row for a later target that reads an earlier target's field reads the value this pass set, when a row set one, else the record's. An earlier target reads the record's value of a later one. So with `targets: [_source, _org_id]` an org row can test the source the same pass chose.

A producer that builds a rule set in code uses `RuleSetSpec`, `RuleSpec`, `MatchSpec` and `ActionSpec` from `scalo.rules`, the types the YAML above parses into.

## Compile and check

```python
from scalo.expression import ProfileConfig
from scalo.rules import CompileOptions, RuleSet, RulesError

rules = RuleSet.compile(config)                     # cascade profile
rules = RuleSet.compile(config, CompileOptions(profile=ProfileConfig(allow_regex=True)))
findings = RuleSet.check(config)                    # never raises
```

One pass reports every finding, so an editor shows them all at once. `compile` raises `RulesError`, and its `diagnostics` lists them. A `RuleDiagnostic` has:

- `severity` -- `Severity.ERROR` stops the set compiling, `Severity.WARNING` does not
- `location` -- The config location, e.g. `rules[2].match.value`, `targets[0]`, `lookups.aliases`
- `rule` -- The id of the row it concerns
- `message` -- What is wrong
- `span` -- For `when`, the byte range in the condition: the function name the profile refused, or the form grippo refused. None for text cel's lexer can't read

`dataclasses.asdict(finding)` gives a JSON-ready dict. The span is UTF-8 bytes, and `finding.span.utf16_offsets(condition)` gives the offsets a JavaScript editor indexes by ([expression.md](expression.md#validating-and-locating-a-problem)). Warnings are reported once the set has no errors: a row an earlier row of the same target always fires before, because the earlier row sets a literal and is unconditional, has the same test, or is a plain `exists` on the field the later row needs. `rules.warnings` keeps the warnings of a compiled set.

## Evaluate

```python
from scalo.rules import Clamp

outcome = rules.evaluate(record)
outcome = rules.evaluate(record, Clamp("_org_id", allowed_orgs, "default"))
for field, assignment in outcome:
    record[field] = assignment.value
```

A record is a parsed JSON object, a `dict` or any `Mapping`.

Each outcome and what it holds:

- `get(target)` -- The `Assignment` (`value`, `rule`), or `None` when no row set it and the clamp left the record's value
- `value(target)` -- The assigned `str`, or `None` when no row set it and the clamp left the record's value
- iteration -- Each assigned field with its assignment, in target order
- `clamp` -- A `ClampResult` with `outcome` `KEPT`, `REPLACED` (with `was` and `rule`) or `DEFAULTED`, `None` without a clamp

### The clamp

`Clamp(target, allowed, default)` is per call, so each credential or listener brings a separate allowed set. After every target is set, the clamp target's final value, the row's or else the record's, is checked against `allowed`. A value outside it becomes `default` (`REPLACED`, naming the row that produced it). No value at all becomes `default` (`DEFAULTED`). The caller keeps `default` inside `allowed`, and a `frozenset` keeps the check one hash lookup.

### Counting

Every row counts the records it set its target on, and the clamp counts what it replaced, per row and for values the record carried.

Each way to read the counts, and what it returns:

- `rules.usage()` -- Per row, in evaluation order: `rule`, `target`, `hits`, `clamped`, since the set compiled
- `rules.record_clamped()` -- Replaced values no row set
- `rules_hits_total{rule_set, rule}` -- With `CompileOptions(metrics=manager)`, cumulative across reloads
- `rules_clamped_total{rule_set, rule}` -- Same. `rule="(record)"` (`RECORD_LABEL`) for a value the record carried

`rules.evaluate` takes a lock per record to count. `with rules.batch() as batch:` counts each `batch.evaluate` locally and adds the totals once, at `batch.flush()` or when the block ends. A set is safe to share between threads.

## Reload

```python
rules = RuleSet.from_file_section("config.yaml", "routing.rules")
```

`from_file_section` reads the YAML file and compiles the section at the dotted key. A file that cannot be read or parsed, or has no such section, raises `RulesLoadError`. A section that does not compile raises `RulesError` with its findings. To reload a set the app keeps in its config cascade, compile it in the `ConfigReloader` `validate_fn`, which keeps the last good config when it returns false ([../core-pillars/config.md](../core-pillars/config.md#hot-reload)).
