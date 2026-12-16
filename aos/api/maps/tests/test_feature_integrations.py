"""Phase 7 spatial correctness and marketplace integration."""
from __future__ import annotations

import math
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from aos.api.ads.list_ads import list_ads_impl
from aos.services.ads.errors import AdsValidationError
from aos.services.ads.nearby import normalize_nearby, nearby_sql
from aos.services.ads.validation import normalize_public_list_filters
from aos.services.chat.errors import ChatError
from aos.services.chat.location_ops import get_shared_location_impl, shared_route_destination
from aos.services.maps.spatial import EARTH_RADIUS_METERS, distance_meters, radius_bbox, route_destination, seller_distance_sql
from aos.services.maps.validation import validate_route_request
from aos.services.sellers.map_points_service import SellerMapPointsService
from aos.tests.feature_test_helpers import AOSFeatureTestMixin


class TestSpatialIntegration(unittest.TestCase):
    def test_spherical_bounds_cover_circle_at_high_latitude_and_dateline(self):
        for lat, lon, radius in ((0, 179.99, 100), (89.8, 30, 100), (-89.8, -170, 100), (80, 40, 100), (0, 0, 10)):
            box = radius_bbox(latitude=lat, longitude=lon, radius_km=radius)
            phi, lam, angle = math.radians(lat), math.radians(lon), radius*1000/EARTH_RADIUS_METERS
            for bearing in range(360):
                theta = math.radians(bearing)
                y = math.asin(math.sin(phi)*math.cos(angle)+math.cos(phi)*math.sin(angle)*math.cos(theta))
                x = lam + math.atan2(math.sin(theta)*math.sin(angle)*math.cos(phi), math.cos(angle)-math.sin(phi)*math.sin(y))
                y, x = math.degrees(y), (math.degrees(x)+180)%360-180
                self.assertTrue(box["south"] <= y <= box["north"])
                self.assertTrue((x >= box["west"] or x <= box["east"]) if box["crosses_antimeridian"] else box["west"] <= x <= box["east"])
        self.assertAlmostEqual(distance_meters({"latitude":0,"longitude":179.99}, {"latitude":0,"longitude":-179.99}), 2223.9, places=0)

    def test_nearby_parameters_and_fixed_sql(self):
        for payload in ({"latitude":0}, {"radius_km":10}, {"latitude":True,"longitude":0},
                        {"latitude":91,"longitude":0}, {"latitude":0,"longitude":0,"radius_km":101},
                        {"latitude":0,"longitude":0,"radius_km":float("nan")}):
            with self.assertRaises(AdsValidationError):
                normalize_nearby(payload)
        filters = normalize_public_list_filters({"latitude":"0","longitude":"179.99","radius_km":"5"})
        self.assertEqual(filters["sort"], "nearest")
        conditions, values, expression = nearby_sql(filters["nearby"])
        self.assertIn("(s.longitude >= %(near_west)s OR s.longitude <= %(near_east)s)", conditions)
        self.assertIn("s.has_location = 1", conditions)
        self.assertIn("LEAST(1.0, GREATEST(0.0,", expression)
        self.assertEqual(values["near_radius"],5)
        self.assertNotIn("179.99", expression)
        with self.assertRaises(ValueError):
            seller_distance_sql(latitude_parameter="1; DROP TABLE x",longitude_parameter="%s")
        for payload in ({"sort":"nearest"}, {"latitude":0,"longitude":0,"sort":"price_low"}, {"latitude":0,"longitude":0,"cursor":"opaque"}):
            with self.assertRaises(AdsValidationError):
                normalize_public_list_filters(payload)
        self.assertNotIn("nearby", normalize_public_list_filters({}))

    def test_cluster_limit_reports_truncation(self):
        rows = [{"latitude":0,"longitude":i*.03} for i in range(301)]
        with patch("aos.services.sellers.map_points_service.list_map_rows", return_value=rows), patch("aos.services.sellers.map_points_service.maps_log"):
            result = SellerMapPointsService().list_seller_map_points({"zoom":14,"north":10,"south":-10,"east":20,"west":-20},viewer=None)
        self.assertEqual(result["type"],"clusters")
        self.assertEqual(result["count"],300)
        self.assertTrue(result["truncated"])

    def test_route_destination_uses_existing_coordinate_contract(self):
        stop = route_destination(0,179.99)
        self.assertEqual(stop,{"latitude":0,"longitude":179.99,"kind":"stop"})
        result = validate_route_request({"locations":[{"latitude":0,"longitude":179.98},stop]})
        self.assertEqual(result["locations"][1],stop)
        for point in ((None,0),(0,float("inf")),(True,0),(91,0),(0,181)):
            self.assertIsNone(route_destination(*point))

    def test_static_live_and_terminal_destination(self):
        now = datetime(2026,12,16,12)
        static = {"kind":"static","status":"static","latitude":0,"longitude":0}
        live = {**static,"kind":"live","status":"active","last_updated_at":now}
        self.assertEqual(shared_route_destination(static,now=now),route_destination(0,0))
        self.assertEqual(shared_route_destination(live,now=now),route_destination(0,0))
        for status in ("expired","stopped","revoked"):
            self.assertIsNone(shared_route_destination({**live,"status":status},now=now))
        for timestamp in (None,now-timedelta(seconds=121),now+timedelta(seconds=1)):
            self.assertIsNone(shared_route_destination({**live,"last_updated_at":timestamp},now=now))

    def test_chat_authorization_precedes_destination_resolution(self):
        with patch("aos.services.chat.location_ops.require_login",return_value=("viewer",None)), \
                patch("aos.services.chat.location_ops.rate_limit",return_value=None), \
                patch("aos.services.chat.location_ops._visible_message",side_effect=ChatError("Location message not found.",code="CHAT_NOT_FOUND",http_status=404)), \
                patch("aos.services.chat.location_ops.location_payloads") as read:
            with self.assertRaises(ChatError):
                get_shared_location_impl(message_id="private-message")
            read.assert_not_called()
        with patch("aos.services.chat.location_ops.require_login",return_value=("viewer",None)), \
                patch("aos.services.chat.location_ops.rate_limit",return_value=None), \
                patch("aos.services.chat.location_ops._visible_message",return_value=SimpleNamespace(sender="owner",conversation="chat")), \
                patch("aos.services.chat.location_ops.location_payloads",return_value={"message":{"kind":"static","status":"static","latitude":0,"longitude":0}}):
            response = get_shared_location_impl(message_id="message",lock_token="authorized-token")
            self.assertEqual(response["data"]["route_destination"],route_destination(0,0))


class TestNearbyMarketplace(AOSFeatureTestMixin, FrappeTestCase):
    def setUp(self):
        self.prefix = self.make_prefix("nearby-marketplace")
        self.created_users = []
        frappe.set_user("Administrator")
        self.configure_test_localization_defaults()
        self.buyer = self.make_user("buyer")

    def tearDown(self):
        frappe.set_user("Administrator")
        self.cleanup_feature_rows()

    def _listing(self,label,longitude):
        user = self.make_user(label)
        ad = self.make_ad(seller_user=user)
        frappe.db.set_value("AOS Seller",ad.seller,{"has_location":1,"latitude":0,"longitude":longitude,
                            "country_code":"KE","location_name":"Test storefront","display_address":"Test address"})
        return user,ad

    def test_actual_sql_radius_order_visibility_and_removal(self):
        near_user,near = self._listing("near",-179.999)
        _,second = self._listing("second",179.96)
        _,far = self._listing("far",179.5)
        frappe.set_user(self.buyer)
        params = {"latitude":0,"longitude":179.99,"radius_km":5,"q":self.prefix,"limit":20}
        settings = SimpleNamespace(base_currency=near.currency,flash_sale_window_days=7,fx_max_stale_hours=24)
        with patch("aos.api.ads.list_ads.rate_limit",return_value=None), \
                patch("aos.api.ads.list_ads.resolve_market_context",return_value=(near.country,near.currency,None)), \
                patch("aos.api.ads.list_ads.get_aos_settings_snapshot",return_value=settings), \
                patch("aos.api.ads.list_ads.search_ad_candidates") as candidates:
            response = list_ads_impl(**params)
            self.assertTrue(response["ok"],response)
            items = response["data"]["items"]
            self.assertEqual([i["id"] for i in items],[near.public_id,second.public_id])
            self.assertNotIn(far.public_id,[i["id"] for i in items])
            self.assertLess(items[0]["seller_location"]["distance_meters"],items[1]["seller_location"]["distance_meters"])
            self.assertTrue(items[0]["seller_location"]["seller_id"].startswith("SELLER-"))
            self.assertEqual(items[0]["seller_location"]["basis"],"seller_public_location")
            self.assertNotIn("latitude",items[0]["seller_location"])
            self.assertEqual(response["data"]["nearby"]["distance_method"],"great_circle")
            self.assertIsNone(response["data"]["pagination"]["next_cursor"])
            candidates.assert_not_called()
            frappe.set_user("Administrator")
            frappe.get_doc({"doctype":"AOS User Block","blocker_user":near_user,"blocked_user":self.buyer,"status":"Active"}).insert(ignore_permissions=True)
            frappe.set_user(self.buyer)
            response = list_ads_impl(**params)
            self.assertTrue(response["ok"],response)
            self.assertEqual([i["id"] for i in response["data"]["items"]],[second.public_id])
            frappe.set_user("Administrator")
            frappe.db.set_value("AOS Seller",second.seller,"has_location",0)
            frappe.set_user(self.buyer)
            response = list_ads_impl(**params)
            self.assertTrue(response["ok"],response)
            self.assertEqual(response["data"]["items"],[])
            self.assertEqual(response["data"]["nearby"]["radius_km"],5)
