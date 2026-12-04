# Expression

[CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md) (Common Expression Language) evaluation backed by the `common-expression-language` package, which wraps the Rust `cel` crate (formerly `cel-interpreter`) via PyO3. scalo-rs (the `scalo` crate) compiles against the same crate, so Python and Rust services parse and evaluate an expression the same way. The extra's floor in `pyproject.toml`, with its reason beside it, is the first release that imports in a clean install and is built on the `cel` version scalo-rs compiles against.

```bash
pip install scalo[expression]
```

```python
from scalo.expression import evaluate, validate

errors = validate('severity == "critical" && amount > 10000')
assert errors == []

result = evaluate('amount > 10000', {"amount": 15000})
assert result is True
```

## Why CEL, why this wrapper

- CEL has no side effects and terminates by construction, so an operator-supplied rule is safe to evaluate.
- One Rust implementation means a rule that scores `true` in Python scores `true` in Rust.
- This wrapper adds the **expression profile**, the subset of CEL with a bounded cost per record. Regex, per-element iteration and time functions are refused until the app unlocks them, see [The expression profile](#the-expression-profile).

## API

| Function | Returns | Use for |
|----------|---------|---------|
| `validate(expr, profile=None)` | `list[str]` (empty if valid) | UI pre-submit, config validation |
| `diagnose(expr, profile=None)` | `list[Diagnostic]` (empty if valid) | an editor that underlines the call or token at fault |
| `evaluate(expr, ctx)` | the typed result | one-shot evaluation |
| `evaluate_condition(expr, ctx)` | `bool` | scoring conditions, alert triggers (missing fields -> `False`) |
| `compile_expression(expr, profile=None)` | `Program` | hot-path reuse: compile once, execute many |
| `transpile_to_clickhouse(expr, profile=None, *, json_columns=(), columns=None, json_fallback=None)` | `str` (SQL) | push CEL filters down into ClickHouse queries |

`profile=None` enforces the profile the config cascade sets, and `evaluate` and `evaluate_condition` always do. `compile_expression`, `evaluate` and `transpile_to_clickhouse` raise `ExpressionError` on profile violations or syntax errors, with an `errors: list[str]` attribute carrying every diagnostic. [rules.md](rules.md) builds ordered first-match rule sets on top.

## Validating and locating a problem

```python
from scalo.expression import validate

errors = validate('amount > 10000 && severity == "critical"')
assert errors == []

errors = validate('items.map(x, x.size)')
# ["Function 'map()' is not allowed in the expression profile. Per-element
#   iteration has O(n) cost proportional to collection size. Set
#   allow_iteration: true in expression config to permit."]
```

Returns a list rather than raising, so a UI renders every error at once. The profile check reads the expression the way CEL's lexer does. A function name inside a string or bytes literal (quoted, triple-quoted or raw) or a `//` comment is data, so `msg.contains("map(x)")` validates clean. Whitespace or a comment between a name and its `(` does not hide a call, so `x.matches//\n("a")` is refused like `x.matches("a")`.

`diagnose` finds what `validate` finds, each as a `Diagnostic` with a `message` and a `span`. The span is a byte range into the UTF-8 text, `end` exclusive, so `expr.encode()[span.start:span.end]` is the text at fault:

```python
from scalo.expression import diagnose

found = diagnose('severity == "high" && host.matches("^w")')
found[0].span    # Span(start=27, end=34), the name "matches"

found = diagnose("severity == && x")
found[0].message  # "Syntax error: extraneous input '&&' expecting ..."
found[0].span     # Span(start=12, end=13), where the parser stopped
```

An editor that indexes strings by character or by UTF-16 code unit, as JavaScript does, converts the span against the same text:

```python
expr = 'label == "été 😀" && x.map(a, a)'
span = diagnose(expr)[0].span   # Span(start=27, end=30), bytes
span.char_offsets(expr)         # (22, 25), so expr[22:25] == "map"
span.utf16_offsets(expr)        # (23, 26), the emoji counts as two units
```

Both raise `ValueError` for a span outside the text or one that ends inside a character.

A profile finding spans the function name, and the profile is checked before the expression is parsed. A syntax error spans the character the parser stopped at, one diagnostic per parser error. An empty expression has no span. `scan_profile(expr, profile=None)` runs only the profile check, and `check_profile` is the same without spans.

## Evaluating

```python
from scalo.expression import evaluate

result = evaluate('severity == "critical"', {"severity": "critical"})
assert result is True

result = evaluate('size(tags) > 0', {"tags": ["foo", "bar"]})
assert result is True
```

`size()` of a string counts its code points, as the CEL spec and grippo do, so a string holding the one character U+00E9 has size 1. The cel runtime counts UTF-8 bytes, so scalo compiles `size()` calls to its own function. The ClickHouse transpiler emits `lengthUTF8()` for a string, so both select the same rows.

`evaluate` compiles on every call, which is fine for occasional checks and wasteful for repeated evaluation against many records.

When the same expression runs against millions of records:

```python
from scalo.expression import compile_expression

program = compile_expression("amount > threshold")
for record in stream:
    if program.execute(record):
        forward(record)
```

`compile_expression` validates against the profile and compiles once. `program.execute(ctx)` is the per-record hot path, with no parsing and no profile checks.

`bool()` evaluates on every path, as the CEL spec defines it: a bool passes through, and a string converts from `1`, `t`, `true`, `TRUE` or `True` and their `0`, `f`, `false`, `FALSE`, `False` counterparts. Any other value is an evaluation error. The cel runtime has no `bool()`, so the returned `Program` registers it when the expression calls it. `program.execute` takes a mapping or a `cel.Context`, and a context that defines its own `bool` keeps it. The ClickHouse transpiler emits `toBool`, which agrees on those ten spellings and also accepts others, `yes` and mixed case among them.

`evaluate_condition` suits routing rules, alert triggers, and `when:` clauses. Missing fields return `False` instead of raising:

```python
from scalo.expression import evaluate_condition

evaluate_condition('severity == "critical"', {})        # False
evaluate_condition('severity == "critical"', {"severity": "info"})  # False
evaluate_condition('severity == "critical"', {"severity": "critical"})  # True
evaluate_condition('user.role == "admin"', {"user": {}})  # False
```

An invalid expression returns `False`, and so does every error the cel package raises while evaluating: a missing variable or map key, a type mismatch, division by zero, an index out of range, an overflow. Each distinct expression is compiled once and kept in an LRU cache of 1,024, so calling it per record with the same few conditions compiles nothing after the first call.

## The expression profile

Allowed functions (frozenset, exposed as `ALLOWED_FUNCTIONS`):

- String methods: `contains`, `startsWith`, `endsWith`
- Size / existence: `size`, `has`
- Type casts: `int`, `uint`, `double`, `string`, `bool`, `bytes`
- Type introspection: `type`, `dyn`
- Timestamp accessors: `getFullYear`, `getHours` and the rest of the `get*` family

A function in neither list is refused, so a misspelt name fails validation rather than evaluation.

Restricted categories, each refused until its flag is set (`DISALLOWED_FUNCTIONS` is all three):

| Category | Functions | Flag | Why |
|---|---|---|---|
| `RESTRICTED_REGEX` | `matches` | `allow_regex` | regex cost per record is unbounded |
| `RESTRICTED_ITERATION` | `map`, `filter`, `exists`, `exists_one`, `existsOne`, `all` | `allow_iteration` | cost grows with the collection |
| `RESTRICTED_TIME` | `timestamp`, `duration` | `allow_time` | keeps a result independent of when the pipeline ran it |

An app sets the flags under `expression` in its config, and every call with `profile=None` reads them from the module-level `settings`, which a `ServiceApp` makes its loaded config, `--config` file and `env_prefix` included:

```yaml
expression:
  allow_regex: true
```

`ProfileConfig(allow_regex=True)` passed as `profile=` overrides the cascade for one call. Once the cascade has an `expression` section that reads cleanly, that profile is kept for the life of the process. Until then each call reads the cascade again and keeps every restriction on, so a read before config loads never pins the defaults. A flag that is not `true` or `false` leaves every restriction on.

## Transpile to ClickHouse SQL

```python
from scalo.expression import transpile_to_clickhouse

sql_where = transpile_to_clickhouse('severity == "critical" && amount > 10000')
# Returns the ClickHouse WHERE-clause fragment
```

Use this when you have a CEL rule the operator defined, and you want to push the filter down into a ClickHouse `WHERE` clause instead of fetching every row and filtering in Python. Raises `TranspileError` for constructs that don't map to SQL. `matches()` transpiles to `match()` only under a profile that allows regex.

Division pushes down only where the expression fixes its type, because CEL divides ints as integers and doubles as doubles. An int literal, `int()`, `size()` or `%` on either side makes it ClickHouse's `intDiv`, which truncates toward zero as CEL does, and a double literal or `double()` makes it `/`. `total / count`, with no typed operand, raises `TranspileError`: evaluate it in process, or write `total / double(count)`.

ClickHouse infers a dynamic `JSON` path's type per row, so `doc.port` can hold an Int64 in one row and a String in the next. Compared as one type, the query fails with `NO_COMMON_TYPE` or `TYPE_MISMATCH` once a second type lands there, and `IN` fails on any JSON path. Pass `json_columns` and each path under those columns reads the typed sub-column the other operand picks:

```python
transpile_to_clickhouse('doc.port == 8080', json_columns=["doc"])
# coalesce(doc.port.:Int64 = 8080, doc.port.:UInt64 = 8080, doc.port.:Float64 = 8080,
#          if(doc.port IS NULL, NULL, false))
```

The answer is CEL's, row by row. `doc.port == 8080` never matches the string `"8080"`, `!=` holds for a row of another type, and a comparison that CEL rejects (`>` on a string and a number, `.contains()` on a number) matches nothing, negated or not. String methods read `.:String`, a bare path in a condition reads `.:Bool`, `size()`, `int()`, `uint()`, `double()` and `string()` read every sub-column they accept, and arithmetic reads `.:Int64` or `.:Float64` by its literal. A path compared with another path, or with a value of no fixed type, raises `TranspileError`.

Limits, all from ClickHouse:

- A path declared with a type in the column (`JSON(port UInt16)`) has no typed sub-columns. List only columns whose filtered paths are dynamic.
- JSON `null` is stored as an absent path, so `== null` and `has()` cannot tell the two apart.
- A string ClickHouse infers as a date or time is not a String. Insert with `input_format_try_infer_dates=0` and `input_format_try_infer_datetimes=0` to keep it one.

A table that keeps its known fields as columns and the rest in one JSON column takes `columns` and `json_fallback`. A name whose root is not in `columns` reads as a path under the fallback column, typed as above, so a rule written against the record's field names runs on either layout:

```python
transpile_to_clickhouse('test == "x"', columns=["ts", "host", "_json"], json_fallback="_json")
# coalesce(_json.test.:String = 'x', if(_json.test IS NULL, NULL, false))
```

A name with a column reads the column. `json_fallback` without `columns` raises `ValueError`.

## Result types and errors

CEL types map to Python types directly: `bool`, `int`, `float`, `str`, `list`, `dict`. CEL never mixes int and double: `evaluate('1 + 1.0')` raises `TypeError`, so write `1.0 + 1.0` or convert with `double()`. Int division truncates toward zero (`-7 / 2` is `-3`), and `%` takes the dividend's sign.

| Exception | When |
|-----------|------|
| `ExpressionError(errors=[...])` | Profile violation or parse error. `errors` is the list returned by `validate`. |
| `RuntimeError` | Evaluation failed at runtime, such as a missing variable. |
| `TypeError` | An operation CEL does not define for its operand types, such as `"a" > 1` or `1 + 1.0`. |
| `TranspileError` | `transpile_to_clickhouse` couldn't lower this construct. |

## Cross-language parity

```python
# Python -- scalo
from scalo.expression import evaluate
evaluate('amount > threshold', {"amount": 15000, "threshold": 10000})  # True
```

```rust
// Rust -- the scalo crate
use scalo::expression::evaluate;
evaluate("amount > threshold", &ctx)?  // also true
```

scalo-py evaluates through common-expression-language 0.10, which bundles an older `cel` crate than scalo-rs's 0.16. They agree on everything above, `size()` code points included, except these:

| Expression | scalo-rs | scalo-py |
|---|---|---|
| `double('NaN') < 1.0`, or any ordering with NaN | `false` | `TypeError` (no such overload) |
| `{'a': 1}.all(k, v, v > 0)`, a two-variable comprehension | evaluates | `RuntimeError` (undefined variable) |
| `has(_table)`, `has()` on a bare name | evaluates | `ExpressionError` (invalid argument to `has()`) |

`has()` on a field, such as `has(metadata.source)`, works in both.
