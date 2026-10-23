#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${AOS_BACKUP_ENV_FILE:-/etc/aos/backup.env}"

[[ -f "$ENV_FILE" ]] || { echo "Missing backup configuration: $ENV_FILE" >&2; exit 1; }
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

: "${AOS_REPO_ROOT:?AOS_REPO_ROOT is required}"
: "${FRAPPE_BENCH_ROOT:?FRAPPE_BENCH_ROOT is required}"
: "${FRAPPE_SITE:?FRAPPE_SITE is required}"
: "${BACKUP_ROOT:?BACKUP_ROOT is required}"

BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
DOCKER_COMPOSE_COMMAND="${DOCKER_COMPOSE_COMMAND:-docker compose}"
QUIESCE_DOCKER_VOLUMES="${QUIESCE_DOCKER_VOLUMES:-true}"
INCLUDE_MINIO_DATA="${INCLUDE_MINIO_DATA:-true}"
INCLUDE_QDRANT_DATA="${INCLUDE_QDRANT_DATA:-true}"
INCLUDE_NOMINATIM_DATA="${INCLUDE_NOMINATIM_DATA:-false}"
INCLUDE_MAP_ARTIFACTS="${INCLUDE_MAP_ARTIFACTS:-true}"
INCLUDE_CONFIGURATION="${INCLUDE_CONFIGURATION:-true}"
REMOTE_COPY_COMMAND="${REMOTE_COPY_COMMAND:-}"
AOS_ENVIRONMENT="${AOS_ENVIRONMENT:-development}"
BACKUP_ENCRYPTION_METHOD="${BACKUP_ENCRYPTION_METHOD:-none}"
BACKUP_ENCRYPTION_REQUIRED="${BACKUP_ENCRYPTION_REQUIRED:-false}"
ENCRYPTED_BACKUP_ROOT="${ENCRYPTED_BACKUP_ROOT:-${BACKUP_ROOT}/encrypted}"
BACKUP_LOCAL_RETENTION_MODE="${BACKUP_LOCAL_RETENTION_MODE:-}"
PLAINTEXT_WORK_ROOT="${PLAINTEXT_WORK_ROOT:-${BACKUP_ROOT}/.plaintext-work}"

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
PRODUCTION_MODE="false"
[[ "${AOS_ENVIRONMENT,,}" == "production" ]] && PRODUCTION_MODE="true"
if [[ -z "$BACKUP_LOCAL_RETENTION_MODE" ]]; then
  [[ "$PRODUCTION_MODE" == "true" ]] && BACKUP_LOCAL_RETENTION_MODE="encrypted-artifact" || BACKUP_LOCAL_RETENTION_MODE="plaintext-development"
fi
case "${BACKUP_LOCAL_RETENTION_MODE,,}" in
  encrypted-artifact)
    [[ "${BACKUP_ENCRYPTION_METHOD,,}" == "age" ]] || { echo "Encrypted local retention requires BACKUP_ENCRYPTION_METHOD=age." >&2; exit 1; }
    install -d -m 700 "$PLAINTEXT_WORK_ROOT"
    BACKUP_DIR="${PLAINTEXT_WORK_ROOT}/${TIMESTAMP}"
    ;;
  plaintext-development)
    [[ "$PRODUCTION_MODE" != "true" ]] || { echo "Production may not retain plaintext backup sets." >&2; exit 1; }
    BACKUP_DIR="${BACKUP_ROOT}/${TIMESTAMP}"
    ;;
  *) echo "Unsupported BACKUP_LOCAL_RETENTION_MODE. Use encrypted-artifact or plaintext-development." >&2; exit 1 ;;
esac
WORK_DIR="${BACKUP_DIR}/.work"
RECOVERY_SERVICES=()

log() { printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*"; }
is_true() { [[ "${1,,}" == "true" || "$1" == "1" || "${1,,}" == "yes" ]]; }
require_cmd() { command -v "$1" >/dev/null 2>&1 || { echo "Missing command: $1" >&2; exit 1; }; }

compose() {
  (cd "$AOS_REPO_ROOT" && bash -lc "$DOCKER_COMPOSE_COMMAND $*")
}

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM 2>/dev/null || true
  if ((${#RECOVERY_SERVICES[@]})); then
    local service id
    for service in "${RECOVERY_SERVICES[@]}"; do
      log "Restoring originally running service: $service"
      if ! compose start "$service" >/dev/null; then
        echo "ERROR: Failed to restart $service after backup." >&2
        exit_code=1
      fi
      id="$(compose ps -q "$service")" || id=""
      if [[ -z "$id" ]] || [[ "$(docker inspect --format '{{.State.Running}}' "$id" 2>/dev/null)" != "true" ]]; then
        echo "ERROR: Service $service is not running after recovery." >&2
        exit_code=1
      fi
    done
  fi
  rm -rf "$WORK_DIR"
  if [[ "${BACKUP_LOCAL_RETENTION_MODE,,}" == "encrypted-artifact" || $exit_code -ne 0 ]]; then
    if [[ -d "$BACKUP_DIR" ]]; then
      log "Removing temporary plaintext backup workspace"
      chmod -R u+rwX,go-rwx "$BACKUP_DIR" 2>/dev/null || true
      rm -rf -- "$BACKUP_DIR"
    fi
    rmdir "$PLAINTEXT_WORK_ROOT" 2>/dev/null || true
  fi
  exit "$exit_code"
}
trap cleanup EXIT INT TERM

require_cmd bench
require_cmd docker
require_cmd tar
require_cmd sha256sum
require_cmd find
require_cmd rsync
require_cmd python3

# Production encryption configuration is validated before any sensitive backup
# material is created. The validator never prints recipients or identities.
"$SCRIPT_DIR/backup_crypto.py" validate

mkdir -p "$BACKUP_DIR" "$WORK_DIR" "$BACKUP_DIR/frappe" "$BACKUP_DIR/docker" "$BACKUP_DIR/config" "$BACKUP_DIR/maps"

# The pinned Frappe CLI supports --backup-path. Write native archives directly
# into the restricted, per-run workspace rather than the site's persistent
# private/backups folder; never sweep arbitrary recently modified backups.
log "Creating native Frappe backup for $FRAPPE_SITE in restricted workspace"
(
  cd "$FRAPPE_BENCH_ROOT"
  bench --site "$FRAPPE_SITE" backup --with-files --compress \
    --backup-path "$BACKUP_DIR/frappe"
)

compgen -G "$BACKUP_DIR/frappe/*" >/dev/null || {
  echo "No fresh Frappe backup files were found." >&2
  exit 1
}

mapfile -d '' -t discovered < <("$SCRIPT_DIR/backup_artifacts.py" discover "$BACKUP_DIR/frappe" --format null)
((${#discovered[@]} == 6)) || { echo "Unexpected backup artifact discovery output." >&2; exit 1; }
DATABASE_BACKUP_PRESENT=true
PUBLIC_FILES_BACKUP_PRESENT=$([[ -n "${discovered[3]}" ]] && echo true || echo false)
PRIVATE_FILES_BACKUP_PRESENT=$([[ -n "${discovered[5]}" ]] && echo true || echo false)
if [[ "$PRODUCTION_MODE" == "true" ]]; then
  [[ "$PUBLIC_FILES_BACKUP_PRESENT" == "true" ]] || { echo "Production backup is missing the public-files archive." >&2; exit 1; }
  [[ "$PRIVATE_FILES_BACKUP_PRESENT" == "true" ]] || { echo "Production backup is missing the private-files archive." >&2; exit 1; }
fi

archive_volume() {
  local volume="$1"
  local output="$2"
  log "Archiving Docker volume $volume"
  docker volume inspect "$volume" >/dev/null
  docker run --rm \
    --read-only \
    --security-opt no-new-privileges:true \
    -v "${volume}:/source:ro" \
    -v "${BACKUP_DIR}/docker:/backup:rw" \
    alpine:3.21 \
    sh -c "cd /source && tar -czf /backup/${output} ."
}

if is_true "$QUIESCE_DOCKER_VOLUMES"; then
  services=()
  is_true "$INCLUDE_QDRANT_DATA" && services+=(qdrant)
  is_true "$INCLUDE_MINIO_DATA" && services+=(minio)
  is_true "$INCLUDE_NOMINATIM_DATA" && services+=(nominatim)
  if ((${#services[@]})); then
    # Register recovery obligations before any stop; failures can be partial.
    for service in "${services[@]}"; do
      id="$(compose ps -q "$service")"
      [[ -n "$id" ]] || { echo "Missing service container: $service" >&2; exit 1; }
      running="$(docker inspect --format '{{.State.Running}}' "$id")"
      case "$running" in
        true) RECOVERY_SERVICES+=("$service") ;;
        false) ;;
        *) echo "Unobservable service state: $service" >&2; exit 1 ;;
      esac
    done
    log "Quiescing Docker services: ${services[*]}"
    compose stop "${services[*]}"
  fi
fi

is_true "$INCLUDE_QDRANT_DATA" && archive_volume aos_qdrant_data qdrant_data.tar.gz
is_true "$INCLUDE_MINIO_DATA" && archive_volume aos_minio_data minio_data.tar.gz
is_true "$INCLUDE_NOMINATIM_DATA" && archive_volume aos_nominatim_data nominatim_data.tar.gz

if is_true "$INCLUDE_MAP_ARTIFACTS"; then
  log "Archiving generated map artifacts"
  for path in maps/tiles maps/valhalla maps/kenya; do
    if [[ -e "$AOS_REPO_ROOT/$path" ]]; then
      tar -C "$AOS_REPO_ROOT" -czf "$BACKUP_DIR/maps/$(basename "$path").tar.gz" "$path"
    fi
  done
  [[ -f "$AOS_REPO_ROOT/infra/maps/manifest.env" ]] && cp -a "$AOS_REPO_ROOT/infra/maps/manifest.env" "$BACKUP_DIR/maps/"
fi

if is_true "$INCLUDE_CONFIGURATION"; then
  log "Copying production configuration"
  [[ -f "$AOS_REPO_ROOT/.env" ]] && cp -a "$AOS_REPO_ROOT/.env" "$BACKUP_DIR/config/aos.env"
  [[ -f "$ENV_FILE" ]] && cp -a "$ENV_FILE" "$BACKUP_DIR/config/backup.env"
  [[ -f "$FRAPPE_BENCH_ROOT/sites/common_site_config.json" ]] && cp -a "$FRAPPE_BENCH_ROOT/sites/common_site_config.json" "$BACKUP_DIR/config/"
  [[ -f "$FRAPPE_BENCH_ROOT/sites/$FRAPPE_SITE/site_config.json" ]] && cp -a "$FRAPPE_BENCH_ROOT/sites/$FRAPPE_SITE/site_config.json" "$BACKUP_DIR/config/"
  rsync -a "$AOS_REPO_ROOT/infra/nginx/" "$BACKUP_DIR/config/nginx/" 2>/dev/null || true
  rsync -a "$AOS_REPO_ROOT/infra/livekit/" "$BACKUP_DIR/config/livekit/" 2>/dev/null || true
fi

cat > "$BACKUP_DIR/metadata.env" <<META
BACKUP_VERSION=1
CREATED_AT_UTC=$TIMESTAMP
HOSTNAME=$(hostname -f 2>/dev/null || hostname)
FRAPPE_SITE=$FRAPPE_SITE
AOS_GIT_COMMIT=$(git -C "$AOS_REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)
AOS_GIT_BRANCH=$(git -C "$AOS_REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)
BACKUP_ENCRYPTION_METHOD=$BACKUP_ENCRYPTION_METHOD
BACKUP_ENCRYPTION_REQUIRED=$BACKUP_ENCRYPTION_REQUIRED
INCLUDE_MINIO_DATA=$INCLUDE_MINIO_DATA
INCLUDE_QDRANT_DATA=$INCLUDE_QDRANT_DATA
INCLUDE_NOMINATIM_DATA=$INCLUDE_NOMINATIM_DATA
INCLUDE_MAP_ARTIFACTS=$INCLUDE_MAP_ARTIFACTS
META

log "Generating checksums"
(
  cd "$BACKUP_DIR"
  find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS
)

"$SCRIPT_DIR/verify-backup.sh" "$BACKUP_DIR"
date -u +%FT%TZ > "$BACKUP_DIR/VERIFIED_AT_UTC"

ENCRYPTED_BACKUP_ARTIFACT=""
if [[ "${BACKUP_ENCRYPTION_METHOD,,}" == "age" ]]; then
  install -d -m 700 "$ENCRYPTED_BACKUP_ROOT"
  ENCRYPTED_BACKUP_ARTIFACT="${ENCRYPTED_BACKUP_ROOT}/${TIMESTAMP}.tar.gz.age"
  log "Encrypting verified backup with age for local encrypted retention"
  "$SCRIPT_DIR/backup_crypto.py" encrypt --backup-dir "$BACKUP_DIR" --output "$ENCRYPTED_BACKUP_ARTIFACT"
  "$SCRIPT_DIR/backup_crypto.py" verify --input "$ENCRYPTED_BACKUP_ARTIFACT" >/dev/null
  encrypted_metadata="${ENCRYPTED_BACKUP_ARTIFACT}.metadata.env"
  metadata_tmp="${encrypted_metadata}.tmp.$$"
  cp -- "$encrypted_metadata" "$metadata_tmp"
  cat >> "$metadata_tmp" <<META
CREATED_AT_UTC=$TIMESTAMP
BACKUP_GIT_COMMIT=$(git -C "$AOS_REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)
DATABASE_BACKUP_PRESENT=$DATABASE_BACKUP_PRESENT
PUBLIC_FILES_BACKUP_PRESENT=$PUBLIC_FILES_BACKUP_PRESENT
PRIVATE_FILES_BACKUP_PRESENT=$PRIVATE_FILES_BACKUP_PRESENT
PLAINTEXT_LOCAL_RETAINED=false
LOCAL_RETENTION_MODE=encrypted-artifact
ENCRYPTED_ARTIFACT_VERIFIED=true
INCLUDE_MINIO_DATA=$INCLUDE_MINIO_DATA
MINIO_ARCHIVE_PRESENT=$INCLUDE_MINIO_DATA
INCLUDE_CONFIGURATION=$INCLUDE_CONFIGURATION
CONFIGURATION_SNAPSHOT_PRESENT=$INCLUDE_CONFIGURATION
META
  chmod 600 "$metadata_tmp"
  mv -f -- "$metadata_tmp" "$encrypted_metadata"
elif [[ "${BACKUP_LOCAL_RETENTION_MODE,,}" == "encrypted-artifact" ]]; then
  echo "Encrypted local retention could not produce an encrypted artifact." >&2
  exit 1
fi

OFFSITE_BACKUP_MODE="${OFFSITE_BACKUP_MODE:-}"
OFFSITE_BACKUP_ENABLED="${OFFSITE_BACKUP_ENABLED:-false}"
if [[ -n "$REMOTE_COPY_COMMAND" || -n "$OFFSITE_BACKUP_MODE" || "${OFFSITE_BACKUP_ENABLED,,}" =~ ^(1|true|yes|on)$ ]]; then
  log "Copying backup to offsite storage"
  "$SCRIPT_DIR/offsite-copy.sh" "$ENCRYPTED_BACKUP_ARTIFACT"
fi

log "Applying retention policy: ${BACKUP_RETENTION_DAYS} days"
# Plaintext timestamp sets are development-only. Production workspaces are
# deleted by the EXIT trap immediately after verified encryption/offsite copy.
if [[ "${BACKUP_LOCAL_RETENTION_MODE,,}" == "plaintext-development" ]]; then
  find "$BACKUP_ROOT" -regextype posix-extended -mindepth 1 -maxdepth 1 \
    -type d -regex '.*/[0-9]{8}T[0-9]{6}Z' -mtime "+$BACKUP_RETENTION_DAYS" \
    -print -exec rm -rf -- {} +
fi
# Encrypted artifacts and their integrity metadata have an independent,
# explicit retention pass.
if [[ -d "$ENCRYPTED_BACKUP_ROOT" ]]; then
  find "$ENCRYPTED_BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type f \
    \( -name '*.tar.gz.age' -o -name '*.tar.gz.age.sha256' -o -name '*.tar.gz.age.metadata.env' \) \
    -mtime "+$BACKUP_RETENTION_DAYS" -print -delete
fi

if [[ "${BACKUP_LOCAL_RETENTION_MODE,,}" == "encrypted-artifact" ]]; then
  log "Backup completed with encrypted-only local retention: $ENCRYPTED_BACKUP_ARTIFACT"
else
  log "Development backup completed: $BACKUP_DIR"
fi
cleanup
