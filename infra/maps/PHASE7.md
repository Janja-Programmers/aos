# Phase 7 — AOS feature integrations

## Ownership

Maps remains a provider-neutral geographic service. Sellers own public
storefront coordinates, optimistic location versions, visibility and map
point projections. Ads own marketplace eligibility, pricing and discovery.
Chat owns private messages, location consent, membership, visibility,
locking, live updates and retention. No new persistence, endpoint, provider,
frontend or deployment is introduced.

Shared `aos/services/maps/spatial.py` centralizes great-circle distances,
a conservative spherical-cap radius prefilter and fixed SQL distance
expressions. The prefilter includes the complete circle at high latitudes
and when crossing the antimeridian; a polar cap uses full longitude.
The final exact spherical distance, not the bounding box, controls
nearby inclusion. SQL Haversine inputs are parameterized and clamped
against floating-point domain errors. The Earth model is a 6371 km sphere,
not an ellipsoidal or road-network distance.

## Seller/storefront discovery

Existing `list_sellers` radius filters and stable keyset pagination
remain Seller-owned. Nearby discovery uses the shared spatial math and
only valid published coordinate/country records. `list_seller_map_points`
continues bounded viewport pins/clusters; its truncated flag now reports
both raw input cap and discarded output clusters. No implication that
the capped viewport represents every seller or that cluster counts
include omitted rows. Public Seller status, enabled account, active
profile and viewer-specific blocks remain enforced. Seller location
writes still require the existing seller authorization/version checks.

## Nearby marketplace listings

Extend existing GET `aos.api.v1.ads.list_ads` with paired WGS84
latitude/longitude and optional radius_km (default 10, range 0.1–100).
Example decoded query:

    {"latitude":-4.05,"longitude":39.67,"radius_km":5,"q":"phone","limit":20}

Nearest sort is inferred when no sort is provided; another sort or cursor
with nearby mode is rejected. Existing non-nearby listing semantics are
unchanged. Nearby mode uses existing bounded offset pagination (maximum
50 results, offset 5000); it is not a consistent snapshot of a changing
marketplace. The authoritative Ad SQL joins the current published Seller
location, enforces a valid opaque public seller ID and country/coordinates,
then applies the exact radius before pagination. Existing Ad active and
unexpired state, seller/account visibility, viewer block rules, seller,
category, attributes, price and other ordinary filters continue to apply.

Nearby text searches use escaped title matching in the same SQL query
instead of the bounded global search candidate list (which can omit local
matches). This is not semantic or exhaustive relevance search. Distance
is primary sort, then creation and public Ad ID for deterministic ties.
Country/location still provide the usual market/currency context rather
than a second radius. The response adds nearby metadata (radius, basis,
method and sort) including when empty; each item adds seller_location
with seller_id, integer distance_meters, basis seller_public_location.
No viewer coordinate echo or additional seller coordinates. The distance
is to a published storefront, not necessarily the listed item's physical
position, shipping origin, inventory or travel time. Use Seller location
read when the user requests directions. Retain existing 600/minute Ads
IP limit plus dedicated 60/minute nearby admission. No new index/migration;
the existing Seller location index remains available. Query plans and
latency with realistic volumes require target-host verification.

## Authorized navigation destination

`get_seller_location` returns nullable route_destination from the
existing authorized exact public/owner location projection.
`get_shared_location` checks login, current Chat visibility, lock,
membership, block rules, clear/hide/delete and live-share state before
returning a nullable destination. Static visible shares are eligible.
Active live shares require a position timestamp within the previous
120 seconds; missing, future, stale or terminal shares cannot supply
a destination. A valid zero coordinate is not confused with a redaction
marker because share status controls eligibility. Returned destination:

    {"latitude":-4.05,"longitude":39.67,"kind":"stop"}

The client explicitly reads and authorizes the location, adds its own
authorized origin, calls coordinate-only calculate_route and selects a
route before navigate_route start. Maps does not resolve message,
conversation, seller or ad IDs. Refresh the feature-owned read before
route start or destination update. Stop offering live navigation
updates once a share is unavailable. No implicit routing, auto-follow,
continuous tracking, new Chat persistence, provider reference cache or
broadcast of precise coordinates. Existing route cache and selected
navigation plan may retain the user-requested coordinate route until
expiry; revocation prevents future authorized reads but cannot retract
coordinates already disclosed to a recipient or guarantee deletion of
a route already calculated. Clients must respect that limitation and
discard revoked/stale live targets; normal coordinate route requests do
not carry a Chat authorization token.

## Acceptance

Source regression coverage includes spherical radius bounds, dateline
and high latitude, SQL parameterization, actual MariaDB proximity
ordering and block/removal filtering, cluster truncation, coordinate-only
route compatibility and Chat stale/terminal authorization behavior.
Existing Seller optimistic concurrency and Chat lifecycle tests remain.

During Phase 8, run authenticated real-device Seller/Ads/Chat flows,
including no location, suspended/blocked accounts, hidden/locked/deleted
messages, membership change, expiry, stale GPS, permission denial,
renderer reload, route failure and explicit consent. Confirm the SQL
query plan, indexes, latency, rate admission, ingress query redaction
and access logs with synthetic requests only. The new nearby query is GET
like the existing public listing and seller search; ensure exact query
coordinates are excluded from proxy/access logs. Ads list error logging
uses a bounded exception class rather than raw traceback. No device,
server, frontend or production changes performed in this phase.

Production HOLD. Phase 8 awaits approval.
