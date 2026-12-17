"""Provider-neutral routing request/response tests, runnable without Frappe."""
from __future__ import annotations

import unittest

from aos.services.maps.errors import MapsDependencyError, MapsValidationError
from aos.services.maps.routing import _decode_shape, _encode_shape, build_provider_request, provider_route_not_found, serialize_routes
from aos.services.maps.validation import validate_route_request

A = {"latitude": -1.0, "longitude": 36.0}
B = {"latitude": -1.1, "longitude": 36.1}
C = {"latitude": -1.2, "longitude": 36.2}
P = [(-1_000_000, 36_000_000), (-1_100_000, 36_100_000)]


def request(**kwargs):
    return validate_route_request({"locations": [A, B], **kwargs})


def leg(points=P):
    return {"summary": {"length": 1.25, "time": 125.6}, "shape": _encode_shape(points), "maneuvers": [
        {"type": 10, "instruction": "Turn right", "length": 1.25, "time": 125.6, "begin_shape_index": 0, "end_shape_index": len(points)-1, "verbal_pre_transition_instruction": "Turn right", "street_names": ["Main Road", "Main Road"], "sign": {"exit_number_elements": [{"text": "2"}]}},
        {"type": 4, "instruction": "Arrive", "length": 0, "time": 0, "begin_shape_index": len(points)-1, "end_shape_index": len(points)-1},
    ]}


def trip(legs=None, units="kilometers"):
    legs = [leg()] if legs is None else legs
    return {"status": 0, "units": units, "language": "en-US", "summary": {"length": len(legs)*1.25, "time": len(legs)*125.6, "has_toll": False}, "legs": legs}


class TestRouting(unittest.TestCase):
    def test_defaults_and_retired_fields_rejected(self):
        r = request()
        self.assertEqual(r["travel_mode"], "driving")
        self.assertEqual(r["alternatives"], 0)
        self.assertEqual(r["locations"][0]["kind"], "stop")
        for fields in ({"costing": "auto"}, {"units": "miles"}, {"seller_id": "x"}, {"travel_mode": "auto"}):
            with self.subTest(fields=fields), self.assertRaises(MapsValidationError):
                request(**fields)

    def test_modes_translate(self):
        for mode, costing in (("driving", "auto"), ("walking", "pedestrian"), ("cycling", "bicycle"), ("motorcycle", "motorcycle")):
            payload = build_provider_request(request(travel_mode=mode))
            self.assertEqual(payload["costing"], costing)
            self.assertEqual(payload["units"], "kilometers")
            self.assertEqual(payload["format"], "json")

    def test_motorized_candidate_radius_preserves_ranking_and_waypoint_types(self):
        locations = [A, {**B, "kind": "via"}, C]
        for mode in ("driving", "walking", "cycling", "motorcycle"):
            canonical = request(locations=locations, travel_mode=mode)
            payload = build_provider_request(canonical)
            for index, (original, point) in enumerate(zip(locations, payload["locations"], strict=True)):
                expected = {"lat": original["latitude"], "lon": original["longitude"],
                            "type": "through" if index == 1 else "break"}
                if mode in ("driving", "motorcycle"):
                    expected["radius"] = 10
                self.assertEqual(point, expected)
            self.assertNotIn("radius", canonical["locations"][0])
        with self.assertRaises(MapsValidationError):
            request(locations=[{**A, "radius": 100}, B])

    def test_preferences_are_best_effort(self):
        r = request(preferences={"avoid_tolls": True, "avoid_ferries": True})
        self.assertEqual(build_provider_request(r)["costing_options"], {"auto": {"use_tolls": 0.0, "use_ferry": 0.0}})
        self.assertEqual(serialize_routes({"trip": trip()}, r)["preference_semantics"], "best_effort")
        for preferences in ({"avoid_tolls": "false"}, {"avoid_tolls": 1}, {"arbitrary": True}, [], None):
            with self.subTest(preferences=preferences), self.assertRaises(MapsValidationError):
                request(preferences=preferences)
        with self.assertRaises(MapsValidationError):
            request(travel_mode="walking", preferences={"avoid_highways": True})

    def test_stopovers_and_vias(self):
        r = request(locations=[A, {**B, "kind": "via"}, C])
        self.assertEqual([p["type"] for p in build_provider_request(r)["locations"]], ["break", "through", "break"])
        for locations in ([{**A, "kind": "via"}, B], [A, {**A, "kind": "via"}, B], [A, {**B, "kind": "bogus"}, C]):
            with self.subTest(locations=locations), self.assertRaises(MapsValidationError):
                request(locations=locations)

    def test_alternative_bounds(self):
        for n in (True, -1, 3, 1.5):
            with self.subTest(n=n), self.assertRaises(MapsValidationError):
                request(alternatives=n)
        with self.assertRaises(MapsValidationError):
            request(locations=[A, B, C], alternatives=1)
        self.assertEqual(build_provider_request(request(alternatives=2))["alternates"], 2)

    def test_normalized_route_and_maneuvers(self):
        result = serialize_routes({"trip": trip()}, request())
        route = result["routes"][0]
        self.assertEqual(route["id"], result["recommended_route_id"])
        self.assertEqual(route["distance_meters"], 1250)
        self.assertEqual(route["duration_seconds"], 126)
        self.assertEqual(route["traffic"], {"available": False})
        self.assertEqual(route["road_features"], {"toll": False, "highway": None, "ferry": None})
        maneuver = route["legs"][0]["maneuvers"][0]
        self.assertEqual(maneuver["type"], "turn_right")
        self.assertEqual(maneuver["street_names"], ["Main Road"])
        self.assertEqual(maneuver["voice"]["before"], "Turn right")
        self.assertEqual(maneuver["sign"]["exit_numbers"], ["2"])
        self.assertEqual(_decode_shape(route["geometry"]["value"]), P)
        self.assertNotIn("distance_display", route)

    def test_miles_consistent_at_every_level(self):
        route = serialize_routes({"trip": trip(units="miles")}, request())["routes"][0]
        self.assertEqual(route["distance_meters"], 2012)
        self.assertEqual(route["legs"][0]["distance_meters"], 2012)
        self.assertEqual(route["legs"][0]["maneuvers"][0]["distance_meters"], 2012)

    def test_alternatives_deduplicated_and_optional(self):
        r = request(alternatives=2)
        different = trip([leg([P[0], (-1_050_000, 36_070_000), P[-1]])])
        result = serialize_routes({"trip": trip(), "alternates": [{"trip": trip()}, {"trip": different}]}, r)
        self.assertEqual(len(result["routes"]), 2)
        self.assertNotEqual(result["routes"][0]["id"], result["routes"][1]["id"])
        self.assertEqual(len(serialize_routes({"trip": trip()}, r)["routes"]), 1)
        with self.assertRaises(MapsDependencyError):
            serialize_routes({"trip": trip(), "alternates": [{"trip": different}]}, request())

    def test_multi_leg_geometry(self):
        points = [P[-1], (-1_200_000, 36_200_000)]
        result = serialize_routes({"trip": trip([leg(), leg(points)])}, request(locations=[A, B, C]))
        self.assertEqual(_decode_shape(result["routes"][0]["geometry"]["value"]), P + points[1:])
        self.assertEqual(len(result["routes"][0]["legs"]), 2)
        with self.assertRaises(MapsDependencyError):
            serialize_routes({"trip": trip([leg(), leg()])}, request(locations=[A, B, C]))

    def test_invalid_geometry_and_provider_values_fail(self):
        for value in ("!", "~~~~", "??", "??~", _encode_shape([(91_000_000, 0), (91_000_001, 0)])):
            with self.subTest(value=value), self.assertRaises(MapsDependencyError):
                _decode_shape(value)
        for value in (float("nan"), float("inf"), -1, True, "4", 10**400):
            bad = trip()
            bad["summary"]["length"] = value
            with self.subTest(value=value), self.assertRaises(MapsDependencyError):
                serialize_routes({"trip": bad}, request())
        bad = trip()
        bad["legs"][0]["maneuvers"][0]["end_shape_index"] = 100
        with self.assertRaises(MapsDependencyError):
            serialize_routes({"trip": bad}, request())

    def test_unknown_maneuver_and_roundabout(self):
        bad = trip()
        bad["legs"][0]["maneuvers"][0].update(type=999, roundabout_exit_count=3)
        result = serialize_routes({"trip": bad}, request())["routes"][0]["legs"][0]["maneuvers"][0]
        self.assertEqual(result["type"], "unknown")
        bad["legs"][0]["maneuvers"][0]["type"] = 26
        result = serialize_routes({"trip": bad}, request())["routes"][0]["legs"][0]["maneuvers"][0]
        self.assertEqual(result["type"], "roundabout_enter")
        self.assertEqual(result["roundabout_exit_count"], 3)

    def test_antimeridian_geometry(self):
        points = [(0, 179_999_999), (0, -179_999_999)]
        self.assertEqual(_decode_shape(_encode_shape(points)), points)

    def test_invalid_primary_or_alternative_rejected(self):
        for raw in ({}, {"trip": {}}, {"trip": trip(), "alternates": [{}]}, {"trip": trip(), "alternates": None}):
            with self.subTest(raw=raw), self.assertRaises(MapsDependencyError):
                serialize_routes(raw, request(alternatives=1))

    def test_no_route_error_is_distinct_and_sanitized(self):
        for code in (171, 441, 442):
            with self.subTest(code=code):
                error = provider_route_not_found(400, {"error_code": code, "error": "secret provider detail"})
                self.assertEqual(error.code, "MAP_ROUTE_NOT_FOUND")
                self.assertEqual(error.http_status, 404)
                self.assertNotIn("secret", str(error))
        for status, payload in ((404, {"error_code": 442}), (400, {"error_code": "442"}), (500, {"error_code": 442}), (400, {"error_code": 125}), (400, None)):
            self.assertIsNone(provider_route_not_found(status, payload))

    def test_smoke_scope_cases_and_failure_exit(self):
        import runpy
        import sys
        from pathlib import Path
        from unittest.mock import patch

        script = Path(__file__).resolve().parents[4] / "infra/maps/scripts/smoke-valhalla-global.py"
        module = runpy.run_path(str(script))
        kenya = dict(module["route_cases"]("kenya"))
        worldwide = dict(module["route_cases"]("global"))
        self.assertEqual(len(kenya), 7)
        self.assertEqual(len(worldwide), 13)
        self.assertTrue(kenya.keys() <= worldwide.keys())
        self.assertEqual(kenya["nairobi-walking"]["travel_mode"], "walking")
        self.assertEqual(kenya["nairobi-cycling"]["travel_mode"], "cycling")
        self.assertEqual(kenya["nairobi-alternatives"]["alternatives"], 2)
        self.assertEqual(kenya["nairobi-stopover"]["locations"][1]["kind"], "stop")
        self.assertEqual(kenya["nairobi-via"]["locations"][1]["kind"], "via")
        self.assertIn("nairobi-motorcycle", dict(module["route_cases"]("kenya", True)))
        main = module["main"]
        seen = []

        def check_route(base, timeout, name, payload):
            seen.append(name)
            if name == "africa-nairobi":
                raise RuntimeError("test provider failure")

        with patch.dict(main.__globals__, {"request_json": lambda *a, **kw: {"status": "ok"}, "check_route": check_route}), patch.object(sys, "argv", [str(script), "--scope", "kenya"]):
            self.assertEqual(main(), 1)
        self.assertEqual(seen, list(kenya))

    def test_smoke_http_error_reports_only_numeric_code(self):
        import io
        import runpy
        import urllib.error
        from pathlib import Path
        from unittest.mock import Mock, patch

        script = Path(__file__).resolve().parents[4] / "infra/maps/scripts/smoke-valhalla-global.py"
        module = runpy.run_path(str(script))
        url = "http://127.0.0.1:8002/route"
        opener = Mock()
        body = io.BytesIO(b'{"error_code":171,"error":"sensitive provider text"}')
        opener.open.side_effect = urllib.error.HTTPError(url, 400, "Bad Request", {}, body)
        with patch("urllib.request.build_opener", return_value=opener), self.assertRaisesRegex(RuntimeError, "HTTP 400; provider error code=171") as error:
            module["request_json"](url, timeout=3, payload={"locations": []})
        self.assertNotIn("sensitive", str(error.exception))
        self.assertTrue(body.closed)
        self.assertIsNone(module["NoRedirect"]().redirect_request(None, None, 302, "", {}, "https://example.invalid"))
