#!/usr/bin/env python3
"""Contract tests for explicit, fail-closed production Maps availability modes."""

from __future__ import annotations

import copy
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "ci/validate_opensearch_plan.py"
spec = importlib.util.spec_from_file_location("validate_opensearch_plan", MODULE)
assert spec and spec.loader
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)
BASE = json.loads((ROOT / "infra/maps/opensearch/production-inventory.json").read_text())


def complete(mode: str = "single_host_initial") -> dict:
	plan = copy.deepcopy(BASE)
	plan["deployment_mode"] = mode
	if mode == "independent_cluster":
		plan["nodes"] = [
			{
				**copy.deepcopy(BASE["nodes"][0]),
				"name": f"maps-node-{i + 1}",
				"private_ip": f"10.77.40.{10 + i}",
				"failure_domain": f"independent-domain-{i + 1}",
			}
			for i in range(3)
		]
	for node in plan["nodes"]:
		node["status"] = "verified"
	plan["gates"] = {key: True for key in validator.required_gates(mode)}
	plan["availability"]["rto_minutes"] = 240
	plan["availability"]["rpo_minutes"] = 60
	plan["availability"]["degraded_mode_documented"] = True
	return plan


class TestOpenSearchPlan(unittest.TestCase):
	def test_current_single_host_plan_is_valid_but_unapproved(self) -> None:
		self.assertEqual(BASE["deployment_mode"], "single_host_initial")
		self.assertEqual(len(BASE["nodes"]), 1)
		self.assertTrue(BASE["availability"]["single_host_outage_accepted"])
		self.assertEqual(validator.check_design(BASE), [])
		findings = validator.check_readiness(BASE)
		self.assertTrue(any("not independently verified" in item for item in findings))
		self.assertTrue(any("RTO" in item for item in findings))
		self.assertTrue(any("host_loss_recovery_rehearsed" in item for item in findings))
		self.assertTrue(any("index_import_rehearsed" in item for item in findings))

	def test_only_fully_attested_single_host_plan_can_pass_inventory(self) -> None:
		plan = complete()
		self.assertEqual(validator.check_design(plan), [])
		self.assertEqual(validator.check_readiness(plan), [])
		for flag in (
			"snapshot_restore_tested",
			"host_loss_recovery_rehearsed",
			"deployment_template_verified",
			"security_roles_verified",
			"production_approval_recorded",
			"private_network_connectivity_verified",
		):
			bad = copy.deepcopy(plan)
			bad["gates"][flag] = False
			self.assertIn(f"not approved/verified: {flag}", validator.check_readiness(bad))

	def test_single_host_cannot_skip_outage_acceptance_or_recovery_objectives(self) -> None:
		for field, value in (
			("single_host_outage_accepted", False),
			("scale_out_target", "never"),
			("degraded_mode_documented", None),
			("rto_minutes", True),
			("rpo_minutes", -1),
		):
			bad = complete()
			bad["availability"][field] = value
			self.assertTrue(validator.check_design(bad), field)
		for field, value in (
			("rto_minutes", None),
			("rpo_minutes", None),
			("degraded_mode_documented", False),
		):
			bad = complete()
			bad["availability"][field] = value
			self.assertTrue(validator.check_readiness(bad), field)

	def test_three_independent_verified_nodes_remain_future_target(self) -> None:
		plan = complete("independent_cluster")
		self.assertEqual(validator.check_design(plan), [])
		self.assertEqual(validator.check_readiness(plan), [])
		for node in plan["nodes"]:
			node["failure_domain"] = "same-rack"
		self.assertIn(
			"three independent failure domains have not been demonstrated",
			validator.check_readiness(plan),
		)

	def test_rejects_unreviewed_modes_counts_and_gate_shortcuts(self) -> None:
		plan = complete()
		plan["deployment_mode"] = "temporary_debug"
		self.assertTrue(validator.check_design(plan))
		for invalid in ([], {}, 0, None):
			plan = complete()
			plan["deployment_mode"] = invalid
			self.assertTrue(validator.check_design(plan))
			self.assertTrue(validator.check_readiness(plan))
		plan = complete()
		plan["nodes"] = plan["nodes"] * 3
		self.assertTrue(validator.check_design(plan))
		plan = complete("independent_cluster")
		plan["nodes"] = plan["nodes"][:1]
		self.assertTrue(validator.check_design(plan))
		plan = complete()
		plan["gates"]["inter_node_connectivity_verified"] = True
		self.assertTrue(validator.check_design(plan))
		plan = complete()
		del plan["gates"]["snapshot_restore_tested"]
		self.assertTrue(validator.check_design(plan))

	def test_rejects_duplicate_addresses_and_disabled_security(self) -> None:
		plan = complete("independent_cluster")
		plan["nodes"][1]["private_ip"] = plan["nodes"][0]["private_ip"]
		self.assertTrue(any("duplicated" in item for item in validator.check_design(plan)))
		plan = complete()
		plan["security"]["http_tls_required"] = False
		plan["security"]["demo_certificates_allowed"] = True
		self.assertTrue(any("http_tls_required" in item for item in validator.check_design(plan)))
		self.assertTrue(any("demo_certificates_allowed" in item for item in validator.check_design(plan)))


if __name__ == "__main__":
	unittest.main()
