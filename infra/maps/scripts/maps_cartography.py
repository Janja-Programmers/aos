"""Backend-owned MapLibre v8 cartography.

Original AOS palettes; optional detail is gated on declared OpenMapTiles fields.
The metadata is not proof that every tile actually contains those features.
"""
from __future__ import annotations

from maps_assets import POI_MATCH

STYLE_PROFILES = ("default-light", "default-dark", "navigation-light", "navigation-dark")
NAME_FIELDS = ("name", "name:latin", "name:nonlatin")
LAYER_FIELDS = {
    "landcover": ("class",), "landuse": ("class",), "park": NAME_FIELDS + ("rank",),
    "water": (), "waterway": NAME_FIELDS, "building": ("render_height", "render_min_height", "hide_3d"),
    "transportation": ("class", "subclass", "brunnel", "layer"),
    "boundary": ("admin_level", "maritime"),
    "transportation_name": NAME_FIELDS + ("class", "ref"),
    "water_name": NAME_FIELDS, "place": NAME_FIELDS + ("class", "rank"),
    "poi": NAME_FIELDS + ("class", "subclass", "rank"), "housenumber": ("housenumber",),
    "aeroway": ("class",), "aerodrome_label": NAME_FIELDS,
}
BUILDING_3D_LAYER = "buildings-3d"
BUILDING_3D_MIN_ZOOM = 15
MAX_BUILDING_HEIGHT = 1500


def buildings_3d_declared(vector):
    return vector["max_zoom"] >= 14 and {"render_height", "render_min_height"} <= set(vector["layers"].get("building", ()))


REQUIRED_LAYERS = ("water", "transportation", "place")
ATTRIBUTION = '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>'
PALETTES = {
    "light": {
        "land": "#f5f5f2", "cover": "#e0eddb", "forest": "#cce3c7", "grass": "#e0efcf",
        "park": "#cfe8cb", "industrial": "#ebe5e4", "commercial": "#f3e9da", "residential": "#efeeea",
        "hospital": "#f4e3e3", "school": "#eee9df", "use": "#edede8", "sand": "#f4ead0",
        "ice": "#edf4f6", "water": "#aad3ec", "stream": "#91c6e4", "building": "#d9d6d0",
        "building_edge": "#c3beb6", "casing": "#bdbbb4", "major_casing": "#c7a76c",
        "motorway": "#f7ce73", "trunk": "#f9db94", "primary": "#ffe7b5", "secondary": "#fff7e6",
        "road": "#ffffff", "path": "#a9a79d", "cycle": "#72a390", "rail": "#a5a7aa",
        "ferry": "#679bb7", "runway": "#d4d5d7", "boundary": "#9ca4ae", "local_boundary": "#b4b8bd",
        "text": "#29323b", "local_text": "#4d5660", "road_text": "#3f4850", "water_text": "#397ba3",
        "park_text": "#38724d", "halo": "#ffffff", "ref": "#52617a",
    },
    "dark": {
        "land": "#20252c", "cover": "#26362e", "forest": "#263e31", "grass": "#303e2c",
        "park": "#284332", "industrial": "#343139", "commercial": "#3b3530", "residential": "#292e34",
        "hospital": "#3b3036", "school": "#363730", "use": "#292e33", "sand": "#403a30",
        "ice": "#364651", "water": "#193a50", "stream": "#315b76", "building": "#39414b",
        "building_edge": "#4b5662", "casing": "#20262e", "major_casing": "#584931",
        "motorway": "#d0ae68", "trunk": "#bda06b", "primary": "#938268", "secondary": "#727c88",
        "road": "#56616e", "path": "#9098a1", "cycle": "#6a9f8b", "rail": "#78828b",
        "ferry": "#6399b9", "runway": "#505760", "boundary": "#7d8794", "local_boundary": "#56616e",
        "text": "#f1f4f7", "local_text": "#c4cdd6", "road_text": "#d6dee6", "water_text": "#85bedc",
        "park_text": "#a2c9a2", "halo": "#20252c", "ref": "#e2e7ee",
    },
}
# Low to high visual priority. Widths at z4, z14 and z18; casing width grows with zoom.
ROAD_GROUPS = (
    ("service", ("service", "track"), 12, (0.2, 1.4, 5), "road"),
    ("minor", ("minor", "residential", "unclassified", "living_street"), 10, (0.3, 2.5, 8), "road"),
    ("tertiary", ("tertiary",), 9, (0.4, 3.2, 9), "road"),
    ("secondary", ("secondary",), 7, (0.5, 4, 11), "secondary"),
    ("primary", ("primary",), 6, (0.7, 5, 13), "primary"),
    ("trunk", ("trunk",), 5, (0.9, 5.8, 15), "trunk"),
    ("motorway", ("motorway",), 4, (1.1, 6.5, 17), "motorway"),
)


def zoom(*stops):
    return ["interpolate", ["linear"], ["zoom"], *stops]


def one_of(field, values):
    return ["in", ["get", field], ["literal", list(values)]]


def generate_style_v1(profile, vector, public_vector_url, asset_base, fontstack):
    if profile not in STYLE_PROFILES:
        raise ValueError("Unknown cartographic profile")
    p = PALETTES[profile.rsplit("-", 1)[1]]
    navigation = profile.startswith("navigation-")
    fields = vector["layers"]
    layers = [{"id": "background", "type": "background", "paint": {"background-color": p["land"]}}]

    def has(source, prop):
        return prop in fields.get(source, ())

    def layer(id_, kind, source, *, paint, layout=None, minzoom=None, filter_=None):
        if source not in fields:
            return
        item = {"id": id_, "type": kind, "source": "basemap", "source-layer": source, "paint": paint}
        for key, value in (("layout", layout), ("minzoom", minzoom), ("filter", filter_)):
            if value is not None:
                item[key] = value
        layers.append(item)

    def color_match(source, groups, default):
        if not has(source, "class"):
            return p[default]
        return ["match", ["get", "class"], *(v for classes, color in groups for v in (classes, p[color])), p[default]]

    landcover = color_match("landcover", ((["wood", "forest"], "forest"), (["grass", "farmland"], "grass"), (["sand"], "sand"), (["ice"], "ice")), "cover")
    layer("landcover", "fill", "landcover", paint={"fill-color": landcover, "fill-opacity": 0.85})
    landuse = color_match("landuse", ((["park", "cemetery", "recreation_ground"], "park"), (["industrial", "railway"], "industrial"), (["commercial", "retail"], "commercial"), (["residential"], "residential"), (["hospital"], "hospital"), (["school", "university", "college"], "school")), "use")
    layer("landuse", "fill", "landuse", paint={"fill-color": landuse, "fill-opacity": 0.85})
    layer("parks", "fill", "park", minzoom=7, paint={"fill-color": p["park"], "fill-opacity": 0.8})
    layer("water", "fill", "water", paint={"fill-color": p["water"]})
    layer("waterway", "line", "waterway", paint={"line-color": p["stream"], "line-width": zoom(6, 0.5, 12, 1.2, 18, 4)})

    if has("boundary", "admin_level"):
        admin = ["to-number", ["coalesce", ["get", "admin_level"], 99], 99]
        boundary_filter = ["<=", admin, 2]
        if has("boundary", "maritime"):
            boundary_filter = ["all", boundary_filter, ["!=", ["to-number", ["get", "maritime"], 0], 1]]
        layer("boundaries", "line", "boundary", filter_=boundary_filter, paint={"line-color": p["boundary"], "line-width": zoom(2, .7, 10, 1.6), "line-dasharray": [3, 2]})
        layer("regional-boundaries", "line", "boundary", minzoom=5, filter_=["all", [">", admin, 2], ["<=", admin, 8]], paint={"line-color": p["local_boundary"], "line-width": zoom(5, .4, 14, 1), "line-dasharray": [2, 3], "line-opacity": .75})
    else:
        layer("boundaries", "line", "boundary", paint={"line-color": p["boundary"], "line-width": zoom(2, .4, 10, 1.2), "line-dasharray": [2, 2], "line-opacity": .7})
    layer("building", "fill", "building", minzoom=14 if navigation else 13, paint={"fill-color": p["building"], "fill-outline-color": p["building_edge"], "fill-opacity": zoom(13, .42 if navigation else .68, 16, .72 if navigation else .95, 18, .85 if navigation else 1)})
    if has("aeroway", "class"):
        layer("runways-area", "fill", "aeroway", minzoom=10, filter_=["all", ["==", ["geometry-type"], "Polygon"], one_of("class", ("runway", "taxiway"))], paint={"fill-color": p["runway"], "fill-opacity": .8})
        layer("runways-line", "line", "aeroway", minzoom=10, filter_=["all", ["==", ["geometry-type"], "LineString"], one_of("class", ("runway", "taxiway"))], paint={"line-color": p["runway"], "line-width": zoom(10, 1, 16, 10, 18, 18)})

    # Sort within each road class/structure when a vertical layer is declared.
    # This improves ordering without pretending to reconstruct junction topology.
    road_layout = {"line-cap": "round", "line-join": "round"}
    if has("transportation", "layer"):
        road_layout["line-sort-key"] = ["to-number", ["coalesce", ["get", "layer"], 0], 0]

    # Draw tunnels below surface roads and bridges above them. Missing brunnel means
    # normal surface road. This is a coarse ordering, not a full crossing topology.
    structures = ("tunnel", "surface", "bridge") if has("transportation", "brunnel") else ("surface",)
    for structure in structures:
        def road_filter(classes):
            base = one_of("class", classes)
            if len(structures) == 1:
                return base
            brunnel = ["coalesce", ["get", "brunnel"], ""]
            condition = ["!", ["in", brunnel, ["literal", ["bridge", "tunnel"]]]] if structure == "surface" else ["==", brunnel, structure]
            return ["all", base, condition]

        prefix = "" if structure == "surface" else structure + "-"
        for casing in (True, False):
            for name, classes, minimum, widths, color in ROAD_GROUPS:
                major = name in ("motorway", "trunk", "primary")
                extras = (0, 1.1, 2.0) if casing else (0, 0, 0)
                paint = {"line-color": p[("major_casing" if major else "casing") if casing else color],
                         "line-width": zoom(4, widths[0] + extras[0], 14, widths[1] + extras[1], 18, widths[2] + extras[2])}
                if structure == "tunnel":
                    paint["line-opacity"] = .6 if casing else .72
                    if not casing:
                        paint["line-dasharray"] = [3, 2]
                layer(prefix + "road-" + name + ("-casing" if casing else ""), "line", "transportation", minzoom=minimum,
                      filter_=road_filter(classes), layout=road_layout.copy(), paint=paint)
        layer(prefix + "railways", "line", "transportation", minzoom=10, filter_=road_filter(("rail", "transit")), paint={"line-color": p["rail"], "line-width": zoom(10, .6, 18, 2), "line-dasharray": [4, 3]})
        paths = ("path", "footway", "pedestrian", "steps", "cycleway")
        cycle = ["==", ["get", "class"], "cycleway"]
        if has("transportation", "subclass"):
            cycle = ["any", cycle, one_of("subclass", ("cycleway",))]
        layer(prefix + "paths", "line", "transportation", minzoom=13, filter_=road_filter(paths), paint={"line-color": ["case", cycle, p["cycle"], p["path"]], "line-width": zoom(13, .6, 18, 2), "line-dasharray": [2, 2]})
    layer("ferries", "line", "transportation", minzoom=8, filter_=one_of("class", ("ferry",)), paint={"line-color": p["ferry"], "line-width": zoom(8, .7, 16, 1.8), "line-dasharray": [3, 3]})

    # Opt-in 3D overlay. Keep footprints for unmapped or invalid heights and
    # never invent heights. The provider may itself estimate render_height.
    if buildings_3d_declared(vector):
        height = ["number", ["get", "render_height"], 0]
        base = ["number", ["get", "render_min_height"], 0]
        valid = ["all", ["==", ["geometry-type"], "Polygon"],
                 [">", height, 0], ["<=", height, MAX_BUILDING_HEIGHT],
                 ["any", ["!", ["has", "render_min_height"]], ["==", ["typeof", ["get", "render_min_height"]], "number"]],
                 [">=", base, 0], ["<", base, height]]
        if has("building", "hide_3d"):
            valid.append(["!", ["in", ["downcase", ["to-string", ["coalesce", ["get", "hide_3d"], False]]],
                                ["literal", ["true", "1", "yes"]]]])
        layer(BUILDING_3D_LAYER, "fill-extrusion", "building", minzoom=BUILDING_3D_MIN_ZOOM,
              filter_=valid, layout={"visibility": "none"},
              paint={"fill-extrusion-color": p["building"], "fill-extrusion-height": height,
                     "fill-extrusion-base": base, "fill-extrusion-opacity": 1})

    def labels(id_, source, minimum, sizes, color, *, line=False, names=NAME_FIELDS, filter_=None, extra=None, halo=1.2):
        available = [name for name in names if has(source, name)]
        if not available:
            return
        expr = ["get", available[0]] if len(available) == 1 else ["coalesce", *(["get", name] for name in available)]
        layout = {"text-field": expr, "text-font": [fontstack], "text-size": sizes, "text-allow-overlap": False, "text-padding": 4}
        if line:
            layout.update({"symbol-placement": "line", "symbol-spacing": 340, "text-max-angle": 35})
        else:
            layout.update({"text-variable-anchor": ["top", "bottom", "left", "right"], "text-radial-offset": .3, "text-max-width": 9})
            if has(source, "rank"):
                layout["symbol-sort-key"] = ["to-number", ["coalesce", ["get", "rank"], 99], 99]
        if extra:
            layout.update(extra)
        layer(id_, "symbol", source, minzoom=minimum, layout=layout, filter_=filter_, paint={"text-color": p[color], "text-halo-color": p["halo"], "text-halo-width": halo})

    # Separate settlement classes by zoom; rank within a class avoids clutter.
    if has("place", "class"):
        settlement_groups = (
            ("place-labels", ("continent", "country"), 0, zoom(0, 10, 4, 15, 8, 18), "text"),
            ("region-labels", ("state", "province"), 4, zoom(4, 10, 8, 14, 12, 16), "local_text"),
            ("city-labels", ("city",), 4, zoom(4, 12, 8, 16, 13, 20), "text"),
            ("town-labels", ("town",), 7, zoom(7, 11, 14, 16, 18, 17), "local_text"),
            ("local-place-labels", ("village", "hamlet", "suburb", "neighbourhood", "quarter", "isolated_dwelling"), 10, zoom(10, 11, 14, 14, 18, 16), "local_text"),
        )
        for id_, classes, minimum, sizes, color in settlement_groups:
            labels(id_, "place", minimum, sizes, color, filter_=one_of("class", classes))
        known = tuple(value for _, classes, *_ in settlement_groups for value in classes)
        labels("other-place-labels", "place", 11, zoom(11, 10, 16, 13), "local_text", filter_=["!", one_of("class", known)])
    else:
        labels("place-labels", "place", 0, zoom(3, 10, 8, 13, 13, 16), "text")
    if has("transportation_name", "ref"):
        ref_filter = ["!=", ["coalesce", ["get", "ref"], ""], ""]
        if has("transportation_name", "class"):
            ref_filter = ["all", ref_filter, one_of("class", ("motorway", "trunk", "primary", "secondary"))]
        labels("road-references", "transportation_name", 7, zoom(7, 10, 15, 12), "ref", line=True, names=("ref",), filter_=ref_filter, extra={"symbol-spacing": 450, "icon-image": "shield-" + profile.rsplit("-", 1)[1], "icon-text-fit": "both", "icon-text-fit-padding": [1, 3, 1, 3], "icon-rotation-alignment": "viewport", "text-rotation-alignment": "viewport"}, halo=0)
    if has("transportation_name", "class"):
        major = ("motorway", "trunk", "primary", "secondary")
        labels("road-labels", "transportation_name", 10, zoom(10, 10, 17, 14), "road_text", line=True, filter_=one_of("class", major))
        labels("minor-road-labels", "transportation_name", 13 if navigation else 12, zoom(12, 10, 15, 12, 18, 14), "road_text", line=True, filter_=["!", one_of("class", major)], extra={"symbol-spacing": 400 if navigation else 360})
    else:
        labels("road-labels", "transportation_name", 10, zoom(10, 10, 17, 14), "road_text", line=True)
    labels("water-labels", "water_name", 7, zoom(7, 10, 14, 13), "water_text")
    labels("waterway-labels", "waterway", 12, zoom(12, 10, 17, 12), "water_text", line=True)
    if not navigation:
        labels("park-labels", "park", 12, zoom(12, 11, 16, 13), "park_text")
        labels("airport-labels", "aerodrome_label", 9, zoom(9, 11, 15, 14), "local_text")
    # Show category pictograms only for known classes. Generic information icons
    # otherwise dominate dense neighbourhoods; keep unmatched named POIs as
    # high-zoom text rather than misclassifying or deleting geographic features.
    poi_field = "class" if has("poi", "class") else "subclass" if has("poi", "subclass") else None
    known_pois = tuple(value for classes, _ in POI_MATCH for value in classes)
    nav_pois = ("fuel", "hospital", "pharmacy", "parking", "transportation", "bus", "railway", "airport", "aerodrome", "health")
    if poi_field:
        icon = ["match", ["get", poi_field], *(v for classes, name in POI_MATCH for v in (classes, name)), "poi"]
        visible = tuple(v for v in known_pois if not navigation or v in nav_pois)
        labels("poi-labels", "poi", 15 if navigation else 13, zoom(13, 10, 16, 12, 18, 13), "local_text",
               filter_=one_of(poi_field, visible), extra={"icon-image": icon, "icon-size": zoom(13, .58, 16, .72, 18, .82),
               "icon-padding": 4, "text-padding": 5, "icon-optional": True, "text-optional": True, "text-radial-offset": 1.1})
        detail_filter = one_of(poi_field, tuple(v for v in nav_pois if v not in known_pois)) if navigation else ["!", one_of(poi_field, known_pois)]
        labels("poi-detail-labels", "poi", 16, zoom(16, 10, 18, 12), "local_text", filter_=detail_filter,
               extra={"text-padding": 6})
    elif not navigation:
        labels("poi-detail-labels", "poi", 16, zoom(16, 10, 18, 12), "local_text", extra={"text-padding": 6})
    if not navigation:
        labels("house-number-labels", "housenumber", 17, 10, "road_text", names=("housenumber",), halo=.8)
    # Draw the most important labels above minor symbols. Placement behavior still
    # requires verification in the actual web and native rendering engines.
    label_order = ("house-number-labels", "poi-detail-labels", "poi-labels", "minor-road-labels", "park-labels", "waterway-labels",
                   "other-place-labels", "local-place-labels", "water-labels", "airport-labels", "town-labels",
                   "road-labels", "road-references", "region-labels", "city-labels", "place-labels")
    priority = {name: index for index, name in enumerate(label_order)}
    layers = [item for item in layers if item["type"] != "symbol"] + sorted(
        (item for item in layers if item["type"] == "symbol"), key=lambda item: priority[item["id"]])
    return {"version": 8, "name": f"AOS {profile}", "sources": {"basemap": {"type": "vector", "url": f"pmtiles://{public_vector_url}", "attribution": ATTRIBUTION}}, "layers": layers, "sprite": asset_base + "/sprite", "glyphs": asset_base + "/glyphs/{fontstack}/{range}.pbf",
            "metadata": {"aos:profile": profile, "aos:basemap-version": vector["version"], "aos:basemap-sha256": vector["sha256"], "aos:label-mode": "hosted-glyphs", "aos:language-policy": "local-name"}}


# Revision 2 retains the v1 generator and assets verbatim for immutable rollback.
# Do not modify v1 constants or output when evolving the current style.
CARTOGRAPHY_REVISION = "2"
POI_V2_MATCH = tuple((tuple(classes), name) for classes, name in POI_MATCH) + (
    (("convenience", "department_store", "marketplace", "bakery", "clothes"), "shop"),
    (("dentist", "veterinary"), "health"),
    (("ferry_terminal", "tram_stop", "subway", "rail", "public_transport"), "transport"),
    (("guest_house", "resort"), "lodging"),
    (("historic", "memorial", "viewpoint", "zoo", "gallery", "theme_park", "fort", "archaeological_site"), "attraction"),
)
# Prefer a recognized specific subtype over a broad class. Do not infer a
# category for arbitrary provider values.
POI_V2_CATEGORIES = {value: name for values, name in POI_V2_MATCH for value in values}
NAV_POI_CATEGORIES = ("fuel", "health", "transport")


def classify_poi(props):
    for key in ("subclass", "class"):
        value = props.get(key)
        if isinstance(value, str) and value in POI_V2_CATEGORIES:
            return POI_V2_CATEGORIES[value]
    return None


def generate_style(profile, vector, public_vector_url, asset_base, fontstack):
    style = generate_style_v1(profile, vector, public_vector_url, asset_base, fontstack)
    style["metadata"]["aos:cartography-revision"] = CARTOGRAPHY_REVISION
    navigation = profile.startswith("navigation-")
    p = PALETTES[profile.rsplit("-", 1)[1]]
    fields = vector["layers"]
    items = {item["id"]: item for item in style["layers"]}
    # Keep highways visually dominant; reduce dense local-road casings and
    # preserve distinct bridge/tunnel passes in both palettes.
    for prefix in ("", "bridge-", "tunnel-"):
        for road, _, _, widths, _ in ROAD_GROUPS:
            if road not in ("minor", "service"):
                continue
            for suffix in ("", "-casing"):
                item = items.get(prefix + "road-" + road + suffix)
                if item:
                    extra = .7 if suffix else 0
                    item["paint"]["line-width"] = zoom(4, widths[0], 14, widths[1] * .8 + extra, 18, widths[2] * .85 + extra)
    if "road-references" in items:
        shield = items["road-references"]
        # Route lists and long regional identifiers cannot produce huge shields.
        # Road names remain independent; do not invent or truncate identifiers.
        shield["filter"] = ["all", shield["filter"], ["<=", ["length", ["to-string", ["get", "ref"]]], 8]]
        shield["layout"].update({"text-size": zoom(7, 9, 15, 11),
                                 "icon-size": .65, "icon-text-fit-padding": [0, 2, 0, 2],
                                 "symbol-spacing": 650, "text-padding": 5})
    if "building" in items:
        building = items["building"]
        building["filter"] = ["==", ["geometry-type"], "Polygon"]
        building["paint"]["fill-opacity"] = zoom(13, .35 if navigation else .55, 16, .65 if navigation else .9, 18, .8 if navigation else .96)
    # Empty local strings must not suppress a populated alternative name.
    for item in style["layers"]:
        layout = item.get("layout", {})
        if item["type"] != "symbol" or item["id"] in ("road-references", "house-number-labels"):
            continue
        available = [name for name in NAME_FIELDS if name in fields.get(item["source-layer"], ())]
        if len(available) > 1:
            layout["text-field"] = ["case", *(part for name in available for part in (
                ["!=", ["coalesce", ["get", name], ""], ""], ["get", name])), ""]
    poi_fields = fields.get("poi", ())
    poi = items.get("poi-labels")
    detail = items.get("poi-detail-labels")
    if poi:
        candidates = [key for key in ("subclass", "class") if key in poi_fields]
        keys = tuple(POI_V2_CATEGORIES)
        category = ["case", *(part for key in candidates for part in (
            one_of(key, keys), ["get", key])), ""]
        visible = tuple(value for value, icon in POI_V2_CATEGORIES.items() if not navigation or icon in NAV_POI_CATEGORIES)
        poi["filter"] = ["in", category, ["literal", list(visible)]]
        poi["layout"]["icon-image"] = ["match", category, *(part for values, icon in POI_V2_MATCH for part in (list(values), icon)), "poi"]
        if detail:
            if navigation:
                # Parking remains a text-only navigation category.
                detail["filter"] = ["all", ["!", ["in", category, ["literal", list(keys)]]],
                                    ["any", *(one_of(key, ("parking",)) for key in candidates)]]
            else:
                detail["filter"] = ["!", ["in", category, ["literal", list(keys)]]]
        if not navigation:
            # Earlier landmark labels with disjoint filters; no duplicate symbols.
            import copy
            landmark = copy.deepcopy(poi)
            landmark["id"] = "landmark-labels"
            landmark["minzoom"] = 12
            landmark["layout"]["icon-size"] = zoom(12, .65, 16, .75, 18, .85)
            landmark["paint"]["text-color"] = p["local_text"]
            landmark_values = [value for value, icon in POI_V2_CATEGORIES.items() if icon == "attraction"]
            is_landmark = ["in", category, ["literal", landmark_values]]
            landmark["filter"] = is_landmark
            poi["filter"] = ["all", poi["filter"], ["!", is_landmark]]
            style["layers"].insert(style["layers"].index(poi) + 1, landmark)
    return style
