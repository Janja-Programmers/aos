# Standard map and global cartography — Phase 1

Schema V7 remains unchanged. Cartography revision 2 adds a style metadata marker;
unmarked revision 1 styles are regenerated with the frozen revision 1 generator for
rollback. Existing sprite assets and their immutable hashes are unchanged.
Changes apply to light/dark default and navigation profiles. The inherited
terrain/hybrid base cartography is generated consistently, but no new imagery,
terrain or 3D availability is claimed.

## Global data gate

On the intended dataset-build host, use the existing digest-pinned Planetiler
manifest and verified OSM planet source. Build under a new dataset version,
then run:

    python3 -B infra/maps/scripts/inspect-vector.py /path/world.pmtiles --global-coverage

The gate decodes 24 fixed XYZ samples at z6, z10 and z14 across six inhabited
continents (three African anchors). It requires named overview places,
classified roads at regional and urban zoom, and urban building polygons,
named/classified POI evidence and road name/reference evidence. Identical
decoded urban tiles across anchors are rejected. Reports include per-tile
observed fields, geometry-type counts, class counts and hashes. This is sampled
attribute evidence, not exhaustive geographic coverage, geometry command
validation, road topology, actual glyph availability or renderer acceptance.

The world build, global verify command and release publisher require the
gate; regional staging retains its explicit regional policy. Save the build
and publish JSON evidence with the exact archive SHA-256 and release ID. Do
not activate a release merely because source tests or these samples pass.
Offline style generation remains usable for metadata-only fixtures. Publisher
fixture tests mock the admission check only where their scope is unrelated;
Phase 1 tests exercise actual decoded synthetic tiles and pointer rollback.
Review both palettes in actual MapLibre renderers once frontend work resumes.
Real OSM input, build capacity, licensed glyphs (including local scripts),
actual archive sample results and public origin/range/rollback rehearsal
remain target-host dependencies. Production HOLD.
