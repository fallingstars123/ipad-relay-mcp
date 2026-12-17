"""register_codex.py edits only its own section, keeps a backup and rolls back."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import ROOT

CONFIG = """model = "x"

[mcp_servers.other]
command = 'a'

[mcp_servers.ipad_relay]
command = 'old-python'
args = ["-B", 'old\\\\ipad_mcp.py']

[mcp_servers.ipad_relay.env]
IPAD_IP = '10.0.0.9'

[profiles.fast]
model = "y"
"""


class RegisterTests(unittest.TestCase):
    def run_script(self, home, *args, ip="192.168.1.20"):
        env = dict(os.environ, CODEX_HOME=str(home), IPAD_IP=ip)
        env.pop("IPAD_RELAY_LOCAL_PYTHON", None)
        env.pop("IPAD_RELAY_UNITY_PROJECTS", None)
        return subprocess.run([sys.executable, str(ROOT / "register_codex.py"), "--venv-python", sys.executable, *args],
                              capture_output=True, text=True, env=env)

    def test_rewrite_backup_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = home / "config.toml"
            cfg.write_text(CONFIG, encoding="utf-8")
            dry = self.run_script(home, "--dry-run")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertEqual(cfg.read_text(encoding="utf-8"), CONFIG)
            done = self.run_script(home)
            self.assertEqual(done.returncode, 0, done.stderr)
            text = cfg.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.other]\ncommand = 'a'", text)
            self.assertIn('[profiles.fast]\nmodel = "y"', text)
            self.assertIn("IPAD_IP = '192.168.1.20'", text)
            self.assertNotIn("old-python", text)
            self.assertNotIn("10.0.0.9", text)
            self.assertEqual(text.count("[mcp_servers.ipad_relay]"), 1)
            self.assertEqual(len(list(home.glob("config.toml.bak-*"))), 1)
            back = self.run_script(home, "--rollback")
            self.assertEqual(back.returncode, 0, back.stderr)
            self.assertEqual(cfg.read_text(encoding="utf-8"), CONFIG)

    def test_keeps_line_endings_byte_for_byte(self):
        for eol in ("\n", "\r\n"):
            with self.subTest(eol=repr(eol)), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                original = CONFIG.replace("\n", eol).encode("utf-8")
                (home / "config.toml").write_bytes(original)
                self.assertEqual(self.run_script(home).returncode, 0)
                data = (home / "config.toml").read_bytes()
                head = original.split(b"[mcp_servers.ipad_relay]")[0]
                tail = original[original.index(b"[profiles.fast]"):]
                self.assertTrue(data.startswith(head) and data.endswith(tail))
                if eol == "\n":
                    self.assertNotIn(b"\r\n", data)
                self.assertEqual(self.run_script(home, "--rollback").returncode, 0)
                self.assertEqual((home / "config.toml").read_bytes(), original)

    def test_unity_projects_are_validated_kept_and_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            proj = home / "My Game & Co"
            (proj / "ProjectSettings").mkdir(parents=True)
            (proj / "Assets").mkdir()
            (proj / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.23f1\n")
            (home / "config.toml").write_text(CONFIG, encoding="utf-8")
            bad = self.run_script(home, "--unity-projects", str(home))
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("Not a Unity project", bad.stderr)
            self.assertEqual((home / "config.toml").read_text(encoding="utf-8"), CONFIG)
            self.assertEqual(self.run_script(home, "--unity-projects", str(proj)).returncode, 0)
            line = f"IPAD_RELAY_UNITY_PROJECTS = '{proj.resolve()}'"
            self.assertIn(line, (home / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(self.run_script(home).returncode, 0)  # not given: kept
            self.assertIn(line, (home / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(self.run_script(home, "--unity-projects", "").returncode, 0)  # cleared
            self.assertNotIn("IPAD_RELAY_UNITY_PROJECTS", (home / "config.toml").read_text(encoding="utf-8"))

    def test_refuses_public_ip(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.toml").write_text(CONFIG, encoding="utf-8")
            out = self.run_script(Path(tmp), ip="8.8.8.8")
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("private", out.stderr)


if __name__ == "__main__":
    unittest.main()
