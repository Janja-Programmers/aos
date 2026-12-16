"""Seller-owned public map-point projection. Reuses Maps coordinate/viewport validation."""
from __future__ import annotations
import math
from typing import Any
from aos.api.shared.user_display import get_user_display_map
from aos.services.maps.observability import maps_log
from aos.services.sellers.constants import SELLER_MAP_POINTS_MAX_ITEMS, SELLER_MAP_POINTS_MAX_RAW_SELLERS
from aos.services.sellers.identity import require_public_seller_id
from aos.services.sellers.repository import list_map_rows

class SellerMapPointsService:
    def list_seller_map_points(self, request: dict[str, Any], *, viewer: str | None) -> dict[str, Any]:
        rows = list_map_rows(
            request,
            viewer=viewer,
            maximum_rows=SELLER_MAP_POINTS_MAX_RAW_SELLERS,
        )
        raw_limit_reached = len(rows) >= SELLER_MAP_POINTS_MAX_RAW_SELLERS
        if request["zoom"] < 14 or len(rows) > SELLER_MAP_POINTS_MAX_ITEMS:
            items = _cluster_rows(rows, request["zoom"])
            response_type = "clusters"
        else:
            selected = rows[:SELLER_MAP_POINTS_MAX_ITEMS]
            displays = get_user_display_map(row.get("user") for row in selected)
            items = [_serialize_pin(row, displays) for row in selected]
            response_type = "pins"
        truncated = raw_limit_reached or len(items) > SELLER_MAP_POINTS_MAX_ITEMS
        items = items[:SELLER_MAP_POINTS_MAX_ITEMS]
        maps_log("maps.seller_points.listed", count=len(items), status=response_type)
        return {
            "items": items,
            "count": len(items),
            "type": response_type,
            "zoom": request["zoom"],
            "truncated": truncated,
            "viewport": {key: request[key] for key in ("north", "south", "east", "west")},
        }


def _cluster_rows(rows: list[dict[str, Any]], zoom: int) -> list[dict[str, Any]]:
    size = 0.5 if zoom <= 7 else 0.25 if zoom <= 9 else 0.12 if zoom <= 11 else 0.05 if zoom <= 13 else 0.02
    buckets: dict[tuple[int, int], list[float]] = {}
    for row in rows:
        try:
            latitude = float(row["latitude"])
            longitude = float(row["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        key = (math.floor(latitude / size), math.floor(longitude / size))
        bucket = buckets.setdefault(key, [0.0, 0.0, 0.0])
        bucket[0] += 1
        bucket[1] += latitude
        bucket[2] += longitude
    clusters = [
        {
            "type": "cluster",
            "latitude": round(values[1] / values[0], 7),
            "longitude": round(values[2] / values[0], 7),
            "count": int(values[0]),
        }
        for values in buckets.values()
        if values[0] > 0
    ]
    return sorted(clusters, key=lambda item: (-item["count"], item["latitude"], item["longitude"]))


def _serialize_pin(row: dict[str, Any], displays: dict[str, dict[str, Any]]) -> dict[str, Any]:
    display = displays.get(str(row.get("user") or ""), {})
    seller_id = require_public_seller_id(row.get("public_id"))
    return {
        "type": "seller",
        "seller_id": seller_id,
        "account_id": display.get("account_id"),
        "display_name": display.get("display_name") or "AOS User",
        "avatar": display.get("avatar"),
        "business_category": row.get("business_category"),
        "seller_type": row.get("seller_type"),
        "is_verified": bool(row.get("is_verified")),
        "latitude": float(row["latitude"]),
        "longitude": float(row["longitude"]),
        "location_name": row.get("location_name"),
        "locality": row.get("locality"),
        "region": row.get("region"),
        "country_code": row.get("country_code"),
    }
