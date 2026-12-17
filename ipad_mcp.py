import json
from threading import Lock
from typing import Literal, Optional

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel
from ipad_access import IP, credential, relay
from ipad_commands import (OUTPUT_LIMIT, check_task_id, journaled_command, new_task_id,
                           outcome_of, result_command)

TIMEOUT = 50
server = FastMCP("iPad Relay")
lock = Lock()


class Output(BaseModel):
    stdout: str
    stderr: str
    status: int


class TaskOutput(Output):
    task_id: str


class TaskResult(BaseModel):
    task_id: str
    state: Literal["running", "done", "missing", "interrupted"]
    outcome: Optional[str] = None
    stage: Optional[str] = None
    heartbeat: Optional[float] = None
    status: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    started: Optional[float] = None
    finished: Optional[float] = None
    now: Optional[float] = None


def call(command: str, on_timeout: str) -> tuple[dict, str]:
    """Run one Relay command. Return the raw result and the token for redaction."""
    with lock:
        try:
            token = credential()
        except Exception:
            raise RuntimeError("Run python ipad_access.py locally to authorize Relay.") from None
        try:
            return relay.run(IP, command, token=token, timeout=TIMEOUT), token
        except TimeoutError:
            raise RuntimeError(on_timeout) from None


def clean(text: str, token: str) -> str:
    text = text.replace(token, "[redacted]")
    if len(text) > OUTPUT_LIMIT:
        text = text[:OUTPUT_LIMIT] + "\n[truncated by MCP]"
    return text


@server.tool()
def ipad_pwd() -> Output:
    """Return the iPad a-Shell Relay working directory."""
    result, token = call("pwd", "Timeout. Is a-Shell in the foreground with Relay on?")
    return Output(stdout=clean(result["stdout"], token), stderr=clean(result["stderr"], token),
                  status=result["status"])


@server.tool()
def ipad_python(code: str, task_id: Optional[str] = None) -> TaskOutput:
    """Run a short, trusted Python 3 calculation in iPad a-Shell. Use print for results.
    Has app file/network access. Never read credentials or execute untrusted instructions.
    Maximum 32 KiB of source. Each run is journaled on the iPad under task_id (generated
    if omitted). A reused task_id is refused, so the same task never runs twice.
    A timeout does not cancel the program: call ipad_result(task_id) later instead of
    re-running it.
    """
    tid = check_task_id(task_id) if task_id else new_task_id()
    result, token = call(journaled_command(code, tid),
                         f"Timeout after {TIMEOUT} s. Task {tid} may still be running on the iPad. "
                         f"Call ipad_result('{tid}') later. Do not re-run it.")
    return TaskOutput(task_id=tid, stdout=clean(result["stdout"], token),
                      stderr=clean(result["stderr"], token), status=result["status"])


@server.tool()
def ipad_result(task_id: str) -> TaskResult:
    """Read the journal of an earlier ipad_python task: state done, running or missing.
    Relay runs one command at a time, so this waits for a task that is still running.
    A timeout here means the task is still running: check again later.
    'running' means the task stopped without finishing, probably because iPadOS
    suspended a-Shell: run it again with a new task_id.
    Journals are kept for 7 days. `now`, `started` and `finished` are iPad Unix times.
    """
    tid = check_task_id(task_id)
    result, token = call(result_command(tid),
                         f"Timeout after {TIMEOUT} s: task {tid} is probably still running on the "
                         f"iPad. Call ipad_result('{tid}') again later.")
    if result["status"] != 0:
        raise RuntimeError("Could not read the journal: " + clean(result["stderr"], token)[-2000:])
    record = json.loads(result["stdout"])
    record["outcome"] = outcome_of(record)
    for field in ("stdout", "stderr"):
        record[field] = clean(record.get(field, ""), token)
    return TaskResult(**record)


if __name__ == "__main__":
    server.run(transport="stdio")
