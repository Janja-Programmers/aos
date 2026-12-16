"""Public configuration discovery; configured capabilities are not health claims."""

import frappe

from aos.api.maps.constants import AUTOCOMPLETE_MAX_LIMIT, SEARCH_MAX_LIMIT, ROUTE_MAX_ALTERNATIVES, ROUTE_MAX_LOCATIONS
from .errors import MapsDependencyError
from .navigation import NAVIGATION_TTL_SECONDS, MAX_NAVIGATION_POINTS, MAX_FIX_ACCURACY_METERS
from .public_url import normalize_public_base
from .providers import geocoder_order, motorcycle_routing_enabled, routing_enabled
from .search_policy import CATEGORY_QUERIES, SEARCH_CATEGORIES, MIN_RADIUS_METERS, MAX_RADIUS_METERS, MAX_VIEWPORT_SPAN


def map_configuration() -> dict:
    value = frappe.conf.get("maps_public_base_url")
    manifest = None
    if value:
        try:
            manifest = normalize_public_base(value) + "/current.json"
        except ValueError as exc:
            raise MapsDependencyError("Map asset configuration is invalid.") from exc
    modes = ["driving", "walking", "cycling"] if routing_enabled() else []
    if modes and motorcycle_routing_enabled():
        modes.append("motorcycle")
    return {"schema_version": 1, "asset_release_pointer_url": manifest,
            "geocoding": {"configured": bool(geocoder_order()), "coordinate_search": True,
                          "autocomplete_max_limit": AUTOCOMPLETE_MAX_LIMIT, "search_max_limit": SEARCH_MAX_LIMIT,
                          "search_filters": {"categories": sorted(SEARCH_CATEGORIES), "discovery_categories": sorted(CATEGORY_QUERIES),
                                             "structured_address": True, "viewport_max_span_degrees": MAX_VIEWPORT_SPAN,
                                             "radius_min_meters": MIN_RADIUS_METERS, "radius_max_meters": MAX_RADIUS_METERS}},
            "routing": {"configured": bool(modes), "travel_modes": modes, "max_locations": ROUTE_MAX_LOCATIONS,
                        "max_alternatives": ROUTE_MAX_ALTERNATIVES, "traffic_available": False, "navigation": {"configured": bool(modes), "plan_ttl_seconds": NAVIGATION_TTL_SECONDS,
                            "max_shape_points": MAX_NAVIGATION_POINTS, "max_fix_accuracy_meters": MAX_FIX_ACCURACY_METERS, "progress_basis": "route_geometry", "explicit_reroute": True}},
            "availability_basis": "configuration_not_health"}
