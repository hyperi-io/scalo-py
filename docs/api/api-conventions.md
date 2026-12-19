# API conventions

`scalo.api` holds a FastAPI service to one set of API conventions. One resource hierarchy names every operation, so the OpenAPI spec, a CLI and MCP tools generated from it group and name things the same way. It supplies the operation ids, the `x-scalo` OpenAPI extension, ETag and If-Match, `dry_run`, RFC 9457 problem+json errors, list pagination, `view`, long-running operations, and a conformance check that fails a test when a route drifts.

```bash
pip install 'scalo[api]'
```

The `api` extra adds `fastapi`, `starlette`, `pydantic` and `pydantic-core`. Base `import scalo` never imports `scalo.api` or FastAPI, and `import scalo.api` without the extra raises `ImportError: scalo.api needs the 'api' extra: pip install 'scalo[api]'`.

The routes name each operation once, in the spec, and every client and check reads it from there.

```mermaid
flowchart LR
    accTitle: L4 Detail -- What reads the spec
    accDescr: Routes written with scalo.api produce an OpenAPI spec with the x-scalo extension. A typed UI client, the CLI scalo.cli.openapi generates, the MCP tools scalo.mcp generates and the conformance test in CI all read that spec. The conformance test also walks app.routes.

    routes["Routes with<br/>scalo.api"]
    spec["OpenAPI spec<br/>with x-scalo"]

    subgraph readers["Read the spec"]
        ui["Typed UI client"]
        cli["Generated CLI"]
        mcp["MCP tools"]
        test["Conformance test"]
    end

    routes --> spec
    spec --> readers

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef ext fill:#EEF0F2,stroke:#6B7280,stroke-width:1px,stroke-dasharray:4 3,color:#1F2937
    classDef group fill:none,stroke:#64748B,stroke-width:1px,stroke-dasharray:2 4
    class ui ext
    class readers group
```

*Figure 1. L4 Detail -- What reads the spec. Typed UI client is the app's client, outside scalo.* Up: [scalo docs](../README.md).

`scalo.cli.openapi` generates the CLI and `scalo.mcp` the MCP tools, and `assert_conformant` runs the conformance test.

## Quick start

<details>
<summary>The whole service in one file</summary>

```python
import threading
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Response

from scalo.api import (
    DryRun, Hierarchy, ListQuery, Page, PreconditionHeaders,
    etag_of, install, list_query, paginate, permission, sort_by_order,
)

hierarchy = Hierarchy(base_path="/api/v1", singletons={"deployment"})
app = FastAPI(generate_unique_id_function=hierarchy.unique_id)

def require(action: str):
    @permission(action)                     # names the action in the spec, the check stays yours
    def check() -> None: ...
    return check

router = APIRouter(prefix="/sources")
SourceList = Annotated[ListQuery, Depends(list_query(order_by=("name", "display_name"), tiebreak="name"))]
writes = threading.Lock()

@router.get("", dependencies=[Depends(require("source:read"))])
def list_sources(query: SourceList, enabled: bool | None = None) -> Page[Source]:   # sources.list
    """List sources."""
    rows = sort_by_order(store.find(enabled=enabled), query.order_by)
    return paginate(rows, query, bound={"enabled": enabled})

@router.put("/{source}", dependencies=[Depends(require("source:write"))])
def apply_source(source: str, body: Source, pre: PreconditionHeaders,
                 dry_run: DryRun, response: Response) -> Source:   # sources.apply
    """Create or replace a source."""
    with pre.guard(writes, lambda: store.etag(source)):   # None when it does not exist yet
        if not dry_run:
            store.write(source, body)
    response.headers["ETag"] = etag_of(body)
    return body

app.include_router(router, prefix="/api/v1")
install(app, hierarchy)                     # problem+json handlers + annotated spec
```

</details>

`install` rejects an app built without `generate_unique_id_function=hierarchy.unique_id`. It wraps whatever `app.openapi` is when called, so assign a custom one first, or call `annotate_openapi(spec, app.routes, hierarchy)`, `declare_etag_headers(spec)` and `declare_problem_responses(spec)` inside it.

## The hierarchy

Resource names alternate collection and id, after Google AIP-122: `sources/{source}/rules/{rule}`. Collections are plural and kebab-case. A singleton has no id and may have children: `deployment`, `orgs/{org}/usage`. Nest only for ownership, a child whose life ends with its parent. The operation id is the resource names, then the verb, below the base path:

| Method and path | Operation id | Why |
| --- | --- | --- |
| `GET /sources` | `sources.list` | GET on a collection |
| `POST /sources` | `sources.create` | POST on a collection |
| `GET /sources/{source}` | `sources.get` | GET on an id |
| `PUT /sources/{source}` | `sources.apply` | PUT creates or replaces |
| `PATCH /sources/{source}` | `sources.update` | - |
| `DELETE /sources/{source}` | `sources.delete` | - |
| `GET /sources/{source}/rules` | `sources.rules.list` | child collection |
| `POST /sources/{source}/deploy` | `sources.deploy` | POSTed literal that is not plural: an action |
| `POST /orgs/{org}/members` | `orgs.members.create` | POSTed plural: a create |
| `POST /sources/{source}/rules/order` | `sources.rules.order` | literal after a collection with no id: an action |
| `GET /deployment` | `deployment.get` | declared singleton |
| `POST /deployment/sync` | `deployment.sync` | action on a singleton |

An action (an AIP-136 custom method) is a GET or a POST. Starlette's `{id}` matches `:`, so actions use a path segment instead of the AIP `:verb` suffix. Cross-parent listing passes `-` as the id (`sources/-/rules`) on the same route.

What the path cannot say is declared. A GET action reads as a child collection unless its verb is declared:

```python
@router.get("/{source}/preview", openapi_extra=scalo_extra(verb="preview"))   # sources.preview
```

A declared verb equal to the trailing literal makes that literal the action. A different one replaces the derived verb.

`Hierarchy` arguments:

- `base_path` -- default `""`. Prefix every path has, part of no name.
- `singletons` -- default `()`. Resource names with no id.
- `roots` -- default any. Root resources the API may declare.
- `max_depth` -- default 3. Most resource levels a path may name.
- `plurals` -- default `()`. Extra plural names that do not end in `s`, on top of `DEFAULT_PLURALS`.
- `tool_prefix` -- default `""`. Prefix of the derived MCP tool name.

A name is plural when its last word ends in `s` but not `ss`, `us` or `is`, or is listed in `plurals` or `DEFAULT_PLURALS` (`children`, `criteria`, `data`, `indices`, `media`, `metadata`, `people`). `Hierarchy.parse(path, method, *, verb=None)` returns an `OperationName` (`path`, `method`, `hierarchy`, `verb`, `group`, `resource`, `depth`, `operation_id`, `problems`) for any path. `unique_id` never raises: a path that breaks a rule still gets an id, and the conformance check reports the rule.

## The `x-scalo` extension

`annotate_openapi` writes one object onto every operation. It is derived from the path, the route's declarations and its permission dependencies, and is never written by hand:

`group` -- The root resource: the CLI group and the MCP namespace

`resource` -- The resource the verb acts on

`hierarchy` -- Resource names from the root

`verb` -- The standard method or the action

`read_only` -- True for GET, HEAD and OPTIONS, or as declared

`cli` -- `{hidden, aliases, positional}`, defaults `false`, `[]`, `[]`

`mcp` -- Present only when the route opts in: `{tool, read_only, destructive, task}`

`action` -- The RBAC action the route checks, a list when it checks several

`public` -- `true` when the route takes no permission check

`list` -- Present on a route that takes a `list_query` dependency: what the list takes, see [Lists and views](#lists-and-views)

A route declares through `openapi_extra=scalo_extra(...)`:

- `verb` -- The action a GET names, or a verb the path cannot derive
- `public` -- No permission check. Refused alongside `action`
- `action` -- The action a handler checks itself, for a check that is not a dependency
- `read_only` -- A POST that changes nothing
- `cli` -- `CliHints(hidden=False, aliases=(), positional=())`
- `mcp` -- `McpHints(tool=None, read_only=None, destructive=None, task=False)`. Passing it opts the operation in. `tool` defaults to `tool_prefix` plus the id with `_` separators, `destructive` to DELETE

The permission hook keeps scalo out of the consumer's roles. Decorate the dependency that performs the check with `permission(action)`. Every route whose dependency tree reaches it, through its dependencies, a router's or a nested one, has that action. The tag is the `ACTION_ATTRIBUTE` attribute on the callable.

## Writes: apply, preconditions and dry_run

One `apply` (PUT) creates and updates, after AIP-133, AIP-134 and AIP-154. The client sends `If-None-Match: *` to create and `If-Match: <etag>` to update. `PreconditionHeaders` reads both, and `pre.check(current_etag)` evaluates them in the RFC 9110 section 13.2.2 order: If-Match with strong comparison, then If-None-Match with weak comparison.

| Outcome | Status | `code` |
| --- | ---: | --- |
| If-Match does not match | 412 | `etag_mismatch`, with the current `etag` |
| If-Match on a resource that does not exist | 412 | `resource_missing` |
| If-None-Match matches, or is `*` on an existing resource | 412 | `resource_exists`, with the current `etag` |
| Neither header sent | 428 | `precondition_required` |
| A header that is not an entity-tag list | 400 | `invalid_precondition` |

`pre.check()` followed by a write races: two requests holding the same ETag can both pass the check before either writes. `pre.guard(lock, current_etag)` holds `lock` while it reads the current ETag, checks it and runs the write in the `with` block. The second writer is then checked against the ETag the first one left. Every writer of the resource must take the same lock. A lock holds only within one process, so with several replicas the store's write must itself be conditional: the guard yields the ETag it checked, to pass to a compare-and-swap write.

`install` declares the `ETag` response header on each GET whose path takes a PUT, PATCH or DELETE with `If-Match`, so client generators can type it. `check(current, require=False)` lets a write with neither header through. `check_preconditions` is the same check as a function. `etag_of(value)` is the SHA-256 of bytes or text as given, and of anything else as canonical JSON, so key order does not change it. `format_etag(value)` quotes an opaque value such as a git blob sha. `parse_etags(header)` returns `"*"` or a tuple of `EntityTag`.

`DryRun` is the `dry_run` query parameter, default false, after AIP-163. A handler given `dry_run=true` validates, reports the change and the ETag it would write, and commits nothing. To bind a commit to the state its preview saw, a client sends the resource's current ETag, the one the preview was computed against, as `If-Match` on both the preview and the commit: the commit then answers 412 if anyone wrote in between. The ETag it would write cannot serve, because `If-Match` is compared with the current one.

`If-Match` binds only the resource state, so a commit that should be exactly the previewed request needs the client to bind that as well. `scalo.mcp` does both, with a preview token over the ETag and the request ([mcp.md](mcp.md)).

A PATCH with an `application/merge-patch+json` body applies with `merge_patch(current, patch)`, RFC 7396: an object merges key by key, `null` deletes a key, and anything else replaces the value whole.

`dry_run` is a parameter the handler must honour. scalo does not turn the request into a no-op, and the `dry-run` conformance rule checks only that the parameter is declared.

## Lists and views

A list takes these query parameters, after AIP-158 and AIP-132:

- `page_size` -- 0 or absent gives the default (50). Above the cap (1000) is cut to it. Negative is refused with 422
- `page_token` -- The previous page's `next_page_token`
- `skip` -- Items to skip after the token's position. Negative is refused with 422. Send it on the first request only, because it counts from the token
- `filter` -- Filter expression, in the API's syntax. Only on a list built with `filter=True`
- `order_by` -- Ordering, such as `display_name desc, name`. Only on a list built with an `order_by` allow-list
- `search` -- A search term. Only on a list built with `search` fields

`ListParams` takes `page_size`, `page_token` and `skip`. `list_query(order_by=("name", "display_name"), tiebreak="name", filter=True, search=("name", "description"))` builds a dependency for a list that takes `filter`, `order_by` and `search`. A list that doesn't take `filter` or `order_by` leaves it out of the spec, and a request that sends it anyway answers 400 `unsupported_parameter`. A list that doesn't take `search` leaves it to the route, so a route with its own `search` parameter keeps working. `list_query` takes `default_page_size` and `max_page_size`. It raises `ValueError` on a default outside the cap, an `order_by` with no `tiebreak`, or an `order_by` or `search` given as one string.

`ListQuery.search` holds the term and `paginate` binds it into the page token. Matching it against the `search` fields is the route's job, since only the route knows where its items live.

The spec publishes each list's options as `x-scalo.list`, so a client builds its controls from them:

```yaml
list:
  page_size: {default: 50, max: 1000, over_max: capped}
  skip: true
  filter: false
  order_by:
    fields: [display_name, name]
    directions: [asc, desc]
    default: name
    multi: true
    field_schema: "#/components/schemas/SourcesListOrderField"
    schema: "#/components/schemas/SourcesListOrderBy"
  search: {param: search, fields: [description, name]}
```

`order_by` and `search` are there only when the list takes them. A sortable list also gets two enums in `components.schemas`, named from its operation id: `<Id>OrderField` holds the fields, and `<Id>OrderBy` holds each field and each field followed by `desc`. A client generated from the spec, such as one from openapi-typescript, types its sort control against `<Id>OrderBy`, so a sort the server would refuse doesn't compile. The `order_by` parameter stays a string, because a client may send several items. `page_size` has no `maximum`, because the server cuts a larger value to the cap rather than refusing it. A route's own filter parameters are typed with `Literal` or `StrEnum`, which the spec already publishes as enums.

`order_by` is a comma-separated list of fields, each optionally followed by `asc` or `desc`. A field outside the allow-list, a field given twice, or any other direction answers 400 `invalid_order_by`. The parsed `ListQuery.order_by` is a tuple of `SortKey(field, descending)`. It ends in the `tiebreak` field when the client didn't name it, so pages stay stable when sort values tie. With no `order_by`, it's the `tiebreak` field alone. `sort_by_order(items, query.order_by)` sorts mappings or objects in memory by dotted field paths. Missing values go last ascending and first descending.

`filter_by_search(items, query)` keeps the items where any field `list_query(search=...)` declared contains `query.search`, ignoring case. `ListQuery.search_fields` holds those fields, and no search term keeps every item.

A list answers `Page[T]`: `items`, `next_page_token` and an optional `total_size`. `next_page_token` is `null` on the last page. A UI stops paging on it with `getNextPageParam: p => p.next_page_token || undefined`. Use `||`, not `??`, so an empty string stops it as well.

`paginate(items, query, bound={...}, with_total=True)` cuts a page out of a list the server has filtered and ordered. Pass in `bound` every list parameter you add that changes `items`, such as an `enabled` flag. `search` is bound already. `encode_page_token` and `decode_page_token` do the same for a list that pages in its datastore.

A page token is base64url JSON and its HMAC-SHA256, so a client can read but not forge one. It holds the offset, the time it was issued and a hash of the request path, `filter`, `order_by`, `search` and `bound`. A token answers 400 `invalid_page_token` if it was tampered with, is older than `PAGE_TOKEN_TTL_SECONDS` (a day), or comes back with any of those changed. The client then starts again from the first page. `page_size` and `skip` may change between pages. A token grants nothing: the handler filters the list for each caller as it always does.

The key comes from the `api.page_token_key` setting (`PAGE_TOKEN_KEY_SETTING`) in the config cascade. It needs at least 32 characters and is read on first use. Without one, each process makes a random key and logs a warning. Then a token from one replica fails on another, and every token fails after a restart. Set the key wherever a service runs more than one replica.

`View` is `basic` or `full`, after AIP-157. `ListView` defaults to `basic` and `GetView` to `full`.

## Long-running operations

A request that starts slow work answers 202 with an `Operation`, after AIP-151, and a `Location` to poll:

```python
@router.post("/{source}/deploy", status_code=202, responses=ACCEPTED_RESPONSES)
def deploy(source: str, response: Response) -> Operation[DeployProgress, DeployResult]:
    operation = Operation[DeployProgress, DeployResult](name=f"operations/{tasks.start(source)}")
    return accept(response, operation, location=f"/api/v1/{operation.name}")
```

`Operation[M, R]` has `name`, `done`, `metadata` (an `M`), `error` (a `Problem`) and `response` (an `R`). A pending operation has neither `error` nor `response`, and a done one has exactly one. The model checks both. `accept(response, operation, location=...)` sets the 202 and the `Location` header, and `ACCEPTED_RESPONSES` declares that header in the spec. Serving `GET` on the polling URL is up to the app, and `TaskRunner` below stores and runs the work.

`TaskRunner` runs the work behind an `Operation` in memory, lost on restart. `runner.submit(kind, coro_fn, *args, held_to=orgs, reportable=(MyError,))` starts `coro_fn(*args, task=handle)`, and `handle.set_progress(50, "Halfway")` reports progress. `accept_task(response, info, location=...)` answers 202. `get`, `list` and `cancel` take `reader_orgs`, and a reader held to its orgs sees only tasks held to a subset of them. `wait_for_progress` feeds an SSE stream, and `await_terminal(task_id, wait)` waits inline. A failure's message reaches readers only for a `reportable` type. `max_active` caps pending plus running tasks with a 429 `too_many_tasks`, and `max_finished` bounds the tasks kept for polling.

## Errors: problem+json

`install_problem_handlers(app)` answers every error with `application/problem+json`, RFC 9457:

```json
{"type": "about:blank", "title": "Unprocessable Content", "status": 422,
 "detail": "The request has 1 invalid field(s)", "code": "validation_error",
 "errors": [{"field": "size", "location": "body", "detail": "Field required",
             "code": "missing", "pointer": "#/size"}]}
```

Each raised condition and the answer it gets:

- `ProblemError(status, detail, code=..., errors=..., headers=..., **extensions)` -- That problem. An extension may not reuse `type`, `title`, `status`, `detail` or `instance`
- `HTTPException` with text -- `detail` is the text. Headers are kept
- `HTTPException` with a dict -- `code` and `message` (or `detail`) become `code` and `detail`. Other keys, apart from `errors` and the reserved RFC 9457 members (`type`, `title`, `status`, `detail`, `instance`), become extension members
- `BlockedUrlError` from `scalo.outbound` -- 422 with its `code`, such as `host_blocked`
- Request validation -- 422 `validation_error`, one `FieldError` per field (AIP-193): `field`, `location`, `detail`, `code`, and `pointer` for a body field
- Anything else -- 500, logged with the route template, never echoing the exception's message. `catch_unhandled=False` leaves it to the server

A validation error FastAPI reports once per declaration of the same body is listed once. `envelopes={"/scim/v2": render}` renders every error under a path prefix with `render(problem, headers)`, for clients that expect another format, and the longest matching prefix wins.

`install` registers handlers for `ProblemError`, `StarletteHTTPException`, `RequestValidationError` and, unless `catch_unhandled=False`, `Exception`. FastAPI keeps the last handler registered per exception, so these replace any the app registered earlier. Pass `problem_handlers=False` to skip both the handlers and `declare_problem_responses`.

`declare_problem_responses(spec)` makes the spec say the same: it adds the `Problem` schema, with `code` and `errors` typed, and points every 4xx and 5xx response a route declares at it as `application/problem+json`, FastAPI's 422 included. It adds a `default` problem response where an operation has none, and drops FastAPI's validation-error schemas once nothing references them. `install` does both, so client generators can type the errors.

The schemas dropped are `HTTPValidationError` and `ValidationError`. A client generated from the spec that names them must move to the `Problem` schema.

## Request body cap

`RequestBodyCapMiddleware` refuses a write's body over its limit before anything else reads it. It refuses a declared `Content-Length` unread and counts what arrives when the header is missing or wrong. The route gets the body whole.

```python
app.add_middleware(RequestBodyCapMiddleware, max_bytes=lambda: settings.api.max_request_body_bytes)

@app.put("/uploads")
@body_limit(lambda: settings.uploads.max_bytes, setting="uploads.max_bytes")
async def upload(request: Request) -> None: ...
```

A limit that is a function is read on each request, so a config reload takes effect. The 413 is problem+json with `code` `payload_too_large`, `setting` and `limit`, and its `detail` names the env var that raises the setting under the active prefix. Add the middleware outside any middleware that reads the body.

## Access log

`AccessLogMiddleware` writes one INFO line, `HTTP request served`, per request once it is answered. It goes through scalo's scrubbed logger with `method`, `route`, `status`, `duration_ms` and `client`. `route` is the matched route's template, so a value in the path never reaches the log, and `__unmatched__` when nothing matched. A handler that raises logs as 500. `/healthz`, `/livez`, `/readyz` and `/metrics` write no line, and `skip_paths=` changes the set.

`scalo.metrics.http_server.route_template(scope)` gives the same template to other code. Where a parameter in a router prefix stops it naming the full template, it returns the route's own template, or `unresolved=` when given. The request histogram passes `__unresolved__`.

## Behind a proxy

`ForwardedHeadersMiddleware(app, trusted=TrustedProxies.parse("10.0.0.0/8, 192.168.1.5"))` takes the client address and scheme from `X-Forwarded-For` and `X-Forwarded-Proto`, but only when the TCP peer is a trusted proxy. It reads `X-Forwarded-For` right to left past every trusted hop, so an address the client wrote on the left never wins. An IPv4 peer a dual-stack listener reports as `::ffff:a.b.c.d` matches its IPv4 network. `*` trusts every peer, and an entry that is neither an address nor a network raises `ValueError` at startup.

## Conformance

`check_conformance(app, hierarchy, allow=..., exempt=..., spec=None)` walks `app.routes` and the spec and reports each operation that breaks a rule. `assert_conformant(...)` raises `AssertionError` with the report, for a test:

```python
def test_api_conformance():
    assert_conformant(app, HIERARCHY, allow=KNOWN_VIOLATIONS,
                      exempt=["/scim/*", "/.well-known/*", "/api/v1/auth/*"])
```

Each rule and what it fires on:

`operation-id` -- No operationId, one not of the form `<root>.<child...>.<verb>`, or one other than the derived id

`duplicate-operation-id` -- One id on two operations

`hierarchy` -- A path that breaks a resource-name rule: kebab-case, plural collections, parameter position, base path, declared roots, a method with no standard verb

`depth` -- More resource levels than `max_depth`

`extension` -- `x-scalo` missing, or different from what the route declares

`response-model` -- No response model on a status with a body

`summary` -- Neither a summary nor a docstring

`permission` -- No `x-scalo.action` and not public

`pagination` -- A list without the `page_size` and `page_token` query parameters

`list-shape` -- A list answering a bare array, or a page without an `items` array and `next_page_token`

`list-parameter` -- A list's own query parameter typed as plain text, with no `enum`, `const` or `format`. `page_token`, `filter`, `order_by` and `search` are free text and exempt

`problem-response` -- No error response, or one not declared as `application/problem+json`

`dry-run` -- A mutation, anything not read-only, without `dry_run`

`if-match` -- A PUT, PATCH or DELETE without the `If-Match` header

`exempt` takes patterns over route paths for protocol routes whose paths a standard fixes, such as SCIM, OIDC or `.well-known`. `allow` takes patterns over a violation's key, `"<rule> <METHOD> <path>"`, so an API adopts the conventions router by router: `"* * /api/v1/sigma/*"` allows a whole router. `report.allow_list()` returns the keys that would pass today, which is the starting allow-list. An entry that matches nothing fails `assert_conformant` (`strict=False` tolerates it), which keeps the list shrinking to empty. `spec=` checks a committed copy of the spec instead of `app.openapi()`.

## Public API

Each public name and what it is:

`Hierarchy`, `OperationName`, `DEFAULT_PLURALS` -- The naming model and one parsed name

`EXTENSION`, `scalo_extra`, `CliHints`, `McpHints` -- The `x-scalo` key and route declarations

`permission`, `ACTION_ATTRIBUTE` -- The permission hook

`annotate_openapi`, `install` -- Write `x-scalo` onto a spec, wire an app

`PreconditionHeaders`, `Preconditions` (`check`, `guard`), `check_preconditions`, `declare_etag_headers` -- If-Match and If-None-Match

`etag_of`, `format_etag`, `parse_etags`, `EntityTag` -- Entity-tags

`DryRun`, `View`, `ListView`, `GetView` -- Shared query parameters

`ListParams`, `ListQuery`, `list_query`, `SortKey`, `sort_by_order`, `filter_by_search`, `Page`, `paginate`, `encode_page_token`, `decode_page_token`, `DEFAULT_PAGE_SIZE`, `MAX_PAGE_SIZE`, `PAGE_TOKEN_KEY_SETTING`, `PAGE_TOKEN_TTL_SECONDS` -- Pagination

`Operation`, `accept`, `ACCEPTED_RESPONSES`, `TaskRunner`, `TaskHandle`, `TaskInfo`, `TaskStatus`, `TaskOperation`, `TaskCapacityError`, `task_operation`, `accept_task`, `MAX_ACTIVE_TASKS`, `MAX_FINISHED_TASKS`, `TASK_FAILED_MESSAGE` -- Long-running operations

`merge_patch` -- RFC 7396 merge patch

`ProblemError`, `Problem`, `FieldError`, `problem_response`, `install_problem_handlers`, `declare_problem_responses`, `PROBLEM_MEDIA_TYPE` -- problem+json

`check_conformance`, `assert_conformant`, `ConformanceReport`, `Violation` -- The conformance check

`RequestBodyCapMiddleware`, `body_limit`, `TOO_LARGE_CODE`, `DEFAULT_BODY_SETTING` -- The request body cap

`AccessLogMiddleware`, `ACCESS_LINE` -- The access log

`ForwardedHeadersMiddleware`, `TrustedProxies` -- Client address and scheme behind trusted proxies

scalo-rs has no counterpart: this is a control-plane concern, and scalo-rs serves the data plane.
