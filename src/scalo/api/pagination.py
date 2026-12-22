#  Project:   scalo
#  File:      src/scalo/api/pagination.py
#  Purpose:   AIP-158 list pagination: signed page tokens, skip, order_by and search allow-lists, a server cap
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Paginated lists after AIP-158 (pagination) and AIP-132 (List).

A list declares the parameters it honours and answers a :class:`Page`::

    SourceList = Annotated[ListQuery, Depends(list_query(order_by=("name", "display_name"), tiebreak="name"))]

    @router.get("", response_model=Page[Source])
    def list_sources(query: SourceList, enabled: bool | None = None) -> Page[Source]:
        rows = sort_by_order(store.find(enabled=enabled), query.order_by)
        return paginate(rows, query, bound={"enabled": enabled})

``list_query`` publishes what the list takes as ``x-scalo.list`` in the spec, so a
client can build its sort, search and paging controls from it.

A ``page_size`` of 0 or none gets the default, one above the cap is cut to it,
and a negative one is refused. A page token carries an HMAC-SHA256, so a client
can't forge one, and it is bound to the request path, ``filter``, ``order_by``
and every ``bound`` value: a token sent with any of them changed, tampered with,
or older than :data:`PAGE_TOKEN_TTL_SECONDS` answers 400 ``invalid_page_token``.
"""

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Query, Request
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from scalo.api.extension import LIST_ATTRIBUTE
from scalo.api.problems import ProblemError
from scalo.logger import logger

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 1000
PAGE_TOKEN_TTL_SECONDS = 86_400
PAGE_TOKEN_KEY_SETTING = "api.page_token_key"  # noqa: S105 -- a setting name, not a secret

_INVALID = "The page_token is not one this API issued for this list and these parameters, or it has expired"

# A token stamped this far ahead of the clock is refused, allowing for skew between replicas.
_CLOCK_SKEW_SECONDS = 60

# One signing key per process, derived on first use from the config cascade.
_signing_key: bytes | None = None
_signing_key_lock = threading.Lock()


def _page_key() -> bytes:
    global _signing_key
    with _signing_key_lock:
        if _signing_key is None:
            from scalo.config import settings

            secret = str(settings.get(PAGE_TOKEN_KEY_SETTING) or "")
            if secret:
                if len(secret) < 32:
                    raise ValueError(f"{PAGE_TOKEN_KEY_SETTING} needs at least 32 characters")
                _signing_key = hmac.digest(secret.encode("utf-8"), b"scalo.api page token", "sha256")
            else:
                logger.warning(
                    "No page token key: tokens break across replicas and restarts",
                    setting=PAGE_TOKEN_KEY_SETTING,
                )
                _signing_key = secrets.token_bytes(32)
        return _signing_key


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(fields: Mapping[str, Any]) -> str:
    """``fields`` as JSON, then a ``.`` and its HMAC-SHA256, both base64url."""
    payload = json.dumps(fields, separators=(",", ":")).encode("utf-8")
    return f"{_b64(payload)}.{_b64(hmac.digest(_page_key(), payload, 'sha256'))}"


def _open(token: str) -> dict[str, Any]:
    """The fields of a token :func:`_sign` made with this key and inside its TTL.

    Raises:
        ValueError: The token is malformed, its HMAC does not match, or it has expired.
    """
    body, _, mac = token.partition(".")
    payload, signature = _unb64(body), _unb64(mac)
    if not hmac.compare_digest(signature, hmac.digest(_page_key(), payload, "sha256")):
        raise ValueError("bad signature")
    fields = json.loads(payload)
    issued = fields.get("t") if isinstance(fields, dict) else None
    if not isinstance(issued, int) or not -_CLOCK_SKEW_SECONDS <= time.time() - issued <= PAGE_TOKEN_TTL_SECONDS:
        raise ValueError("expired")
    return fields


@dataclass(frozen=True, slots=True)
class SortKey:
    """One field of an ordering.

    Attributes:
        field: The field name, dotted for a subfield.
        descending: Sort high to low.
    """

    field: str
    descending: bool = False

    def __str__(self) -> str:
        """The key as ``order_by`` writes it."""
        return f"{self.field} desc" if self.descending else self.field


@dataclass(frozen=True, slots=True)
class ListQuery:
    """One list request's paging, filtering and ordering.

    Attributes:
        page_size: Items to return, already defaulted and capped.
        page_token: The ``next_page_token`` of the previous page, if any.
        skip: Items to skip past the token's position.
        filter: The filter expression, in the API's own syntax, where the list takes one.
        order_by: The parsed ordering, with the list's tiebreak appended when the client did not name it.
        path: The request path, which a page token is bound to.
        search: The search term, where the list takes one.
        search_fields: The fields ``search`` matches, as ``list_query`` declared them.
    """

    page_size: int
    page_token: str | None = None
    skip: int = 0
    filter: str | None = None
    order_by: tuple[SortKey, ...] = ()
    path: str = ""
    search: str | None = None
    search_fields: tuple[str, ...] = ()


def _parse_order_by(text: str, allowed: Collection[str], tiebreak: str | None) -> tuple[SortKey, ...]:
    """Parse ``"display_name desc, name"``, appending ``tiebreak`` when it is not named.

    Raises:
        ValueError: On a field outside ``allowed``, one listed twice, or a direction other than asc or desc.
    """
    keys: list[SortKey] = []
    for part in text.split(","):
        words = part.split()
        if not 1 <= len(words) <= 2 or (len(words) == 2 and words[1].lower() not in {"asc", "desc"}):
            raise ValueError(f"order_by {text!r}: each item is a field, then optionally asc or desc")
        if words[0] not in allowed:
            raise ValueError(f"order_by cannot sort on {words[0]!r}: use one of {sorted(allowed)}")
        if any(key.field == words[0] for key in keys):
            raise ValueError(f"order_by names {words[0]!r} twice")
        keys.append(SortKey(words[0], len(words) == 2 and words[1].lower() == "desc"))
    if tiebreak and all(key.field != tiebreak for key in keys):
        keys.append(SortKey(tiebreak))
    return tuple(keys)


def _unsupported(name: str) -> ProblemError:
    return ProblemError(400, f"This list does not take {name}", code="unsupported_parameter")


def list_query(
    *,
    default_page_size: int = DEFAULT_PAGE_SIZE,
    max_page_size: int = MAX_PAGE_SIZE,
    order_by: Collection[str] = (),
    tiebreak: str | None = None,
    filter: bool = False,
    search: Collection[str] = (),
) -> Callable[..., ListQuery]:
    """Build the FastAPI dependency that reads a list's query parameters.

    The spec declares ``filter``, ``order_by`` and ``search`` only on a list that
    takes them. A request that sends ``filter`` or ``order_by`` anyway answers 400
    ``unsupported_parameter``. One that sends ``search`` leaves it to the route.

    Args:
        default_page_size: Page size when the caller sends none, or 0.
        max_page_size: The server cap a larger request is cut to.
        order_by: Fields a client may sort on. Empty takes no ``order_by``.
        tiebreak: A unique field appended to an ordering that does not name it, and the ordering when the client sends none.
        filter: Take the ``filter`` parameter.
        search: Fields a ``search`` term matches. Empty takes no ``search``.

    Returns:
        A dependency answering :class:`ListQuery`.

    Raises:
        ValueError: Unless ``1 <= default_page_size <= max_page_size``, when
            ``order_by`` has no ``tiebreak``, or when ``order_by`` or ``search``
            is a single string rather than a collection of field names.
    """
    if not 1 <= default_page_size <= max_page_size:
        raise ValueError(f"need 1 <= default_page_size ({default_page_size}) <= max_page_size ({max_page_size})")
    for name, fields in (("order_by", order_by), ("search", search)):
        if isinstance(fields, str):
            raise ValueError(f"{name} takes a collection of field names, not the string {fields!r}")
    if order_by and not tiebreak:
        raise ValueError("an order_by allow-list needs a tiebreak: the list's unique field")
    sorts = bool(order_by)
    searches = bool(search)
    default = (SortKey(tiebreak),) if tiebreak else ()
    order_help = f"Ordering over {', '.join(sorted(order_by))}, each optionally followed by desc"
    search_help = f"Text matched against {', '.join(sorted(search))}"

    def dependency(
        request: Request,
        page_size: Annotated[
            int,
            Query(ge=0, description=f"Items per page: 0 means {default_page_size}, above {max_page_size} is cut to it"),
        ] = 0,
        page_token: Annotated[str | None, Query(description="The next_page_token of the previous page")] = None,
        skip: Annotated[int, Query(ge=0, description="Items to skip, after page_token")] = 0,
        filter_text: Annotated[
            str | None, Query(alias="filter", include_in_schema=filter, description="Filter expression")
        ] = None,
        order_text: Annotated[
            str | None, Query(alias="order_by", include_in_schema=sorts, description=order_help)
        ] = None,
        search_text: Annotated[
            str | None, Query(alias="search", include_in_schema=searches, description=search_help)
        ] = None,
    ) -> ListQuery:
        if filter_text is not None and not filter:
            raise _unsupported("filter")
        if order_text is not None and not sorts:
            raise _unsupported("order_by")
        try:
            order = _parse_order_by(order_text, order_by, tiebreak) if order_text else default
        except ValueError as exc:
            raise ProblemError(400, str(exc), code="invalid_order_by") from exc
        size = default_page_size if page_size == 0 else min(page_size, max_page_size)
        return ListQuery(
            size,
            page_token,
            skip,
            filter_text,
            order,
            request.url.path,
            search_text if searches else None,
            tuple(sorted(search)),
        )

    setattr(
        dependency, LIST_ATTRIBUTE, _published(default_page_size, max_page_size, order_by, tiebreak, filter, search)
    )
    return dependency


def _published(
    default_page_size: int,
    max_page_size: int,
    order_by: Collection[str],
    tiebreak: str | None,
    filter: bool,
    search: Collection[str],
) -> dict[str, Any]:
    """The list's options as ``x-scalo.list`` carries them."""
    published: dict[str, Any] = {
        "page_size": {"default": default_page_size, "max": max_page_size, "over_max": "capped"},
        "skip": True,
        "filter": filter,
    }
    if order_by:
        published["order_by"] = {
            "fields": sorted(order_by),
            "directions": ["asc", "desc"],
            "default": tiebreak,
            "multi": True,
        }
    if search:
        published["search"] = {"param": "search", "fields": sorted(search)}
    return published


ListParams = Annotated[ListQuery, Depends(list_query())]


class Page[T](BaseModel):
    """One page of a list.

    Attributes:
        items: The page's items.
        next_page_token: Token for the next page, ``None`` on the last one.
        total_size: Items across every page, when the server counts them.
    """

    items: list[T]
    next_page_token: str | None = None
    total_size: int | None = None


def _ordered(value: Any) -> Any:
    """``value`` with every set as a sorted list, because a set's own order differs from process to process."""
    if isinstance(value, set | frozenset):
        items = [to_jsonable_python(_ordered(item)) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, Mapping):
        return {key: _ordered(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_ordered(item) for item in value]
    return value


def _fingerprint(query: ListQuery, bound: Mapping[str, Any] | None) -> str:
    """Everything that shapes the list, which a token is bound to."""
    shape = [query.path, query.filter, [str(key) for key in query.order_by], to_jsonable_python(_ordered(bound or {}))]
    # Appended only when set, so a token issued before search existed still opens.
    if query.search is not None:
        shape.append(query.search)
    text = json.dumps(shape, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def encode_page_token(offset: int, query: ListQuery, *, bound: Mapping[str, Any] | None = None) -> str:
    """A signed token resuming the list at ``offset`` under the same path, filter, ordering, search and ``bound``."""
    return _sign({"o": offset, "f": _fingerprint(query, bound), "t": int(time.time())})


def decode_page_token(query: ListQuery, *, bound: Mapping[str, Any] | None = None) -> int:
    """The offset ``query.page_token`` resumes at, 0 when there is no token.

    Raises:
        ProblemError: 400 ``invalid_page_token`` when the token is forged,
            expired, or was issued for a different path, filter, ordering, search or ``bound``.
    """
    token = query.page_token
    if not token:
        return 0
    try:
        payload = _open(token)
    # binascii.Error, UnicodeError and JSONDecodeError are ValueErrors.
    except ValueError as exc:
        raise ProblemError(400, _INVALID, code="invalid_page_token") from exc
    offset = payload.get("o")
    if not isinstance(offset, int) or offset < 0 or payload.get("f") != _fingerprint(query, bound):
        raise ProblemError(400, _INVALID, code="invalid_page_token")
    return offset


def paginate[T](
    items: Sequence[T], query: ListQuery, *, bound: Mapping[str, Any] | None = None, with_total: bool = True
) -> Page[T]:
    """Cut one page out of a list the server already filtered and ordered.

    Args:
        items: Every matching item, in order.
        query: The list request.
        bound: The list's own parameters that shape ``items``, such as a search term.
        with_total: Report ``total_size``.

    Returns:
        The page, with a ``next_page_token`` unless it is the last.

    Raises:
        ProblemError: 400 ``invalid_page_token`` on a bad token.
    """
    start = decode_page_token(query, bound=bound) + query.skip
    end = start + query.page_size
    next_token = encode_page_token(end, query, bound=bound) if end < len(items) else None
    return Page[T](
        items=list(items[start:end]), next_page_token=next_token, total_size=len(items) if with_total else None
    )


def _field_value(item: Any, field: str) -> Any:
    value = item
    for part in field.split("."):
        value = value.get(part) if isinstance(value, Mapping) else getattr(value, part, None)
    return value


def filter_by_search[T](items: Iterable[T], query: ListQuery) -> list[T]:
    """Keep the items where any of ``query.search_fields`` contains ``query.search``, ignoring case.

    Args:
        items: Mappings or objects. A dotted field reads a nested value.
        query: The list request. No search term keeps every item.

    Returns:
        A new list, in the order given.
    """
    rows = list(items)
    if not query.search:
        return rows
    needle = query.search.casefold()
    return [
        row
        for row in rows
        if any(
            needle in str(value).casefold()
            for field in query.search_fields
            if (value := _field_value(row, field)) is not None
        )
    ]


def sort_by_order[T](items: Iterable[T], order_by: Sequence[SortKey]) -> list[T]:
    """Sort mappings or objects by ``order_by``, missing values last in ascending order.

    Args:
        items: Mappings or objects.
        order_by: :attr:`ListQuery.order_by`.

    Returns:
        A new sorted list.
    """
    rows = list(items)
    for key in reversed(order_by):
        field = key.field
        rows.sort(key=lambda row, f=field: (_field_value(row, f) is None, _field_value(row, f)), reverse=key.descending)
    return rows
