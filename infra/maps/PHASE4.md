# Phase 4 — Advanced geographic search

The existing provider-neutral Maps API exposes advanced geographic search
through its two existing GET methods. No additional endpoint, permission,
public provider or database is introduced. Photon 1.2.0 remains primary;
Nominatim is the existing explicitly enabled fallback. Result items and
the `items/count/cached` envelope remain unchanged.

## Request contract

Both `search_places` and `autocomplete_places` accept the following:

- `q`: normalized free text, 2–160 characters, or decimal WGS84 coordinate pair.
- `address`: alternative JSON object with text fields `house_number`, `street`,
  `locality`, `region`, `postcode`, `country`; use instead of q. House number
  requires street. Each component is limited to 100 characters; the canonical
  combined address is limited to 160. Photon uses /structured when possible
  and free-form search for a country name; Nominatim maps structured fields
  to its own search parameters. Structured matches are ranked, not guaranteed.
- `category`: optional canonical place category filter. Ten discovery
  categories support omitting q/address if a bounded area is supplied.
- `viewport`: JSON object containing west, south, east, north (WGS84).
  Each span must be positive and at most 30 degrees. West greater than east
  crosses the antimeridian.
- `radius_meters`: integer 100–50,000, with both latitude and longitude.
  Use instead of viewport, not both. Final distance is great-circle distance.
- `latitude` and `longitude` without radius remain a soft bias; a viewport
  without bias uses its center for ranking. `country_code`, `language` and
  existing result limit semantics are retained.

Examples (decoded query dictionaries):

    {"q":"Central Market","category":"shopping","country_code":"KE"}
    {"address":{"house_number":"12","street":"Main Road","locality":"Mombasa"}}
    {"category":"food","latitude":-4.05,"longitude":39.67,"radius_meters":3000}
    {"q":"station","viewport":{"west":179,"south":-1,"east":-179,"north":1}}

Clients serialize address and viewport objects as JSON query parameters.
Coordinate queries are local and cannot combine with country, category or
geographic restrictions. Malformed/unknown fields fail validation.

## Retrieval and ranking

Category discovery is a bounded search using Photon native include filters
on principal OSM categories. Native categories have been supported since
Photon 1.0.0. Actual index category coverage must be verified on the pinned
1.2.0 deployment. Nominatim fallback uses a representative category term
and bounded viewbox; it is not an exhaustive category inventory. Text plus
category uses normalized result filtering. Neither mode guarantees all
nearby places or the nearest unreturned candidate.

Non-wrapping provider boxes are generated from the viewport or a radius
envelope; dateline crossing splits into at most two calls per provider,
under the original shared geocoding deadline. Photon bbox uses west/south/
east/north, Nominatim bounded viewbox west/north/east/south. Strict country,
category, point-in-viewport and great-circle radius checks also apply locally
and to cached hits. Ranking prioritizes exact names, token prefixes, complete
name tokens, address tokens and structured address component matches; distance
is bounded for free-text relevance and primary for category-only discovery
among returned candidates. Latin accent folding affects comparison only;
non-Latin scripts and original display text are retained. Stable OSM object
identity deduplicates split queries; distinct stable objects remain distinct.

The cache namespace changes only for search/autocomplete. Canonical validated
filters are part of the hashed cache key; no raw queries or coordinates are
added to logs. Existing provider response limits, session closure, deadlines,
fallback cache policy and IP rate limits remain. Constrained requests ask
for at most 40 candidates per provider call (providers may cap further);
public limits remain 8 autocomplete and 20 search. Configuration advertises
the supported filters without asserting health or actual coverage.

## Target-host acceptance

Exercise the pinned private Photon and optional Nominatim instances using
real multi-country places, address components, multilingual names and
accents, category discovery, missing records, country/viewport/radius
boundaries, dateline queries, cache isolation, timeouts and fallback.
Measure relevance and latency with a reviewed corpus of expected candidates;
validate actual index categories and source freshness. Do not collect
user queries, coordinates or addresses in evidence logs. Search remains
dependent on OSM/import coverage, not Google business profiles, live
opening hours, reviews, photos or comprehensive commercial directories.
No server or frontend deployment, Phase 5 or production activation.
