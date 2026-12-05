#!/usr/bin/env bash
# Run from the exact release's Compose project directory with the same Compose
# options/project environment used for the running deployment.
set -Eeuo pipefail
[[ $# == 2 && "$1" =~ ^[1-9][0-9]*$ && "$2" =~ ^[1-9][0-9]*$ ]] || {
    printf 'Usage: %s EXPECTED_VIDEO_WORKERS EXPECTED_CALLBACK_WORKERS\n' "$0" >&2
    exit 2
}
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
expected="$(python3 "$root/aos/services/video_contract.py")"
for service in video-api video-worker video-callback-worker; do
    wanted=1
    case "$service" in
        video-worker) wanted="$1" ;;
        video-callback-worker) wanted="$2" ;;
    esac
    ids="$(docker compose ps -q "$service")"
    [[ -n "$ids" ]] || { echo "HOLD: no running $service" >&2; exit 1; }
    mapfile -t replicas <<< "$ids"
    [[ ${#replicas[@]} == "$wanted" ]] || { echo "HOLD: unexpected $service replica count" >&2; exit 1; }
    for container in "${replicas[@]}"; do
        [[ "$(docker inspect --format '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$container")" == "true healthy" ]] || { echo "HOLD: unhealthy $service" >&2; exit 1; }
        actual="$(docker exec "$container" python -m app.contract)"
        [[ "$actual" == "$expected" ]] || { echo "HOLD: source mismatch $service" >&2; exit 1; }
        docker exec "$container" python -c 'import shutil; from pathlib import Path; from app.download_branding import FONT_PATH, LOGO_PATH; assert all(shutil.which(x) for x in ("ffmpeg", "ffprobe", "prlimit")); assert Path(FONT_PATH).is_file() and LOGO_PATH.is_file()'
        printf '%s %s: MATCH\n' "$service" "$container"
    done
done
printf 'VIDEO_COMPANION_REPLICA_ALIGNMENT=PASS\n'
