"""Run the generated a-Shell commands with the local Python, in a temporary home folder.

python -m unittest discover -s tests
"""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from helpers import run_command
import ipad_commands as ic


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.docs = self.home / "Documents"
        self.jobs = self.docs / ".ipad-relay-jobs"

    def tearDown(self):
        self.tmp.cleanup()

    def run_command(self, command):
        r = run_command(command, self.home)
        return r["status"], r["stdout"], r["stderr"]

    def journal(self, tid):
        return json.loads((self.jobs / f"{tid}.json").read_text(encoding="utf-8"))

    def result(self, tid):
        status, out, err = self.run_command(ic.result_command(tid))
        self.assertEqual(status, 0, err)
        return json.loads(out)

    def test_plain_command(self):
        status, out, _ = self.run_command(ic.python_command('print("é \\"quoted\\" \'single\'")'))
        self.assertEqual((status, out), (0, 'é "quoted" \'single\'\n'))

    def test_success_is_journaled(self):
        code = 'import sys\nif __name__ == "__main__":\n    print(6 * 7)\n    print("warn", file=sys.stderr)'
        status, out, err = self.run_command(ic.journaled_command(code, "ok-1", request_id="req-1"))
        self.assertEqual((status, out, err), (0, "42\n", "warn\n"))
        record = self.result("ok-1")
        self.assertEqual((record["state"], record["status"], record["stdout"], record["stderr"]),
                         ("done", 0, "42\n", "warn\n"))
        self.assertEqual(record["request_id"], "req-1")
        self.assertEqual(ic.outcome_of(record), "completed")
        self.assertLessEqual(record["started"], record["finished"])
        self.assertIn("heartbeat", record)
        self.assertGreaterEqual(record["metrics"]["elapsed_s"], 0)

    def test_exception_and_exit_codes(self):
        cases = [("raise ValueError('boom')", 1, "ValueError: boom"),
                 ("import sys; sys.exit(3)", 3, ""),
                 ("import sys; sys.exit('bad input')", 1, "bad input"),
                 ("import sys; sys.exit()", 0, "")]
        for i, (code, want, text) in enumerate(cases):
            with self.subTest(code=code):
                status, _, err = self.run_command(ic.journaled_command(code, f"exit-{i}"))
                self.assertEqual(status, want)
                self.assertIn(text, err)
                self.assertNotIn("<ipad-relay>", err)
                record = self.journal(f"exit-{i}")
                self.assertEqual((record["state"], record["status"]), ("done", want))
                self.assertEqual(ic.outcome_of(record), "completed" if want == 0 else "failed")

    def test_reused_task_id_is_refused(self):
        self.run_command(ic.journaled_command("print('first')", "same"))
        status, out, err = self.run_command(ic.journaled_command("print('second')", "same"))
        self.assertEqual((status, out), (1, ""))
        self.assertIn("already used", err)
        self.assertEqual(self.journal("same")["stdout"], "first\n")

    def test_missing_task(self):
        record = self.result("never-ran")
        self.assertEqual((record["state"], ic.outcome_of(record)), ("missing", "missing"))

    def test_interrupted_task_is_detected(self):
        self.jobs.mkdir(parents=True)
        (self.jobs / "cut.json").write_text(json.dumps(
            {"task_id": "cut", "state": "running", "pid": -1, "stage": "compute", "heartbeat": time.time() - 30}))
        record = self.result("cut")
        self.assertEqual(record["state"], "interrupted")
        self.assertFalse(record["same_app_process"])
        self.assertGreater(record["seconds_since_heartbeat"], 25)

    def test_journal_redacts_secrets(self):
        self.docs.mkdir(parents=True)
        secret = "S3cretRelayToken_0123456789abcdef"
        (self.docs / ".relay.json").write_text(json.dumps({"port": 8765, "tokens": [{"token": secret}]}))
        code = (f"print('token {secret}')\n"
                "print('-----BEGIN PRIVATE KEY-----\\nMIIabc\\n-----END PRIVATE KEY-----')\n"
                "print('\\x1b[31mred\\x1b[0m')")
        status, out, _ = self.run_command(ic.journaled_command(code, "secret"))
        self.assertEqual(status, 0)
        self.assertIn(secret, out)  # the live stream is redacted by the PC client, not here
        stored = self.journal("secret")["stdout"]
        self.assertNotIn(secret, stored)
        self.assertNotIn("MIIabc", stored)
        self.assertNotIn("\x1b[", stored)
        self.assertIn("[redacted]", stored)
        self.assertIn("[redacted private key]", stored)

    def test_progress_stage_and_checkpoints(self):
        code = ("stage('load')\nprogress(0.5, 'half')\ncheckpoint_save('run-a', {'done': [1, 2]})\n"
                "print(checkpoint_load('run-a'), checkpoint_load('none', 7), TASK_ID, WORKSPACE.endswith('.ipad-relay-work'))")
        status, out, err = self.run_command(ic.journaled_command(code, "prog"))
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "{'done': [1, 2]} 7 prog True\n")
        record = self.journal("prog")
        self.assertEqual((record["stage"], record["progress"], record["progress_message"]), ("load", 0.5, "half"))
        status, out, _ = self.run_command(ic.journaled_command("print(checkpoint_load('run-a'))", "prog-2"))
        self.assertEqual(out, "{'done': [1, 2]}\n")

    def test_journal_truncates_but_stream_does_not(self):
        status, out, _ = self.run_command(ic.journaled_command("print('x' * 40000)", "big"))
        self.assertEqual((status, len(out)), (0, 40001))
        stdout = self.journal("big")["stdout"]
        self.assertTrue(stdout.startswith("x" * ic.OUTPUT_LIMIT))
        self.assertTrue(stdout.endswith("[truncated in journal]"))

    def test_old_journals_are_removed(self):
        self.jobs.mkdir(parents=True)
        old, fresh = self.jobs / "old.json", self.jobs / "fresh.json"
        for f in (old, fresh):
            f.write_text("{}")
        stale = time.time() - (ic.KEEP_DAYS + 1) * 86400
        os.utime(old, (stale, stale))
        self.run_command(ic.journaled_command("pass", "cleanup"))
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_measure_memory(self):
        self.run_command(ic.journaled_command("x = bytearray(5_000_000)", "mem", measure_memory=True))
        self.assertGreater(self.journal("mem")["metrics"]["tracemalloc_peak_bytes"], 4_000_000)

    def test_validation(self):
        for bad in ("", "a/b", "../x", "x" * 65, "id with space"):
            with self.subTest(task_id=bad), self.assertRaises(ValueError):
                ic.journaled_command("pass", bad)
        for code in ("", "   ", "#" * (ic.MAX_SOURCE + 1)):
            with self.subTest(size=len(code)), self.assertRaises(ValueError):
                ic.python_command(code)
        for bad in ("", ".hidden", "a/b", "x" * 65):
            with self.subTest(checkpoint=bad), self.assertRaises(ValueError):
                ic.check_checkpoint_name(bad)
        self.assertRegex(ic.new_task_id(), r"^[0-9a-f]{12}$")


if __name__ == "__main__":
    unittest.main()
