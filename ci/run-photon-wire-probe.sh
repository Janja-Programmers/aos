#!/usr/bin/env bash
# Explicitly opted-in GitHub-hosted disposable Photon/OpenSearch wire experiment.
# No production credentials, published ports, SSH, or persistent data volumes.
set -Eeuo pipefail

fail() {
	printf 'Disposable Photon probe BLOCKED: %s\n' "$1" >&2
	exit 1
}

[[ "$GITHUB_ACTIONS" == "true" && "$CI" == "true" ]] || fail "requires GitHub Actions"
[[ "$GITHUB_REF" == "refs/heads/main" ]] || fail "requires reviewed main"
[[ "$AOS_PROBE_CONFIRM" == "YES" ]] || fail "explicit opt-in missing"
[[ "$GITHUB_RUN_ID" =~ ^[0-9]{1,15}$ ]] || fail "invalid GitHub run identifier"
[[ "$GITHUB_RUN_ATTEMPT" =~ ^[0-9]{1,4}$ ]] || fail "invalid GitHub run attempt"
[[ -d "$RUNNER_TEMP" ]] || fail "missing ephemeral runner directory"
case "$(hostname)" in
	*aos-staging*|*aos-maps-prod*|*aos-prod*) fail "refusing AOS server execution" ;;
esac

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[[ "$(realpath "$ROOT")" == "$(realpath "$GITHUB_WORKSPACE")" ]] ||
	fail "this is not the runner checkout"
command -v docker >/dev/null || fail "Docker is required"
command -v python3 >/dev/null || fail "Python 3 is required"
[[ "$(sysctl -n vm.max_map_count)" -ge 262144 ]] ||
	fail "runner vm.max_map_count must be at least 262144"
docker info >/dev/null || fail "Docker engine unavailable"

# Read digest pins from canonical existing repository files, not new copies.
OPENSEARCH_IMAGE="$(python3 - "$ROOT/infra/maps/opensearch/production-inventory.json" <<'PY'
import json
import sys
with open(sys.argv[1], encoding="utf-8") as source:
    inventory = json.load(source)
assert inventory["opensearch_version"] == "3.8.0"
print(inventory["image"])
PY
)"
PYTHON_IMAGE="$(awk '$1=="FROM" && $2 ~ /^python:3\.14\.6-slim-bookworm@sha256:/ {print $2; exit}' \
	"$ROOT/infra/translation/Dockerfile")"
[[ "$OPENSEARCH_IMAGE" =~ ^opensearchproject/opensearch@sha256:[a-f0-9]{64}$ ]] ||
	fail "invalid OpenSearch image digest"
[[ "$PYTHON_IMAGE" =~ ^python:3\.14\.6-slim-bookworm@sha256:[a-f0-9]{64}$ ]] ||
	fail "invalid Python image digest"

PREFIX="aos-photon-wire-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
NETWORK="$PREFIX"
OPENSEARCH="$PREFIX-os"
RECORDER="$PREFIX-recorder"
PHOTON="$PREFIX-photon"
PHOTON_IMAGE="$PREFIX:ci"
REPORT="$RUNNER_TEMP/aos-artifacts/photon-wire"
mkdir -p "$REPORT"
[[ ! -e "$REPORT/import.jsonl" && ! -e "$REPORT/serve.jsonl" ]] ||
	fail "previous experiment artifacts exist"

cleanup() {
	local result=$?
	trap - EXIT
	set +e
	docker rm --force "$PHOTON" "$RECORDER" "$OPENSEARCH" >/dev/null 2>&1
	docker network rm "$NETWORK" >/dev/null 2>&1
	docker image rm "$PHOTON_IMAGE" >/dev/null 2>&1
	exit "$result"
}
trap cleanup EXIT

# Pull and build on the ephemeral runner, before creating the internal network.
docker pull "$OPENSEARCH_IMAGE" >/dev/null
docker pull "$PYTHON_IMAGE" >/dev/null
docker build --pull --tag "$PHOTON_IMAGE" "$ROOT/infra/maps/photon" >/dev/null
if docker network inspect "$NETWORK" >/dev/null 2>&1; then
	fail "experiment network name is already present"
fi
docker network create --driver bridge --internal --label "aos.maps.disposable=true" "$NETWORK" >/dev/null

# SECURITY PLUGIN DISABLED ONLY in this one-container, network-internal,
# ephemeral test. No public host ports or data mounts. NOT production config.
docker run --detach --name "$OPENSEARCH" \
	--network "$NETWORK" --network-alias opensearch \
	--memory 2g --cpus 2 --pids-limit 512 --ulimit nofile=65536:65536 \
	--security-opt no-new-privileges:true \
	--env "discovery.type=single-node" --env "cluster.name=photon" \
	--env "bootstrap.memory_lock=false" \
	--env "OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m" \
	--env "DISABLE_INSTALL_DEMO_CONFIG=true" --env "DISABLE_SECURITY_PLUGIN=true" \
	"$OPENSEARCH_IMAGE" >/dev/null

network_curl() {
	docker run --rm --network "$NETWORK" --entrypoint curl "$PHOTON_IMAGE" \
		--fail --silent --show-error --max-time 15 "$@"
}

ready=0
for attempt in $(seq 1 120); do
	if network_curl "http://opensearch:9200/" >/dev/null 2>&1; then
		ready=1
		break
	fi
	sleep 2
done
[[ "$ready" == "1" ]] || fail "disposable OpenSearch did not become ready"

start_recorder() {
	local phase="$1"
	docker run --detach --name "$RECORDER" \
		--network "$NETWORK" --network-alias recorder \
		--read-only --cap-drop ALL --pids-limit 80 --memory 128m \
		--security-opt no-new-privileges:true \
		--tmpfs /tmp:rw,nosuid,nodev,size=16m \
		--volume "$ROOT/ci/photon_wire_recorder.py:/ci/recorder.py:ro" \
		--env AOS_DISPOSABLE_PROBE=YES --env "AOS_PROBE_PHASE=$phase" \
		"$PYTHON_IMAGE" python -u /ci/recorder.py >/dev/null
	local active=0
	for attempt in $(seq 1 30); do
		if network_curl "http://recorder:9200/__probe_ready" >/dev/null 2>&1; then
			active=1
			break
		fi
		sleep 1
	done
	[[ "$active" == "1" ]] || fail "disposable recorder failed"
}

stop_recorder() {
	local phase="$1"
	docker stop --time 5 "$RECORDER" >/dev/null
	# The recorder only emits JSON with fixed route labels and status classes.
	docker logs "$RECORDER" >"$REPORT/$phase.jsonl" 2>/dev/null
	docker rm --force "$RECORDER" >/dev/null 2>&1
}

start_recorder import
if ! docker run --rm --interactive --network "$NETWORK" \
	--memory 1536m --pids-limit 240 --security-opt no-new-privileges:true \
	--env "PHOTON_OPENSEARCH_TRANSPORT_ADDRESSES=recorder:9200" \
	--env "PHOTON_OPENSEARCH_CLUSTER=photon" \
	--env "JAVA_OPTS=-Xms256m -Xmx768m" \
	"$PHOTON_IMAGE" import -import-file - \
	<"$ROOT/ci/fixtures/photon-wire-probe.jsonl" >/dev/null 2>&1; then
	fail "real Photon import into disposable target failed"
fi
imported=0
for attempt in $(seq 1 30); do
	if network_curl "http://opensearch:9200/photon/_count" |
		python3 -c 'import json,sys; assert json.load(sys.stdin)["count"] >= 1'; then
		imported=1
		break
	fi
	sleep 1
done
[[ "$imported" == "1" ]] || fail "disposable Photon index has no visible imported documents"
stop_recorder import

start_recorder serve
docker run --detach --name "$PHOTON" \
	--network "$NETWORK" --network-alias photon \
	--read-only --cap-drop ALL --pids-limit 250 --memory 1536m \
	--security-opt no-new-privileges:true \
	--tmpfs /tmp:rw,nosuid,nodev,size=128m,mode=1777 \
	--env "PHOTON_LISTEN_IP=0.0.0.0" \
	--env "PHOTON_OPENSEARCH_TRANSPORT_ADDRESSES=recorder:9200" \
	--env "PHOTON_OPENSEARCH_CLUSTER=photon" \
	--env "PHOTON_METRICS_ENABLED=true" \
	--env "JAVA_OPTS=-Xms256m -Xmx768m" \
	"$PHOTON_IMAGE" serve >/dev/null

ready=0
for attempt in $(seq 1 90); do
	if network_curl "http://photon:2322/status" >/dev/null 2>&1; then
		ready=1
		break
	fi
	sleep 2
done
[[ "$ready" == "1" ]] || fail "real Photon serving process did not start"

for path in \
	"/api?q=AOS%20Fixture%20Town" \
	"/reverse?lon=0&lat=0" \
	"/structured?city=AOS%20Fixture%20Town" \
	"/metrics"; do
	network_curl "http://photon:2322$path" >/dev/null ||
		fail "real Photon endpoint request failed"
done

# Explicitly test recorder denials, not OpenSearch Security-plugin RBAC.
for request in "DELETE /photon" "POST /_bulk" "GET /_plugins/_security/api/roles"; do
	read -r method path <<< "$request"
	status="$(docker run --rm --network "$NETWORK" --entrypoint curl "$PHOTON_IMAGE" \
		--silent --show-error --output /dev/null --write-out '%{http_code}' \
		--max-time 15 --request "$method" "http://recorder:9200$path")"
	[[ "$status" == "403" ]] || fail "disposable recorder allowed a forbidden operation"
done
network_curl "http://opensearch:9200/photon/_count" |
	python3 -c 'import json,sys; assert json.load(sys.stdin)["count"] >= 1'
stop_recorder serve

python3 - "$REPORT" <<'PY'
import collections
import json
import pathlib
import sys

folder = pathlib.Path(sys.argv[1])
summary = {}
for phase in ("import", "serve"):
    events = []
    for line in (folder / f"{phase}.jsonl").read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        assert set(item) == {"phase", "method", "route", "status_class", "forwarded"}
        assert item["phase"] == phase
        assert item["status_class"] in {"2xx", "3xx", "4xx", "5xx"}
        assert "?" not in item["route"] and "%" not in item["route"]
        events.append(item)
    assert events, f"no {phase} operation evidence"
    summary[phase] = dict(sorted(collections.Counter(
        f'{event["method"]} {event["route"]} {event["status_class"]}' for event in events
    ).items()))
assert any(key.startswith("DELETE /photon 4xx") for key in summary["serve"])
assert any("_mapping" in key for key in summary["serve"])
assert any("_search" in key for key in summary["serve"])
(folder / "summary.json").write_text(
    json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
)
print("DISPOSABLE Photon/OpenSearch HTTP wire probe PASS (not TLS/RBAC proof)")
PY
