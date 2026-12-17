"""Codex delegation: gating, sandbox refusal, command flags and event parsing. No model calls."""
import os
import unittest

import helpers  # noqa: F401  (sets test environment)
import codex_delegate as cd

REFUSAL = ("Codex: iOS cannot enforce Codex filesystem or network restrictions; use danger-full-access "
           "within the signed host app sandbox, or an executor that provides the requested sandbox.")


class Scripted:
    """Answers shell commands from a table; records what was sent."""

    def __init__(self, table):
        self.table, self.sent = table, []

    def run(self, command, timeout=50):
        self.sent.append(command)
        for prefix, result in self.table:
            if command.startswith(prefix):
                return dict(result)
        raise AssertionError("unexpected command: " + command)

    def redact(self, text):
        return text


def ok(stdout="", stderr=""):
    return {"status": 0, "stdout": stdout, "stderr": stderr}


IPAD_TODAY = [("codex --version", ok("codex-cli 0.160.0\n")),
              ("codex login status", ok("\nLogged in using ChatGPT\n")),
              ("codex debug prompt-input", {"status": 1, "stdout": "", "stderr": REFUSAL})]


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.pop(k, None) for k in ("IPAD_RELAY_ENABLE_CODEX", "IPAD_RELAY_CODEX_SANDBOX")}

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_disabled_by_default(self):
        t = Scripted(IPAD_TODAY)
        with self.assertRaisesRegex(cd.CodexUnavailable, "disabled"):
            cd.run_task(t, "hello")
        self.assertEqual(t.sent, [])

    def test_blocked_when_ipad_refuses_sandbox(self):
        os.environ["IPAD_RELAY_ENABLE_CODEX"] = "1"
        t = Scripted(IPAD_TODAY)
        out = cd.run_task(t, "hello")
        self.assertEqual(out["state"], "blocked")
        self.assertIn("cannot enforce", out["reason"])
        self.assertFalse(any(c.startswith("codex exec") for c in t.sent))
        self.assertFalse(any("danger" in c for c in t.sent))

    def test_never_danger_full_access(self):
        os.environ["IPAD_RELAY_ENABLE_CODEX"] = "1"
        os.environ["IPAD_RELAY_CODEX_SANDBOX"] = "danger-full-access"
        with self.assertRaises(cd.CodexUnavailable):
            cd.run_task(Scripted(IPAD_TODAY), "hello")
        with self.assertRaises(cd.CodexUnavailable):
            cd.probe(Scripted(IPAD_TODAY), "danger-full-access")

    def test_runs_when_a_sandbox_is_enforced(self):
        os.environ["IPAD_RELAY_ENABLE_CODEX"] = "1"
        events = "\n".join([
            '{"type":"thread.started","thread_id":"x"}',
            '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0}}',
            '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}',
            '{"type":"turn.completed","usage":{"input_tokens":1200,"cached_input_tokens":800,"output_tokens":90}}'])
        t = Scripted([("codex --version", ok("codex-cli 9.0.0")), ("codex login status", ok("Logged in")),
                      ("codex debug prompt-input", ok("[]")), ("mkdir -p", ok()), ("codex exec", ok(events))])
        out = cd.run_task(t, "it's a test; rm -rf /", task_id="t1")
        self.assertEqual(out["state"], "completed")
        self.assertEqual(out["usage"]["input_tokens"], 1200)
        self.assertEqual(out["last_message"], "done")
        self.assertEqual(out["commands"], [{"command": "ls", "exit_code": 0}])
        cmd = t.sent[-1]
        self.assertIn("-s read-only", cmd)
        self.assertIn("--ephemeral", cmd)
        self.assertNotIn("dangerously", cmd)
        self.assertNotIn("approve-for-me", cmd)
        self.assertTrue(cmd.endswith("-- 'it'\"'\"'s a test; rm -rf /'"))

    def test_parse_without_usage(self):
        self.assertIsNone(cd.parse_events("noise\n{bad json\n")["usage"])


if __name__ == "__main__":
    unittest.main()
