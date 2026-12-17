"""generate.ps1 in a temporary LOCALAPPDATA: setup, renewal, rollback. Windows with OpenSSL only."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from helpers import ROOT

OPENSSL = shutil.which("openssl") or os.path.join(os.environ.get("ProgramFiles", ""), "Git", "usr", "bin", "openssl.exe")


@unittest.skipUnless(sys.platform == "win32" and os.path.exists(OPENSSL), "needs Windows and OpenSSL")
class GenerateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "aShellRelay"

    def tearDown(self):
        self.tmp.cleanup()

    def ps(self, *args):
        env = dict(os.environ, LOCALAPPDATA=self.tmp.name)
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                               str(ROOT / "generate.ps1"), *args], capture_output=True, text=True, env=env,
                              cwd=self.tmp.name, timeout=180)

    def test_setup_renew_rollback(self):
        self.assertEqual(self.ps().returncode, 0)
        original = (self.base / "client.pem").read_text()
        self.assertNotEqual(self.ps().returncode, 0)  # refuses to overwrite
        renew = self.ps("-Renew")
        self.assertEqual(renew.returncode, 0, renew.stderr)
        renewed = (self.base / "client.pem").read_text()
        self.assertNotEqual(renewed, original)
        self.assertFalse(list(self.base.glob("client.new.*")))
        back = self.ps("-Rollback")
        self.assertEqual(back.returncode, 0, back.stderr)
        self.assertEqual((self.base / "client.pem").read_text(), original)
        self.assertEqual(len(list(self.base.glob("client.pem.*.rolledback"))), 1)
        again = self.ps("-Rollback")  # no backup left
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual((self.base / "client.pem").read_text(), original)

    def test_flags_conflict(self):
        self.assertNotEqual(self.ps("-Renew", "-Rollback").returncode, 0)


if __name__ == "__main__":
    unittest.main()
