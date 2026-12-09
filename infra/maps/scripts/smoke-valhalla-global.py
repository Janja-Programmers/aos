#!/usr/bin/env python3
"""Validate a private Valhalla runtime against representative global routes."""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

# Run the same canonical normalizer used by Frappe, without a Frappe site.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from aos.services.maps.routing import build_provider_request, serialize_routes
from aos.services.maps.validation import validate_route_request
from aos.services.maps.internal_url import normalize_internal_maps_url

CASES = (
    ("africa-nairobi", "driving", (-1.286389, 36.817223), (-1.292066, 36.821945)),
    ("europe-london", "walking", (51.5074, -0.1278), (51.5155, -0.1410)),
    ("europe-amsterdam", "cycling", (52.3676, 4.9041), (52.3728, 4.8936)),
    ("asia-tokyo", "driving", (35.6812, 139.7671), (35.6896, 139.7006)),
    ("north-america-new-york", "driving", (40.7580, -73.9855), (40.7484, -73.9857)),
    ("south-america-sao-paulo", "driving", (-23.5505, -46.6333), (-23.5614, -46.6559)),
    ("oceania-sydney", "driving", (-33.8688, 151.2093), (-33.8731, 151.2065)),
)


def request_json(url: str, *, timeout: float, payload: dict | None = None) -> dict:
    data = None
    headers = {"Accept": "application/json", "User-Agent": "AOS-Valhalla-Smoke/1.0"}
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - operator supplied private URL
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            decoded = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(str(exc)) from exc
    if not isinstance(decoded, dict):
        raise RuntimeError("response was not a JSON object")
    return decoded


def check_route(base: str, timeout: float, name: str, payload: dict) -> dict:
    canonical = validate_route_request(payload)
    raw = request_json(f"{base}/route", timeout=timeout, payload=build_provider_request(canonical))
    result = serialize_routes(raw, canonical)
    primary = result["routes"][0]
    if primary["distance_meters"] <= 0 or primary["duration_seconds"] <= 0:
        raise RuntimeError(f"{name}: non-positive route summary")
    print(f"{name}: PASS ({len(result['routes'])} route(s))")
    return result


def point(coordinates: tuple[float, float], kind: str = "stop") -> dict:
    return {"latitude": coordinates[0], "longitude": coordinates[1], "kind": kind}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8002")
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--motorcycle", action="store_true", help="Require motorcycle routing acceptance")
    args = parser.parse_args()
    base = normalize_internal_maps_url(args.base_url, service="Valhalla")
    status = request_json(f"{base}/status", timeout=args.timeout)
    if not status:
        raise SystemExit("Valhalla /status returned an empty object")
    print("status: PASS")

    for name, mode, origin, destination in CASES:
        check_route(base, args.timeout, name, {"locations": [point(origin), point(destination)], "travel_mode": mode})
    origin, destination = CASES[0][2:]
    middle = (-1.2894, 36.8190)
    check_route(base, args.timeout, "nairobi-alternatives-preferences", {"locations": [point(origin), point(destination)], "alternatives": 2, "preferences": {"avoid_tolls": True, "avoid_highways": True, "avoid_ferries": True}})
    check_route(base, args.timeout, "nairobi-stopover", {"locations": [point(origin), point(middle), point(destination)]})
    check_route(base, args.timeout, "nairobi-via", {"locations": [point(origin), point(middle, "via"), point(destination)]})
    if args.motorcycle:
        check_route(base, args.timeout, "nairobi-motorcycle", {"locations": [point(origin), point(destination)], "travel_mode": "motorcycle"})

    print("VALHALLA GLOBAL ROUTING SMOKE: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
