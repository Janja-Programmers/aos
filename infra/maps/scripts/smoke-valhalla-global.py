#!/usr/bin/env python3
"""Validate a private Valhalla runtime against representative global or explicitly regional routes."""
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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A private operator endpoint must never redirect the route to another host.
        return None


def request_json(url: str, *, timeout: float, payload: dict | None = None) -> dict:
    data = None
    headers = {"Accept": "application/json", "User-Agent": "AOS-Valhalla-Smoke/1.0"}
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise RuntimeError("Provider response exceeds size limit")
            decoded = json.loads(raw)
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                body = json.loads(exc.read(8192))
                code = body.get("error_code") if isinstance(body, dict) else None
            except (ValueError, UnicodeError, RecursionError):
                code = None
        raise RuntimeError(f"HTTP {exc.code}; provider error code={code if type(code) is int else 'unknown'}") from None
    except (urllib.error.URLError, TimeoutError, ValueError, RecursionError) as exc:
        raise RuntimeError(f"Provider request failed: {type(exc).__name__}") from None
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


def route_cases(scope, motorcycle=False):
    if scope not in ("global", "kenya"):
        raise ValueError("Unknown routing smoke scope")
    for name, mode, origin, destination in CASES if scope == "global" else CASES[:1]:
        yield name, {"locations": [point(origin), point(destination)], "travel_mode": mode}
    origin, destination = CASES[0][2:]
    middle = (-1.2894, 36.8190)
    for mode in ("walking", "cycling"):
        yield f"nairobi-{mode}", {"locations": [point(origin), point(destination)], "travel_mode": mode}
    yield "nairobi-alternatives", {"locations": [point(origin), point(destination)], "alternatives": 2}
    yield "nairobi-preferences", {"locations": [point(origin), point(destination)], "preferences": {"avoid_tolls": True, "avoid_highways": True, "avoid_ferries": True}}
    yield "nairobi-stopover", {"locations": [point(origin), point(middle), point(destination)]}
    yield "nairobi-via", {"locations": [point(origin), point(middle, "via"), point(destination)]}
    if motorcycle:
        yield "nairobi-motorcycle", {"locations": [point(origin), point(destination)], "travel_mode": "motorcycle"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8002")
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--scope", choices=("global", "kenya"), default="global")
    parser.add_argument("--motorcycle", action="store_true", help="Require motorcycle routing acceptance")
    args = parser.parse_args()
    base = normalize_internal_maps_url(args.base_url, service="Valhalla")
    status = request_json(f"{base}/status", timeout=args.timeout)
    if not status:
        raise SystemExit("Valhalla /status returned an empty object")
    print("status: PASS")

    failed = 0
    total = 0
    for name, payload in route_cases(args.scope, args.motorcycle):
        total += 1
        try:
            check_route(base, args.timeout, name, payload)
        except Exception as exc:
            print(f"{name}: FAIL ({type(exc).__name__}: {exc})")
            failed += 1
    print(f"VALHALLA {args.scope.upper()} ROUTING SMOKE: {'FAIL' if failed else 'PASS'} ({total - failed}/{total})")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
