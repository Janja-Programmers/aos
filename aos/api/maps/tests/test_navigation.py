"""Phase 5 navigation geometry, authenticated plans and recovery contracts."""
from __future__ import annotations

import copy
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from aos.api.maps import navigation as endpoint
from aos.api.maps.tests.test_routing import leg, trip, request
from aos.services.maps import navigation as n, navigation_service as ns
from aos.services.maps.errors import MapsDependencyError, MapsNotFoundError, MapsValidationError
from aos.services.maps.navigation_validation import validate_navigation_request
from aos.services.maps.routing import serialize_routes

A = {"latitude": 0, "longitude": 0}
B = {"latitude": 0, "longitude": .01}
C = {"latitude": 0, "longitude": .02}
D = {"latitude": 0, "longitude": .03}
P = [(0, 0), (0, 5000), (0, 10000)]
Q = [(0, 10000), (0, 15000), (0, 20000)]


def fix(lat=0, lon=0, accuracy=5):
    return {"latitude": lat, "longitude": lon, "accuracy_meters": accuracy}


def route(points=P):
    req = request(locations=[A, B])
    return serialize_routes({"trip": trip([leg(points)])}, req)["routes"][0]


class TestNavigationGeometry(unittest.TestCase):
    def test_progress_and_next_instruction(self):
        selected = route()
        result = n.navigation_progress(selected, fix(lon=.005), 0)
        self.assertEqual(result["status"], "on_route")
        self.assertAlmostEqual(result["match"]["leg_progress_fraction"], .5, places=5)
        self.assertEqual(result["remaining_distance_meters"], 625)
        self.assertEqual(result["remaining_duration_seconds"], 63)
        self.assertEqual(result["current_maneuver"]["type"], "turn_right")
        self.assertEqual(result["next_maneuver"]["type"], "arrive")
        self.assertEqual(result["distance_to_next_maneuver_meters"], 625)
        self.assertFalse(result["traffic_available"])

    def test_off_route_and_poor_accuracy(self):
        selected = route()
        result = n.navigation_progress(selected, fix(lat=.01, lon=.005), 0)
        self.assertEqual(result["status"], "off_route")
        self.assertTrue(result["reroute_recommended"])
        self.assertIsNone(result["match"])
        self.assertIsNone(result["remaining_duration_seconds"])
        result = n.navigation_progress(selected, fix(lat=.01, lon=.005, accuracy=80), 0)
        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["reroute_recommended"])

    def test_multi_leg_arrival_and_remaining(self):
        req = request(locations=[A, B, C])
        selected = serialize_routes({"trip": trip([leg(P), leg(Q)])}, req)["routes"][0]
        result = n.navigation_progress(selected, fix(lon=.01), 0)
        self.assertEqual(result["status"], "leg_complete")
        self.assertEqual(result["remaining_distance_meters"], 1250)
        self.assertEqual(result["remaining_duration_seconds"], 126)
        result = n.navigation_progress(selected, fix(lon=.02), 1)
        self.assertEqual(result["status"], "arrived")
        self.assertEqual(result["remaining_distance_meters"], 0)
        self.assertEqual(result["remaining_duration_seconds"], 0)
        self.assertIsNone(result["next_maneuver"])
        with self.assertRaises(MapsValidationError):
            n.navigation_progress(selected, fix(), 2)

    def test_antimeridian_and_polar_projection(self):
        selected = route([(0, 179990000), (0, -179990000)])
        result = n.navigation_progress(selected, fix(lon=180), 0)
        self.assertEqual(result["status"], "on_route")
        self.assertAlmostEqual(result["match"]["leg_progress_fraction"], .5, places=5)
        self.assertAlmostEqual(abs(result["match"]["coordinates"]["longitude"]), 180, places=5)
        selected = route([(89990000, 0), (89990000, 180000000)])
        result = n.navigation_progress(selected, fix(lat=90, lon=0), 0)
        self.assertEqual(result["status"], "on_route")
        self.assertAlmostEqual(result["match"]["leg_progress_fraction"], .5, places=5)

    def test_ambiguous_crossing_and_hint_boundaries(self):
        selected = route([(0, 0), (0, 10000), (10000, 10000), (10000, 0), (0, 0), (0, 20000)])
        self.assertEqual(n.navigation_progress(selected, fix(lon=.005), 0)["status"], "uncertain")
        selected = route([(0, i*100) for i in range(300)])
        result = n.navigation_progress(selected, fix(lon=.025), 0, 0)
        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["reroute_recommended"])
        with self.assertRaises(MapsValidationError):
            n.navigation_progress(selected, fix(), 0, 300)

    def test_degenerate_and_oversized_route(self):
        with self.assertRaises(MapsValidationError):
            n.validate_plan_size(route([(0, 0), (0, 0)]))
        with patch.object(n, "MAX_NAVIGATION_POINTS", 2), self.assertRaises(MapsValidationError):
            n.validate_plan_size(route())


class TestNavigationValidation(unittest.TestCase):
    def test_strict_action_inputs(self):
        selected = route()
        payload = {"action": "start", "route_request": {"locations": [A, B]}, "route_id": selected["id"]}
        self.assertEqual(validate_navigation_request(payload)["route_request"], request(locations=[A, B]))
        progress = {"action": "progress", "navigation_id": "a"*32, "fix": fix(), "leg_index": 0}
        self.assertIsNone(validate_navigation_request(progress)["previous_segment_index"])
        for invalid in (
            None, {"action": []}, {**payload, "route_id": "bad"}, {**payload, "unknown": 1},
            {**progress, "navigation_id": "x"*32}, {**progress, "leg_index": True},
            {**progress, "fix": {"latitude": 0, "longitude": 0}}, {**progress, "fix": fix(accuracy=True)},
            {**progress, "fix": '{"latitude":0,"latitude":1,"longitude":0,"accuracy_meters":3}'},
            {**progress, "fix": fix(lat=91)}, {**progress, "previous_segment_index": -1},
            {**progress, "action": "reroute"}, {**progress, "fix": fix(accuracy=float("nan"))},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(MapsValidationError):
                validate_navigation_request(invalid)

    def test_recovery_retains_unvisited_vias_and_stops(self):
        original = request(locations=[A, {**B, "kind": "via"}, C, D], preferences={"avoid_tolls": True})
        recovered = n.recovery_request(original, fix(lat=.001), 0, 1)
        self.assertEqual(recovered["locations"][1:], original["locations"][1:])
        self.assertEqual(recovered["preferences"], original["preferences"])
        self.assertEqual(recovered["alternatives"], 0)
        self.assertEqual(n.recovery_request(original, fix(lat=.001), 0, 2)["locations"][1:], original["locations"][2:])
        for leg_index, next_index in ((0, 0), (0, 3), (1, 2), (2, 3)):
            with self.assertRaises(MapsValidationError):
                n.recovery_request(original, fix(lat=.001), leg_index, next_index)
        with self.assertRaises(MapsValidationError):
            n.recovery_request(original, fix(accuracy=100), 0, 1)


class TestNavigationPlans(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.storage = {}
        self.revision = stack.enter_context(patch.object(ns, "routing_revision", return_value="graph-v1"))
        self.enabled = stack.enter_context(patch.object(ns, "routing_enabled", return_value=True))
        stack.enter_context(patch.object(ns, "motorcycle_routing_enabled", return_value=True))
        stack.enter_context(patch.object(ns, "get_cached_json", side_effect=lambda key, **_: copy.deepcopy(self.storage.get(key))))
        self.set = stack.enter_context(patch.object(ns, "set_cached_json", side_effect=lambda key, payload, **_: self.storage.update({key: copy.deepcopy(payload)})))
        self.service = stack.enter_context(patch.object(ns, "MapsService")).return_value
        self.req = request(locations=[A, B])
        self.response = serialize_routes({"trip": trip([leg(P)])}, self.req)
        self.service.route.return_value = {**self.response, "cached": False}

    def start(self, user="owner@example.invalid"):
        return ns.navigate(user, {"action": "start", "route_request": self.req, "route_id": self.response["recommended_route_id"]})

    def progress(self, nav_id, user="owner@example.invalid"):
        return ns.navigate(user, {"action": "progress", "navigation_id": nav_id, "fix": fix(lon=.005),
                                  "leg_index": 0, "previous_segment_index": None})

    def test_owner_isolation_no_fix_writes_and_revision(self):
        plan = self.start()
        nav_id = plan["navigation_id"]
        self.assertEqual(self.set.call_args.kwargs["ttl_seconds"], n.NAVIGATION_TTL_SECONDS)
        before = copy.deepcopy(self.storage)
        self.assertEqual(self.progress(nav_id)["status"], "on_route")
        self.assertEqual(self.storage, before)
        self.service.route.assert_called_once()
        self.set.assert_called_once()
        with self.assertRaises(MapsNotFoundError):
            self.progress(nav_id, "another@example.invalid")
        self.revision.return_value = "graph-v2"
        with self.assertRaises(MapsNotFoundError):
            self.progress(nav_id)

    def test_expiry_and_replacement(self):
        first = self.start()
        second = self.start()
        self.assertNotEqual(first["navigation_id"], second["navigation_id"])
        self.assertEqual(len(self.storage), 1)
        with self.assertRaises(MapsNotFoundError):
            self.progress(first["navigation_id"])
        with patch.object(ns.time, "time", return_value=second["expires_at_unix"]):
            with self.assertRaises(MapsNotFoundError):
                self.progress(second["navigation_id"])

    def test_store_failure_and_disabled_route(self):
        self.set.side_effect = None
        with self.assertRaises(MapsDependencyError):
            self.start()
        self.enabled.return_value = False
        self.service.route.reset_mock()
        with self.assertRaises(MapsDependencyError):
            self.start()
        self.service.route.assert_not_called()

    def test_tampered_plan_and_unknown_route(self):
        plan = self.start()
        stored = next(iter(self.storage.values()))
        stored["request"]["untrusted"] = True
        with self.assertRaises(MapsNotFoundError):
            self.progress(plan["navigation_id"])
        with self.assertRaises(MapsNotFoundError):
            ns.navigate("owner@example.invalid", {"action": "start", "route_request": self.req, "route_id": "0"*64})

    def test_reroute_creates_new_plan_preserving_preferences(self):
        self.req = request(locations=[A, {**B, "kind": "via"}, C, D], preferences={"avoid_tolls": True})
        self.response = serialize_routes({"trip": trip([leg(P+Q[1:]), leg([(0,20000),(0,30000)])])}, self.req)
        self.service.route.return_value = self.response
        first = self.start()
        new_fix = fix(lat=.001, lon=.002)
        expected = n.recovery_request(self.req, new_fix, 0, 1)
        new_result = serialize_routes({"trip": trip([leg([(1000,2000),(0,10000),(0,20000)]), leg([(0,20000),(0,30000)])])}, expected)
        self.service.route.return_value = new_result
        new = ns.navigate("owner@example.invalid", {"action": "reroute", "navigation_id": first["navigation_id"],
                           "fix": new_fix, "leg_index": 0, "next_location_index": 1})
        self.assertEqual(self.service.route.call_args.args[0], expected)
        self.assertEqual(new["locations"][1:], self.req["locations"][1:])
        self.assertNotEqual(new["navigation_id"], first["navigation_id"])
        with self.assertRaises(MapsNotFoundError):
            self.progress(first["navigation_id"])


class TestNavigationAdmission(unittest.TestCase):
    def test_guest_and_rate_limit_precede_service(self):
        denied = {"ok": False, "error": "AUTH_REQUIRED"}
        with patch.object(endpoint, "require_login", return_value=(None, denied)), \
                patch.object(endpoint, "_route_rate_limit") as limiter, patch.object(endpoint, "navigate") as navigate:
            self.assertIs(endpoint.navigate_route_impl(), denied)
            limiter.assert_not_called()
            navigate.assert_not_called()
        limited = {"ok": False, "error": "RATE_LIMIT"}
        with patch.object(endpoint, "require_login", return_value=("user", None)), \
                patch.object(endpoint, "_route_rate_limit", return_value=limited), patch.object(endpoint, "navigate") as navigate:
            self.assertIs(endpoint.navigate_route_impl(), limited)
            navigate.assert_not_called()

    def test_plan_uses_shared_route_admission(self):
        limited = {"ok": False, "error": "RATE_LIMIT"}
        selected = route()
        with patch.object(endpoint, "require_login", return_value=("user", None)), \
                patch.object(endpoint, "_route_rate_limit", side_effect=[None, None, limited]) as limiter, \
                patch.object(endpoint, "navigate") as navigate:
            self.assertIs(endpoint.navigate_route_impl(action="start", route_request={"locations": [A,B]}, route_id=selected["id"]), limited)
            self.assertEqual([c.kwargs["operation"] for c in limiter.call_args_list], ["navigation", "navigation_plan", "calculate_route"])
            navigate.assert_not_called()
