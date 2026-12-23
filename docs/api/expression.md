# Expression

[CEL](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md) (Common Expression Language) evaluation on grippo, a core dependency. grippo runs an expression as its own checks where they cover it, and on cel-rust, the crate scalo-rs compiles against (`src/scalo/expression/__init__.py` names its version), everywhere else. So Python and Rust services parse and evaluate an expression the same way, and grippo ships wheels for Linux, arm64 macOS and Windows only, so those platforms need no Rust toolchain. The `expression` extra is empty and kept so `scalo[expression]` pins resolve.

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
- This wrapper adds the **expression profile**, the subset of CEL with a bounded cost per record. Regex, per-element iteration and time functions are refused until the app turns them on, see [The expression profile](#the-expression-profile).

## API

Each function, what it returns and what it is for:

| Function | Returns | Use for |
| --- | --- | --- |
| `validate(expr, profile=None)` | `list[str]` (empty if valid) | UI pre-submit, config validation |
| `diagnose(expr, profile=None)` | `list[Diagnostic]` (empty if valid) | an editor that underlines the call or token at fault |
| `evaluate(expr, ctx)` | the typed result | one-shot evaluation |
| `evaluate_condition(expr, ctx)` | `bool` | scoring conditions, alert triggers |
| `compile_expression(expr, profile=None)` | `Program` | hot-path reuse: compile once, execute many |
| `transpile_to_clickhouse(expr, ...)` | `str` (SQL) | push CEL filters down into ClickHouse queries |

`profile=None` enforces the profile the config cascade sets, and `evaluate` and `evaluate_condition` always do. `compile_expression`, `evaluate` and `transpile_to_clickhouse` raise `ExpressionError` on profile violations or syntax errors, with an `errors: list[str]` attribute carrying every diagnostic. Ordered first-match rule sets build on top of this module, see [rules](rules.md).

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

Returns a list rather than raising, so a UI renders every error at once. The profile check reads each call from `grippo.names`, which parses the text as cel does, and matches on the function a call resolves to, `optional.of` for `optional.of(1)`. A function name inside a string or bytes literal or a `//` comment is data, so `msg.contains("map(x)")` validates clean. Whitespace or a comment between a name and its `(` does not hide a call, so `x.matches//\n("a")` is refused like `x.matches("a")`. Text cel's lexer can't read, such as a vertical tab or a line break inside a one-line literal, is refused whole with no span: `The expression profile can't read this expression: <why> at bytes <start>..<end>`, as scalo-rs words it.

`diagnose` finds what `validate` finds, each as a `Diagnostic` with a `message` and a `span`. The span is a byte range into the UTF-8 text, `end` exclusive, so `expr.encode()[span.start:span.end]` is the text at fault:

```python
from scalo.expression import diagnose

found = diagnose('severity == "high" && host.matches("^w")')
found[0].span    # Span(start=27, end=34), the name "matches"

found = diagnose("severity == && x")
found[0].message  # "Invalid expression: text cel doesn't compile"
found[0].span     # Span(start=12, end=16), the form grippo refused
```

An editor that indexes strings by character or by UTF-16 code unit, as JavaScript does, converts the span against the same text:

```python
expr = 'label == "été 😀" && x.map(a, a)'
span = diagnose(expr)[0].span   # Span(start=27, end=30), bytes
span.char_offsets(expr)         # (22, 25), so expr[22:25] == "map"
span.utf16_offsets(expr)        # (23, 26), the emoji counts as two units
```

Both raise `ValueError` for a span outside the text or one that ends inside a character.

A profile finding spans the function name, and the profile is checked before the expression is compiled. A syntax error is one diagnostic, cel's first parse error, spanning the character the parser stopped at, as scalo-rs reports it. An empty expression has no span. `scan_profile(expr, profile=None)` runs only the profile check, and `check_profile` is the same without spans.

## Evaluating

```python
from scalo.expression import evaluate

result = evaluate('severity == "critical"', {"severity": "critical"})
assert result is True

result = evaluate('size(tags) > 0', {"tags": ["foo", "bar"]})
assert result is True
```

`size()` of a string counts its code points, as the CEL spec and grippo do, so a string holding the one character U+00E9 has size 1. The ClickHouse transpiler emits `lengthUTF8()` for a string, so both select the same rows.

`evaluate` compiles on every call, which is fine for occasional checks and wasteful for repeated evaluation against many records.

When the same expression runs against millions of records:

```python
from scalo.expression import compile_expression

program = compile_expression("amount > threshold")
for record in stream:
    if program.execute(record):
        forward(record)
```

`compile_expression` validates against the profile and compiles once. `program.execute(ctx)` is the per-record hot path, with no parsing and no profile checks. `program.source` is the expression, `program.variables()` the top-level names it reads, `program.functions()` the functions it calls, and `program.engine` is `lowered` for grippo's own checks or `cel` for the fallback.

The context reaches CEL as JSON, each value in the form scalo-rs and dfe-engine share:

| Python value | CEL sees | Read back with |
| --- | --- | --- |
| `datetime` | RFC 3339 string in UTC, `2026-01-02T03:04:05Z` | `timestamp(v)` |
| `date` | `2026-01-02` | - |
| `timedelta` | seconds, `3600.5s` | `duration(v)` |
| `Decimal`, `UUID`, IP address or network | its string | - |
| `set`, `frozenset`, `tuple` | a list | - |
| `bytes`, any other object | refused with `TypeError` | - |
| NaN or an infinity | refused with `ValueError`, as JSON has no number for it | pass it as a string |

A naive `datetime` is taken as UTC.

`bool()` evaluates as the CEL spec defines it: a bool passes through, and a string converts from `1`, `t`, `true`, `TRUE` or `True` and their `0`, `f`, `false`, `FALSE`, `False` counterparts. Any other value is an evaluation error. The ClickHouse transpiler emits `toBool`, which agrees on those ten spellings and also accepts others, `yes` and mixed case among them.

`evaluate_condition` suits routing rules, alert triggers, and `when:` clauses. Missing fields return `False` instead of raising:

```python
from scalo.expression import evaluate_condition

evaluate_condition('severity == "critical"', {})        # False
evaluate_condition('severity == "critical"', {"severity": "info"})  # False
evaluate_condition('severity == "critical"', {"severity": "critical"})  # True
evaluate_condition('user.role == "admin"', {"user": {}})  # False
```

An invalid expression returns `False`, and so does every evaluation error: a missing variable or map key, a type mismatch, division by zero, an index out of range, an overflow, a value with no JSON form. Each distinct expression is compiled once and kept in an LRU cache of 1,024, so calling it per record with the same few conditions compiles nothing after the first call.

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
| --- | --- | --- | --- |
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

`transpile_to_clickhouse` takes `(expr, profile=None, *, json_columns=(), columns=None, json_fallback=None)`. Use this when you have a CEL rule the operator defined, and you want to push the filter down into a ClickHouse `WHERE` clause instead of fetching every row and filtering in Python. It reads CEL with `grippo.expr.parse`, and raises `TranspileError` for constructs that don't map to SQL, such as an index, a map or a bytes literal. `matches()` transpiles to `match()` only under a profile that allows regex.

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
- A pushed-down filter matches CEL on date strings only if the writer inserted them with `input_format_try_infer_dates=0` and `input_format_try_infer_datetimes=0`. Without both, ClickHouse stores a date string as a date, drops its UTC offset, and a filter on the text misses it. Which forms it takes depends on `date_time_input_format`, which clickhouse-connect sets to `best_effort`.

A table that keeps its known fields as columns and the rest in one JSON column takes `columns` and `json_fallback`. A name whose root is not in `columns` reads as a path under the fallback column, typed as above, so a rule written against the record's field names runs on either layout:

```python
transpile_to_clickhouse('test == "x"', columns=["ts", "host", "_json"], json_fallback="_json")
# coalesce(_json.test.:String = 'x', if(_json.test IS NULL, NULL, false))
```

A name with a column reads the column. `json_fallback` without `columns` raises `ValueError`.

## Result types and errors

CEL types map to Python types directly: `bool`, `int`, `float`, `str`, `list`, `dict`, `None`. CEL never mixes int and double: `evaluate('1 + 1.0')` raises `ValueError: type_mismatch`, so write `1.0 + 1.0` or convert with `double()`. Int division truncates toward zero (`-7 / 2` is `-3`), and `%` takes the dividend's sign.

Each exception and when it is raised:

- `ExpressionError(errors=[...])` -- Profile violation or parse error. `errors` is the list returned by `validate`
- `ValueError` -- Evaluation failed, the message naming cel's error: `missing_root` or `missing_field` for an absent name or key, `type_mismatch` for `"a" > 1` or `1 + 1.0`, `out_of_range` for `x / 0` or an index past the end, `overflow`, `conversion`, `undeclared`, `function`, `duplicate_key`, `malformed` or `other`. Also a NaN or an infinity in the context
- `TypeError` -- A context value with no JSON form, such as `bytes`
- `grippo.PanicError` -- grippo panicked, which is a bug in grippo
- `TranspileError` -- `transpile_to_clickhouse` couldn't lower this construct

`EVALUATION_ERRORS` in `scalo.expression.cel` is the last three before `TranspileError`, for an `except` that treats any of them as no answer.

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

Both run the same cel-rust, so they agree on NaN ordering (`false`), `size()` code points and `has(_table)` on a bare name (true when the record has the field). Time functions, two-variable comprehensions and type names evaluate on both.
