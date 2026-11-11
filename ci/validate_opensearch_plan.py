#!/usr/bin/env python3
"""Offline production inventory checks. Never starts services or reads secrets."""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import sys
from pathlib import Path

DEFAULT_PLAN = Path(__file__).resolve().parents[1] / "infra/maps/opensearch/production-inventory.json"
REQUIRED_SECURITY = (
	"security_plugin_enabled",
	"http_tls_required",
	"transport_mtls_required",
	"hostname_verification_required",
	"separate_admin_query_import_identities",
	"photon_gateway_required",
	"gateway_must_be_private",
)
# These are evidence gates, not a declaration that any live service is ready.
REQUIRED_GATES = (
	"node_inventory_verified",
	"tls_material_verified",
	"security_roles_verified",
	"gateway_isolation_verified",
	"index_import_rehearsed",
	"snapshot_restore_tested",
	"production_approval_recorded",
)
MODE_GATES = {
	"single_host_initial": (
		"private_network_connectivity_verified",
		"host_loss_recovery_rehearsed",
		"recovery_objectives_approved",
		"deployment_template_verified",
	),
	"independent_cluster": ("inter_node_connectivity_verified",),
}


def required_gates(mode: str) -> tuple[str, ...]:
	return (*REQUIRED_GATES, *MODE_GATES.get(mode, ()))


def _valid_objective(value: object, *, zero_allowed: bool) -> bool:
	return type(value) is int and value >= (0 if zero_allowed else 1) and value <= 60 * 24 * 365


def check_design(plan: dict) -> list[str]:
	"""Check that the intended topology is coherent; incomplete nodes may be planned."""
	errors = []
	if plan.get("schema_version") != 1:
		errors.append("schema_version must equal 1")
	mode = plan.get("deployment_mode")
	if not isinstance(mode, str) or mode not in MODE_GATES:
		errors.append("deployment_mode must be single_host_initial or independent_cluster")
		mode = None
	if mode == "single_host_initial":
		availability = plan.get("availability")
		availability = availability if isinstance(availability, dict) else {}
		if availability.get("single_host_outage_accepted") is not True:
			errors.append("single-host availability risk must be explicitly accepted")
		if availability.get("scale_out_target") != "three_independent_hosts":
			errors.append("single-host scale-out target must be three independent hosts")
		for field, allow_zero in (("rto_minutes", False), ("rpo_minutes", True)):
			value = availability.get(field)
			if value is not None and not _valid_objective(value, zero_allowed=allow_zero):
				errors.append(f"invalid single-host availability objective: {field}")
		if type(availability.get("degraded_mode_documented")) is not bool:
			errors.append("single-host degraded-mode flag must be a boolean")
	if plan.get("cluster_name") != "photon":
		errors.append("cluster_name must be photon")
	if plan.get("opensearch_version") != "3.8.0":
		errors.append("OpenSearch version drift requires a separately reviewed revision")
	image = plan.get("image", "")
	if not isinstance(image, str) or not re.fullmatch(
		r"opensearchproject/opensearch@sha256:[a-f0-9]{64}", image
	):
		errors.append("image must use a complete official registry SHA-256 digest")

	network = plan.get("network")
	network = network if isinstance(network, dict) else {}
	if network.get("provider") != "hetzner-vswitch" or network.get("vlan_id") != 4000:
		errors.append("expected Hetzner VLAN 4000")
	if network.get("mtu") != 1400:
		errors.append("expected 1400-byte vSwitch MTU")
	try:
		subnet = ipaddress.IPv4Network(network["subnet"], strict=True)
		if subnet != ipaddress.IPv4Network("10.77.40.0/24"):
			errors.append("private subnet differs from verified design")
		if not subnet.is_private:
			errors.append("network must use private IPv4 addressing")
		for other in network.get("local_docker_subnets", []):
			if subnet.overlaps(ipaddress.IPv4Network(other, strict=False)):
				errors.append("network overlaps a local Docker bridge")
	except KeyError, ValueError, TypeError:
		subnet = None
		errors.append("invalid private subnet or Docker bridge inventory")

	security = plan.get("security")
	security = security if isinstance(security, dict) else {}
	for field in REQUIRED_SECURITY:
		if security.get(field) is not True:
			errors.append(f"mandatory security policy not enabled: {field}")
	for field in ("demo_certificates_allowed", "public_opensearch_ports_allowed"):
		if security.get(field) is not False:
			errors.append(f"forbidden security exception: {field}")

	nodes = plan.get("nodes")
	expected_nodes = 1 if mode == "single_host_initial" else 3
	if not isinstance(nodes, list) or len(nodes) != expected_nodes:
		errors.append(f"{mode or 'unknown'} requires exactly {expected_nodes} planned nodes")
		nodes = []
	names, ips = set(), set()
	for i, node in enumerate(nodes, start=1):
		if not isinstance(node, dict):
			errors.append(f"node {i} must be an object")
			continue
		name = node.get("name")
		if not isinstance(name, str) or not name or name in names:
			errors.append(f"node {i} has missing or duplicate name")
		else:
			names.add(name)
		if node.get("cluster_manager_eligible") is not True or node.get("data_capable") is not True:
			errors.append(f"node {i} must be cluster-manager-eligible and data-capable")
		if node.get("status") not in {"not_provisioned", "host_prepared", "verified"}:
			errors.append(f"node {i} has invalid preparation status")
		address = node.get("private_ip")
		if address is not None:
			try:
				parsed = ipaddress.IPv4Address(address)
				if subnet is None or parsed not in subnet or parsed in ips:
					errors.append(f"node {i} private address outside VLAN or duplicated")
				ips.add(parsed)
			except ValueError:
				errors.append(f"node {i} has invalid IPv4 address")
		domain = node.get("failure_domain")
		if domain is not None and (not isinstance(domain, str) or not domain.strip()):
			errors.append(f"node {i} has invalid failure domain")

	gates = plan.get("gates")
	gates = gates if isinstance(gates, dict) else {}
	for key in required_gates(mode or ""):
		if type(gates.get(key)) is not bool:
			errors.append(f"missing boolean gate: {key}")
	if mode is not None and set(gates) != set(required_gates(mode)):
		errors.append("evidence gates differ from the exact requirements for deployment mode")
	return errors


def check_readiness(plan: dict) -> list[str]:
	"""Inventory assertions only; still not live attestation or launch approval."""
	errors = check_design(plan)
	mode = plan.get("deployment_mode")
	if not isinstance(mode, str) or mode not in MODE_GATES:
		return errors
	nodes = plan.get("nodes")
	if not isinstance(nodes, list) or len(nodes) != (1 if mode == "single_host_initial" else 3):
		return errors
	domains = []
	for i, node in enumerate(nodes, start=1):
		if not isinstance(node, dict):
			continue
		if node.get("status") != "verified":
			errors.append(f"node {i} is not independently verified")
		if not node.get("private_ip"):
			errors.append(f"node {i} has no assigned private IP")
		if not node.get("data_path"):
			errors.append(f"node {i} has no reviewed data path")
		domain = node.get("failure_domain")
		if not domain:
			errors.append(f"node {i} has no verified failure domain")
		else:
			domains.append(domain)
	if mode == "independent_cluster" and len(set(domains)) != 3:
		errors.append("three independent failure domains have not been demonstrated")
	if mode == "single_host_initial":
		availability = plan.get("availability")
		availability = availability if isinstance(availability, dict) else {}
		if not _valid_objective(availability.get("rto_minutes"), zero_allowed=False):
			errors.append("single-host RTO must be explicitly approved and positive")
		if not _valid_objective(availability.get("rpo_minutes"), zero_allowed=True):
			errors.append("single-host RPO must be explicitly approved")
		if availability.get("degraded_mode_documented") is not True:
			errors.append("single-host degraded-mode behavior must be documented")
	gates = plan.get("gates", {})
	gates = gates if isinstance(gates, dict) else {}
	for key in required_gates(mode):
		if gates.get(key) is not True:
			errors.append(f"not approved/verified: {key}")
	return list(dict.fromkeys(errors))


def main() -> int:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN)
	parser.add_argument(
		"--require-ready", action="store_true", help="fail if any deployment prerequisite is unverified"
	)
	args = parser.parse_args()
	try:
		plan = json.loads(args.plan.read_text(encoding="utf-8"))
		if not isinstance(plan, dict):
			raise ValueError("inventory root must be an object")
	except (OSError, ValueError) as exc:
		print(f"FAIL: cannot load inventory: {exc}", file=sys.stderr)
		return 2
	errors = check_readiness(plan) if args.require_ready else check_design(plan)
	if errors:
		print("READINESS: BLOCKED" if args.require_ready else "DESIGN: INVALID")
		for message in errors:
			print(f" - {message}")
		return 1
	print(
		"READINESS INVENTORY: REVIEWED (not live attestation)"
		if args.require_ready
		else "DESIGN: VALID (deployment still blocked until --require-ready passes)"
	)
	return 0


if __name__ == "__main__":
	sys.exit(main())
