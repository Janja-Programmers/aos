# Phase 6 — Advanced mapping services

## Scope and availability

The existing Valhalla graph supports additional analysis actions without a
new service or public provider. Enable `maps_advanced_mapping_enabled` only
after target-host acceptance; it defaults false and requires
`maps_routing_enabled`. Motorcycle remains independently gated. The public
configuration advertises supported actions, limits and explicit unavailability
of traffic and transit. Configured is not healthy, nor is it proof of coverage.
The private graph image is pinned by the Maps manifest. Verify the actual
serving image and graph release before enabling any additional action.

Public transport is not implemented: the graph builder explicitly disables
transit. A reviewed, licensed GTFS static feed with calendar/timezone and
geographic validity, a transit graph build, and multimodal route normalization
and acceptance would be required. Live departures additionally require
accepted, fresh GTFS-Realtime or equivalent feeds. Traffic visualization and
traffic-aware routes require licensed segment speed/incident feeds, mapping
to the exact graph revision, expiry/freshness and coverage controls, a
separate traffic-aware routing contract, and renderer integration. Neither
a static route duration nor graph road class is a congestion measurement.
No invented data, public third-party routing endpoint or new provider.
No commercial service is selected, purchased or enabled.

## Authenticated API

POST /api/method/aos.api.v1.maps.analyze_routes

All actions take exactly action, travel_mode and parameters (JSON object).
Coordinate objects are WGS84 latitude/longitude. Travel mode is driving,
walking, cycling or separately gated motorcycle. These services use the
static routing graph; they do not take a traffic/time or transit request.
The API uses fixed private Valhalla paths, original transport deadlines,
2 MiB response cap, authenticated user/IP analysis limits of 6/24 per
minute and shared calculate_route limits of 60/240. It does not persist
analysis inputs/results or cache GPS trace histories.

### Matrix

    {"action":"matrix","travel_mode":"driving","parameters":{"sources":[{"latitude":0,"longitude":0}],"targets":[{"latitude":0,"longitude":0.01}]}}

At most 10 sources and 10 targets, 100 cells, 500 km geodesic source-target
span. Uses /sources_to_targets with explicit verbose output and kilometres.
Response rows preserve each input source/target index, reachable boolean,
distance_meters and duration_seconds; unreachable pairs have null values
rather than zero. Missing or duplicate cells reject the response. The
matrix is not a route geometry or an optimized multi-stop itinerary.

### Isochrone

    {"action":"isochrone","travel_mode":"walking","parameters":{"origin":{"latitude":0,"longitude":0},"minutes":[5,15,30]}}

One origin and up to four unique ascending integer contours of 1–60 minutes.
Uses /isochrone. Returns a GeoJSON FeatureCollection named contours, with
Polygon/MultiPolygon features and integer minutes properties, coordinates
in longitude/latitude order. Rejects malformed, missing or out-of-request
contours, unclosed rings and more than 20,000 positions. This is structural
validation; polygons are approximate reachable-area contours, not a guarantee
of travel or polygon topology. They may overlap; client must render them
accordingly and check dateline rendering.

### Road-network trace matching

    {"action":"trace_match","travel_mode":"driving","parameters":{"points":[{"latitude":0,"longitude":0},{"latitude":0,"longitude":0.01}]}}

2–100 ordered samples, maximum geodesic trace length 50 km, adjacent gaps
at most 2 km. Uses /trace_attributes map_snap, independent of Phase 5
projection onto a chosen route. Returns one normalized point per input
(index, status matched/interpolated/unmatched, snapped coordinates or
null, geodesic distance_meters or null, discontinuity), matched_count,
continuous, and polyline6 geometry only if every point is matched or
interpolated without a reported discontinuity. A partial trace must not
be rendered as a continuous matched road path. Maximum admitted
snap displacement 250 m; geometry bound to first/last matched coordinates
within 10 m; maximum 20,000 decoded points. It does not prove the actual
road or lane taken, or provide a location tracking service. No timestamps
or speed inferred.

### Point graph coverage

    {"action":"coverage","travel_mode":"cycling","parameters":{"points":[{"latitude":0,"longitude":0}]}}

1–10 points using /locate, non-verbose. Returns ordered points with index,
nearby_graph_edge and nearest_edge_distance_meters (null when no edge).
Nearby is within 250 m of a returned correlated point. Null provider
edge lists are treated as absent; missing or malformed lists reject.
This is point correlation, not confirmation of a usable path to another
point, full geographic coverage, traffic or transit service availability.
No provider graph/way IDs or diagnostic details are exposed.

Every result includes action, travel_mode and traffic_available:false.
No coordinate, raw provider error text, trace payload or user identifier
is emitted in application telemetry. Normal shared transport and admission
checks still apply. A changed routing revision invalidates an in-flight
analysis; no server/frontend deployment or production activation.

## Verification on target hosts

Run actual authenticated requests for all enabled actions against the
reviewed graph, including positive urban and negative rural/ocean cases,
partial and discontinuous traces, unreachable matrix cells, all requested
contours, date-line cases and mode differences. Use reviewed synthetic
locations for evidence, not user traces. Check pinned provider request
and response compatibility, actual service limits, graph connectivity,
timeout/response cap, load and resource contention with ordinary routing,
and private ingress access. Compare matrix against representative point-to-
point routes with tolerance rather than assuming exact equality.
Verify the disabled flag, user/IP denial, dependency errors and configuration
disclosure. Enable only following acceptance, with rollback by disabling
the advanced flag. Traffic/transit need independent evidence and are HOLD.

Upstream public interface references (target pinned image still requires
runtime proof):
- https://valhalla.github.io/valhalla/api/matrix/
- https://valhalla.github.io/valhalla/api/isochrone/
- https://valhalla.github.io/valhalla/api/map-matching/
- https://valhalla.github.io/valhalla/api/locate/

Production HOLD. Phase 7 not started.

Driving and motorcycle matrix, isochrone and coverage location translation
share the bounded 10 m motorized candidate radius with route calculation.
Trace matching retains its distinct observation matching semantics; walking
and cycling are unchanged. Motorcycle point-analysis runtime acceptance is
required separately from the route probe.
Provider-specific search parameters are not part of the public API. Matrix
and route algorithms can still return different distances; verify real
provider interoperability and route quality separately.
