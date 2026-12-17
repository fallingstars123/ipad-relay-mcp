"""Test helpers: run generated a-Shell commands with the local Python in a fake iPad home."""
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# relay_client reads LOCALAPPDATA at import; give non-Windows runs a harmless value.
os.environ.setdefault("LOCALAPPDATA", tempfile.gettempdir())
os.environ["IPAD_RELAY_LOG_LEVEL"] = "OFF"  # keep tests from holding log files open

import relay_client  # noqa: E402


def run_command(command, home, timeout=60):
    """Execute a `python3 -c ...` Relay command locally with HOME set to `home`."""
    argv = shlex.split(command)
    if argv and argv[0] == "echo":
        return {"stdout": " ".join(argv[1:]) + "\n", "stderr": "", "status": 0}
    assert argv[:2] == ["python3", "-c"], argv[:2]
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING="utf-8")
    # Pass the script on stdin: Windows caps command lines at 32 KB, the Relay does not.
    done = subprocess.run([sys.executable, "-"], input=argv[2], capture_output=True, text=True,
                          encoding="utf-8", env=env, timeout=timeout)
    return {"stdout": done.stdout, "stderr": done.stderr, "status": done.returncode}


class FakeTransport:
    """Stands in for RelayTransport. `plan` is a list of actions, one per call:
    "ok" run normally, "lost" run then raise RelayOutcomeUnknown (response lost),
    "drop" raise RelayOutcomeUnknown without running (lost before start),
    "down" raise RelayUnavailable, "busy" raise RelayOutcomeUnknown (reader timed out)."""

    def __init__(self, home, plan=None, token="T" * 40):
        self.home = Path(home)
        self.plan = list(plan or [])
        self.token = token
        self.calls = []

    def run(self, command, timeout=50):
        action = self.plan.pop(0) if self.plan else "ok"
        self.calls.append(action)
        if action == "down":
            raise relay_client.RelayUnavailable("Cannot reach Relay (test)")
        if action in ("drop", "busy"):
            raise relay_client.RelayOutcomeUnknown("No complete response (test)")
        result = run_command(command, self.home)
        if action == "lost":
            raise relay_client.RelayOutcomeUnknown("No complete response (test)")
        return result

    def redact(self, text):
        return text.replace(self.token, "[redacted]") if text else text
