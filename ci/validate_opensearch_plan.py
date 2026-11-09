#!/usr/bin/env python3
"""Offline production inventory checks. Never starts services or reads secrets."""
from __future__ import annotations

import argparse
import ipaddress
import json
from pathlib import Path
import re
import sys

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
REQUIRED_GATES = (
    "node_inventory_verified",
    "inter_node_connectivity_verified",
    "tls_material_verified",
    "security_roles_verified",
    "gateway_isolation_verified",
    "index_import_rehearsed",
    "snapshot_restore_tested",
    "production_approval_recorded",
)

def check_design(plan: dict) -> list[str]:
    """Check that the intended topology is coherent; incomplete nodes may be planned."""
    errors = []
    if plan.get("schema_version") != 1:
        errors.append("schema_version must equal 1")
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
    except (KeyError, ValueError, TypeError):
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
    if not isinstance(nodes, list) or len(nodes) != 3:
        errors.append("exactly three planned nodes are required")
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
            except (ValueError, ipaddress.AddressValueError):
                errors.append(f"node {i} has invalid IPv4 address")
        domain = node.get("failure_domain")
        if domain is not None and (not isinstance(domain, str) or not domain.strip()):
            errors.append(f"node {i} has invalid failure domain")

    gates = plan.get("gates")
    gates = gates if isinstance(gates, dict) else {}
    for key in REQUIRED_GATES:
        if not isinstance(gates.get(key), bool):
            errors.append(f"missing boolean gate: {key}")
    return errors

def check_readiness(plan: dict) -> list[str]:
    """Inventory assertions only, never proof of live security or approval."""
    errors = check_design(plan)
    nodes = plan.get("nodes")
    if not isinstance(nodes, list) or len(nodes) != 3:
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
    if len(set(domains)) != 3:
        errors.append("three independent failure domains have not been demonstrated")
    gates = plan.get("gates", {})
    if not isinstance(gates, dict):
        gates = {}
    for key in REQUIRED_GATES:
        if gates.get(key) is not True:
            errors.append(f"not approved/verified: {key}")
    return list(dict.fromkeys(errors))

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN)
    parser.add_argument("--require-ready", action="store_true",
                        help="fail if any deployment prerequisite is unverified")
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
    print("READINESS INVENTORY: REVIEWED (not live attestation)" if args.require_ready
          else "DESIGN: VALID (deployment still blocked until --require-ready passes)")
    return 0

if __name__ == "__main__":
    sys.exit(main())
