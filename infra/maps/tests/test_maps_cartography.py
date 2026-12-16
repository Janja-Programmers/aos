"""Phase 2 cartographic contract tests; no renderer or live world tiles required."""
import json
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maps_assets as assets
import maps_cartography as c


def style(profile="default-light", fields=None):
    vector = {"version": "fixture", "sha256": "0" * 64,
              "max_zoom": 14, "layers": fields if fields is not None else c.LAYER_FIELDS}
    return c.generate_style_v1(profile, vector, "https://maps.example/basemap/world.pmtiles",
                            "https://maps.example/basemap/assets/fixture", "Fixture Sans")


def layers(profile="default-light", fields=None):
    return {layer["id"]: layer for layer in style(profile, fields)["layers"]}


def evaluate(expr, props):
    """Evaluate the limited filter vocabulary used in road/settlement tests.

    Not a MapLibre expression implementation or substitute for its validator.
    """
    if not isinstance(expr, list):
        return expr
    op, *args = expr
    if op == "get":
        return props.get(args[0])
    if op == "has":
        return args[0] in props
    if op == "geometry-type":
        return props.get("_geometry", "Polygon")
    if op == "number":
        return next(v for v in (evaluate(a, props) for a in args) if type(v) in (int, float))
    if op == "typeof":
        return "number" if type(evaluate(args[0], props)) in (int, float) else "other"
    if op == "to-string":
        v = evaluate(args[0], props)
        return str(v).lower() if type(v) is bool else str(v)
    if op == "downcase":
        return evaluate(args[0], props).lower()
    if op in (">", "<=", ">=", "<"):
        a, b = (evaluate(v, props) for v in args)
        return {">": a > b, "<=": a <= b, ">=": a >= b, "<": a < b}[op]
    if op == "literal":
        return args[0]
    if op == "coalesce":
        return next((v for v in (evaluate(a, props) for a in args) if v is not None), None)
    if op == "in":
        return evaluate(args[0], props) in evaluate(args[1], props)
    if op == "!":
        return not evaluate(args[0], props)
    if op == "all":
        return all(evaluate(a, props) for a in args)
    if op == "any":
        return any(evaluate(a, props) for a in args)
    if op == "!=":
        return evaluate(args[0], props) != evaluate(args[1], props)
    if op == "==":
        return evaluate(args[0], props) == evaluate(args[1], props)
    if op == "case":
        return evaluate(args[1] if evaluate(args[0], props) else args[2], props)
    raise AssertionError(f"Unsupported fixture expression: {op}")


class CartographyTests(unittest.TestCase):
    def test_all_profiles_are_deterministic_and_unique(self):
        first = [json.dumps(style(p), sort_keys=True) for p in c.STYLE_PROFILES]
        self.assertEqual(first, [json.dumps(style(p), sort_keys=True) for p in c.STYLE_PROFILES])
        self.assertEqual(len(set(first)), 4)
        for p in c.STYLE_PROFILES:
            ids = [item["id"] for item in style(p)["layers"]]
            self.assertEqual(len(ids), len(set(ids)))

    def test_road_class_and_structure_are_mutually_exclusive(self):
        items = layers()
        road_fills = [item for id_, item in items.items() if "road-" in id_ and item["type"] == "line" and not id_.endswith("-casing")]
        for name, classes, *_ in c.ROAD_GROUPS:
            for road_class in classes:
                for structure in (None, "", "ford", "bridge", "tunnel"):
                    props = {"class": road_class, "brunnel": structure}
                    matched = [item["id"] for item in road_fills if evaluate(item["filter"], props)]
                    prefix = structure + "-" if structure in ("bridge", "tunnel") else ""
                    self.assertEqual(matched, [prefix + "road-" + name])

    def test_bridge_tunnel_order_casings_and_widths(self):
        items = layers()
        ids = list(items)
        self.assertLess(ids.index("tunnel-road-motorway"), ids.index("road-service-casing"))
        self.assertLess(ids.index("road-motorway"), ids.index("bridge-road-service-casing"))
        self.assertIn("line-dasharray", items["tunnel-road-primary"]["paint"])
        self.assertNotIn("line-dasharray", items["bridge-road-primary"]["paint"])
        widths = []
        for name, *_ in c.ROAD_GROUPS:
            fill = items["road-" + name]
            casing = items["road-" + name + "-casing"]
            self.assertLess(ids.index(casing["id"]), ids.index(fill["id"]))
            self.assertGreater(casing["paint"]["line-width"][-1], fill["paint"]["line-width"][-1])
            widths.append(fill["paint"]["line-width"][-1])
        self.assertEqual(widths, sorted(set(widths)))

    def test_rail_ferry_and_cycle_paths_are_not_ordinary_roads(self):
        items = layers()
        for cls, target in (("rail", "railways"), ("ferry", "ferries"), ("path", "paths")):
            self.assertTrue(evaluate(items[target]["filter"], {"class": cls}))
            self.assertFalse(evaluate(items["road-minor"]["filter"], {"class": cls}))
        color = items["paths"]["paint"]["line-color"]
        self.assertEqual(evaluate(color, {"class": "path", "subclass": "cycleway"}), c.PALETTES["light"]["cycle"])
        self.assertEqual(evaluate(color, {"class": "cycleway"}), c.PALETTES["light"]["cycle"])
        self.assertEqual(evaluate(color, {"class": "path"}), c.PALETTES["light"]["path"])

    def test_settlement_filters_are_disjoint_and_fallback_is_visible(self):
        items = [item for item in layers().values() if item.get("source-layer") == "place"]
        for cls, expected in (("country", "place-labels"), ("city", "city-labels"), ("town", "town-labels"),
                              ("village", "local-place-labels"), ("state", "region-labels"), (None, "other-place-labels"),
                              ("unknown", "other-place-labels")):
            matched = [item for item in items if evaluate(item["filter"], {"class": cls})]
            self.assertEqual([item["id"] for item in matched], [expected])
            self.assertIn("symbol-sort-key", matched[0]["layout"])
        self.assertLess(layers()["city-labels"]["minzoom"], layers()["local-place-labels"]["minzoom"])
        self.assertGreater(list(layers()).index("city-labels"), list(layers()).index("poi-labels"))

    def test_navigation_profiles_reduce_clutter_but_keep_paths_and_refs(self):
        for theme in ("light", "dark"):
            default, nav = layers("default-" + theme), layers("navigation-" + theme)
            for name in ("house-number-labels", "park-labels", "airport-labels"):
                self.assertIn(name, default)
                self.assertNotIn(name, nav)
            for name in ("paths", "railways", "road-references", "city-labels"):
                self.assertIn(name, nav)
            self.assertGreater(nav["poi-labels"]["minzoom"], default["poi-labels"]["minzoom"])
            self.assertTrue(evaluate(nav["poi-labels"]["filter"], {"class": "fuel"}))
            self.assertFalse(evaluate(nav["poi-labels"]["filter"], {"class": "shop"}))

    def test_shields_use_themed_sprite_and_fit_text_at_both_resolutions(self):
        for theme in ("light", "dark"):
            ref = layers("default-" + theme)["road-references"]
            self.assertEqual(ref["layout"]["icon-image"], "shield-" + theme)
            self.assertEqual(ref["layout"]["icon-text-fit"], "both")
            self.assertEqual(ref["layout"]["text-field"], ["get", "ref"])
            self.assertFalse(evaluate(ref["filter"], {"class": "primary", "ref": ""}))
            self.assertTrue(evaluate(ref["filter"], {"class": "primary", "ref": "A1"}))
            for ratio in (1, 2):
                index, png = assets.sprite_sheet(ratio)
                item = json.loads(index)["shield-" + theme]
                self.assertEqual(item["stretchX"], [[7*ratio, 17*ratio]])
                self.assertEqual(item["content"], [4*ratio, 4*ratio, 20*ratio, 20*ratio])
                width, height = struct.unpack_from(">II", png, 16)
                self.assertLessEqual(item["x"] + item["width"], width)
                self.assertLessEqual(item["y"] + item["height"], height)
                assets.validate_sprite_png(png, ratio)

    def test_minimal_schema_omits_unavailable_detail(self):
        items = layers(fields={"water": [], "transportation": ["class"], "place": ["name"]})
        for name in ("road-motorway", "paths", "place-labels", "water"):
            self.assertIn(name, items)
        for name in ("bridge-road-motorway", "road-references", "poi-labels", "city-labels", "runways-line"):
            self.assertNotIn(name, items)
        self.assertNotIn("symbol-sort-key", items["place-labels"]["layout"])

    def test_theme_palettes_cover_all_categories(self):
        self.assertEqual(set(c.PALETTES["light"]), set(c.PALETTES["dark"]))
        for profile in c.STYLE_PROFILES:
            items = layers(profile)
            self.assertIn("match", items["landuse"]["paint"]["fill-color"])
            self.assertIn("regional-boundaries", items)
            self.assertIn("runways-line", items)
            self.assertFalse(items["poi-labels"]["layout"]["text-allow-overlap"])

    def test_native_palette_separation(self):
        # Solid-colour design guard only: real rendered contrast depends on
        # alpha blending, text halos, scale and underlying feature colours.
        def luminance(color):
            rgb = [int(color[i:i+2], 16) / 255 for i in (1, 3, 5)]
            linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in rgb]
            return sum(w * v for w, v in zip((.2126, .7152, .0722), linear))

        def contrast(a, b):
            lo, hi = sorted((luminance(a), luminance(b)))
            return (hi + .05) / (lo + .05)

        for theme, palette in c.PALETTES.items():
            for label in ("text", "local_text", "road_text"):
                self.assertGreaterEqual(contrast(palette[label], palette["halo"]), 4.5)
            self.assertGreaterEqual(contrast(palette["building_edge"], palette["land"]), 1.5)
            self.assertGreaterEqual(contrast(palette["road"], palette["casing"]), 1.8)
            if theme == "dark":
                self.assertGreaterEqual(contrast(palette["road"], palette["land"]), 2.3)
            else:
                self.assertGreaterEqual(contrast(palette["casing"], palette["land"]), 1.7)

    def test_poi_categories_and_details_are_disjoint(self):
        known = {value: icon for classes, icon in assets.POI_MATCH for value in classes}
        for theme in ("light", "dark"):
            items = layers("default-" + theme)
            poi, detail = items["poi-labels"], items["poi-detail-labels"]
            self.assertEqual(poi["minzoom"], 13)
            self.assertEqual(detail["minzoom"], 16)
            self.assertNotIn("icon-image", detail["layout"])
            for cls in [*known, "place_of_worship", "unknown", None]:
                props = {"class": cls}
                self.assertEqual(evaluate(poi["filter"], props), cls in known)
                self.assertEqual(evaluate(detail["filter"], props), cls not in known)
            self.assertGreater(list(items).index("road-labels"), list(items).index(detail["id"]))
            self.assertEqual(poi["layout"]["icon-size"], c.zoom(13, .58, 16, .72, 18, .82))
            self.assertIn("symbol-sort-key", poi["layout"])

    def test_navigation_poi_policy_and_schema_fallback(self):
        for theme in ("light", "dark"):
            nav = layers("navigation-" + theme)
            self.assertEqual(nav["poi-labels"]["minzoom"], 15)
            for cls in ("fuel", "hospital", "railway"):
                self.assertTrue(evaluate(nav["poi-labels"]["filter"], {"class": cls}))
            for cls in ("shop", "restaurant", "unknown", "parking", None):
                self.assertFalse(evaluate(nav["poi-labels"]["filter"], {"class": cls}))
                self.assertEqual(evaluate(nav["poi-detail-labels"]["filter"], {"class": cls}), cls == "parking")
            self.assertNotIn("icon-image", nav["poi-detail-labels"]["layout"])
        fields = dict(c.LAYER_FIELDS, poi=["name", "subclass"])
        self.assertTrue(evaluate(layers(fields=fields)["poi-labels"]["filter"], {"subclass": "school"}))
        fields = dict(c.LAYER_FIELDS, poi=["name"])
        self.assertNotIn("poi-labels", layers(fields=fields))
        self.assertNotIn("icon-image", layers(fields=fields)["poi-detail-labels"]["layout"])
        self.assertNotIn("poi-detail-labels", layers("navigation-dark", fields=fields))
        fields = dict(c.LAYER_FIELDS, poi=["class"])
        self.assertNotIn("poi-labels", layers(fields=fields))
        self.assertNotIn("poi-detail-labels", layers(fields=fields))

    def test_navigation_footprints_and_road_label_spacing(self):
        for theme in ("light", "dark"):
            default, nav = layers("default-" + theme), layers("navigation-" + theme)
            self.assertGreater(nav["building"]["minzoom"], default["building"]["minzoom"])
            for a, b in zip(nav["building"]["paint"]["fill-opacity"][4::2], default["building"]["paint"]["fill-opacity"][4::2]):
                self.assertLess(a, b)
            self.assertGreater(nav["minor-road-labels"]["layout"]["symbol-spacing"], default["minor-road-labels"]["layout"]["symbol-spacing"])
            for items in (default, nav):
                self.assertGreater(items["city-labels"]["layout"]["text-size"][-1], items["local-place-labels"]["layout"]["text-size"][-1])
                self.assertEqual(items[c.BUILDING_3D_LAYER]["layout"], {"visibility": "none"})

    def test_v3_release_contract_superseded(self):
        import maps_release as release
        with self.assertRaises(release.ReleaseError):
            release.validate_pointer({"schema_version": 3, "release_id": "0"*64,
                                      "manifest": release.manifest_key("0"*64), "sha256": "0"*64})
