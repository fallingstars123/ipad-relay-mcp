"""Run the generated a-Shell commands with the local Python, in a temporary home folder.

python -m unittest discover -s tests
"""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ipad_commands as ic  # noqa: E402


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.jobs = self.home / "Documents" / ".ipad-relay-jobs"

    def tearDown(self):
        self.tmp.cleanup()

    def run_command(self, command):
        argv = shlex.split(command)
        self.assertEqual(argv[:2], ["python3", "-c"])
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), PYTHONIOENCODING="utf-8")
        done = subprocess.run([sys.executable, "-c", argv[2]], capture_output=True, text=True,
                              encoding="utf-8", env=env, timeout=60)
        return done.returncode, done.stdout, done.stderr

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
        status, out, err = self.run_command(ic.journaled_command(code, "ok-1"))
        self.assertEqual((status, out, err), (0, "42\n", "warn\n"))
        record = self.result("ok-1")
        self.assertEqual((record["state"], record["status"], record["stdout"], record["stderr"]),
                         ("done", 0, "42\n", "warn\n"))
        self.assertLessEqual(record["started"], record["finished"])
        self.assertIn("now", record)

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
                record = self.journal(f"exit-{i}")
                self.assertEqual((record["state"], record["status"]), ("done", want))
                self.assertIn(text, record["stderr"])

    def test_reused_task_id_is_refused(self):
        self.run_command(ic.journaled_command("print('first')", "same"))
        status, out, err = self.run_command(ic.journaled_command("print('second')", "same"))
        self.assertEqual((status, out), (1, ""))
        self.assertIn("already used", err)
        self.assertEqual(self.journal("same")["stdout"], "first\n")

    def test_missing_task(self):
        self.assertEqual(self.result("never-ran")["state"], "missing")

    def test_journal_truncates_but_stream_does_not(self):
        code = "print('x' * 40000)"
        status, out, _ = self.run_command(ic.journaled_command(code, "big"))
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

    def test_validation(self):
        for bad in ("", "a/b", "../x", "x" * 65, "id with space"):
            with self.subTest(task_id=bad), self.assertRaises(ValueError):
                ic.journaled_command("pass", bad)
        for code in ("", "   ", "#" * (ic.MAX_SOURCE + 1)):
            with self.subTest(size=len(code)), self.assertRaises(ValueError):
                ic.python_command(code)
        self.assertRegex(ic.new_task_id(), r"^[0-9a-f]{12}$")


if __name__ == "__main__":
    unittest.main()
