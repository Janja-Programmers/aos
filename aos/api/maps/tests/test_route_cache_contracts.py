"""Canonical route cache admission and recovery regressions."""
from __future__ import annotations

import copy
import json
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from aos.api.maps.tests.test_routing import A, B, C, P, leg, request, trip
from aos.services.maps import routing, service
from aos.services.maps.errors import MapsDependencyError
from aos.services.maps.routing import _encode_shape, _route_id, serialize_routes, valid_cached_routes


class RouteCacheContractTests(unittest.TestCase):
    def setUp(self):
        self.request = request(alternatives=2)
        alternate = trip([leg([P[0], (-1_050_000, 36_070_000), P[-1]])])
        self.payload = serialize_routes({"trip": trip(), "alternates": [{"trip": alternate}]}, self.request)

    def test_serializer_round_trip_and_optional_alternatives(self):
        for req in (request(), self.request, request(travel_mode="walking"), request(travel_mode="motorcycle")):
            with self.subTest(mode=req["travel_mode"]):
                result = serialize_routes({"trip": trip(units="miles")}, req)
                self.assertTrue(valid_cached_routes(json.loads(json.dumps(result)), req))
        self.assertTrue(valid_cached_routes(self.payload, self.request))

    def test_multileg_via_and_antimeridian(self):
        second = [P[-1], (-1_200_000, 36_200_000)]
        cases = [
            (request(locations=[A, B, C]), trip([leg(), leg(second)])),
            (request(locations=[A, {**B, "kind": "via"}, C]), trip([leg(P + second[1:])])),
            (request(locations=[{"latitude": 0, "longitude": 179.999999}, {"latitude": 0, "longitude": -179.999999}]),
             trip([leg([(0, 179_999_999), (0, -179_999_999)])])),
        ]
        for req, raw in cases:
            with self.subTest(locations=req["locations"]):
                self.assertTrue(valid_cached_routes(serialize_routes({"trip": raw}, req), req))

    def test_request_correspondence_and_strict_boolean_types(self):
        for field, value in (("travel_mode", "cycling"), ("alternatives_requested", True),
                             ("alternatives_requested", 1), ("preferences", {"avoid_tolls": False}),
                             ("preference_semantics", "guaranteed"), ("locations", [A, B]), ("cached", True)):
            with self.subTest(field=field):
                self.assertFalse(valid_cached_routes({**self.payload, field: value}, self.request))
        for key, value in (("latitude", -1.3), ("kind", "via"), ("longitude", True)):
            bad = copy.deepcopy(self.payload)
            bad["locations"][0][key] = value
            self.assertFalse(valid_cached_routes(bad, self.request))
        bad = copy.deepcopy(self.payload)
        bad["preferences"]["avoid_ferries"] = 0
        self.assertFalse(valid_cached_routes(bad, self.request))
        self.assertFalse(valid_cached_routes(self.payload, request(locations=[A, C], alternatives=2)))

    def test_route_list_recommendation_and_duplicate_identity(self):
        for routes in ([], [self.payload["routes"][0]] * 2, self.payload["routes"] * 2, [{}], [None]):
            self.assertFalse(valid_cached_routes({**self.payload, "routes": routes}, self.request))
        self.assertFalse(valid_cached_routes({**self.payload, "recommended_route_id": self.payload["routes"][1]["id"]}, self.request))
        bad = copy.deepcopy(self.payload)
        bad["routes"][0]["id"] = "0" * 64
        bad["recommended_route_id"] = "0" * 64
        self.assertFalse(valid_cached_routes(bad, self.request))

    def test_geometry_must_match_legs_even_with_recomputed_id(self):
        bad = copy.deepcopy(self.payload)
        route = bad["routes"][0]
        route["geometry"]["value"] = _encode_shape([P[0], (-1_020_000, 36_030_000), P[-1]])
        route["id"] = _route_id(route["geometry"]["value"], self.request["travel_mode"])
        bad["recommended_route_id"] = route["id"]
        self.assertFalse(valid_cached_routes(bad, self.request))
        for shape in ("??", "~~", _encode_shape([(91_000_000, 0), (91_000_001, 0)])):
            bad = copy.deepcopy(self.payload)
            bad["routes"][0]["legs"][0]["geometry"]["value"] = shape
            self.assertFalse(valid_cached_routes(bad, self.request))
        bad = copy.deepcopy(self.payload)
        bad["routes"][0]["geometry"]["format"] = "polyline5"
        self.assertFalse(valid_cached_routes(bad, self.request))

    def test_leg_count_index_and_continuity(self):
        req = request(locations=[A, B, C])
        result = serialize_routes({"trip": trip([leg(), leg([P[-1], (-1_200_000, 36_200_000)])])}, req)
        for mutate in (
            lambda legs: legs.pop(),
            lambda legs: legs[1].update(index=0),
            lambda legs: legs[0].update(index=False),
            lambda legs: legs[1]["geometry"].update(value=_encode_shape(P)),
        ):
            bad = copy.deepcopy(result)
            mutate(bad["routes"][0]["legs"])
            self.assertFalse(valid_cached_routes(bad, req))

    def test_summary_types_and_unsupported_traffic(self):
        for key, value in (("distance_meters", -1), ("duration_seconds", 1.0), ("distance_meters", True),
                           ("duration_seconds", 100_000_001), ("distance_meters", 160_934_400_001),
                           ("language", []), ("traffic", {"available": True}), ("traffic", {"available": 0}),
                           ("road_features", {"toll": 0, "highway": None, "ferry": None})):
            bad = copy.deepcopy(self.payload)
            bad["routes"][0][key] = value
            self.assertFalse(valid_cached_routes(bad, self.request))

    def test_maneuver_shape_and_navigation_fields(self):
        for key, value in (("index", False), ("type", "invalid"), ("type", []), ("instruction", ""),
                           ("instruction", "x" * 1001), ("instruction", "\ud800"),
                           ("begin_shape_index", -1), ("end_shape_index", 2), ("end_shape_index", True),
                           ("voice", {"alert": None}), ("voice", {"alert": [], "before": None, "after": None}),
                           ("street_names", ["A", "A"]), ("street_names", [None]),
                           ("roundabout_exit_count", 0), ("roundabout_exit_count", True),
                           ("sign", {"exit_numbers": []}), ("road_features", {"toll": True}),
                           ("distance_meters", -1)):
            with self.subTest(field=key):
                bad = copy.deepcopy(self.payload)
                bad["routes"][0]["legs"][0]["maneuvers"][0][key] = value
                self.assertFalse(valid_cached_routes(bad, self.request))
        bad = copy.deepcopy(self.payload)
        bad["routes"][0]["legs"][0]["maneuvers"][1]["begin_shape_index"] = 0
        self.assertFalse(valid_cached_routes(bad, self.request))

    def test_geometry_and_maneuver_budgets(self):
        with patch.object(routing, "_MAX_POINTS", 1):
            self.assertFalse(valid_cached_routes(self.payload, self.request))
        with patch.object(routing, "_MAX_MANEUVERS", 1):
            self.assertFalse(valid_cached_routes(self.payload, self.request))
        with patch.object(routing, "_MAX_SHAPE_BYTES", 2):
            self.assertFalse(valid_cached_routes(self.payload, self.request))

    def test_missing_and_unexpected_fields(self):
        for field in ("routes", "locations", "preferences", "recommended_route_id"):
            bad = copy.deepcopy(self.payload)
            del bad[field]
            self.assertFalse(valid_cached_routes(bad, self.request))
        for path in (("routes", 0), ("routes", 0, "legs", 0), ("routes", 0, "legs", 0, "maneuvers", 0)):
            bad = copy.deepcopy(self.payload)
            obj = bad
            for key in path:
                obj = obj[key]
            obj["unexpected"] = True
            self.assertFalse(valid_cached_routes(bad, self.request))

    def test_nullable_and_provider_resolved_fields_remain_valid(self):
        raw = trip()
        raw["language"] = "fr-FR"
        raw["summary"]["time"] = 126.4
        raw["legs"][0]["maneuvers"][0].update(type=999, roundabout_exit_count=3)
        req = request(language="en-US")
        self.assertTrue(valid_cached_routes(serialize_routes({"trip": raw}, req), req))


class RouteCacheRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.req = request()
        self.payload = serialize_routes({"trip": trip()}, self.req)
        self.client = Mock()
        self.client.get_route.return_value = {"trip": trip()}
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enabled = stack.enter_context(patch.object(service, "routing_enabled", return_value=True))
        self.motorcycle = stack.enter_context(patch.object(service, "motorcycle_routing_enabled", return_value=False))
        stack.enter_context(patch.object(service, "routing_revision", return_value="graph-fixture"))
        self.read = stack.enter_context(patch.object(service, "get_cached_json", return_value=self.payload))
        self.write = stack.enter_context(patch.object(service, "set_cached_json"))
        self.provider = stack.enter_context(patch.object(service, "get_valhalla_client", return_value=self.client))
        stack.enter_context(patch.object(service, "maps_log"))

    def test_valid_hit_avoids_provider_and_write(self):
        self.assertEqual(service.MapsService().route(self.req), {**self.payload, "cached": True})
        self.provider.assert_not_called()
        self.write.assert_not_called()
        self.assertIn(":route-v3:", self.read.call_args.args[0])

    def test_invalid_hit_recalculates_and_replaces_cache(self):
        self.read.return_value = {**self.payload, "recommended_route_id": "invalid"}
        self.assertEqual(service.MapsService().route(self.req), {**self.payload, "cached": False})
        self.client.get_route.assert_called_once_with(request=self.req)
        self.client.close.assert_called_once()
        self.write.assert_called_once_with(self.read.call_args.args[0], self.payload, ttl_seconds=120)

    def test_invalid_hit_does_not_mask_provider_failure(self):
        self.read.return_value = {"routes": []}
        self.client.get_route.side_effect = MapsDependencyError("Unavailable")
        with self.assertRaises(MapsDependencyError):
            service.MapsService().route(self.req)
        self.client.close.assert_called_once()
        self.write.assert_not_called()

    def test_disabled_capabilities_cannot_be_bypassed_by_cache(self):
        self.enabled.return_value = False
        with self.assertRaises(MapsDependencyError):
            service.MapsService().route(self.req)
        self.enabled.return_value = True
        with self.assertRaises(MapsDependencyError):
            service.MapsService().route(request(travel_mode="motorcycle"))
        self.read.assert_not_called()
        self.provider.assert_not_called()
