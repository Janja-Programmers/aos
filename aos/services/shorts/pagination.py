"""Shared keyset pagination for audience-filtered Shorts collections."""
from __future__ import annotations

from typing import Callable, Any

from .cursor import encode_cursor
from .policy import filter_distributable_rows, filter_viewable_rows
from .serializers import serialize_short_rows


def visible_page(
    *,
    fetch: Callable[[dict[str, str], int], list[Any]],
    limit: int,
    viewer: str | None,
    order_fields: tuple[str, str],
    cursor: dict[str, str],
    distributable: bool,
) -> dict:
    """Scan until limit+1 *eligible* records are found or the source ends.

    Cursor ordering is the exact SQL (time, unique row-id) ordering. The
    preceding ineligible records are safely skipped, including across pages.
    """
    first, second = order_fields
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
        position = {first: str(rows[-1][first]), second: str(rows[-1][second])}
    page = eligible[:limit]
    return {
        "items": serialize_short_rows(page, viewer=viewer),
        "next_cursor": encode_cursor({first: str(page[-1][first]), second: str(page[-1][second])})
        if len(eligible) > limit and page else None,
    }
