"""Capability registry and resource snapshots."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from helpers import FakeTransport
import capabilities as cap
import executor
import resources


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.reg = cap.Registry(Path(self.tmp.name) / "caps.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_fingerprint_and_age_invalidate(self):
        self.reg.record("ipad", "fp1", {"numpy_linalg": {"ok": True}, "pandas_basic": {"ok": False}})
        self.assertTrue(self.reg.has("ipad", "numpy_linalg", "fp1"))
        self.assertFalse(self.reg.has("ipad", "pandas_basic", "fp1"))
        self.assertIsNone(self.reg.has("ipad", "numpy_linalg", "fp2"))  # environment changed
        self.assertIsNone(self.reg.has("ipad", "sklearn_knn", "fp1"))  # never tested
        self.assertIsNone(self.reg.has("ipad", "numpy_linalg", "fp1", max_age_s=-1))  # stale
        self.reg.record("ipad", "fp2", {"numpy_linalg": {"ok": True}})
        self.assertIsNone(self.reg.has("ipad", "pandas_basic", "fp2"))  # old results dropped

    def test_unknown_test_rejected(self):
        with self.assertRaises(ValueError):
            cap.test_code(["nope"], "x")

    def test_probe_on_fake_ipad_and_local(self):
        tmp = Path(self.tmp.name)
        os.environ["IPAD_RELAY_HOME"] = str(tmp / "pc")
        try:
            t = FakeTransport(tmp)
            from ipad_commands import python_command
            entry = cap.probe_device("ipad", lambda code, tid: executor.run_ipad(t, code, tid),
                                     lambda code: t.run(python_command(code))["stdout"], self.reg,
                                     groups=["tables"])
            self.assertIn("pandas_basic", entry["results"])
            self.assertIn("fingerprint", entry)
            self.assertEqual(entry["environment"]["python"], sys.version.split()[0])
        finally:
            os.environ.pop("IPAD_RELAY_HOME", None)


class SnapshotTests(unittest.TestCase):
    def check_metrics(self, node):
        if isinstance(node, dict) and "source" in node and "value" in node:
            self.assertIn(node["source"], ("measured", "estimated", "unavailable"))
            if node["source"] == "unavailable":
                self.assertIsNone(node["value"])
                self.assertTrue(node.get("note"))
        elif isinstance(node, dict):
            for v in node.values():
                self.check_metrics(v)
        elif isinstance(node, list):
            for v in node:
                self.check_metrics(v)

    def test_pc_snapshot(self):
        snap = resources.pc_snapshot(top=3)
        self.check_metrics(snap)
        if sys.platform == "win32":
            mem = snap["memory"]
            self.assertGreater(mem["total_bytes"]["value"], mem["available_bytes"]["value"])
            self.assertLessEqual(len(snap["top_processes"]["value"]), 3)
        flat = resources.compact(snap)
        self.assertEqual(flat["device"], "pc")

    def test_ipad_probe_runs_and_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = resources.ipad_snapshot(FakeTransport(tmp), latency_samples=1)
        self.check_metrics(snap)
        self.assertEqual(snap["relay_round_trip_s"]["source"], "measured")
        self.assertEqual(snap["app_process_memory"]["source"], "unavailable")


if __name__ == "__main__":
    unittest.main()
