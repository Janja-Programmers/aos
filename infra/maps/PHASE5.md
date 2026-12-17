# Phase 5 — Routing and navigation

Existing authenticated coordinate-only calculate_route remains the
authority for Valhalla driving, walking, cycling and gated motorcycle
routing, alternative routes, stopovers, via points, best-effort preferences,
polyline6 geometry, maneuver instructions, voice prompts and sign metadata.
The new authenticated POST navigate_route uses the same routing policy and
canonical route contract. It does not implement a tracking service or
automatically reroute a user in the background.

## Public navigation contract

POST /api/method/aos.api.v1.maps.navigate_route, with an authenticated session.

Start after calculating a route and choosing an actual returned route ID:

    {"action":"start","route_request":{"locations":[{"latitude":0,"longitude":0},{"latitude":0,"longitude":0.01}]},"route_id":"<64 lowercase hex characters>"}

Send the same validated route request, including mode, preferences, language,
stops/vias and alternative count. The service retrieves or recalculates it
using calculate_route's domain service, verifies the selected ID and caches
only that selected route. A missing selected route requires recalculation and
selection. Response: navigation_id (32 random lowercase hex characters),
expires_at_unix, route, locations, travel_mode. One active plan per
authenticated user per site; starting a new plan replaces the preceding
plan. Fixed two-hour TTL, no sliding GPS writes. A graph revision change,
disabled routing or unavailable mode invalidates use. The cache is a
trusted private dependency; values contain planned geographic coordinates.
The user can end navigation locally; cached plan expires automatically.
The user may restart navigation for long journeys. No GPS history,
location subscription, account database writes or server-side background
tracking. No session identity, route or GPS fix in application telemetry.

Progress request:

    {"action":"progress","navigation_id":"<id>","fix":{"latitude":0,"longitude":0.005,"accuracy_meters":5},"leg_index":0,"previous_segment_index":0}

Use the explicitly selected active leg and optionally the last matched
segment index from the same leg. On a new leg omit that hint. Do not advance
a leg merely because its geometry intersects another leg. The matcher
projects onto minor great-circle arcs of the selected polyline, including
the antimeridian and poles. It returns status uncertain, off_route, on_route,
leg_complete or arrived; match (coordinates, segment index/fraction,
distance from route, leg progress fraction), remaining distance and duration,
current/next maneuver and distance to next maneuver. Uncertain/off-route
results have null match/estimates/instructions. Accuracy >50 m is uncertain;
off-route threshold is max(40 m, twice stated accuracy). A hint limits
backward/forward candidate indices (10/100 segments); ambiguous crossings
or a substantially closer nonlocal branch return uncertain. Arrival requires
proximity to the actual leg endpoint and <=25 m accuracy. Geometry progress
is a best-effort spatial projection, not road-network trace matching or
a guarantee of lane, heading, movement or arrival. Repeated fixes, time
ordering, debounce/hysteresis, permission, GPS freshness, voice playback,
camera and background lifecycle belong to the client.

Remaining distance/duration scale the current leg's provider summary by
geometric fraction and add remaining legs. Static routing estimate, not
live traffic or measured speed. Current/next maneuver indices are leg-local.
The client can display an estimated arrival time using current time plus
remaining duration; it must not present traffic-aware arrival claims.

Explicit reroute request (only after client has confirmed the next
unvisited original waypoint; never infer which via point was visited):

    {"action":"reroute","navigation_id":"<id>","fix":{"latitude":0,"longitude":0.004,"accuracy_meters":5},"leg_index":0,"next_location_index":1}

The index refers to the plan's original ordered locations; must be within
the current leg, after its origin stop and at or before its destination
stop. Keep that point and every subsequent point, including the final
destination, preserve mode/preferences/language, use current fix as origin
and request no alternatives. Successful recovery replaces the active plan;
new indices refer to the returned locations. The client should require
consistent off-route evidence and avoid retry storms; no automatic network
request is made by a progress check. A failed reroute retains the old plan.

## Limits and acceptance

All navigation actions require login and shared user/IP admission (60/240
per minute); plan start/recovery additionally 6/24 per minute plus the
existing calculate_route admission. At most 20,000 decoded points and
512,000 serialized plan bytes, one active cached plan per user. Progress is
bounded by the selected geometry, uses no provider call and never stores
fixes. No extra Valhalla endpoint or external service. Configuration
advertises navigation capability and limits, not runtime health.
MAP_NAVIGATION_NOT_FOUND means expired, unknown, replaced or graph-changed
plan; retry by calculating/selecting a current route.

Source tests cover geometric matching, uncertainty, dateline/pole, multiple
legs, recovery, owner isolation, invalid plan/cache, expiry and rate limits.
Real multi-mode Valhalla routes, long route geometry, provider revision
changes, resource and latency benchmarks under GPS request load, real
device fixes, intersections/parallel roads, missed turns, voice and
renderer behavior remain target-host/client acceptance dependencies.
True road-network trace matching, lane-level guidance, live speed limits,
traffic and transit are not provided here. Production HOLD.

## Driving correlation quality correction

Staging Nairobi diagnostics showed a default auto route of 9,589 m / 703 s
from a point adjacent to stacked motorway and surface-road edges. An explicit
10 m candidate radius at the origin yielded 989 m / 191 s, retaining normal
candidate ranking and road access checks. Use a provider-owned 10 m radius for
driving route locations (including stops and vias); walking, cycling and the
separately gated motorcycle mode retain their existing behavior. The radius is
not a hard snap cutoff, a ground-level assumption, a road exclusion, or a
shortest-distance guarantee. No public provider parameters are accepted.
Navigation start and reroute use the same translation. Route and navigation
cache namespaces advance to route-v4 and navigation-v2; old plans expire
naturally and clients must recalculate and start again. Validate both route
ends, ordinary roads, grade-separated roads, preferences, alternatives,
stopovers, vias, and navigation on the installed runtime before acceptance.
A single Nairobi fixture does not establish global route quality.

### Motorcycle correlation extension

After motorcycle activation on Kenya staging, the same origin/destination
fixture returned 9,589 m / 703 s under motorcycle costing. Applying the
same 10 m candidate radius to both endpoints returned 989 m / 191 s;
25 m and 50 m yielded no additional improvement. Reverse and Westlands
probes improved, while local, offset-origin and expressway-derived probes
were unchanged. Extend the shared point policy to driving and motorcycle,
retaining each costing model, normal candidate ranking and access checks.
Walking and cycling remain unchanged. The expressway probe is provider
behavior, not independent evidence of legal motorcycle access. Route and
navigation namespaces advance to route-v5 and navigation-v3, invalidating
previous cached routes and plans for all modes; clients must recalculate
and start again. Recheck the installed authenticated motorcycle route,
cache, navigation and advanced point analysis before acceptance. Production HOLD.
