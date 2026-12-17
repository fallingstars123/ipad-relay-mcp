"""generate.ps1 in a temporary LOCALAPPDATA: setup, renewal, rollback, and robustness to the
PowerShell environment it is started from. Windows with OpenSSL only."""
import hashlib
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from helpers import ROOT

OPENSSL = shutil.which("openssl") or os.path.join(os.environ.get("ProgramFiles", ""), "Git", "usr", "bin", "openssl.exe")
# The full path, so a PATH without System32 (some agent sandboxes) still finds Windows PowerShell.
WINPS = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                     "powershell.exe")
PWSH = shutil.which("pwsh")


def environment(update=None, drop=()):
    """os.environ with some variables replaced or removed. Windows variable names are
    case-insensitive and os.environ upper-cases them, so match names case-insensitively;
    a plain dict(os.environ, PSModulePath=...) would leave the old value in place."""
    names = {k.upper() for k in (update or {})} | {k.upper() for k in drop}
    env = {k: v for k, v in os.environ.items() if k.upper() not in names}
    env.update(update or {})
    return env

# A stand-in for PowerShell 7's Microsoft.PowerShell.Utility: Windows PowerShell 5.1 cannot load it,
# which is what happens when 5.1 inherits PowerShell 7's PSModulePath.
PS7_UTILITY = """@{
    GUID = '1da87e53-152b-403e-98dc-74d7b4d63d59'
    ModuleVersion = '7.0.0.0'
    PowerShellVersion = '7.0'
    CompatiblePSEditions = @('Core')
    NestedModules = @('Microsoft.PowerShell.Commands.Utility.dll')
    CmdletsToExport = @('Get-FileHash')
}
"""


@unittest.skipUnless(sys.platform == "win32" and os.path.exists(OPENSSL), "needs Windows and OpenSSL")
class GenerateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "aShellRelay"

    def tearDown(self):
        self.tmp.cleanup()

    def ps(self, *args, shell=WINPS, env_update=None, drop=(), local=None):
        env = environment(dict(env_update or {}, LOCALAPPDATA=local or self.tmp.name), drop)
        return subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                               str(ROOT / "generate.ps1"), *args], capture_output=True, text=True, env=env,
                              cwd=self.tmp.name, timeout=180, encoding="utf-8", errors="replace")

    def check_setup(self, name, **kw):
        local = Path(self.tmp.name) / name
        local.mkdir()
        out = self.ps(local=str(local), **kw)
        self.assertEqual(out.returncode, 0, f"{name}: {out.stderr[-800:]}")
        der = local / "aShellRelay" / ".relay-client-ca.der"
        expected = hashlib.sha256(der.read_bytes()).hexdigest().upper()
        shown = re.search(r"SHA256 ([0-9A-F]{64})", out.stdout)
        self.assertIsNotNone(shown, f"{name}: no fingerprint in output")
        self.assertEqual(shown.group(1), expected, name)

    def test_fingerprint_in_different_powershell_environments(self):
        mods = Path(self.tmp.name) / "ps7-modules"
        fake = mods / "Microsoft.PowerShell.Utility" / "7.0.0.0"
        fake.mkdir(parents=True)
        (fake / "Microsoft.PowerShell.Utility.psd1").write_text(PS7_UTILITY, encoding="utf-8")
        inherited = str(mods) + os.pathsep + os.environ.get("PSModulePath", "")
        # Show the environment really is hostile: Get-FileHash cannot load there.
        probe = subprocess.run([WINPS, "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; Get-FileHash $PSHOME\\powershell.exe"],
                               capture_output=True, text=True, env=environment({"PSModulePath": inherited}),
                               timeout=60, encoding="utf-8", errors="replace")
        self.assertNotEqual(probe.returncode, 0)
        self.check_setup("default")
        self.check_setup("ps7-module-path-inherited", env_update={"PSModulePath": inherited})
        self.check_setup("no-module-path", drop=("PSModulePath",))
        if PWSH:
            self.check_setup("pwsh", shell=PWSH)
            self.check_setup("pwsh-with-5.1-path", shell=PWSH,
                             env_update={"PSModulePath": os.environ.get("PSModulePath", "")})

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
