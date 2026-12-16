"""Public AOS API v1 wrappers for maps.

These thin wrappers are the stable external contract for /api/method/aos.api.v1.maps.*.
Implementation stays in aos.api.maps implementation modules.
"""

from __future__ import annotations

import frappe

from aos.api.shared.transport import execute_endpoint as _execute_endpoint

from aos.api.maps.config import get_map_config_impl as _get_map_config_impl
from aos.api.maps.navigation import navigate_route_impl as _navigate_route_impl
from aos.api.maps.advanced import analyze_routes_impl as _analyze_routes_impl
from aos.api.maps.autocomplete import (
    autocomplete_places_impl as _autocomplete_places_impl,
)
from aos.api.maps.search import (
    search_places_impl as _search_places_impl,
)
from aos.api.maps.reverse import (
    reverse_geocode_impl as _reverse_geocode_impl,
)
from aos.api.maps.route import (
    calculate_route_impl as _calculate_route_impl,
)

@frappe.whitelist(
    allow_guest=True,
    methods=["GET"],
)
def autocomplete_places(**kwargs):
    """Fast global place autocomplete with optional location bias."""
    return _execute_endpoint(_autocomplete_places_impl, kwargs)


@frappe.whitelist(
    allow_guest=True,
    methods=["GET"],
)
def search_places(**kwargs):
    """Search places globally through the provider-neutral AOS contract."""
    return _execute_endpoint(_search_places_impl, kwargs)


@frappe.whitelist(
    allow_guest=True,
    methods=["GET"],
)
def reverse_geocode(**kwargs):
    """Resolve coordinates into a normalized address."""
    return _execute_endpoint(_reverse_geocode_impl, kwargs)


@frappe.whitelist(methods=["POST"])
def calculate_route(**kwargs):
    """Calculate a route between two or more authorized coordinate points."""
    return _execute_endpoint(_calculate_route_impl, kwargs)


@frappe.whitelist(
    allow_guest=True,
    methods=["GET"],
)
def get_map_config(**kwargs):
    """Discover configured geographic services and the public release pointer."""
    return _execute_endpoint(_get_map_config_impl, kwargs)


@frappe.whitelist(methods=["POST"])
def navigate_route(**kwargs):
    """Start a navigation plan, match a fix or explicitly reroute."""
    return _execute_endpoint(_navigate_route_impl, kwargs)


@frappe.whitelist(methods=["POST"])
def analyze_routes(**kwargs):
    """Calculate bounded geographic graph analysis."""
    return _execute_endpoint(_analyze_routes_impl, kwargs)
