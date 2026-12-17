"""Run tasks on the iPad (with journal-based recovery) or locally (in a child process).

Task code is portable: both targets provide TASK_ID, WORKSPACE, progress(),
checkpoint_save() and checkpoint_load(), and both report results through stdout.

Recovery rules for the iPad, applied when a connection breaks after sending:
  journal missing      the command never started: resend once with the same task id
  journal done         return the recorded result
  journal interrupted  a-Shell restarted mid-task: report it, do not resend
  reader times out     Relay is still busy, so the task is still running: report unknown
Because the iPad refuses a task id it has seen, a resend can never run a task twice.
"""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from ipad_commands import OUTPUT_LIMIT, _source, journaled_command, result_command
import relay_client
import relay_config

DEFAULT_TIMEOUT = 50
ALREADY_USED = "was already used. Read it with ipad_result"


class RelayTransport:
    """Serialize Relay calls: a-Shell runs one command at a time anyway."""

    def __init__(self, ip, token_provider, run=None):
        self.ip = ip
        self.token_provider = token_provider
        self._run = run or relay_client.run
        self.lock = threading.Lock()
        self.token = None

    def run(self, command, timeout=DEFAULT_TIMEOUT):
        with self.lock:
            token = self.token_provider()
            self.token = token
            return self._run(self.ip, command, token=token, timeout=timeout)

    def redact(self, text):
        if self.token and text:
            text = text.replace(self.token, "[redacted]")
        return text


def _outcome(task_id, state, *, status=None, stdout="", stderr="", metrics=None, error=None,
             recovered=False, **extra):
    if state == "done":
        outcome = "completed" if status == 0 else "failed"
    elif state == "failed":
        outcome = "failed"
    else:
        outcome = state  # running, interrupted, missing, unknown, unavailable, cancelled
    data = dict(task_id=task_id, state=state, outcome=outcome, status=status, stdout=stdout,
                stderr=stderr, metrics=metrics, error=error, recovered=recovered)
    data.update(extra)
    return data


def read_journal(transport, task_id, timeout=DEFAULT_TIMEOUT):
    """Return the iPad journal record for task_id (state done, running, interrupted or missing)."""
    result = transport.run(result_command(task_id), timeout)
    if result["status"] != 0:
        raise RuntimeError("Could not read the journal: " + transport.redact(result["stderr"])[-500:])
    record = json.loads(result["stdout"])
    for field in ("stdout", "stderr"):
        record[field] = transport.redact(record.get(field, ""))
    return record


def _from_journal(record, recovered=True):
    state = record.get("state")
    if state == "done":
        return _outcome(record["task_id"], "done", status=record.get("status"), stdout=record.get("stdout", ""),
                        stderr=record.get("stderr", ""), metrics=record.get("metrics"), recovered=recovered,
                        progress=record.get("progress"))
    note = {"interrupted": "The task stopped without finishing, probably because iPadOS suspended "
                           "a-Shell. Its side effects are unknown; decide before submitting it again.",
            "running": "The journal says running in the current a-Shell process. Check again later.",
            "missing": "No journal: the task never started on the iPad."}
    return _outcome(record["task_id"], state, error=note.get(state), recovered=recovered,
                    progress=record.get("progress"), progress_message=record.get("progress_message"),
                    stage=record.get("stage"), heartbeat=record.get("heartbeat"),
                    seconds_since_heartbeat=record.get("seconds_since_heartbeat"))


def reconcile(transport, task_id, timeout=DEFAULT_TIMEOUT):
    """Find out what happened to a task whose response was lost. Never re-runs it."""
    log = relay_config.logger()
    try:
        record = read_journal(transport, task_id, timeout)
    except relay_client.RelayOutcomeUnknown:
        log.info("task %s: journal read timed out, task still running", task_id)
        return _outcome(task_id, "unknown", error="Relay is still busy, so the task is probably still "
                        f"running. Call ipad_result('{task_id}') later.")
    except relay_client.RelayUnavailable as exc:
        log.warning("task %s: iPad unreachable during recovery", task_id)
        return _outcome(task_id, "unknown", error=f"{exc} The journal could not be checked.")
    log.info("task %s: journal state %s", task_id, record.get("state"))
    return _from_journal(record)


def run_ipad(transport, code, task_id, *, measure=False, timeout=DEFAULT_TIMEOUT, fetch_metrics=False):
    """Run journaled code on the iPad. Return an outcome dict; never raises for task failures.
    state: done (finished, see status), unknown, interrupted, running or unavailable."""
    log = relay_config.logger()
    for attempt in (1, 2):
        command = journaled_command(code, task_id, measure_memory=measure, request_id=f"{task_id[:58]}-r{attempt}")
        started = time.perf_counter()
        try:
            result = transport.run(command, timeout)
        except relay_client.RelayUnavailable as exc:
            log.warning("task %s: not delivered (%s)", task_id, type(exc.__cause__).__name__)
            return _outcome(task_id, "unavailable", error=str(exc))
        except relay_client.RelayOutcomeUnknown:
            log.warning("task %s: response lost after sending, checking journal", task_id)
            outcome = reconcile(transport, task_id, timeout)
            if outcome["state"] == "missing" and attempt == 1:
                log.info("task %s: never started, resending once", task_id)
                continue
            if outcome["state"] == "missing":
                outcome = _outcome(task_id, "unknown", error="Two deliveries were lost before the task "
                                   "started. It may still be queued on the iPad; check with ipad_result.")
            return outcome
        wall = time.perf_counter() - started
        stdout, stderr = transport.redact(result["stdout"]), transport.redact(result["stderr"])
        if result["status"] != 0 and not stdout and ALREADY_USED in stderr:
            log.info("task %s: id already used on the iPad, returning its journal", task_id)
            return reconcile(transport, task_id, timeout)
        outcome = _outcome(task_id, "done", status=result["status"], stdout=stdout, stderr=stderr,
                           metrics={"wall_s": wall}, recovered=attempt > 1)
        if fetch_metrics:
            try:
                record = read_journal(transport, task_id, timeout)
                outcome["metrics"].update(record.get("metrics") or {})
            except Exception as exc:  # metrics are optional
                log.info("task %s: metrics unavailable (%s)", task_id, type(exc).__name__)
        log.info("task %s: done status %s in %.2f s", task_id, result["status"], wall)
        return outcome
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- local execution

_LOCAL_RUNNER = r'''
import base64, json, os, sys, time, traceback

TID, SRC, HOME, METRICS, MEASURE = (os.environ["IRL_TASK_ID"], os.environ["IRL_SRC"],
    os.environ["IRL_HOME"], os.environ["IRL_METRICS"], os.environ.get("IRL_MEASURE") == "1")
for key in [k for k in os.environ if k.startswith("IRL_")]:
    del os.environ[key]
ckpt_dir = os.path.join(HOME, "checkpoints")
progress_path = os.path.join(HOME, "local-jobs", TID + ".json")
workspace = os.path.join(HOME, "workspace")


def _name(name):
    import re
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or name.startswith("."):
        raise ValueError("checkpoint names are 1 to 64 letters, digits, '.', '-' or '_'")
    return os.path.join(ckpt_dir, "ckpt-" + name + ".json")


def checkpoint_save(name, obj):
    os.makedirs(ckpt_dir, exist_ok=True)
    target = _name(name)
    with open(target + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(target + ".tmp", target)


def checkpoint_load(name, default=None):
    try:
        with open(_name(name), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


_last = [0.0]
_prog = [None]


def progress(fraction, message=""):
    _prog[0] = max(0.0, min(1.0, float(fraction)))
    if time.time() - _last[0] < 0.5 and _prog[0] < 1:
        return
    _last[0] = time.time()
    os.makedirs(os.path.dirname(progress_path), exist_ok=True)
    with open(progress_path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump({"progress": _prog[0], "progress_message": str(message)[:200], "stage": _stage[0],
                   "heartbeat": time.time()}, fh)
    os.replace(progress_path + ".tmp", progress_path)


_stage = ["running"]


def stage(name):
    _stage[0] = str(name)[:64]
    _last[0] = 0.0
    progress(0.0 if _prog[0] is None else _prog[0], "")


def peak_memory():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class C(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize",
                "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]
        c = C(cb=ctypes.sizeof(C))
        k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
            return {"peak_bytes": c.PeakWorkingSetSize, "peak_private_bytes": c.PeakPagefileUsage}
        return {}
    import resource
    scale = 1 if sys.platform == "darwin" else 1024
    return {"peak_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale}


status = 0
t0, c0 = time.perf_counter(), time.process_time()
if MEASURE:  # same scope as the iPad runner: top-level imports happen before tracing
    import ast, importlib
    try:
        _tree = ast.parse(base64.b64decode(SRC).decode("utf-8"))
    except SyntaxError:
        _tree = ast.parse("")
    for _node in _tree.body:
        _names = ([a.name for a in _node.names] if isinstance(_node, ast.Import) else
                  [_node.module] + [_node.module + "." + a.name for a in _node.names if a.name != "*"]
                  if isinstance(_node, ast.ImportFrom) and _node.level == 0 and _node.module else [])
        for _n in _names:
            try:
                importlib.import_module(_n)
            except Exception:
                pass
    import tracemalloc
    tracemalloc.start()
try:
    exec(compile(base64.b64decode(SRC), "<local>", "exec"),
         {"__name__": "__main__", "TASK_ID": TID, "WORKSPACE": workspace, "progress": progress,
          "stage": stage, "checkpoint_save": checkpoint_save, "checkpoint_load": checkpoint_load})
except SystemExit as exc:
    status = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    if isinstance(exc.code, str):
        print(exc.code, file=sys.stderr)
except BaseException:
    kind, error, tb = sys.exc_info()
    traceback.print_exception(kind, error, tb.tb_next)
    status = 1
sys.stdout.flush()
metrics = {"elapsed_s": time.perf_counter() - t0, "cpu_s": time.process_time() - c0}
metrics.update(peak_memory())
if MEASURE:
    metrics["tracemalloc_peak_bytes"] = tracemalloc.get_traced_memory()[1]
    metrics["tracemalloc_scope"] = "after top-level imports"
with open(METRICS, "w", encoding="utf-8") as fh:
    json.dump(metrics, fh)
sys.exit(status)
'''


class LocalRuns:
    """Track running local child processes so they can be cancelled."""

    def __init__(self):
        self._procs = {}
        self._cancelled = set()
        self._lock = threading.Lock()

    def add(self, task_id, proc):
        with self._lock:
            self._procs[task_id] = proc
            self._cancelled.discard(task_id)

    def remove(self, task_id):
        with self._lock:
            self._procs.pop(task_id, None)

    def cancel(self, task_id):
        with self._lock:
            proc = self._procs.get(task_id)
            if proc is None:
                return False
            self._cancelled.add(task_id)
        proc.terminate()
        return True

    def was_cancelled(self, task_id):
        with self._lock:
            return task_id in self._cancelled

    def running(self):
        with self._lock:
            return list(self._procs)


LOCAL_RUNS = LocalRuns()


def _clip(text):
    return text if len(text) <= OUTPUT_LIMIT else text[:OUTPUT_LIMIT] + "\n[truncated]"


def run_local(code, task_id, *, measure=False, timeout=600, python=None, registry=LOCAL_RUNS):
    """Run task code in a separate local Python process. Return an outcome dict like run_ipad."""
    payload = base64.b64encode(_source(code)).decode("ascii")
    home = relay_config.home()
    home.mkdir(parents=True, exist_ok=True)
    fd, metrics_path = tempfile.mkstemp(prefix="irl-", suffix=".json", dir=str(home))
    os.close(fd)
    env = dict(os.environ, IRL_TASK_ID=task_id, IRL_SRC=payload, IRL_HOME=str(home),
               IRL_METRICS=metrics_path, IRL_MEASURE="1" if measure else "0", PYTHONIOENCODING="utf-8")
    started = time.perf_counter()
    proc = subprocess.Popen([python or relay_config.local_python(), "-I", "-c", _LOCAL_RUNNER],
                            # Own stdin: inside the MCP server, stdin is the protocol pipe, and a child
                            # that inherits it on Windows blocks while the server waits to read it.
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8", errors="replace",
                            cwd=str(home))
    registry.add(task_id, proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        state, error = "done", None
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        state, error = "failed", f"Local task exceeded {timeout} s and was stopped."
    finally:
        registry.remove(task_id)
    metrics = {}
    try:
        metrics = json.loads(Path(metrics_path).read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        pass
    finally:
        try:
            os.remove(metrics_path)
        except OSError:
            pass
    metrics["wall_s"] = time.perf_counter() - started
    if state == "done" and "elapsed_s" not in metrics:
        if registry.was_cancelled(task_id):
            state, error = "cancelled", "The local process was stopped on request."
        else:
            state, error = "failed", "The local process ended before the runner finished."
    return _outcome(task_id, state, status=proc.returncode, stdout=_clip(stdout), stderr=_clip(stderr),
                    metrics=metrics, error=error)
