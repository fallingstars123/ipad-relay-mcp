"""Experimental: hand a task from desktop Codex to the Codex CLI on the iPad.

Disabled by default and, on current iPadOS, blocked even when enabled.

Evidence (Codex CLI 0.160.0 in a-Shell): `codex sandbox ...` reports that it "is not
supported on this operating system", and any read-only or workspace-write run is refused
with "iOS cannot enforce Codex filesystem or network restrictions; use danger-full-access
...". danger-full-access would let the agent read everything in the a-Shell container,
including ~/Documents/.relay.json, which holds the Relay token. This module never requests
danger-full-access, never passes --dangerously-* or --approve-for-me, and never falls back
to a weaker sandbox after a refusal. It checks isolation before every task, so the tool can
start working only if a future Codex release can enforce a sandbox on iOS.

What runs where, when a task is allowed:
  inference   OpenAI's cloud, through the Codex account signed in on the iPad
  local work  the Codex process and any commands it runs, on the iPad, inside the sandbox
"""
import json
import os
import shlex
import time
import uuid

import relay_config
from ipad_commands import WORK_DIR, check_task_id

SANDBOXES = ("read-only", "workspace-write")
MAX_PROMPT = 8000
REFUSAL_MARKERS = ("cannot enforce", "not supported on this operating system")
INFERENCE_NOTE = ("Model inference runs in OpenAI's cloud on the Codex account signed in on the iPad; "
                  "only the Codex process and its tool commands run on the iPad.")


class CodexUnavailable(RuntimeError):
    pass


def enabled():
    return relay_config.flag("IPAD_RELAY_ENABLE_CODEX")


def requested_sandbox():
    mode = os.environ.get("IPAD_RELAY_CODEX_SANDBOX", "read-only").strip() or "read-only"
    if mode not in SANDBOXES:
        raise CodexUnavailable(f"IPAD_RELAY_CODEX_SANDBOX must be one of {SANDBOXES}; "
                               "danger-full-access is never used")
    return mode


def probe(transport, sandbox="read-only"):
    """Check, without any model call, whether Codex on the iPad can enforce `sandbox`.

    `codex debug prompt-input` only renders the prompt locally; it validates the sandbox
    setting first, which is what this probe relies on."""
    if sandbox not in SANDBOXES:
        raise CodexUnavailable("only read-only or workspace-write can be probed")
    report = {"sandbox": sandbox, "checked": time.time()}
    version = transport.run("codex --version", 20)
    if version["status"] != 0:
        report.update(installed=False, isolation="unavailable", reason="codex is not installed on the iPad")
        return report
    report["version"] = version["stdout"].strip()
    login = transport.run("codex login status", 20)
    report["logged_in"] = login["status"] == 0 and "logged in" in (login["stdout"] + login["stderr"]).lower()
    check = transport.run(f'codex debug prompt-input -c sandbox_mode="{sandbox}" probe', 30)
    text = (check["stdout"] + check["stderr"]).strip()
    refused = check["status"] != 0 and any(m in text.lower() for m in REFUSAL_MARKERS)
    if refused:
        report.update(isolation="unavailable",
                      reason="Codex on the iPad refused the sandbox: " + transport.redact(text)[:300])
    elif check["status"] != 0:
        report.update(isolation="unknown", reason="sandbox check failed: " + transport.redact(text)[:300])
    else:
        report.update(isolation="enforced_by_codex", reason="Codex accepted the sandbox setting")
    return report


def exec_command(prompt, workspace, sandbox, last_message):
    """The exact `codex exec` command used, with every safety-relevant flag explicit.
    Paths are left unquoted so a-Shell expands '~'; they contain only safe characters."""
    for path in (workspace, last_message):
        if not all(c.isalnum() or c in "~/._-" for c in path):
            raise ValueError("unsafe workspace path")
    return " ".join([
        "codex", "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--color", "never",
        "-s", sandbox, "-C", workspace, "-o", last_message,
        "--", shlex.quote(prompt)])


def parse_events(stdout):
    """Summarize `codex exec --json` output: token usage, command count, errors."""
    usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
    seen_usage = False
    commands, errors, events, message = [], [], 0, None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        events += 1
        kind = event.get("type", "")
        if isinstance(event.get("usage"), dict):
            seen_usage = True
            for k in usage:
                usage[k] += int(event["usage"].get(k) or 0)
        item = event.get("item") or {}
        if item.get("type") == "command_execution" and kind == "item.completed":
            commands.append({"command": str(item.get("command", ""))[:200], "exit_code": item.get("exit_code")})
        if item.get("type") == "agent_message" and item.get("text"):
            message = item["text"]
        if kind in ("error", "turn.failed"):
            errors.append(str(event.get("message") or event.get("error") or event)[:300])
    return {"events": events, "usage": usage if seen_usage else None, "commands": commands,
            "errors": errors, "last_message": message}


def run_task(transport, prompt, *, task_id=None, timeout=300):
    """Run one Codex task on the iPad, or explain why it cannot run. Never weakens the sandbox."""
    if not enabled():
        raise CodexUnavailable("Codex delegation is disabled. It stays off unless IPAD_RELAY_ENABLE_CODEX=1, "
                               "and on iPadOS it is blocked because Codex cannot enforce a sandbox there.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt is empty")
    if len(prompt) > MAX_PROMPT:
        raise ValueError(f"prompt is longer than {MAX_PROMPT} characters")
    sandbox = requested_sandbox()
    task_id = check_task_id(task_id or "codex-" + uuid.uuid4().hex[:12])
    isolation = probe(transport, sandbox)
    result = {"task_id": task_id, "sandbox": sandbox, "isolation": isolation, "inference": INFERENCE_NOTE}
    if isolation["isolation"] != "enforced_by_codex":
        result.update(state="blocked", reason=isolation["reason"])
        return result
    if not isolation.get("logged_in"):
        result.update(state="blocked", reason="Codex on the iPad is not signed in")
        return result
    workspace = f"{WORK_DIR}/codex-{task_id}"
    last = f"{workspace}/last-message.txt"
    made = transport.run(f"mkdir -p {workspace}", 20)
    if made["status"] != 0:
        result.update(state="failed", reason="could not create the task workspace")
        return result
    started = time.perf_counter()
    out = transport.run(exec_command(prompt, workspace, sandbox, last), timeout)
    summary = parse_events(transport.redact(out["stdout"]))
    result.update(state="completed" if out["status"] == 0 else "failed", status=out["status"],
                  seconds=round(time.perf_counter() - started, 3), workspace=workspace,
                  stderr=transport.redact(out["stderr"])[-2000:], **summary)
    relay_config.logger().info("codex task %s finished: status=%s events=%s", task_id, out["status"],
                               summary["events"])
    return result
