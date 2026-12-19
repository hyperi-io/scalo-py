#  Project:   scalo
#  File:      src/scalo/api/__init__.py
#  Purpose:   API conventions for FastAPI services: one resource hierarchy for API, CLI and MCP
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""API conventions for FastAPI services, behind the ``api`` extra.

One resource hierarchy names every operation, so the spec, the CLI and MCP
tools generated from it agree. The module supplies the operation ids, the
``x-scalo`` OpenAPI extension, ETag and If-Match, ``dry_run``, problem+json
errors, list pagination, ``view``, long-running operations, and a conformance check::

    from fastapi import FastAPI
    from scalo.api import Hierarchy, install

    hierarchy = Hierarchy(base_path="/api/v1", singletons={"deployment"})
    app = FastAPI(generate_unique_id_function=hierarchy.unique_id)
    ...
    install(app, hierarchy)

Install with ``pip install 'scalo[api]'``. Base ``import scalo`` never imports
this module or FastAPI.
"""

try:
    import fastapi
except ImportError as exc:
    raise ImportError("scalo.api needs the 'api' extra: pip install 'scalo[api]'") from exc
del fastapi

from .access_log import ACCESS_LINE, AccessLogMiddleware
from .body_limits import (
    DEFAULT_BODY_SETTING,
    TOO_LARGE_CODE,
    RequestBodyCapMiddleware,
    body_limit,
)
from .conformance import ConformanceReport, Violation, assert_conformant, check_conformance
from .extension import ACTION_ATTRIBUTE, EXTENSION, CliHints, McpHints, permission, scalo_extra
from .forwarded import ForwardedHeadersMiddleware, TrustedProxies
from .hierarchy import DEFAULT_PLURALS, Hierarchy, OperationName
from .merge_patch import merge_patch
from .openapi import annotate_openapi, install
from .operations import ACCEPTED_RESPONSES, Operation, accept
from .pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PAGE_TOKEN_KEY_SETTING,
    PAGE_TOKEN_TTL_SECONDS,
    ListParams,
    ListQuery,
    Page,
    SortKey,
    decode_page_token,
    encode_page_token,
    filter_by_search,
    list_query,
    paginate,
    sort_by_order,
)
from .params import DryRun, GetView, ListView, View
from .preconditions import (
    EntityTag,
    PreconditionHeaders,
    Preconditions,
    check_preconditions,
    declare_etag_headers,
    etag_of,
    format_etag,
    parse_etags,
)
from .problems import (
    PROBLEM_MEDIA_TYPE,
    FieldError,
    Problem,
    ProblemError,
    declare_problem_responses,
    install_problem_handlers,
    problem_response,
)
from .tasks import (
    MAX_ACTIVE_TASKS,
    MAX_FINISHED_TASKS,
    TASK_FAILED_MESSAGE,
    TaskCapacityError,
    TaskHandle,
    TaskInfo,
    TaskOperation,
    TaskRunner,
    TaskStatus,
    accept_task,
    task_operation,
)

__all__ = [
    "ACCEPTED_RESPONSES",
    "ACCESS_LINE",
    "ACTION_ATTRIBUTE",
    "DEFAULT_BODY_SETTING",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_PLURALS",
    "EXTENSION",
    "MAX_ACTIVE_TASKS",
    "MAX_FINISHED_TASKS",
    "MAX_PAGE_SIZE",
    "PAGE_TOKEN_KEY_SETTING",
    "PAGE_TOKEN_TTL_SECONDS",
    "PROBLEM_MEDIA_TYPE",
    "TASK_FAILED_MESSAGE",
    "TOO_LARGE_CODE",
    "AccessLogMiddleware",
    "CliHints",
    "ConformanceReport",
    "DryRun",
    "EntityTag",
    "FieldError",
    "ForwardedHeadersMiddleware",
    "GetView",
    "Hierarchy",
    "ListParams",
    "ListQuery",
    "ListView",
    "McpHints",
    "Operation",
    "OperationName",
    "Page",
    "PreconditionHeaders",
    "Preconditions",
    "Problem",
    "ProblemError",
    "RequestBodyCapMiddleware",
    "SortKey",
    "TaskCapacityError",
    "TaskHandle",
    "TaskInfo",
    "TaskOperation",
    "TaskRunner",
    "TaskStatus",
    "TrustedProxies",
    "View",
    "Violation",
    "accept",
    "accept_task",
    "annotate_openapi",
    "assert_conformant",
    "body_limit",
    "check_conformance",
    "check_preconditions",
    "declare_etag_headers",
    "declare_problem_responses",
    "decode_page_token",
    "encode_page_token",
    "etag_of",
    "filter_by_search",
    "format_etag",
    "install",
    "install_problem_handlers",
    "list_query",
    "merge_patch",
    "paginate",
    "parse_etags",
    "permission",
    "problem_response",
    "scalo_extra",
    "sort_by_order",
    "task_operation",
]
