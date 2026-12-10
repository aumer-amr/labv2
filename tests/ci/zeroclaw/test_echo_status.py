import json
import sys
import tomllib
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[3] / "kubernetes/apps/ai/zeroclaw/workflow"
sys.path.insert(0, str(WORKFLOW))
from echo_status import project


class EchoStatusTests(unittest.TestCase):
    def setUp(self):
        self.raw = {"kind": "Deployment", "metadata": {"name": "echo", "namespace": "network",
                    "generation": 10, "annotations": {"helm-values": "synthetic-private"}},
                    "spec": {"replicas": 2, "template": {"env": "synthetic-private"}},
                    "status": {"observedGeneration": 10, "readyReplicas": 2,
                               "conditions": [{"message": "synthetic-private"}]}}

    def test_only_fixed_identity_and_integer_fields_leave_reader(self):
        self.assertEqual(project(self.raw), {"workload": "echo", "namespace": "network", "generation": 10,
                         "observedGeneration": 10, "desired": 2, "ready": 2, "updated": 0, "available": 0})
        self.assertNotIn("synthetic-private", json.dumps(project(self.raw)))
        self.raw["status"]["readyReplicas"] = "synthetic-private"
        with self.assertRaises(ValueError):
            project(self.raw)

    def test_other_workload_is_rejected(self):
        self.raw["metadata"]["name"] = "other"
        with self.assertRaises(ValueError):
            project(self.raw)

    def test_pilot_has_one_fixed_tool(self):
        config = tomllib.loads((WORKFLOW.parent / "app/config/config.toml").read_text())
        agent = config["agents"]["echo_pilot"]
        profile = config["risk_profiles"][agent["risk_profile"]]
        self.assertEqual([t for t in profile["allowed_tools"] if not t.startswith("memini_echo_pilot__")],
                         ["echo_reader__echo_status"])
        self.assertEqual(profile["allowed_commands"], [])
        self.assertFalse(agent["delegate_same_risk_profile"])
        self.assertEqual(agent["mcp_bundles"], ["echo_pilot", "memini_echo_pilot"])
        self.assertEqual(config["mcp_bundles"]["echo_pilot"]["servers"], ["echo_reader"])
