"""Validate genuine but unauthenticated Photon wire evidence without granting RBAC."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "infra/maps/opensearch/photon-authz-evidence.json"
ROLES = ROOT / "infra/maps/opensearch/security/roles.yml.template"
REQUIRED_SERVING = {
	"GET /_cluster/health 2xx": 3,
	"GET /photon/_mapping 2xx": 3,
	"GET /photon/_stats 2xx": 1,
	"POST /photon/_count 2xx": 1,
	"POST /photon/_refresh 2xx": 1,
	"POST /photon/_search 2xx": 3,
}
REQUIRED_DENIED = {
	"DELETE /photon 4xx": 1,
	"GET unclassified 4xx": 1,
	"POST /_bulk 4xx": 1,
}
REQUIRED_IMPORT = {
	"GET /_cluster/health 2xx": 1,
	"GET /photon/_settings 2xx": 1,
	"HEAD /photon 4xx": 1,
	"POST /_bulk 2xx": 1,
	"POST /photon/_refresh 2xx": 1,
	"PUT /photon 2xx": 1,
	"PUT /photon/_mapping 2xx": 3,
	"PUT /photon/_settings 2xx": 2,
}
CANDIDATE_ACTIONS = {
	"GET /_cluster/health": ["cluster:monitor/health"],
	"GET /photon/_mapping": ["indices:admin/mappings/get"],
	"GET /photon/_stats": ["indices:monitor/stats"],
	"POST /photon/_count": ["indices:data/read/search"],
	"POST /photon/_refresh": ["indices:admin/refresh"],
	"POST /photon/_search": ["indices:data/read/search"],
}
REQUIRED_SECURITY = {
	"serving_permissions_reviewed": False,
	"importer_permissions_reviewed": False,
	"runtime_tls_authentication_verified": False,
	"open_search_security_plugin_authorization_verified": False,
	"gateway_method_path_allowlist_verified": False,
	"serving_refresh_requires_specific_decision": True,
	"serving_index_write_permitted": False,
	"importer_role_privileges_enabled": False,
	"production_changes_permitted": False,
}
NEXT_EXPERIMENT = {
	"deployment_environment": "disposable-github-hosted-runner-only",
	"security_plugin": "enabled-with-non-demo-test-identities",
	"https_verified_ca_and_hostname": True,
	"separate_import_and_serve_identities": True,
	"privileged_import_scope": "inactive-disposable-index-only",
	"require_403_denials_for_write_delete_snapshot_security": True,
	"requires_operator_review_before_enabling": True,
}


def check_contract(contract: dict, role_yaml: str) -> list[str]:
	"""Fail closed on fabricated evidence, privilege broadening, or ready claims."""
	errors: list[str] = []
	if (
		set(contract)
		!= {
			"schema_version",
			"evidence",
			"observed",
			"serving_action_candidates",
			"security_boundary",
			"next_experiment",
		}
		or contract.get("schema_version") != 1
	):
		errors.append("unexpected evidence contract schema")
	if contract.get("evidence") != {
		"source": "https://github.com/Janja-Programmers/aos/actions/runs/42788281411",
		"workflow_run_id": 42788281411,
		"workflow_event": "workflow_dispatch",
		"photon_version": "1.2.0",
		"opensearch_version": "3.8.0",
		"source_test": "disposable-single-node-http",
		"security_plugin_enabled": False,
		"tls_verified": False,
		"authorization_verified": False,
	}:
		errors.append("unauthenticated source evidence cannot claim security verification")
	if contract.get("observed") != {
		"serve_forwarded": REQUIRED_SERVING,
		"serve_denied_by_recorder": REQUIRED_DENIED,
		"import_forwarded": REQUIRED_IMPORT,
	}:
		errors.append("observed routes/status counts drift from sanitized GitHub Actions evidence")
	if contract.get("serving_action_candidates") != CANDIDATE_ACTIONS:
		errors.append("unreviewed or missing candidate OpenSearch permissions")
	if contract.get("security_boundary") != REQUIRED_SECURITY:
		errors.append("security and deployment gates must remain unresolved")
	if contract.get("next_experiment") != NEXT_EXPERIMENT:
		errors.append("next experiment must use isolated custom security identities and TLS")
	if "POST /photon/_refresh 2xx" not in REQUIRED_SERVING:
		errors.append("startup refresh must remain explicit")
	try:
		roles = yaml.safe_load(role_yaml)
	except yaml.YAMLError:
		roles = None
	if not isinstance(roles, dict):
		return [*errors, "OpenSearch role templates are invalid"]
	query = roles.get("aos_photon_query")
	importer = roles.get("aos_photon_import")
	if (
		not isinstance(query, dict)
		or query.get("cluster_permissions") != []
		or query.get("index_permissions")
		!= [{"index_patterns": ["photon"], "allowed_actions": ["indices:data/read/search"]}]
	):
		errors.append("query RBAC template expanded before authenticated runtime evidence")
	if (
		not isinstance(importer, dict)
		or importer.get("cluster_permissions") != []
		or importer.get("index_permissions") != []
	):
		errors.append("import RBAC template must stay privilege-free")
	return errors


def main() -> int:
	try:
		contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
		roles = ROLES.read_text(encoding="utf-8")
	except OSError, ValueError:
		print("Photon Security evidence BLOCKED: input unavailable or malformed", file=sys.stderr)
		return 2
	if not isinstance(contract, dict):
		print("Photon Security evidence BLOCKED: root must be an object", file=sys.stderr)
		return 2
	errors = check_contract(contract, roles)
	if errors:
		for error in errors:
			print(f"Photon Security evidence BLOCKED: {error}", file=sys.stderr)
		return 1
	print("Observed Photon wire evidence VALID; authenticated TLS/RBAC remains unverified")
	return 0


if __name__ == "__main__":
	sys.exit(main())
