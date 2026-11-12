#!/usr/bin/env bash
# Opt-in GitHub-hosted real Photon -> authenticated gateway -> OpenSearch 3.8 experiment.
# No AOS servers, published ports, SSH, image publication, or persistent volumes.
set -Eeuo pipefail

fail() {
	printf 'Disposable OpenSearch Security probe BLOCKED: %s\n' "$1" >&2
	exit 1
}

[[ "$GITHUB_ACTIONS" == "true" && "$CI" == "true" ]] || fail "requires Actions"
[[ "$GITHUB_REF" == "refs/heads/main" ]] || fail "requires reviewed main"
[[ "$AOS_PHOTON_AUTH_GATEWAY_CONFIRM" == "YES" ]] || fail "explicit opt-in missing"
[[ "$GITHUB_RUN_ID" =~ ^[0-9]{1,15}$ ]] || fail "invalid run ID"
[[ "$GITHUB_RUN_ATTEMPT" =~ ^[0-9]{1,4}$ ]] || fail "invalid attempt"
[[ -d "$RUNNER_TEMP" ]] || fail "missing ephemeral runner directory"
case "$(hostname)" in
	*aos-staging*|*aos-maps-prod*|*aos-prod*) fail "refusing AOS host" ;;
esac

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[[ "$(realpath "$ROOT")" == "$(realpath "$GITHUB_WORKSPACE")" ]] ||
	fail "requires canonical runner checkout"
command -v docker >/dev/null || fail "Docker is required"
command -v openssl >/dev/null || fail "OpenSSL is required"
command -v python3 >/dev/null || fail "Python 3 is required"
docker info >/dev/null || fail "Docker unavailable"
[[ "$(sysctl -n vm.max_map_count)" -ge 262144 ]] ||
	fail "ephemeral runner vm.max_map_count insufficient"

# Use existing canonical image digests only.
OPENSEARCH_IMAGE="$(python3 - "$ROOT/infra/maps/opensearch/production-inventory.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    data = json.load(source)
assert data["opensearch_version"] == "3.8.0"
print(data["image"])
PY
)"
PYTHON_IMAGE="$(awk '$1=="FROM" && $2 ~ /^python:3\.14\.6-slim-bookworm@sha256:/ {print $2; exit}' \
	"$ROOT/infra/translation/Dockerfile")"
[[ "$OPENSEARCH_IMAGE" =~ ^opensearchproject/opensearch@sha256:[a-f0-9]{64}$ ]] ||
	fail "unapproved OpenSearch image"
[[ "$PYTHON_IMAGE" =~ ^python:3\.14\.6-slim-bookworm@sha256:[a-f0-9]{64}$ ]] ||
	fail "unapproved Python image"

PREFIX="aos-photon-auth-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
FRONT="$PREFIX-front"
BACK="$PREFIX-back"
OPENSEARCH="$PREFIX-os"
GATEWAY="$PREFIX-gateway"
PHOTON="$PREFIX-photon"
PHOTON_IMAGE="$PREFIX:ci"
ACTIVE_PHASE=""
REPORT="$RUNNER_TEMP/aos-artifacts/photon-authenticated"
mkdir -p "$REPORT"
[[ ! -e "$REPORT/import.jsonl" && ! -e "$REPORT/serve.jsonl" ]] ||
	fail "prior probe report exists"
TEMP_ROOT="$(mktemp -d "$RUNNER_TEMP/aos-authz-material.XXXXXXXX")"
MATERIAL="$TEMP_ROOT/authz-material"

cleanup() {
	local result=$?
	trap - EXIT
	set +e
	if [[ -n "$ACTIVE_PHASE" ]]; then
		docker logs "$GATEWAY" >"$REPORT/$ACTIVE_PHASE.jsonl" 2>/dev/null || true
	fi
	docker rm --force "$PHOTON" "$GATEWAY" "$OPENSEARCH" >/dev/null 2>&1
	docker network rm "$FRONT" "$BACK" >/dev/null 2>&1
	docker image rm "$PHOTON_IMAGE" >/dev/null 2>&1
	rm -rf -- "$TEMP_ROOT"
	exit "$result"
}
trap cleanup EXIT

# No containers can communicate outside the internal Docker network.
docker pull "$OPENSEARCH_IMAGE" >/dev/null
docker pull "$PYTHON_IMAGE" >/dev/null
docker build --pull --tag "$PHOTON_IMAGE" "$ROOT/infra/maps/photon" >/dev/null
password() {
	python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
}
READER_PASSWORD="$(password)"
IMPORT_PASSWORD="$(password)"
[[ "$READER_PASSWORD" != "$IMPORT_PASSWORD" ]] || fail "distinct passwords required"

# Generate bcrypt with OpenSearch's own hash tool. Never print credentials.
password_hash() {
	local output
	output="$(docker run --rm --entrypoint /bin/bash \
		--env "AOS_SYNTHETIC_PASSWORD=$1" "$OPENSEARCH_IMAGE" \
		-c '/usr/share/opensearch/plugins/opensearch-security/tools/hash.sh -p "$AOS_SYNTHETIC_PASSWORD"' \
		2>/dev/null)" || fail "disposable password hashing failed"
	printf '%s\n' "$output" | grep -E '^\$2[aby]\$[0-9]{2}\$[./A-Za-z0-9]{53}$' | tail -n 1
}
READER_HASH="$(password_hash "$READER_PASSWORD")"
IMPORT_HASH="$(password_hash "$IMPORT_PASSWORD")"
[[ -n "$READER_HASH" && -n "$IMPORT_HASH" && "$READER_HASH" != "$IMPORT_HASH" ]] ||
	fail "hash generation failed"

# The only added permission is the audited, index-scoped importer action.
# This flag affects this disposable gateway's temporary bootstrap roles only.
AOS_SECURITY_PROBE=YES AOS_PHOTON_AUTH_IMPORT_GET_TRIAL=YES \
	AOS_PHOTON_AUTH_GATEWAY_CONFIRM=YES AOS_PROBE_READER_HASH="$READER_HASH" \
	AOS_PROBE_IMPORT_HASH="$IMPORT_HASH" \
	python3 "$ROOT/ci/prepare_opensearch_security_probe.py" "$MATERIAL" >/dev/null
unset READER_HASH IMPORT_HASH

# Admin credentials are mounted only on the separate securityadmin helper.
sudo chown 1000:1000 "$MATERIAL/node/node-key.pem" \
	"$MATERIAL/bootstrap/admin-key.pem" "$MATERIAL/bootstrap/internal_users.yml"
sudo chmod 0600 "$MATERIAL/node/node-key.pem" \
	"$MATERIAL/bootstrap/admin-key.pem" "$MATERIAL/bootstrap/internal_users.yml"

if docker network inspect "$FRONT" >/dev/null 2>&1 ||
	docker network inspect "$BACK" >/dev/null 2>&1; then
	fail "disposable network name already exists"
fi
docker network create --driver bridge --internal --label "aos.maps.disposable=true" "$FRONT" >/dev/null
docker network create --driver bridge --internal --label "aos.maps.disposable=true" "$BACK" >/dev/null

docker run --detach --name "$OPENSEARCH" \
	--network "$BACK" --network-alias opensearch \
	--memory 3g --cpus 2 --pids-limit 512 --ulimit nofile=65536:65536 \
	--security-opt no-new-privileges:true \
	--env "DISABLE_INSTALL_DEMO_CONFIG=true" \
	--env "OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m" \
	--volume "$MATERIAL/node/opensearch.yml:/usr/share/opensearch/config/opensearch.yml:ro" \
	--volume "$MATERIAL/node/ca.pem:/usr/share/opensearch/config/ca.pem:ro" \
	--volume "$MATERIAL/node/node.pem:/usr/share/opensearch/config/node.pem:ro" \
	--volume "$MATERIAL/node/node-key.pem:/usr/share/opensearch/config/node-key.pem:ro" \
	"$OPENSEARCH_IMAGE" >/dev/null

tls_ready=0
for attempt in $(seq 1 90); do
	if docker run --rm --network "$BACK" --entrypoint python \
		--volume "$MATERIAL/node/ca.pem:/probe/ca.pem:ro" "$PYTHON_IMAGE" \
		-c 'import socket,ssl;c=ssl.create_default_context(cafile="/probe/ca.pem");s=socket.create_connection(("opensearch",9200),3);c.wrap_socket(s,server_hostname="opensearch").close()' \
		>/dev/null 2>&1; then
		tls_ready=1
		break
	fi
	sleep 2
done
[[ "$tls_ready" == "1" ]] || fail "disposable TLS endpoint failed"

# Preflight cert/key material locally without weakening certificate checks.
openssl verify -CAfile "$MATERIAL/node/ca.pem" -verify_hostname opensearch \
	"$MATERIAL/node/node.pem" >/dev/null 2>&1 ||
	fail "test server certificate chain/hostname verification failed"
openssl verify -CAfile "$MATERIAL/bootstrap/ca.pem" -purpose sslclient \
	"$MATERIAL/bootstrap/admin.pem" >/dev/null 2>&1 ||
	fail "test administrator certificate verification failed"

# OpenSearch Security 3.8 -cd requires action_groups.yml and tenants.yml
# in addition to the authentication/role configuration files. Check access as
# the exact same isolated image identity running securityadmin; never log paths.
if ! docker run --rm --network "$BACK" \
	--volume "$MATERIAL/bootstrap:/probe:ro" \
	--entrypoint /bin/bash "$OPENSEARCH_IMAGE" -c \
	'for name in config.yml roles.yml roles_mapping.yml internal_users.yml action_groups.yml tenants.yml nodes_dn.yml ca.pem admin.pem admin-key.pem; do test -r "/probe/$name" || exit 1; done' \
	>/dev/null 2>&1; then
	fail "bootstrap helper cannot read the mandatory security configuration files"
fi

# securityadmin diagnostics can include hostnames, DNs and other sensitive details.
# Keep any raw transcript ONLY in a private ephemeral file; never emit it in
# Actions logs, never copy it into the artifact directory.
umask 077
BOOTSTRAP_LOG="$(mktemp "$TEMP_ROOT/securityadmin.XXXXXXXX.log")"
if docker run --rm --network "$BACK" \
	--volume "$MATERIAL/bootstrap:/probe:ro" \
	--entrypoint /bin/bash "$OPENSEARCH_IMAGE" -c \
	'/usr/share/opensearch/plugins/opensearch-security/tools/securityadmin.sh -h opensearch -p 9200 -cn photon -cd /probe -cacert /probe/ca.pem -cert /probe/admin.pem -key /probe/admin-key.pem' \
	>"$BOOTSTRAP_LOG" 2>&1; then
	rm -f "$BOOTSTRAP_LOG"
else
	AOS_SECURITY_PROBE=YES python3 "$ROOT/ci/classify_opensearch_bootstrap.py" "$BOOTSTRAP_LOG" ||
		printf '%s\n' 'bootstrap_failure_category=unavailable_diagnostic'
	rm -f "$BOOTSTRAP_LOG"
	fail "non-demo Security bootstrap failed"
fi

# This is the actual Photon process, NOT the Security probe's synthetic index.
# Photon has NO back-network attachment; only the gateway bridges front -> back.
if docker run --rm --network "$FRONT" --entrypoint getent "$PHOTON_IMAGE" \
	hosts opensearch >/dev/null 2>&1; then
	fail "private OpenSearch DNS is visible from the Photon network"
fi

start_gateway() {
	local phase="$1"
	local password
	if [[ "$phase" == "import" ]]; then
		password="$IMPORT_PASSWORD"
	elif [[ "$phase" == "serve" ]]; then
		password="$READER_PASSWORD"
	else
		fail "unknown gateway identity phase"
	fi
	umask 077
	local envfile="$TEMP_ROOT/gateway.env"
	printf 'AOS_AUTHENTICATED_GATEWAY_PROBE=YES\nAOS_GATEWAY_PHASE=%s\nAOS_GATEWAY_PASSWORD=%s\nPYTHONUNBUFFERED=1\n' \
		"$phase" "$password" >"$envfile"
	docker run --detach --name "$GATEWAY" \
		--network "$FRONT" --network-alias gateway \
		--read-only --cap-drop ALL --pids-limit 80 --memory 192m \
		--security-opt no-new-privileges:true \
		--tmpfs /tmp:rw,nosuid,nodev,size=16m \
		--volume "$MATERIAL/node/ca.pem:/probe/ca.pem:ro" \
		--volume "$ROOT/ci/photon_authenticated_gateway_probe.py:/probe/gateway.py:ro" \
		--volume "$ROOT/ci/photon_wire_recorder.py:/probe/photon_wire_recorder.py:ro" \
		--env-file "$envfile" \
		"$PYTHON_IMAGE" python -u /probe/gateway.py >/dev/null
	rm -f "$envfile"
	ACTIVE_PHASE="$phase"
	docker network connect "$BACK" "$GATEWAY"
	local ready=0
	for attempt in $(seq 1 30); do
		if front_curl "http://gateway:9200/__probe_ready" >/dev/null 2>&1; then
			ready=1
			break
		fi
		sleep 1
	done
	[[ "$ready" == "1" ]] || fail "disposable authenticated gateway did not become ready"
}

stop_gateway() {
	local phase="$1"
	docker stop --time 5 "$GATEWAY" >/dev/null
	# Only the gateway's sanitized JSON stdout enters the evidence artifact.
	# Python exception traces, request values and credentials are discarded.
	docker logs "$GATEWAY" >"$REPORT/$phase.jsonl" 2>/dev/null
	docker rm --force "$GATEWAY" >/dev/null 2>&1
	ACTIVE_PHASE=""
}

front_curl() {
	docker run --rm --network "$FRONT" --entrypoint curl "$PHOTON_IMAGE" \
		--fail --silent --show-error --max-time 15 "$@"
}

# Exercise only a HEAD on the untouched disposable index directly over
# CA+hostname-verified HTTPS, with the *same* importer Basic identity used
# by the gateway. This control does not create, seed or refresh any index.
# It records only a fixed method/route/actor and exact HTTP status.
docker run --rm --network "$BACK" \
	--read-only --cap-drop ALL --pids-limit 80 --memory 128m \
	--security-opt no-new-privileges:true \
	--volume "$MATERIAL/node/ca.pem:/probe/ca.pem:ro" \
	--volume "$ROOT/ci/opensearch_security_probe_client.py:/probe/client.py:ro" \
	--env "AOS_SECURITY_PROBE=YES" \
	--env "AOS_PROBE_IMPORT_PASSWORD=$IMPORT_PASSWORD" \
	"$PYTHON_IMAGE" python /probe/client.py head >"$REPORT/direct-index-exists.json" ||
	fail "direct CA-verified importer HEAD control did not execute"

start_gateway import
# Input records are two entirely fictional places in upstream Photon JSONL
# format. No real customer data or external import endpoint is used.
if ! docker run --rm --interactive --network "$FRONT" \
	--memory 1536m --pids-limit 240 --security-opt no-new-privileges:true \
	--env "PHOTON_OPENSEARCH_TRANSPORT_ADDRESSES=gateway:9200" \
	--env "PHOTON_OPENSEARCH_CLUSTER=photon" \
	--env "JAVA_OPTS=-Xms256m -Xmx768m" \
	"$PHOTON_IMAGE" import -import-file - \
	<"$ROOT/ci/fixtures/photon-wire-probe.jsonl" >/dev/null 2>&1; then
	fail "real Photon authenticated import failed (see sanitized gateway events)"
fi
stop_gateway import

# A successful process exit is not import evidence: require actual successful
# index creation, bulk indexing and refresh before any serving attempts.
python3 "$ROOT/ci/photon_authenticated_import_evidence.py" \
	"$REPORT/import.jsonl" "$REPORT/direct-index-exists.json" ||
	fail "real Photon authenticated import trace or direct control incomplete"

# Reuse the existing CA+hostname-verified Security 200/401/403 contract now,
# before Photon serving. Its mapping and count checks prove visible import data.
# Reuse the Security-plugin's already proven read + 401/403 denial contract
# DIRECTLY against actual OpenSearch using independently scoped credentials.
# This does not insert another document or bypass the real Photon importer.
docker run --rm --network "$BACK" \
	--read-only --cap-drop ALL --pids-limit 80 --memory 128m \
	--security-opt no-new-privileges:true \
	--volume "$MATERIAL/node/ca.pem:/probe/ca.pem:ro" \
	--volume "$ROOT/ci/opensearch_security_probe_client.py:/probe/client.py:ro" \
	--env "AOS_SECURITY_PROBE=YES" \
	--env "AOS_PROBE_READER_PASSWORD=$READER_PASSWORD" \
	--env "AOS_PROBE_IMPORT_PASSWORD=$IMPORT_PASSWORD" \
	"$PYTHON_IMAGE" python /probe/client.py verify >"$REPORT/authorization.json" ||
	fail "real OpenSearch Security permissions/denials failed"

start_gateway serve
docker run --detach --name "$PHOTON" \
	--network "$FRONT" --network-alias photon \
	--read-only --cap-drop ALL --pids-limit 250 --memory 1536m \
	--security-opt no-new-privileges:true \
	--tmpfs /tmp:rw,nosuid,nodev,size=128m,mode=1777 \
	--env "PHOTON_LISTEN_IP=0.0.0.0" \
	--env "PHOTON_OPENSEARCH_TRANSPORT_ADDRESSES=gateway:9200" \
	--env "PHOTON_OPENSEARCH_CLUSTER=photon" \
	--env "PHOTON_METRICS_ENABLED=true" \
	--env "JAVA_OPTS=-Xms256m -Xmx768m" \
	"$PHOTON_IMAGE" serve >/dev/null

ready=0
for attempt in $(seq 1 90); do
	if front_curl "http://photon:2322/status" >/dev/null 2>&1; then
		ready=1
		break
	fi
	sleep 2
done
[[ "$ready" == "1" ]] || fail "real Photon did not start through authenticated gateway"

for path in \
	"/api?q=AOS%20Fixture%20Town" \
	"/reverse?lon=0&lat=0" \
	"/structured?city=AOS%20Fixture%20Town" \
	"/metrics"; do
	front_curl "http://photon:2322$path" >/dev/null ||
		fail "Photon endpoint failed through authenticated gateway"
done

# Serving-side method/path denial must happen before any TLS upstream traffic.
for request in "DELETE /photon" "PUT /photon" "POST /_bulk" "GET /_plugins/_security/api/roles"; do
	read -r method route <<< "$request"
	status="$(docker run --rm --network "$FRONT" --entrypoint curl "$PHOTON_IMAGE" \
		--silent --show-error --output /dev/null --write-out '%{http_code}' \
		--max-time 15 --request "$method" "http://gateway:9200$route")"
	[[ "$status" == "403" ]] || fail "serving gateway admitted an unapproved route"
done

stop_gateway serve

python3 - "$REPORT" <<'PY'
import collections
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
summary = {}
required = {
    "import": {("PUT", "/photon"), ("POST", "/_bulk"), ("POST", "/photon/_refresh")},
    "serve": {
        ("GET", "/photon/_mapping"), ("POST", "/photon/_refresh"),
        ("POST", "/photon/_search"), ("POST", "/photon/_count"),
        ("GET", "/photon/_stats"),
    },
}
for phase in ("import", "serve"):
    events = []
    for raw in (root / f"{phase}.jsonl").read_text(encoding="utf-8").splitlines():
        item = json.loads(raw)
        base_keys = {"phase", "method", "route", "status_class", "forwarded"}
        assert set(item) in (base_keys, base_keys | {"http_status"}, base_keys | {"reject_reason"})
        if "reject_reason" in item:
            assert item["forwarded"] is False
            assert item["status_class"] in {"4xx", "5xx"}
            assert item["reject_reason"] in {
                "noncanonical_path", "unapproved_operation", "unapproved_query",
                "blocked_headers", "invalid_framing", "unsupported_content_type",
                "unclassified",
            }
        elif item["forwarded"] is False and item["status_class"] in {"4xx", "5xx"}:
            raise AssertionError("missing fixed denial reason")
        assert item["phase"] == phase
        assert item["status_class"] in {"2xx", "3xx", "4xx", "5xx"}
        if "http_status" in item:
            assert item["forwarded"] is True
            assert item["route"] in {
                "/_cluster/health", "/photon", "/photon/_mapping",
                "/photon/_settings", "/_bulk", "/photon/_refresh",
                "/photon/_search", "/photon/_count", "/photon/_stats",
            }
            status = item["http_status"]
            assert type(status) is int and 100 <= status <= 599
            assert f"{status // 100}xx" == item["status_class"]
        assert item["route"] in {
            "unclassified", "__probe_ready", "/_cluster/health",
            "/photon", "/photon/_mapping", "/photon/_settings",
            "/_bulk", "/photon/_refresh", "/photon/_search",
            "/photon/_count", "/photon/_stats",
        }
        events.append(item)
    assert events, f"missing {phase} traffic evidence"
    observed = {
        (item["method"], item["route"])
        for item in events
        if item["forwarded"] and item["status_class"] == "2xx"
    }
    assert required[phase].issubset(observed), f"incomplete authenticated {phase} contract"
    summary[phase] = dict(sorted(collections.Counter(
        f'{item["method"]} {item["route"]} {item["status_class"]} '
        f'{"forwarded" if item["forwarded"] else "blocked"}'
        for item in events
    ).items()))
assert any("DELETE /photon 4xx blocked" in key for key in summary["serve"])
authorization = json.loads((root / "authorization.json").read_text(encoding="utf-8"))
assert authorization["stage"] == "verify"
assert authorization["security_plugin"] == "enabled"
assert authorization["tls_peer_trust_and_hostname"] == "verified"
assert authorization["role_separation"] == "verified"
assert len(authorization["events"]) >= 15
(root / "summary.json").write_text(json.dumps(summary, sort_keys=True, indent=2) + "\n", encoding="utf-8")
print("DISPOSABLE real Photon -> authenticated gateway -> OpenSearch 3.8 PASS (not production proof)")
PY
