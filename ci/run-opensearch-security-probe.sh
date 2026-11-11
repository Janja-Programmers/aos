#!/usr/bin/env bash
# Explicitly opted-in GitHub-hosted disposable OpenSearch Security experiment.
# No AOS servers, published ports, SSH, image publication, or persistent volumes.
set -Eeuo pipefail

fail() {
	printf 'Disposable OpenSearch Security probe BLOCKED: %s\n' "$1" >&2
	exit 1
}

[[ "$GITHUB_ACTIONS" == "true" && "$CI" == "true" ]] || fail "requires Actions"
[[ "$GITHUB_REF" == "refs/heads/main" ]] || fail "requires reviewed main"
[[ "$AOS_SECURITY_PROBE_CONFIRM" == "YES" ]] || fail "explicit opt-in missing"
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

NETWORK="aos-authz-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
OPENSEARCH="$NETWORK-os"
REPORT="$RUNNER_TEMP/aos-artifacts/opensearch-security"
mkdir -p "$REPORT"
[[ ! -e "$REPORT/seed.json" && ! -e "$REPORT/verify.json" &&
   ! -e "$REPORT/index-exists-audit.json" &&
   ! -e "$REPORT/startup-baseline.json" && ! -e "$REPORT/startup-debug-only.json" &&
   ! -e "$REPORT/startup-pool-only.json" && ! -e "$REPORT/startup-audit.json" ]] ||
	fail "prior probe report exists"
TEMP_ROOT="$(mktemp -d "$RUNNER_TEMP/aos-authz-material.XXXXXXXX")"
MATERIAL="$TEMP_ROOT/authz-material"

cleanup() {
	local result=$?
	trap - EXIT
	set +e
	docker rm --force "$OPENSEARCH" >/dev/null 2>&1
	docker network rm "$NETWORK" >/dev/null 2>&1
	rm -rf -- "$TEMP_ROOT"
	exit "$result"
}
trap cleanup EXIT

# No containers can communicate outside the internal Docker network.
docker pull "$OPENSEARCH_IMAGE" >/dev/null
docker pull "$PYTHON_IMAGE" >/dev/null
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

AOS_SECURITY_PROBE=YES AOS_SECURITY_PROBE_AUDIT=YES AOS_PROBE_READER_HASH="$READER_HASH" \
	AOS_PROBE_IMPORT_HASH="$IMPORT_HASH" \
	python3 "$ROOT/ci/prepare_opensearch_security_probe.py" "$MATERIAL" >/dev/null
unset READER_HASH IMPORT_HASH

# Admin credentials are mounted only on the separate securityadmin helper.
sudo chown 1000:1000 "$MATERIAL/node/node-key.pem" \
	"$MATERIAL/bootstrap/admin-key.pem" "$MATERIAL/bootstrap/internal_users.yml"
sudo chmod 0600 "$MATERIAL/node/node-key.pem" \
	"$MATERIAL/bootstrap/admin-key.pem" "$MATERIAL/bootstrap/internal_users.yml"

if docker network inspect "$NETWORK" >/dev/null 2>&1; then
	fail "network already exists"
fi
docker network create --driver bridge --internal \
	--label "aos.maps.disposable-security=true" "$NETWORK" >/dev/null

# Four-way audit startup control: same non-demo Security image, generated
# CA, DNS name, verified TLS, resource limits and internal Docker network.
# A separate fresh container is used for each immutable config; remove each
# control container and its ephemeral writable layer before starting the next.
# The final audit-enabled container stays only if all variants pass.
start_node() {
	local config_file="$1"
	[[ "$config_file" == "$MATERIAL/node/opensearch-baseline.yml" ||
	   "$config_file" == "$MATERIAL/node/opensearch-debug-only.yml" ||
	   "$config_file" == "$MATERIAL/node/opensearch-pool-only.yml" ||
	   "$config_file" == "$MATERIAL/node/opensearch.yml" ]] ||
		fail "unreviewed node configuration"
	docker run --detach --name "$OPENSEARCH" \
		--network "$NETWORK" --network-alias opensearch \
		--memory 3g --cpus 2 --pids-limit 512 --ulimit nofile=65536:65536 \
		--security-opt no-new-privileges:true \
		--env "DISABLE_INSTALL_DEMO_CONFIG=true" \
		--env "OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m" \
		--volume "$config_file:/usr/share/opensearch/config/opensearch.yml:ro" \
		--volume "$MATERIAL/node/ca.pem:/usr/share/opensearch/config/ca.pem:ro" \
		--volume "$MATERIAL/node/node.pem:/usr/share/opensearch/config/node.pem:ro" \
		--volume "$MATERIAL/node/node-key.pem:/usr/share/opensearch/config/node-key.pem:ro" \
		"$OPENSEARCH_IMAGE" >/dev/null
}

# No bypass of CA/hostname validation, even in the baseline control.
wait_for_verified_tls() {
	local attempt
	for attempt in $(seq 1 90); do
		if docker run --rm --network "$NETWORK" --entrypoint python \
			--volume "$MATERIAL/node/ca.pem:/probe/ca.pem:ro" "$PYTHON_IMAGE" \
			-c 'import socket,ssl;c=ssl.create_default_context(cafile="/probe/ca.pem");s=socket.create_connection(("opensearch",9200),3);c.wrap_socket(s,server_hostname="opensearch").close()' \
			>/dev/null 2>&1; then
			return 0
		fi
		# A node which has exited cannot become TLS-ready; classify it now.
		if [[ "$(docker inspect --format '{{.State.Running}}' "$OPENSEARCH" 2>/dev/null)" != "true" ]]; then
			break
		fi
		sleep 2
	done
	return 1
}

startup_evidence() {
	local variant="$1" tls="$2"
	[[ "$variant" == "baseline" || "$variant" == "debug-only" ||
	   "$variant" == "pool-only" || "$variant" == "audit" ]] ||
		fail "unexpected startup variant"
	[[ "$tls" == "verified" || "$tls" == "failed" ]] ||
		fail "unexpected TLS state"
	umask 077
	local private_state="$TEMP_ROOT/$variant-startup-state.json"
	local private_log="$TEMP_ROOT/$variant-startup.log"
	# Docker State.Error and node logs are untrusted and potentially sensitive.
	# Never log them, attach them to artifacts, or print classifier input.
	docker inspect --format '{{json .State}}' "$OPENSEARCH" >"$private_state" 2>/dev/null ||
		fail "private Docker state capture failed"
	docker logs --tail 400 "$OPENSEARCH" >"$private_log" 2>&1 ||
		fail "private Docker startup log capture failed"
	AOS_SECURITY_PROBE_STARTUP=YES python3 "$ROOT/ci/classify_opensearch_startup.py" \
		"$variant" "$tls" "$private_state" "$private_log" \
		>"$REPORT/startup-$variant.json" ||
		fail "startup diagnostic evidence incomplete"
	rm -f "$private_state" "$private_log"
}

# Collect every variant's sanitized result, even if one of the earlier
# experimental variants fails. Nothing may proceed to Security bootstrap
# unless ALL four CA- and hostname-verified TLS checks succeeded.
startup_matrix_failed=0
for variant in baseline debug-only pool-only audit; do
	case "$variant" in
		baseline) node_config="$MATERIAL/node/opensearch-baseline.yml" ;;
		debug-only) node_config="$MATERIAL/node/opensearch-debug-only.yml" ;;
		pool-only) node_config="$MATERIAL/node/opensearch-pool-only.yml" ;;
		audit) node_config="$MATERIAL/node/opensearch.yml" ;;
		*) fail "unexpected startup variant" ;;
	esac
	start_node "$node_config"
	tls_status="failed"
	if wait_for_verified_tls; then
		tls_status="verified"
	else
		startup_matrix_failed=1
	fi
	startup_evidence "$variant" "$tls_status"
	# Complete teardown includes the writable layer and avoids concurrent
	# nodes. The final combined-audit node is reserved for Security bootstrap.
	if [[ "$variant" != "audit" ]]; then
		docker rm --force "$OPENSEARCH" >/dev/null 2>&1 ||
			fail "startup control teardown failed"
	fi
done
[[ "$startup_matrix_failed" == "0" ]] ||
	fail "OpenSearch startup matrix has unverified TLS variants (sanitized evidence uploaded)"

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
if ! docker run --rm --network "$NETWORK" \
	--volume "$MATERIAL/bootstrap:/probe:ro" \
	--entrypoint /bin/bash "$OPENSEARCH_IMAGE" -c \
	'for name in config.yml roles.yml roles_mapping.yml internal_users.yml action_groups.yml tenants.yml nodes_dn.yml audit.yml ca.pem admin.pem admin-key.pem; do test -r "/probe/$name" || exit 1; done' \
	>/dev/null 2>&1; then
	fail "bootstrap helper cannot read the mandatory security configuration files"
fi

# securityadmin diagnostics can include hostnames, DNs and other sensitive details.
# Keep any raw transcript ONLY in a private ephemeral file; never emit it in
# Actions logs, never copy it into the artifact directory.
umask 077
BOOTSTRAP_LOG="$(mktemp "$TEMP_ROOT/securityadmin.XXXXXXXX.log")"
if docker run --rm --network "$NETWORK" \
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

client() {
	docker run --rm --network "$NETWORK" \
		--read-only --cap-drop ALL --pids-limit 80 --memory 128m \
		--security-opt no-new-privileges:true \
		--volume "$MATERIAL/node/ca.pem:/probe/ca.pem:ro" \
		--volume "$ROOT/ci/opensearch_security_probe_client.py:/probe/client.py:ro" \
		--env "AOS_SECURITY_PROBE=YES" \
		--env "AOS_PROBE_READER_PASSWORD=$READER_PASSWORD" \
		--env "AOS_PROBE_IMPORT_PASSWORD=$IMPORT_PASSWORD" \
		"$PYTHON_IMAGE" python /probe/client.py "$1"
}
if ! client seed >"$REPORT/seed.json"; then
	rm -f "$REPORT/seed.json"
	fail "restricted synthetic import failed"
fi
# The debug audit sink is enabled ONLY on this standalone disposable node.
# Capture OpenSearch raw logs before the negative authorization probes to
# correlate any importer MISSING_PRIVILEGES with precisely the two HEADs in
# seed.json. Raw logs stay in the private runner temp directory and are
# destroyed by cleanup; never send them to GitHub logs or artifact upload.
umask 077
AUDIT_RAW="$TEMP_ROOT/opensearch-security-audit-private.log"
docker logs "$OPENSEARCH" >"$AUDIT_RAW" 2>&1 ||
	fail "private disposable audit capture failed"
if ! AOS_SECURITY_PROBE_AUDIT=YES python3 \
	"$ROOT/ci/classify_opensearch_index_exists_audit.py" \
	"$AUDIT_RAW" "$REPORT/seed.json" >"$REPORT/index-exists-audit.json"; then
	rm -f "$REPORT/index-exists-audit.json"
	fail "sanitized index-exists transport audit unavailable"
fi
rm -f "$AUDIT_RAW"

if ! client verify >"$REPORT/verify.json"; then
	rm -f "$REPORT/verify.json"
	fail "TLS or authorization assertions failed"
fi

python3 - "$REPORT" <<'PY'
import json
import pathlib
import sys

folder = pathlib.Path(sys.argv[1])
for stage in ("seed", "verify"):
    result = json.loads((folder / f"{stage}.json").read_text(encoding="utf-8"))
    assert result["stage"] == stage
    assert result["security_plugin"] == "enabled"
    assert result["events"]
    for item in result["events"]:
        assert set(item) == {"actor", "method", "route", "status"}
        assert item["actor"] in {"reader", "importer", "anonymous"}
        assert item["status"] in {200, 201, 401, 403, 404}
        assert "?" not in item["route"] and "%" not in item["route"]
assert result["tls_peer_trust_and_hostname"] == "verified"
assert result["role_separation"] == "verified"
seed = json.loads((folder / "seed.json").read_text(encoding="utf-8"))
audit = json.loads((folder / "index-exists-audit.json").read_text(encoding="utf-8"))
assert set(audit) == {
    "stage", "actor", "source", "importer_role_mapping_verified",
    "index_exists_before_create_http", "index_exists_after_create_http",
    "missing_privileges",
}
assert audit["stage"] == "standalone-index-exists-audit"
assert audit["actor"] == "importer"
assert audit["source"] == "transport_missing_privileges"
assert audit["importer_role_mapping_verified"] is True
assert audit["index_exists_before_create_http"] == seed["index_exists_before_create_http"]
assert audit["index_exists_after_create_http"] == seed["index_exists_after_create_http"]
assert isinstance(audit["missing_privileges"], list)
assert seed["importer_role_mapping_verified"] is True
before = seed["index_exists_before_create_http"]
after = seed["index_exists_after_create_http"]
assert type(before) is int and before in {403, 404}
assert type(after) is int and after in {200, 403}
events = seed["events"]
assert events[0] == {
    "actor": "importer", "method": "GET",
    "route": "/_plugins/_security/authinfo", "status": 200,
}
heads = [(i, item["status"]) for i, item in enumerate(events)
         if item["method"] == "HEAD" and item["route"] == "/photon"]
assert len(heads) == 2
assert heads[0][1] == before and heads[1][1] == after
creates = [i for i, item in enumerate(events)
           if item["method"] == "PUT" and item["route"] == "/photon"]
assert len(creates) == 1
assert heads[0][0] < creates[0] < heads[1][0]
assert events[creates[0]]["status"] == 200
if before != 404:
    raise SystemExit("DISPOSABLE OpenSearch index-exists diagnostic BLOCKED: absent-index HEAD denied")
if after != 200:
    raise SystemExit("DISPOSABLE OpenSearch index-exists diagnostic BLOCKED: created-index HEAD denied")
print("DISPOSABLE OpenSearch Security/HTTPS probe PASS (not Photon/gateway proof)")
PY
