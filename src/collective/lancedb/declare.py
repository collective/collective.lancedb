"""Reporting why a full-text search answered nothing (or answered late).

The index and the search service call ``declare(reason)``. It keeps two
records apart:

- the request's record (an annotation), shown in a response header and on
  the page: it includes auxiliary searches of the same request;
- the record of the searches inside a ``collected()`` block, which the REST
  services use to decide their status: an auxiliary search that failed
  earlier does not turn a good answer into a 503.

Nothing about the query (its text, uids, counts) is ever logged or shown.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

HEADER = "X-Collective-Lancedb-Unavailable"
ANNOTATION_KEY = "collective.lancedb.declared"
NO_STORE = "no-store"

_lock = threading.Lock()
_counts: dict[str, int] = {}
_local = threading.local()


def declare(reason: str) -> None:
    """Record ``reason`` for this process, the open ``collected()`` blocks
    of this thread and the current request."""
    with _lock:
        _counts[reason] = _counts.get(reason, 0) + 1
    logger.info("full-text search: %s", reason)
    for bucket in _stack():
        bucket.append(reason)
    from zope.globalrequest import getRequest

    request = getRequest()
    if request is None:
        return
    reasons = _request_reasons(request)
    if reason not in reasons:
        reasons.append(reason)
    response = request.response
    response.setHeader(HEADER, ",".join(reasons))
    # An empty or stale answer must not be cached; a stricter value stays.
    cache_control = response.getHeader("Cache-Control") or ""
    if NO_STORE not in cache_control:
        response.setHeader("Cache-Control", NO_STORE)


def keep_no_store(event: Any) -> None:
    """Subscriber of the response's last step before commit: put no-store
    back when a reason was declared.

    plone.app.caching rewrites Cache-Control at the same step (with a
    caching proxy, "max-age=0, must-revalidate, private"); this subscriber
    is registered after it, so the answer still is not stored.
    """
    request = getattr(event, "request", None)
    if request is None or not declared(request):
        return
    response = request.response
    cache_control = response.getHeader("Cache-Control") or ""
    if NO_STORE not in cache_control:
        value = f"{cache_control}, {NO_STORE}" if cache_control else NO_STORE
        response.setHeader("Cache-Control", value)


@contextmanager
def collected() -> Iterator[list[str]]:
    """The reasons declared inside the block, in this thread. Blocks nest;
    each removes exactly the list it added, also after an exception."""
    bucket: list[str] = []
    stack = _stack()
    stack.append(bucket)
    try:
        yield bucket
    finally:
        for position, item in enumerate(stack):
            if item is bucket:
                del stack[position]
                break


def declared(request: Any) -> tuple[str, ...]:
    """The reasons declared during ``request``, in order."""
    return tuple(_request_reasons(request))


def counts() -> dict[str, int]:
    """How many times each reason was declared since the process started."""
    with _lock:
        return dict(_counts)


def _stack() -> list[list[str]]:
    stack: list[list[str]] | None = getattr(_local, "stack", None)
    if stack is None:
        stack = _local.stack = []
    return stack


def _request_reasons(request: Any) -> list[str]:
    from zope.annotation.interfaces import IAnnotations

    try:
        annotations = IAnnotations(request)
    except TypeError:
        # A request that cannot hold annotations: the header is the record.
        value = request.response.getHeader(HEADER) or ""
        return [reason for reason in value.split(",") if reason]
    reasons: list[str] | None = annotations.get(ANNOTATION_KEY)
    if reasons is None:
        reasons = annotations[ANNOTATION_KEY] = []
    return reasons
