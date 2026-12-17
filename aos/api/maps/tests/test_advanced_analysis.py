"""Advanced graph analysis request, response and admission regressions."""
import unittest
from unittest.mock import Mock, patch

from aos.api.maps import advanced as endpoint
from aos.api.maps.clients.valhalla_client import ValhallaClient
from aos.services.maps import advanced as a, advanced_service as service
from aos.services.maps.errors import MapsDependencyError, MapsValidationError
from aos.services.maps.routing import _encode_shape

P = {"latitude": 0, "longitude": 0}
Q = {"latitude": 0, "longitude": .01}
R = {"latitude": .01, "longitude": .01}


def request(action, parameters, mode="driving"):
    return a.validate_analysis_request({"action": action, "parameters": parameters, "travel_mode": mode})


def matrix():
    return {"units": "kilometers", "sources_to_targets": [[
        {"from_index": 0, "to_index": 0, "distance": 1.25, "time": 125},
        {"from_index": 0, "to_index": 1, "distance": None, "time": None},
    ]]}


def feature(minutes=15):
    return {"type": "Feature", "properties": {"metric": "time", "contour": minutes, "color": "#123456"},
            "geometry": {"type": "Polygon", "coordinates": [[[0,0],[.01,0],[.01,.01],[0,0]]]}}


def trace():
    return {"shape": _encode_shape([(0,0),(0,10000)]),
            "matched_points": [{"type": "matched", "lat": 0, "lon": 0},
                               {"type": "interpolated", "lat": 0, "lon": .01}]}


class TestAdvancedAnalysisValidation(unittest.TestCase):
    def test_modes_and_provider_translation(self):
        for mode, costing in (("driving", "auto"), ("walking", "pedestrian"), ("cycling", "bicycle"), ("motorcycle", "motorcycle")):
            req = request("matrix", {"sources": [P], "targets": [Q,R]}, mode)
            path, payload = a.provider_analysis_request(req)
            self.assertEqual(path, "/sources_to_targets")
            self.assertEqual(payload["costing"], costing)
            extra = {"radius": 10} if mode in ("driving", "motorcycle") else {}
            self.assertEqual(payload["sources"], [{"lat": 0, "lon": 0, **extra}])
            self.assertEqual(payload["targets"], [{"lat": 0, "lon": .01, **extra}, {"lat": .01, "lon": .01, **extra}])
            self.assertTrue(payload["verbose"])
        req = request("isochrone", {"origin": P, "minutes": [5,15,30]})
        path, payload = a.provider_analysis_request(req)
        self.assertEqual(path, "/isochrone")
        self.assertEqual(payload["contours"], [{"time": 5}, {"time": 15}, {"time": 30}])
        self.assertTrue(payload["polygons"])
        self.assertEqual(payload["locations"], [{"lat": 0, "lon": 0, "radius": 10}])
        _, trace_payload = a.provider_analysis_request(request("trace_match", {"points":[P,Q]}))
        self.assertEqual(trace_payload["shape_match"], "map_snap")
        self.assertEqual(trace_payload["shape"], [{"lat": 0, "lon": 0}, {"lat": 0, "lon": .01}])
        path, coverage_payload = a.provider_analysis_request(request("coverage", {"points":[P]}))
        self.assertEqual(path, "/locate")
        self.assertEqual(coverage_payload["locations"], [{"lat": 0, "lon": 0, "radius": 10}])

    def test_point_analysis_uses_motorized_correlation_but_not_trace_matching(self):
        for mode in ("driving", "motorcycle", "walking", "cycling"):
            with self.subTest(mode=mode):
                expected = {"lat": 0, "lon": 0}
                if mode in ("driving", "motorcycle"):
                    expected["radius"] = 10
                _, isochrone = a.provider_analysis_request(
                    request("isochrone", {"origin": P, "minutes": [5]}, mode)
                )
                _, coverage = a.provider_analysis_request(
                    request("coverage", {"points": [P]}, mode)
                )
                _, trace = a.provider_analysis_request(
                    request("trace_match", {"points": [P, Q]}, mode)
                )
                self.assertEqual(isochrone["locations"], [expected])
                self.assertEqual(coverage["locations"], [expected])
                self.assertEqual(trace["shape"], [{"lat": 0, "lon": 0}, {"lat": 0, "lon": .01}])

    def test_strict_request_limits(self):
        for action, params, mode in (
            ("traffic", {}, "driving"), ("matrix", {"sources":[P]*11,"targets":[Q]}, "driving"),
            ("matrix", {"sources":[P],"targets":[{"latitude":80,"longitude":0}]}, "driving"),
            ("matrix", {"sources":[P],"targets":[Q],"unknown":1}, "driving"),
            ("isochrone", {"origin":P,"minutes":[60,5]}, "driving"),
            ("isochrone", {"origin":P,"minutes":[True]}, "driving"),
            ("isochrone", {"origin":P,"minutes":[61]}, "driving"),
            ("isochrone", {"origin":P,"minutes":[5,5]}, "driving"),
            ("trace_match", {"points":[P,P]}, "driving"),
            ("trace_match", {"points":[P,{"latitude":1,"longitude":0}]}, "driving"),
            ("trace_match", {"points":[P,Q]*51}, "driving"),
            ("coverage", {"points":[{"latitude":False,"longitude":0}]}, "driving"),
            ("coverage", {"points":[P]}, "transit"),
            ("coverage", {"points":[P]}, None),
            ("coverage", '{"points":[],"points":[{"latitude":0,"longitude":0}]}', "driving"),
        ):
            with self.subTest(action=action, params=params), self.assertRaises(MapsValidationError):
                request(action, params, mode)

    def test_dateline_trace_distance(self):
        west = {"latitude":0,"longitude":179.999}
        east = {"latitude":0,"longitude":-179.999}
        self.assertEqual(request("trace_match", {"points":[west,east]})["points"], [west,east])


class TestAdvancedAnalysisSerialization(unittest.TestCase):
    def test_matrix_preserves_null_and_index_order(self):
        req = request("matrix", {"sources":[P],"targets":[Q,R]})
        result = a.serialize_analysis(matrix(), req)
        self.assertEqual(result["rows"][0][0], {"source_index":0,"target_index":0,"reachable":True,"distance_meters":1250,"duration_seconds":125})
        self.assertEqual(result["rows"][0][1], {"source_index":0,"target_index":1,"reachable":False,"distance_meters":None,"duration_seconds":None})
        raw = matrix()
        raw["sources_to_targets"] = list(reversed(raw["sources_to_targets"][0]))
        self.assertEqual(a.serialize_analysis(raw, req), result)
        self.assertFalse(result["traffic_available"])

    def test_matrix_malformed_cells_rejected(self):
        req = request("matrix", {"sources":[P],"targets":[Q,R]})
        for key, value in (("from_index",True),("to_index",1),("time",None),("distance",float("nan")),("distance",-1)):
            raw = matrix()
            raw["sources_to_targets"][0][0][key] = value
            with self.subTest(key=key,value=value), self.assertRaises(MapsDependencyError):
                a.serialize_analysis(raw, req)
        raw = matrix()
        raw["sources_to_targets"][0].pop()
        with self.assertRaises(MapsDependencyError):
            a.serialize_analysis(raw, req)

    def test_isochrone_polygon_and_multipolygon(self):
        req = request("isochrone", {"origin":P,"minutes":[5,15]})
        first, second = feature(5), feature(15)
        second["geometry"] = {"type":"MultiPolygon","coordinates":[second["geometry"]["coordinates"]]}
        result = a.serialize_analysis({"type":"FeatureCollection","features":[first,second]}, req)
        self.assertEqual([x["properties"] for x in result["contours"]["features"]], [{"minutes":5},{"minutes":15}])
        self.assertEqual(result["contours"]["features"][1]["geometry"]["type"], "MultiPolygon")

    def test_isochrone_rejects_bad_ring_and_missing_contour(self):
        req = request("isochrone", {"origin":P,"minutes":[15]})
        for raw in (feature(10), {**feature(), "geometry":{"type":"LineString","coordinates":[]}},
                    {**feature(), "geometry":{"type":"Polygon","coordinates":[[[0,0],[1,1],[2,2],[3,3]]]}},
                    {**feature(), "geometry":{"type":"Polygon","coordinates":[[[0,0],[181,0],[1,1],[0,0]]]}}):
            with self.assertRaises(MapsDependencyError):
                a.serialize_analysis({"type":"FeatureCollection","features":[raw]}, req)
        with patch.object(a, "MAX_GEOMETRY_POINTS", 3), self.assertRaises(MapsDependencyError):
            a.serialize_analysis({"type":"FeatureCollection","features":[feature()]}, req)

    def test_trace_continuous_and_partial(self):
        req = request("trace_match", {"points":[P,Q]})
        result = a.serialize_analysis(trace(), req)
        self.assertTrue(result["continuous"])
        self.assertEqual(result["matched_count"], 2)
        self.assertEqual(result["geometry"]["format"], "polyline6")
        raw = trace()
        raw["matched_points"][1] = {"type":"unmatched"}
        result = a.serialize_analysis(raw, req)
        self.assertFalse(result["continuous"])
        self.assertIsNone(result["geometry"])
        self.assertIsNone(result["points"][1]["coordinates"])
        raw = trace()
        raw["matched_points"][0]["begin_route_discontinuity"] = True
        self.assertFalse(a.serialize_analysis(raw, req)["continuous"])

    def test_trace_invalid_correspondence_and_shape(self):
        req = request("trace_match", {"points":[P,Q]})
        for mutation in (
            lambda r:r["matched_points"].pop(),
            lambda r:r["matched_points"][0].update(lat=20),
            lambda r:r["matched_points"][0].update(type="unknown"),
            lambda r:r.update(shape="??"),
            lambda r:r.update(shape=_encode_shape([(100000,0),(100000,10000)])),
        ):
            raw = trace()
            mutation(raw)
            with self.assertRaises(MapsDependencyError):
                a.serialize_analysis(raw, req)

    def test_coverage_near_far_and_missing(self):
        req = request("coverage", {"points":[P,Q,R]})
        raw = [{"input_lat":0,"input_lon":0,"edges":[{"correlated_lat":0,"correlated_lon":.0001}]},
               {"input_lat":0,"input_lon":.01,"edges":[{"correlated_lat":0,"correlated_lon":.02}]},
               {"input_lat":.01,"input_lon":.01,"edges":None,"nodes":None}]
        result = a.serialize_analysis(raw, req)
        self.assertEqual([p["nearby_graph_edge"] for p in result["points"]], [True,False,False])
        self.assertIsNone(result["points"][2]["nearest_edge_distance_meters"])
        self.assertEqual(result["coverage_basis"], "point_correlation_not_route_connectivity")
        raw[0]["input_lon"] = 1
        with self.assertRaises(MapsDependencyError):
            a.serialize_analysis(raw, req)


class TestAdvancedAnalysisService(unittest.TestCase):
    def test_config_gate_and_motorcycle(self):
        req = request("matrix", {"sources":[P],"targets":[Q,R]})
        with patch.object(service,"advanced_mapping_enabled",return_value=False), patch.object(service,"get_valhalla_client") as client:
            with self.assertRaises(MapsDependencyError):
                service.analyze(req)
            client.assert_not_called()
        req["travel_mode"] = "motorcycle"
        with patch.object(service,"advanced_mapping_enabled",return_value=True), patch.object(service,"motorcycle_routing_enabled",return_value=False), patch.object(service,"get_valhalla_client") as client:
            with self.assertRaises(MapsDependencyError):
                service.analyze(req)
            client.assert_not_called()

    def test_revision_and_client_closure(self):
        req = request("matrix", {"sources":[P],"targets":[Q,R]})
        client = Mock()
        client.analyze.return_value = matrix()
        with patch.object(service,"advanced_mapping_enabled",return_value=True), patch.object(service,"routing_revision",return_value="v1"), patch.object(service,"get_valhalla_client",return_value=client):
            self.assertEqual(service.analyze(req)["target_count"],2)
            client.close.assert_called_once()
        with patch.object(service,"advanced_mapping_enabled",return_value=True), patch.object(service,"routing_revision",side_effect=["v1","v2"]), patch.object(service,"get_valhalla_client",return_value=client):
            with self.assertRaises(MapsDependencyError):
                service.analyze(req)
        self.assertEqual(client.close.call_count,2)

    def test_fixed_valhalla_endpoint(self):
        client = ValhallaClient(base_url="http://127.0.0.1:8002")
        self.addCleanup(client.close)
        with patch.object(client,"_post_json",return_value=matrix()) as post:
            req = request("matrix", {"sources":[P],"targets":[Q,R]})
            client.analyze(request=req)
            self.assertEqual(post.call_args.kwargs["endpoint"],"/sources_to_targets")

    def test_admission_before_service(self):
        denied = {"ok":False,"error":"AUTH_REQUIRED"}
        with patch.object(endpoint,"require_login",return_value=(None,denied)), patch.object(endpoint,"_route_rate_limit") as limit, patch.object(endpoint,"analyze") as analyze:
            self.assertIs(endpoint.analyze_routes_impl(),denied)
            limit.assert_not_called()
            analyze.assert_not_called()
        limited = {"ok":False,"error":"RATE_LIMIT"}
        with patch.object(endpoint,"require_login",return_value=("user",None)), patch.object(endpoint,"_route_rate_limit",side_effect=[None,limited]) as limit, patch.object(endpoint,"analyze") as analyze:
            self.assertIs(endpoint.analyze_routes_impl(action="matrix",parameters={"sources":[P],"targets":[Q]},travel_mode="driving"),limited)
            self.assertEqual([c.kwargs["operation"] for c in limit.call_args_list],["analysis","calculate_route"])
            analyze.assert_not_called()
