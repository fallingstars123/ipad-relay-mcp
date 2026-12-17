"""Recovery rules for lost responses, and local execution."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from helpers import FakeTransport
import executor

COUNT = ("import os\np = os.path.join(os.path.expanduser('~'), 'runs.txt')\n"
         "open(p, 'a').write('x')\nprint('ran')")


class IpadRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        os.environ["IPAD_RELAY_HOME"] = str(self.home / "pc")

    def tearDown(self):
        os.environ.pop("IPAD_RELAY_HOME", None)
        self.tmp.cleanup()

    def runs(self):
        p = self.home / "runs.txt"
        return len(p.read_text()) if p.exists() else 0

    def test_normal_run(self):
        out = executor.run_ipad(FakeTransport(self.home), COUNT, "t-ok", fetch_metrics=True)
        self.assertEqual((out["state"], out["outcome"], out["stdout"]), ("done", "completed", "ran\n"))
        self.assertIn("elapsed_s", out["metrics"])
        self.assertEqual(self.runs(), 1)

    def test_lost_response_is_recovered_without_rerun(self):
        t = FakeTransport(self.home, ["lost"])
        out = executor.run_ipad(t, COUNT, "t-lost")
        self.assertEqual((out["outcome"], out["stdout"], out["recovered"]), ("completed", "ran\n", True))
        self.assertEqual(self.runs(), 1)
        self.assertEqual(t.calls, ["lost", "ok"])

    def test_lost_before_start_is_resent_once(self):
        t = FakeTransport(self.home, ["drop"])
        out = executor.run_ipad(t, COUNT, "t-drop")
        self.assertEqual((out["outcome"], out["recovered"]), ("completed", True))
        self.assertEqual(self.runs(), 1)
        self.assertEqual(t.calls, ["drop", "ok", "ok"])

    def test_never_starting_twice_gives_unknown(self):
        t = FakeTransport(self.home, ["drop", "ok", "drop", "ok"])
        out = executor.run_ipad(t, COUNT, "t-drop2")
        self.assertEqual(out["outcome"], "unknown")
        self.assertEqual(self.runs(), 0)

    def test_busy_reader_means_unknown_not_failure(self):
        t = FakeTransport(self.home, ["drop", "busy"])
        out = executor.run_ipad(t, COUNT, "t-busy")
        self.assertEqual(out["outcome"], "unknown")
        self.assertIn("still", out["error"])
        self.assertEqual(self.runs(), 0)

    def test_unavailable_is_not_sent(self):
        out = executor.run_ipad(FakeTransport(self.home, ["down"]), COUNT, "t-down")
        self.assertEqual(out["outcome"], "unavailable")
        self.assertEqual(self.runs(), 0)

    def test_reused_id_returns_original_result(self):
        executor.run_ipad(FakeTransport(self.home), COUNT, "t-dup")
        out = executor.run_ipad(FakeTransport(self.home), "print('other')", "t-dup")
        self.assertEqual((out["outcome"], out["stdout"]), ("completed", "ran\n"))
        self.assertEqual(self.runs(), 1)

    def test_token_redacted(self):
        t = FakeTransport(self.home)
        out = executor.run_ipad(t, f"print('{t.token}')", "t-tok")
        self.assertEqual(out["stdout"], "[redacted]\n")


class LocalRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["IPAD_RELAY_HOME"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("IPAD_RELAY_HOME", None)
        self.tmp.cleanup()

    def test_success_with_metrics_and_helpers(self):
        code = ("stage = None\nprogress(1.0, 'done')\ncheckpoint_save('c1', [1])\n"
                "print(checkpoint_load('c1'), TASK_ID)")
        out = executor.run_local(code, "l-ok", measure=True)
        self.assertEqual((out["outcome"], out["stdout"]), ("completed", "[1] l-ok\n"))
        self.assertGreater(out["metrics"]["peak_bytes"], 1_000_000)
        self.assertIn("tracemalloc_peak_bytes", out["metrics"])
        self.assertFalse(list(Path(self.tmp.name).glob("irl-*.json")))

    def test_failure_and_timeout(self):
        out = executor.run_local("raise RuntimeError('nope')", "l-bad")
        self.assertEqual((out["outcome"], out["status"]), ("failed", 1))
        self.assertIn("RuntimeError: nope", out["stderr"])
        out = executor.run_local("import time\ntime.sleep(30)", "l-slow", timeout=1)
        self.assertEqual(out["outcome"], "failed")
        self.assertIn("exceeded", out["error"])

    def test_cancel(self):
        result = {}
        th = threading.Thread(target=lambda: result.update(executor.run_local(
            "import time\ntime.sleep(30)", "l-cancel")))
        th.start()
        for _ in range(100):
            if executor.LOCAL_RUNS.cancel("l-cancel"):
                break
            time.sleep(0.05)
        th.join(20)
        self.assertEqual(result["outcome"], "cancelled")


if __name__ == "__main__":
    unittest.main()
