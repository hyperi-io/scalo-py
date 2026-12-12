#  Project:   scalo
#  File:      src/scalo/api/conformance.py
#  Purpose:   Check every API operation against the conventions, with an allow-list to adopt them gradually
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Check every operation of an app against the API conventions.

One test holds an API to them::

    def test_api_conformance():
        assert_conformant(app, HIERARCHY, allow=KNOWN_VIOLATIONS, exempt=["/scim/*", "/.well-known/*"])

``allow`` lists today's violations so a consumer can adopt the conventions
router by router. Each entry is a pattern over a violation's key,
``"<rule> <METHOD> <path>"``, so ``"* * /api/v1/sigma/*"`` allows a whole
router. An entry that matches nothing fails the check, which keeps the list
shrinking. ``exempt`` names paths the conventions never apply to, such as
SCIM or OIDC, whose shape a protocol fixes.

The rules:

==========================  =====================================================
``operation-id``            missing, not ``<root>.<child...>.<verb>``, or not the
                            id the hierarchy derives
``duplicate-operation-id``  the same id on two operations
``hierarchy``               the path breaks a resource-name rule
``depth``                   more resource levels than the hierarchy allows
``extension``               ``x-scalo`` missing, or not what the route declares
``response-model``          no response model on a response with a body
``summary``                 neither a summary nor a docstring
``permission``              no ``x-scalo.action`` and not declared public
``pagination``              a list without the ``page_size`` and ``page_token``
                            query parameters
``list-shape``              a list answering a bare array, or a page without an
                            ``items`` array and ``next_page_token``
``list-parameter``          a list's own query parameter typed as plain text,
                            with no enum, const or format a client can type
``problem-response``        no error response, or one not declared as
                            ``application/problem+json``
``dry-run``                 a mutation without the ``dry_run`` query parameter
``if-match``                a PUT, PATCH or DELETE without the ``If-Match`` header
==========================  =====================================================
"""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from fastapi import FastAPI
from fastapi.routing import RouteContext

from scalo._openapi import RefResolver, json_media, merge_all_of, merged_parameters

from .extension import EXTENSION, declared_extension, dependency_listing
from .hierarchy import Hierarchy, OperationName
from .openapi import api_routes, operation_extension, route_actions
from .problems import PROBLEM_MEDIA_TYPE

_OPERATION_ID = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*(\.[a-z][a-z0-9]*(-[a-z0-9]+)*)+$")
_SPEC_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})
_NO_BODY_STATUS = frozenset({204, 205, 304})
_PRECONDITION_METHODS = frozenset({"PUT", "PATCH", "DELETE"})
# Free text by design: list_query's own parameters.
_FREE_TEXT_LIST_PARAMETERS = frozenset({"page_token", "filter", "order_by", "search"})


@dataclass(frozen=True, slots=True)
class Violation:
    """One operation breaking one rule.

    Attributes:
        rule: The rule's name, such as ``pagination``.
        method: The HTTP method.
        path: The route path.
        operation_id: The operation's id in the spec, if it has one.
        message: What is wrong, and how to fix it.
    """

    rule: str
    method: str
    path: str
    operation_id: str | None
    message: str

    @property
    def key(self) -> str:
        """``"<rule> <METHOD> <path>"``, which an allow-list entry matches."""
        return f"{self.rule} {self.method} {self.path}"


@dataclass(frozen=True, slots=True)
class ConformanceReport:
    """The outcome of :func:`check_conformance`.

    Attributes:
        violations: Violations no allow-list entry covers.
        allowed: Violations an allow-list entry covers.
        unused_allowances: Allow-list entries that matched no violation.
        checked: Operations checked.
        exempt: Operations skipped as exempt.
    """

    violations: tuple[Violation, ...]
    allowed: tuple[Violation, ...]
    unused_allowances: tuple[str, ...]
    checked: int
    exempt: int

    @property
    def ok(self) -> bool:
        """No uncovered violation and no unused allow-list entry."""
        return not self.violations and not self.unused_allowances

    def allow_list(self) -> list[str]:
        """The keys of every violation, allowed or not: the allow-list that would pass today."""
        return sorted({violation.key for violation in (*self.violations, *self.allowed)})

    def format(self) -> str:
        """A readable report naming each violation and the allow-list entry that would cover it."""
        lines = [
            f"API conformance -- violations: {len(self.violations)}, allowed: {len(self.allowed)}, "
            f"unused allow-list entries: {len(self.unused_allowances)}, checked: {self.checked}, exempt: {self.exempt}"
        ]
        for violation in self.violations:
            lines.append(f"  {violation.key}: {violation.message}")
        if self.unused_allowances:
            lines.append("  allow-list entries that match nothing, to remove:")
            lines.extend(f"    {entry!r}" for entry in self.unused_allowances)
        return "\n".join(lines)


def _success_properties(operation: dict[str, Any], resolver: RefResolver) -> dict[str, Any]:
    """Properties of the first 2xx response's JSON body, through a referenced response."""
    # A YAML spec reads unquoted status codes as integers, beside string keys such as "default".
    for status, response in sorted((operation.get("responses") or {}).items(), key=lambda pair: str(pair[0])):
        if str(status).startswith("2") and isinstance(response, dict):
            media = json_media(resolver.resolve(response).get("content")) or {}
            return merge_all_of(media.get("schema"), resolver)[0]
    return {}


def _parameters(item: dict[str, Any], operation: dict[str, Any], resolver: RefResolver) -> set[tuple[str, str]]:
    """``(location, lower-case name)`` for every parameter, path-item and referenced ones included."""
    return {(parameter["in"], parameter["name"].lower()) for parameter in merged_parameters(item, operation, resolver)}


def _plain_text_parameters(item: dict[str, Any], operation: dict[str, Any], resolver: RefResolver) -> list[str]:
    """Names of query parameters whose schema is a string, or a string or null, with nothing a client can type."""
    plain: list[str] = []
    for parameter in merged_parameters(item, operation, resolver):
        if parameter["in"] != "query" or parameter["name"] in _FREE_TEXT_LIST_PARAMETERS:
            continue
        schema = resolver.resolve(parameter.get("schema") or {})
        options = [resolver.resolve(option) for option in schema.get("anyOf") or [schema]]
        texts = [option for option in options if option.get("type") != "null"]
        if len(texts) == 1 and texts[0].get("type") == "string" and not {"enum", "const", "format"} & texts[0].keys():
            plain.append(parameter["name"])
    return sorted(plain)


def _extension_drift(actual: Any, expected: dict[str, Any]) -> str | None:
    """Why the spec's ``x-scalo`` is not the expected one, or None when it is."""
    if not isinstance(actual, dict):
        return f"no {EXTENSION}: wire the app with scalo.api.install(), or call annotate_openapi() on its spec"
    differing = sorted(key for key in {*actual, *expected} if actual.get(key) != expected.get(key))
    if not differing:
        return None
    return f"{EXTENSION} disagrees with the route on {differing}: it is written by annotate_openapi(), never by hand"


@dataclass(frozen=True, slots=True)
class _Expected:
    """What one route method should look like in the spec."""

    operation_id: str
    name: OperationName
    extension: dict[str, Any]


def _operation_problems(
    item: dict[str, Any],
    operation: dict[str, Any],
    expected: _Expected,
    context: RouteContext,
    hierarchy: Hierarchy,
    id_counts: Counter[Any],
    resolver: RefResolver,
) -> list[tuple[str, str]]:
    """``(rule, message)`` for every rule one operation breaks."""
    problems: list[tuple[str, str]] = []
    name, extension = expected.name, expected.extension
    operation_id = operation.get("operationId")
    params = _parameters(item, operation, resolver)

    if not isinstance(operation_id, str) or not operation_id:
        problems.append(("operation-id", f"no operationId: the hierarchy derives {expected.operation_id!r}"))
    elif not _OPERATION_ID.match(operation_id):
        problems.append(("operation-id", f"{operation_id!r} is not <root>.<child...>.<verb>"))
    elif operation_id != expected.operation_id:
        problems.append(
            (
                "operation-id",
                f"{operation_id!r} is not the derived {expected.operation_id!r}: build the app with "
                "generate_unique_id_function=hierarchy.unique_id and set no operation_id by hand",
            )
        )
    if isinstance(operation_id, str) and id_counts[operation_id] > 1:
        problems.append(("duplicate-operation-id", f"{operation_id!r} names {id_counts[operation_id]} operations"))
    if name.problems:
        problems.append(("hierarchy", "; ".join(name.problems)))
    if name.depth > hierarchy.max_depth:
        problems.append(("depth", f"{name.depth} resource levels, over the limit of {hierarchy.max_depth}"))
    drift = _extension_drift(operation.get(EXTENSION), extension)
    if drift:
        problems.append(("extension", drift))
    if context.response_model is None and context.status_code not in _NO_BODY_STATUS:
        problems.append(("response-model", "no response model: set response_model or annotate the return type"))
    if not (context.summary or context.description):
        problems.append(("summary", "neither a summary nor a docstring"))
    if "action" not in extension and not extension.get("public"):
        problems.append(
            (
                "permission",
                f"no {EXTENSION}.action and not public: guard it with a permission() dependency, "
                "or declare scalo_extra(public=True)",
            )
        )
    if name.verb == "list":
        missing = [key for key in ("page_size", "page_token") if ("query", key) not in params]
        if missing:
            problems.append(
                ("pagination", f"a list without the {' and '.join(missing)} query parameter: use ListParams")
            )
        properties = _success_properties(operation, resolver)
        items = resolver.resolve(properties.get("items") or {})
        if items.get("type") != "array" or "next_page_token" not in properties:
            problems.append(("list-shape", "a bare array or a page without items and next_page_token: answer Page[T]"))
        plain = _plain_text_parameters(item, operation, resolver)
        if plain:
            problems.append(
                (
                    "list-parameter",
                    f"query parameters {plain} take any text: type them as a Literal or StrEnum, "
                    "or move a search to list_query(search=...)",
                )
            )
    errors = {
        str(status): resolver.resolve(response)
        for status, response in (operation.get("responses") or {}).items()
        if str(status)[0] in "45" or str(status) == "default"
    }
    plain = sorted(
        status for status, response in errors.items() if PROBLEM_MEDIA_TYPE not in (response.get("content") or {})
    )
    if not errors or plain:
        problems.append(
            ("problem-response", f"error responses {plain} are not {PROBLEM_MEDIA_TYPE}: wire the app with install()")
        )
    if not extension["read_only"]:
        if ("query", "dry_run") not in params:
            problems.append(("dry-run", "a mutation without the dry_run query parameter: take DryRun"))
        if name.method in _PRECONDITION_METHODS and ("header", "if-match") not in params:
            problems.append(("if-match", "a write without the If-Match header: take PreconditionHeaders"))
    return problems


def check_conformance(
    app: FastAPI,
    hierarchy: Hierarchy,
    *,
    allow: Iterable[str] = (),
    exempt: Iterable[str] = (),
    spec: dict[str, Any] | None = None,
) -> ConformanceReport:
    """Check every operation the app serves against the API conventions.

    Args:
        app: The application.
        hierarchy: The naming model the app is held to.
        allow: Patterns over violation keys (``"<rule> <METHOD> <path>"``) for
            violations accepted for now.
        exempt: Patterns over route paths the conventions do not apply to.
        spec: The spec to check, such as a committed copy. Defaults to ``app.openapi()``.

    Returns:
        The report. Its :attr:`~ConformanceReport.ok` is the pass condition.
    """
    spec = app.openapi() if spec is None else spec
    paths: dict[str, Any] = spec.get("paths") or {}
    resolver = RefResolver(spec)
    allow_patterns = tuple(dict.fromkeys(allow))
    exempt_patterns = tuple(exempt)
    id_counts = Counter(
        operation.get("operationId")
        for item in paths.values()
        for method, operation in item.items()
        if method in _SPEC_METHODS and isinstance(operation, dict)
    )

    found: list[Violation] = []
    checked = exempted = 0
    for context in api_routes(app.routes):
        path = context.path_format or ""
        methods = sorted(context.methods or ())
        if any(fnmatchcase(path, pattern) for pattern in exempt_patterns):
            exempted += len(methods)
            continue
        declared = declared_extension(context.openapi_extra)
        verb = declared.get("verb")
        actions = route_actions(context)
        listing = dependency_listing(context.dependant)
        expected_id = hierarchy.unique_id(context)
        for method in methods:
            checked += 1
            item = paths.get(path, {})
            operation = item.get(method.lower())
            if not isinstance(operation, dict):
                found.append(Violation("operation-id", method, path, None, "the spec carries no operation for it"))
                continue
            name = hierarchy.parse(path, method, verb=verb if isinstance(verb, str) else None)
            expected = _Expected(expected_id, name, operation_extension(name, declared, actions, hierarchy, listing))
            operation_id = operation.get("operationId")
            problems = _operation_problems(item, operation, expected, context, hierarchy, id_counts, resolver)
            for rule, message in problems:
                found.append(
                    Violation(rule, method, path, operation_id if isinstance(operation_id, str) else None, message)
                )

    violations: list[Violation] = []
    allowed: list[Violation] = []
    used: set[str] = set()
    for violation in found:
        matched = [pattern for pattern in allow_patterns if fnmatchcase(violation.key, pattern)]
        used.update(matched)
        (allowed if matched else violations).append(violation)
    return ConformanceReport(
        violations=tuple(violations),
        allowed=tuple(allowed),
        unused_allowances=tuple(pattern for pattern in allow_patterns if pattern not in used),
        checked=checked,
        exempt=exempted,
    )


def assert_conformant(
    app: FastAPI,
    hierarchy: Hierarchy,
    *,
    allow: Iterable[str] = (),
    exempt: Iterable[str] = (),
    spec: dict[str, Any] | None = None,
    strict: bool = True,
) -> ConformanceReport:
    """Fail a test when the app breaks the conventions, for use under pytest.

    Args:
        app: The application.
        hierarchy: The naming model the app is held to.
        allow: Patterns over violation keys accepted for now.
        exempt: Patterns over route paths the conventions do not apply to.
        spec: The spec to check. Defaults to ``app.openapi()``.
        strict: Also fail on an allow-list entry that matches nothing.

    Returns:
        The report, when it passes.

    Raises:
        AssertionError: With the formatted report, on any uncovered violation,
            or on an unused allow-list entry when ``strict``.
    """
    report = check_conformance(app, hierarchy, allow=allow, exempt=exempt, spec=spec)
    if report.violations or (strict and report.unused_allowances):
        raise AssertionError(report.format())
    return report
