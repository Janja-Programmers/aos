#!/usr/bin/env python3
"""Validate the source-derived Photon/OpenSearch compatibility plan; no network calls."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PLAN = ROOT / "infra/maps/opensearch/photon-compatibility.json"
SOURCE_ROOT = "src/main/java/de/komoot/photon/"
EXPECTED_OPERATIONS = {
	"http_transport": ("connection", "Server.java", 'HttpHost("http", ...)', "protocol"),
	"cluster_health_startup": ("startup", "Server.java", "client.cluster().health", "cluster-monitor"),
	"get_index_mapping": ("startup", "Server.java", "client.indices().getMapping", "index-metadata"),
	"refresh_index_startup": ("startup", "Server.java", "client.indices().refresh", "index-maintenance"),
	"search_places": ("serving", "opensearch/OpenSearchSearchHandler.java", "client.search", "index-read"),
	"search_reverse": ("serving", "opensearch/OpenSearchReverseHandler.java", "client.search", "index-read"),
	"search_structured": (
		"serving",
		"opensearch/OpenSearchStructuredSearchHandler.java",
		"client.search",
		"index-read",
	),
	"metrics_count": ("metrics", "metrics/OpenSearchMetrics.java", "client.count", "index-read"),
	"metrics_stats": (
		"metrics",
		"metrics/OpenSearchMetrics.java",
		"client.indices().stats",
		"index-monitor",
	),
	"metrics_health": (
		"metrics",
		"metrics/OpenSearchMetrics.java",
		"client.cluster().health",
		"cluster-monitor",
	),
	"delete_existing_index": ("import", "Server.java", "client.indices().delete", "destructive"),
	"create_index": (
		"import",
		"opensearch/IndexSettingBuilder.java",
		"client.indices().create",
		"index-management",
	),
	"import_bulk": ("import", "opensearch/Importer.java", "BulkRequest", "write"),
	"import_refresh": (
		"import",
		"opensearch/Importer.java",
		"client.indices().refresh",
		"index-maintenance",
	),
	"synonyms_close_index": (
		"conditional-synonyms",
		"opensearch/IndexSettingBuilder.java",
		"client.indices().close",
		"index-management",
	),
	"synonyms_put_settings": (
		"conditional-synonyms",
		"opensearch/IndexSettingBuilder.java",
		"client.indices().putSettings",
		"index-management",
	),
	"synonyms_open_index": (
		"conditional-synonyms",
		"opensearch/IndexSettingBuilder.java",
		"client.indices().open",
		"index-management",
	),
}
REQUIRED_GATES = (
	"exact_wire_methods_paths_verified",
	"startup_with_query_identity_verified",
	"search_reverse_structured_verified",
	"metrics_with_query_identity_verified",
	"denied_write_and_admin_verified",
	"isolated_import_operations_verified",
	"private_http_to_verified_https_gateway_verified",
	"gateway_credential_isolation_verified",
)


def validate_contract(plan: dict, dockerfile: str, compose: str, role_yaml: str) -> list[str]:
	"""Prevent premature production claims or broad RBAC permissions."""
	errors: list[str] = []
	if plan.get("schema_version") != 1:
		errors.append("unexpected contract schema")
	if plan.get("photon_release") != "1.2.0":
		errors.append("Photon release drift requires new source and wire evidence")
	if plan.get("opensearch_version") != "3.8.0":
		errors.append("OpenSearch version drift requires separate approval")
	if plan.get("upstream_source") != "komoot/photon refs/tags/1.2.0":
		errors.append("source reference must remain the audited Photon tag")
	if plan.get("artifact_digest_source") != "infra/maps/photon/Dockerfile:ARG PHOTON_JAR_SHA256":
		errors.append("Photon artifact must refer to the canonical Dockerfile digest")
	if not re.search(r"(?m)^ARG PHOTON_JAR_SHA256=[a-f0-9]{64}$", dockerfile):
		errors.append("Photon Dockerfile is missing a complete SHA-256 artifact pin")
	if not re.search(r"(?m)^ARG PHOTON_VERSION=1\.2\.0$", dockerfile):
		errors.append("Dockerfile Photon version differs from audited release")
	if 'PHOTON_METRICS_ENABLED: "true"' not in compose:
		errors.append("metrics configuration differs from audited Compose contract")
	staging = plan.get("staging_checkpoint")
	if not isinstance(staging, dict) or staging != {
		"index": "photon",
		"synonyms_installed": False,
		"metrics_enabled": True,
		"photon_serving_running": True,
	}:
		errors.append("staging checkpoint must be independently re-reviewed after changes")
	transport = plan.get("transport")
	if not isinstance(transport, dict) or transport != {
		"client_scheme": "http",
		"client_authentication": "none-in-release",
		"https_capability_demonstrated": False,
		"production_gateway_required": True,
		"cleartext_ingress_scope": "private-ephemeral-container-network-only",
		"upstream_tls_required": True,
		"upstream_hostname_validation_required": True,
	}:
		errors.append("unverified or unsafe Photon transport contract")
	operations = plan.get("source_operations")
	seen: set[str] = set()
	if not isinstance(operations, list) or len(operations) != len(EXPECTED_OPERATIONS):
		errors.append("source operation inventory must contain the entire audited set")
		operations = []
	for item in operations:
		if not isinstance(item, dict):
			errors.append("source operation must be a structured object")
			continue
		name = item.get("id")
		if not isinstance(name, str) or name in seen or name not in EXPECTED_OPERATIONS:
			errors.append("unknown or duplicate source operation")
			continue
		seen.add(name)
		phase, path, call, security_class = EXPECTED_OPERATIONS[name]
		if item != {
			"id": name,
			"phase": phase,
			"source": SOURCE_ROOT + path,
			"source_call": call,
			"security_class": security_class,
			"wire_observed": False,
		}:
			errors.append(f"{name}: code-level evidence must not be represented as observed wire traffic")
	if seen != set(EXPECTED_OPERATIONS):
		errors.append("missing source-derived operations")
	policy = plan.get("policy")
	if policy != {
		"query_identity_requires_no_index_write": True,
		"import_identity_permissions_disabled": True,
		"role_templates_unchanged": True,
		"gateway_policy_status": "not_implemented",
		"production_changes_permitted": False,
	}:
		errors.append("unapproved compatibility or deployment policy change")
	gates = plan.get("evidence_gates")
	if not isinstance(gates, dict) or set(gates) != set(REQUIRED_GATES):
		errors.append("missing or unexpected compatibility evidence gates")
	else:
		for gate in REQUIRED_GATES:
			if gates[gate] is not False:
				errors.append(f"{gate}: cannot assert runtime verification using source-only evidence")
	try:
		roles = yaml.safe_load(role_yaml)
	except yaml.YAMLError:
		roles = None
	if not isinstance(roles, dict):
		errors.append("cannot parse OpenSearch security roles")
	else:
		query = roles.get("aos_photon_query")
		importer = roles.get("aos_photon_import")
		if (
			not isinstance(query, dict)
			or query.get("cluster_permissions") != []
			or query.get("index_permissions")
			!= [{"index_patterns": ["photon"], "allowed_actions": ["indices:data/read/search"]}]
		):
			errors.append("existing Photon query role must not gain privileges in compatibility PR")
		if (
			not isinstance(importer, dict)
			or importer.get("cluster_permissions") != []
			or importer.get("index_permissions") != []
		):
			errors.append("Photon importer role must remain privilege-free")
	return errors


def main() -> int:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN)
	parser.add_argument(
		"--require-runtime-evidence",
		action="store_true",
		help="block release while wire traces, isolated gateway and RBAC tests are missing",
	)
	args = parser.parse_args()
	try:
		plan = json.loads(args.plan.read_text(encoding="utf-8"))
		if not isinstance(plan, dict):
			raise ValueError("plan root must be an object")
		dockerfile = (ROOT / "infra/maps/photon/Dockerfile").read_text(encoding="utf-8")
		compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
		roles = (ROOT / "infra/maps/opensearch/security/roles.yml.template").read_text(encoding="utf-8")
	except OSError, ValueError:
		print("Photon compatibility BLOCKED: invalid or missing input", file=sys.stderr)
		return 2
	errors = validate_contract(plan, dockerfile, compose, roles)
	if errors:
		print("Photon compatibility contract INVALID:", file=sys.stderr)
		for error in errors:
			print(f" - {error}", file=sys.stderr)
		return 1
	if args.require_runtime_evidence:
		print("Photon compatibility NOT VERIFIED: no audited wire traces or gateway tests", file=sys.stderr)
		return 1
	print("Photon source compatibility inventory VALID; runtime/gateway compatibility remains BLOCKED")
	return 0


if __name__ == "__main__":
	sys.exit(main())
