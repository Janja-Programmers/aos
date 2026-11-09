#!/usr/bin/env python3
"""Contract tests for the fail-closed production Maps cluster inventory."""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "ci/validate_opensearch_plan.py"
spec = importlib.util.spec_from_file_location("validate_opensearch_plan", MODULE)
assert spec and spec.loader
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)
BASE = json.loads((ROOT / "infra/maps/opensearch/production-inventory.json").read_text())

class TestOpenSearchPlan(unittest.TestCase):
    def test_current_design_is_valid_but_unapproved(self):
        self.assertEqual(validator.check_design(BASE), [])
        findings = validator.check_readiness(BASE)
        self.assertTrue(findings)
        self.assertTrue(any("not independently verified" in item for item in findings))

    def test_only_full_independent_verified_cluster_passes(self):
        p = copy.deepcopy(BASE)
        for index, node in enumerate(p["nodes"]):
            node.update(
                name=f"maps-node-{index+1}",
                private_ip=f"10.77.40.{10+index}",
                failure_domain=f"independent-domain-{index+1}",
                data_path="/srv/aos/maps/opensearch",
                status="verified",
            )
        p["gates"] = {key: True for key in validator.REQUIRED_GATES}
        self.assertEqual(validator.check_readiness(p), [])

    def test_rejects_insufficient_failure_domains(self):
        p = copy.deepcopy(BASE)
        for index, node in enumerate(p["nodes"]):
            node.update(private_ip=f"10.77.40.{10+index}", failure_domain="same-rack",
                        data_path="/srv/aos/maps/opensearch", status="verified")
        p["gates"] = {key: True for key in validator.REQUIRED_GATES}
        self.assertIn("three independent failure domains have not been demonstrated",
                      validator.check_readiness(p))

    def test_rejects_duplicate_private_ip(self):
        p = copy.deepcopy(BASE)
        p["nodes"][1]["private_ip"] = "10.77.40.10"
        self.assertTrue(any("duplicated" in x for x in validator.check_design(p)))

    def test_rejects_disabled_security_and_demo_credentials(self):
        p = copy.deepcopy(BASE)
        p["security"]["http_tls_required"] = False
        p["security"]["demo_certificates_allowed"] = True
        self.assertTrue(any("http_tls_required" in x for x in validator.check_design(p)))
        self.assertTrue(any("demo_certificates_allowed" in x for x in validator.check_design(p)))

    def test_rejects_node_count_less_than_three(self):
        p = copy.deepcopy(BASE)
        p["nodes"] = p["nodes"][:1]
        self.assertTrue(validator.check_readiness(p))

if __name__ == "__main__":
    unittest.main()
