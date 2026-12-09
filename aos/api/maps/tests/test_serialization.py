from __future__ import annotations

import unittest

from aos.services.maps.geocoding import coordinate_place, normalize_place, ranked_places, parse_coordinate_query, distance_meters
from aos.services.maps.errors import MapsValidationError


def photon(name="Tokyo", *, osm_id=123, lon=139.6917, lat=35.6895, **properties):
    return {"geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"osm_type": "N", "osm_id": osm_id, "name": name, "country": "Japan",
                           "countrycode": "JP", "city": "Tokyo", "osm_key": "place", "osm_value": "city", **properties}}


def nominatim(**extra):
    return {"place_id": 999999, "osm_type": "node", "osm_id": 123,
            "lat": "35.6895", "lon": "139.6917", "name": "Tokyo", "display_name": "Tokyo, Japan",
            "category": "place", "type": "city", "addresstype": "city",
            "address": {"city": "Tokyo", "country": "Japan", "country_code": "jp"}, **extra}


class TestMapsSerialization(unittest.TestCase):
    def test_provider_neutral_shape(self):
        p = normalize_place(photon(), photon=True)
        n = normalize_place(nominatim(), photon=False)
        self.assertEqual(p, n)
        self.assertEqual(p["id"], "osm:node:123")
        self.assertEqual(p["coordinates"], {"latitude": 35.6895, "longitude": 139.6917})
        self.assertEqual(p["address"]["country_code"], "JP")
        self.assertEqual(p["category"], "locality")
        self.assertNotIn("place_id", p)

    def test_invalid_geometry_and_coordinates(self):
        for val in (None, [], 91, True, float("nan"), float("inf"), "35", 10**400):
            with self.subTest(val=val):
                self.assertIsNone(normalize_place(photon(lat=val), photon=True))
        for val in (None, True, "nan", "inf", "181", {}, 10**400):
            self.assertIsNone(normalize_place(nominatim(lon=val), photon=False))
        for raw in (None, [], {}, {"geometry": {"type": "LineString", "coordinates": [1, 2]}}):
            self.assertIsNone(normalize_place(raw, photon=True))

    def test_stable_identity_never_invented(self):
        for value in (0, -1, True, 1.2, "1.2", None, 2**63):
            self.assertIsNone(normalize_place(photon(osm_id=value), photon=True)["id"])
        self.assertEqual(normalize_place(nominatim(osm_type="relation", osm_id=88), photon=False)["id"], "osm:relation:88")

    def test_address_street_and_house(self):
        p = normalize_place(photon("Example", street="Main Road", housenumber="12", district="Central", state="Region", postcode="123"), photon=True)
        self.assertEqual(p["address"]["street"], "Main Road")
        self.assertEqual(p["address"]["house_number"], "12")
        self.assertEqual(p["address"]["locality"], "Tokyo")
        self.assertEqual(p["address"]["neighborhood"], "Central")
        self.assertIn("12 Main Road", p["address"]["formatted"])

    def test_bbox_orders_and_antimeridian(self):
        a = normalize_place(photon(extent=[170, 10, -170, -10]), photon=True)["bounding_box"]
        b = normalize_place(nominatim(boundingbox=[-10, 10, 170, -170]), photon=False)["bounding_box"]
        self.assertEqual(a, b)
        self.assertTrue(a["crosses_antimeridian"])
        for extent in ([1, -5, 2, 5], [1, 10, 200, 0], [1, 10, 2, float("nan")]):
            self.assertIsNone(normalize_place(photon(extent=extent), photon=True)["bounding_box"])

    def test_multilingual_and_control_text(self):
        p = normalize_place(photon("Cafe\u0301 \u202e東京\x00", countrycode="éé"), photon=True)
        self.assertEqual(p["name"], "Café 東京")
        self.assertIsNone(p["address"]["country_code"])
        self.assertIsNone(normalize_place(photon(name={}, city=None, country=None), photon=True))

    def test_category_mapping(self):
        for key, value, want in [("amenity", "hospital", "healthcare"), ("shop", "bakery", "shopping"), ("highway", "primary", "street"), ("railway", "station", "transport"), ("tourism", "museum", "landmark")]:
            self.assertEqual(normalize_place(photon(osm_key=key, osm_value=value, type=None), photon=True)["category"], want)

    def test_coordinate_search(self):
        point = parse_coordinate_query("-1.2921, +36.8219")
        self.assertEqual(point, {"latitude": -1.2921, "longitude": 36.8219})
        self.assertEqual(coordinate_place(point)["category"], "coordinates")
        self.assertIsNone(coordinate_place(point)["address"]["formatted"])
        self.assertIsNone(parse_coordinate_query("12, Main Street"))
        with self.assertRaises(MapsValidationError):
            parse_coordinate_query("91, 0")

    def test_dedupe_country_filter_and_exact_matches(self):
        records = [photon("Tokyo Station", osm_id=1), photon("Tokyo", osm_id=2), photon("Tokyo", osm_id=2),
                   photon("Tokyo", osm_id=3), photon("Tokyo", osm_id=4, countrycode="US"),
                   photon("Tokyo", osm_id=None, lon=0), photon("Tokyo", osm_id=None, lon=0)]
        result = ranked_places([normalize_place(r, photon=True) for r in records], {"query": "tokyo", "country_code": "JP", "limit": 10})
        self.assertEqual([p["id"] for p in result], ["osm:node:2", "osm:node:3", None, "osm:node:1"])

    def test_soft_bias_and_antimeridian(self):
        records = [photon("Tokyo", osm_id=1, lon=0, lat=0), photon("Tokyo", osm_id=2, lon=-179.99, lat=0)]
        result = ranked_places([normalize_place(r, photon=True) for r in records], {"query": "Tokyo", "latitude": 0, "longitude": 179.99, "limit": 1})
        self.assertEqual(result[0]["id"], "osm:node:2")
        self.assertLess(distance_meters({"latitude": 0, "longitude": 179.99}, result[0]["coordinates"]), 3000)
