"""Validate non-deployable production OpenSearch node template invariants."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TEMPLATE = ROOT / "infra/maps/opensearch/opensearch.node.yml.template"
INITIAL_TEMPLATE = ROOT / "infra/maps/opensearch/opensearch.single-host.yml.template"
TLS_PATHS = (
	"plugins.security.ssl.transport.pemcert_filepath",
	"plugins.security.ssl.transport.pemkey_filepath",
	"plugins.security.ssl.transport.pemtrustedcas_filepath",
	"plugins.security.ssl.http.pemcert_filepath",
	"plugins.security.ssl.http.pemkey_filepath",
	"plugins.security.ssl.http.pemtrustedcas_filepath",
)
REQUIRED_TRUE = (
	"bootstrap.memory_lock",
	"action.destructive_requires_name",
	"plugins.security.ssl.transport.enabled",
	"plugins.security.ssl.http.enabled",
	"transport.ssl.enforce_hostname_verification",
	"transport.ssl.resolve_hostname",
)
REQUIRED_FALSE = (
	"plugins.security.disabled",
	"plugins.security.allow_unsafe_democertificates",
	"plugins.security.allow_default_init_securityindex",
)
EXPECTED_TOKENS = {
	"__AOS_NODE_NAME__",
	"__AOS_NODE_PRIVATE_IP__",
	"__AOS_NODE_1_FQDN__",
	"__AOS_NODE_2_FQDN__",
	"__AOS_NODE_3_FQDN__",
	"__AOS_NODE_1_CERT_DN__",
	"__AOS_NODE_2_CERT_DN__",
	"__AOS_NODE_3_CERT_DN__",
	"__AOS_ADMIN_CERT_DN__",
}


def validate_template(raw: str) -> list[str]:
	"""Reject TLS weakening, incomplete node topology, and deployment-ready content."""
	errors: list[str] = []
	try:
		cfg = yaml.safe_load(raw)
	except yaml.YAMLError as exc:
		return [f"invalid YAML: {exc}"]
	if not isinstance(cfg, dict):
		return ["template must be a YAML mapping"]
	if cfg.get("cluster.name") != "photon":
		errors.append("unexpected cluster name")
	if cfg.get("node.name") != "__AOS_NODE_NAME__":
		errors.append("missing node identity placeholder")
	if cfg.get("node.roles") != ["cluster_manager", "data", "ingest"]:
		errors.append("node roles must include cluster_manager, data, and ingest")
	if cfg.get("network.bind_host") != "__AOS_NODE_PRIVATE_IP__":
		errors.append("node must bind only to the reviewed private address")
	if cfg.get("network.publish_host") != "__AOS_NODE_PRIVATE_IP__":
		errors.append("published address must be the reviewed private address")
	if cfg.get("http.port") != 9200 or cfg.get("transport.port") != 9300:
		errors.append("unexpected OpenSearch service ports")
	if cfg.get("discovery.seed_hosts") != [f"__AOS_NODE_{i}_FQDN__:9300" for i in range(1, 4)]:
		errors.append("three approved private seed hosts required")
	if cfg.get("path.data") != "/usr/share/opensearch/data":
		errors.append("data must remain on the approved persistent mount target")
	for field in REQUIRED_TRUE:
		if cfg.get(field) is not True:
			errors.append(f"mandatory setting not enabled: {field}")
	for field in REQUIRED_FALSE:
		if cfg.get(field) is not False:
			errors.append(f"unsafe setting not explicitly disabled: {field}")
	for field in TLS_PATHS:
		value = cfg.get(field)
		if not isinstance(value, str) or not value.startswith("tls/") or ".." in value:
			errors.append(f"TLS asset must be config-relative: {field}")
	if cfg.get("plugins.security.ssl.transport.pemcert_filepath") != "tls/node.pem":
		errors.append("unexpected transport certificate path")
	if cfg.get("plugins.security.ssl.transport.pemkey_filepath") != "tls/node-key.pem":
		errors.append("unexpected transport private key path")
	if cfg.get("plugins.security.ssl.transport.pemtrustedcas_filepath") != "tls/ca.pem":
		errors.append("unexpected transport trusted CA path")
	for field in ("pemcert_filepath", "pemkey_filepath", "pemtrustedcas_filepath"):
		if cfg.get(f"plugins.security.ssl.http.{field}") != cfg.get(
			f"plugins.security.ssl.transport.{field}"
		):
			errors.append("HTTP and transport TLS paths must match reviewed node certificate layout")
	if cfg.get("plugins.security.nodes_dn") != [f"__AOS_NODE_{i}_CERT_DN__" for i in range(1, 4)]:
		errors.append("three explicit node certificate DNs required")
	if cfg.get("plugins.security.authcz.admin_dn") != ["__AOS_ADMIN_CERT_DN__"]:
		errors.append("one distinct certificate administrator identity required")
	if "cluster.initial_cluster_manager_nodes" in cfg:
		errors.append("one-time bootstrap setting must not be in steady-state node template")
	if cfg.get("discovery.type") == "single-node":
		errors.append("single-node discovery forbidden")
	for prohibited in (
		"plugins.security.ssl.allow_unsafe_democertificates",
		"plugins.security.ssl.transport.enforce_hostname_verification",
		"DISABLE_SECURITY_PLUGIN",
		"OPENSEARCH_INITIAL_ADMIN_PASSWORD",
	):
		if prohibited in cfg:
			errors.append(f"unapproved or deprecated setting: {prohibited}")
	expected_keys = {
		"cluster.name",
		"node.name",
		"node.roles",
		"network.bind_host",
		"network.publish_host",
		"http.port",
		"transport.port",
		"discovery.seed_hosts",
		"path.data",
		"plugins.security.nodes_dn",
		"plugins.security.authcz.admin_dn",
		*REQUIRED_TRUE,
		*REQUIRED_FALSE,
		*TLS_PATHS,
	}
	if set(cfg) != expected_keys:
		errors.append("template includes missing or unreviewed settings")
	actual_tokens = {word for word in EXPECTED_TOKENS if word in raw}
	if actual_tokens != EXPECTED_TOKENS:
		errors.append("missing required non-deployable placeholders")
	return errors


def validate_initial_template(raw: str) -> list[str]:
	"""Check the explicitly approved single-host *non-deployable* review layout."""
	try:
		cfg = yaml.safe_load(raw)
	except yaml.YAMLError:
		return ["invalid initial-host YAML"]
	if not isinstance(cfg, dict):
		return ["initial-host template must be a mapping"]
	errors: list[str] = []
	expected = {
		"cluster.name",
		"node.name",
		"node.roles",
		"network.bind_host",
		"network.publish_host",
		"http.port",
		"transport.port",
		"discovery.type",
		"path.data",
		"plugins.security.nodes_dn",
		"plugins.security.authcz.admin_dn",
		*REQUIRED_TRUE,
		*REQUIRED_FALSE,
		*TLS_PATHS,
	}
	if set(cfg) != expected:
		errors.append("single-host settings contain missing or unreviewed fields")
	for field, value in (
		("cluster.name", "photon"),
		("node.name", "__AOS_SINGLE_NODE_NAME__"),
		("network.bind_host", "__AOS_SINGLE_NODE_PRIVATE_IP__"),
		("network.publish_host", "__AOS_SINGLE_NODE_PRIVATE_IP__"),
		("discovery.type", "single-node"),
		("path.data", "/usr/share/opensearch/data"),
		("http.port", 9200),
		("transport.port", 9300),
	):
		if cfg.get(field) != value:
			errors.append(f"unreviewed single-host setting: {field}")
	if cfg.get("node.roles") != ["cluster_manager", "data", "ingest"]:
		errors.append("single host requires cluster-manager, data and ingest roles")
	if cfg.get("plugins.security.nodes_dn") != ["__AOS_SINGLE_NODE_CERT_DN__"]:
		errors.append("single host needs one exact private node certificate DN")
	if cfg.get("plugins.security.authcz.admin_dn") != ["__AOS_ADMIN_CERT_DN__"]:
		errors.append("administrator must have a distinct unresolved certificate DN")
	for field in REQUIRED_TRUE:
		if cfg.get(field) is not True:
			errors.append(f"mandatory setting not enabled: {field}")
	for field in REQUIRED_FALSE:
		if cfg.get(field) is not False:
			errors.append(f"unsafe setting not explicitly disabled: {field}")
	for field in TLS_PATHS:
		value = cfg.get(field)
		if not isinstance(value, str) or not value.startswith("tls/") or ".." in value:
			errors.append(f"unsafe private TLS asset path: {field}")
	for kind, expected_file in (
		("pemcert_filepath", "tls/node.pem"),
		("pemkey_filepath", "tls/node-key.pem"),
		("pemtrustedcas_filepath", "tls/ca.pem"),
	):
		for layer in ("transport", "http"):
			field = f"plugins.security.ssl.{layer}.{kind}"
			if cfg.get(field) != expected_file:
				errors.append(f"unreviewed TLS asset: {field}")
	for token in (
		"__AOS_SINGLE_NODE_NAME__",
		"__AOS_SINGLE_NODE_PRIVATE_IP__",
		"__AOS_SINGLE_NODE_CERT_DN__",
		"__AOS_ADMIN_CERT_DN__",
	):
		if token not in raw:
			errors.append(f"missing non-deployable placeholder: {token}")
	if "cluster.initial_cluster_manager_nodes" in cfg or "discovery.seed_hosts" in cfg:
		errors.append("multi-node bootstrap/discovery is forbidden in initial-host template")
	return errors


def main() -> int:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
	args = parser.parse_args()
	try:
		errors = validate_template(args.template.read_text(encoding="utf-8"))
		errors.extend(validate_initial_template(INITIAL_TEMPLATE.read_text(encoding="utf-8")))
	except OSError as exc:
		print(f"FAIL: cannot read OpenSearch node template: {exc}", file=sys.stderr)
		return 2
	if errors:
		for error in errors:
			print(f"FAIL: {error}", file=sys.stderr)
		return 1
	print("OpenSearch template policies: VALID (both templates intentionally NOT deployable)")
	return 0


if __name__ == "__main__":
	sys.exit(main())
