#!/usr/bin/env bash
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"
load_basemap_manifest
require_command python3
require_command docker

SOURCE="${ROOT_DIR}/maps/downloads/${OSM_PLANET_FILENAME}"
OUT_DIR="${ROOT_DIR}/maps/basemap/${MAP_DATA_VERSION}"
DEST="${OUT_DIR}/${BASEMAP_PMTILES_FILENAME}"
assert_nonempty_file "${SOURCE}"
[[ "$(sha256_file "${SOURCE}")" == "${OSM_PLANET_SHA256,,}" ]] || fail "Planet checksum mismatch"
[[ ! -e "${DEST}" && ! -L "${DEST}" && ! -e "${DEST}.sha256" && ! -L "${DEST}.sha256" ]] || fail "Dataset version already exists"
mkdir -p "${OUT_DIR}" "${ROOT_DIR}/${PLANETILER_TMP_DIR:-maps/planetiler/tmp}"
TMP_DIR="$(mktemp -d "${OUT_DIR}/.build.XXXXXXXX")"
TMP="${TMP_DIR}/${BASEMAP_PMTILES_FILENAME}"
TMP_REL="basemap/${MAP_DATA_VERSION}/$(basename "${TMP_DIR}")/${BASEMAP_PMTILES_FILENAME}"
trap 'rm -rf "${TMP_DIR}"' EXIT
ensure_image "${PLANETILER_IMAGE}"
info "Building global OpenMapTiles-compatible PMTiles artifact; this is an offline build job"
docker_args=(--rm --user "$(id -u):$(id -g)" --security-opt no-new-privileges:true)
if [[ -n "${PLANETILER_BUILD_CPUS:-}" && "${PLANETILER_BUILD_CPUS}" != "0" ]]; then
    docker_args+=(--cpus "${PLANETILER_BUILD_CPUS}")
fi
docker run "${docker_args[@]}" \
    -e "JAVA_TOOL_OPTIONS=-Xmx${PLANETILER_JAVA_MEMORY:-64g}" \
    -v "${ROOT_DIR}/maps:/data:rw" "${PLANETILER_IMAGE}" \
    --osm-path="/data/downloads/${OSM_PLANET_FILENAME}" \
    --output="/data/${TMP_REL}" \
    --tmpdir="/data/planetiler/tmp" \
    --download --force
assert_nonempty_file "${TMP}"
python3 -B "${SCRIPT_DIR}/inspect-vector.py" "${TMP}" --global-coverage
# A dataset version is immutable: publish under a new version instead of replacing it.
sha256_file "${TMP}" > "${TMP}.sha256"
ln -T "${TMP}" "${DEST}"
ln -T "${TMP}.sha256" "${DEST}.sha256"
info "Basemap ready: ${DEST}"
