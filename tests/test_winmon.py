"""Windows monitor: read-only smoke tests against the real system, plus parsing helpers."""
import os
import subprocess
import sys
import time
import unittest

from helpers import ROOT  # noqa: F401

if os.name == "nt":
    import winmon


@unittest.skipUnless(os.name == "nt", "Windows only")
class WinmonTests(unittest.TestCase):
    def test_memory_status_is_consistent(self):
        m = winmon.memory_status()
        self.assertGreater(m["physical_total"], 0)
        self.assertLessEqual(m["physical_available"], m["physical_total"])
        self.assertEqual(m["physical_used"], m["physical_total"] - m["physical_available"])
        self.assertLessEqual(m["commit_total"], m["commit_limit"])
        self.assertEqual(m["commit_headroom"], m["commit_limit"] - m["commit_total"])
        self.assertTrue(0 <= m["load_percent"] <= 100)

    def test_own_process_and_child_tree(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], stdin=subprocess.DEVNULL)
        try:
            time.sleep(0.5)
            table = winmon.process_table()
            self.assertIn(os.getpid(), table)
            me = winmon.process_details(os.getpid(), command_line=True)
            self.assertGreater(me["private_bytes"], 0)
            self.assertIn("python", (me.get("image") or "").lower())
            self.assertIn("unittest", me.get("command_line") or "")  # how this test was started
            details = {p: winmon.process_details(p) for p in (os.getpid(), child.pid)}
            self.assertIn(child.pid, winmon.descendants(table, os.getpid(), details))
        finally:
            child.kill()
            child.wait()

    def test_reused_pid_guard(self):
        table = {1: {"pid": 1, "ppid": 0, "name": "a"}, 2: {"pid": 2, "ppid": 1, "name": "b"}}
        details = {1: {"created": 200.0}, 2: {"created": 100.0}}  # "child" is older than its parent
        self.assertEqual(winmon.descendants(table, 1, details), [1])
        self.assertEqual(sorted(winmon.descendants(table, 1)), [1, 2])

    def test_pdh_counters(self):
        sample, missing = winmon.pdh_sample(["pages_input", "disk_idle"], interval=0.2)
        self.assertEqual(missing, [])
        self.assertIsNotNone(winmon._first(sample["pages_input"]))

    def test_private_working_sets_pairs_by_position(self):
        sample = {"proc_id": [("python", 10.0), ("python", 20.0), ("Idle", 0.0)],
                  "proc_private_ws": [("python", 1000.0), ("python", 2000.0), ("Idle", 8.0)]}
        self.assertEqual(winmon.private_working_sets(sample), {10: 1000, 20: 2000})  # Idle and _Total skipped
        sample["proc_id"].append(("x", 5.0))
        self.assertEqual(winmon.private_working_sets(sample), {})  # unequal arrays are never paired

    def test_cpu_percent(self):
        a = winmon.cpu_times()
        time.sleep(0.2)
        pct = winmon.cpu_percent(a, winmon.cpu_times())
        self.assertTrue(pct is None or 0 <= pct <= 100)


if __name__ == "__main__":
    unittest.main()
