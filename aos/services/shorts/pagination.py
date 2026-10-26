"""Shared keyset pagination for audience-filtered Shorts collections."""
from __future__ import annotations

from typing import Callable, Any

from .cursor import encode_cursor
from .policy import filter_distributable_rows, filter_viewable_rows
from .serializers import serialize_short_rows


def visible_page(
    *,
    fetch: Callable[[dict[str, Any], int], list[Any]],
    limit: int,
    viewer: str | None,
    order_fields: tuple[str, ...],
    cursor: dict[str, Any],
    distributable: bool,
    cursor_scope: str | None = None,
) -> dict:
    """Scan until limit+1 *eligible* records are found or the source ends.

    Cursor ordering is the exact SQL keyset ordering (including relevance when used). The
    preceding ineligible records are safely skipped, including across pages.
    """
    if len(order_fields) < 2:
        raise ValueError("At least two keyset order fields are required")
    position = dict(cursor)
    eligible = []
    scan_limit = min(max(limit * 3, 50), 200)
    predicate = filter_distributable_rows if distributable else filter_viewable_rows
    while len(eligible) <= limit:
        rows = fetch(position, scan_limit)
        if not rows:
            break
        eligible.extend(predicate(rows, viewer=viewer))
        if len(eligible) > limit or len(rows) < scan_limit:
            break
        position = {key: rows[-1][key] for key in order_fields}
    page = eligible[:limit]
    return {
        "items": serialize_short_rows(page, viewer=viewer),
        "next_cursor": encode_cursor({
            **{key: page[-1][key] for key in order_fields},
            **({"scope": cursor_scope} if cursor_scope else {}),
        })
        if len(eligible) > limit and page else None,
    }
