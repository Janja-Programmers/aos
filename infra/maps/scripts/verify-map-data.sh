#!/usr/bin/env bash
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"
scope=global
services=false
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --scope) [[ "$#" -ge 2 ]] || fail "Missing scope"; scope="$2"; shift ;;
        --services) services=true ;;
        *) fail "usage: verify-map-data.sh [--scope global|regional] [--services]" ;;
    esac
    shift
done
[[ "$scope" == global || "$scope" == regional ]] || fail "Invalid vector scope"
load_basemap_manifest
require_command python3
require_command sha256sum
source_file="${ROOT_DIR}/maps/downloads/${OSM_PLANET_FILENAME}"
artifact="${ROOT_DIR}/maps/basemap/${MAP_DATA_VERSION}/${BASEMAP_PMTILES_FILENAME}"
assert_nonempty_file "${source_file}"
assert_nonempty_file "${artifact}"
[[ "$(sha256_file "${source_file}")" == "${OSM_PLANET_SHA256,,}" ]] || fail "Planet checksum mismatch"
if [[ "$scope" == global ]]; then
    python3 -B "${SCRIPT_DIR}/inspect-vector.py" "${artifact}" --global-coverage
else
    python3 -B "${SCRIPT_DIR}/inspect-vector.py" "${artifact}" --metadata-only --scope regional
fi
if [[ "$services" == true ]]; then
    require_command curl
    curl --fail --silent --show-error --max-time 10 "http://127.0.0.1:${PHOTON_PORT:-2322}/status" >/dev/null
fi
info "Planet checksum and selected scope checks passed (not exhaustive tile coverage)"
