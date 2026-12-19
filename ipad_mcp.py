"""MCP server for iPad a-Shell Relay: run, queue, schedule and measure Python work on the
iPad and on this PC.

The server is a persistent process, so after the first call an iPad task costs the PC almost
no extra memory (no new client process, no new interpreter). The iPad runs one command at a
time; the PC runs local tasks in separate processes. Nothing here claims more parallelism.

Existing tools keep their names and fields: ipad_pwd, ipad_python, ipad_result.
"""
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import ssl
import statistics
import time
from typing import Any, Literal, Optional

import anyio
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

import capabilities as caps
import codex_delegate
import executor
import jobs
import metal_backend
import partition
import pressure
import relay_client
import relay_config
import resources
import router
import scheduler
import transfer
import unity_assets
import unity_build
import unity_workspaces as unity_workspaces_mod
from ipad_commands import OUTPUT_LIMIT, check_task_id, new_task_id, outcome_of, python_command, result_command
from task_store import TaskStore

TIMEOUT = executor.DEFAULT_TIMEOUT
VERSION = "2.3.1"
server = FastMCP("iPad Relay")


class Output(BaseModel):
    stdout: str
    stderr: str
    status: int


class TaskOutput(Output):
    task_id: str
    outcome: Optional[str] = None
    metrics: Optional[dict] = None
    recovered: bool = False


class TaskResult(BaseModel):
    task_id: str
    state: Literal["running", "done", "missing", "interrupted"]
    outcome: Optional[str] = None
    stage: Optional[str] = None
    heartbeat: Optional[float] = None
    progress: Optional[float] = None
    status: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    started: Optional[float] = None
    finished: Optional[float] = None
    now: Optional[float] = None
    metrics: Optional[dict] = None


# ------------------------------------------------------------------ shared state
class Runtime:
    """Created on first use, so listing tools needs no iPad, token or database."""

    def __init__(self):
        self._transport = None
        self._store = None
        self._dispatcher = None
        self.ipad_cache = {"at": 0.0, "snapshot": None, "reachable": None}
        self._pressure = None
        self._orchestrator = None
        self.metal = metal_backend.Backend()
        self.metal_cache = metal_backend.ResultCache()

    @property
    def winmon(self):
        import winmon  # Windows only; imported on first use
        return winmon

    @property
    def pressure(self):
        """Memory pressure tracker, fed every IPAD_RELAY_PRESSURE_SAMPLE_S seconds (default 5)
        by a background thread on Windows."""
        if self._pressure is None:
            tracker = pressure.Tracker()
            if os.name == "nt":
                every = relay_config.number("IPAD_RELAY_PRESSURE_SAMPLE_S", 5, 1, 300)
                tracker.update(self.winmon.memory_status())
                pressure.Sampler(tracker, self.winmon.memory_status, every).start()
            self._pressure = tracker
        return self._pressure

    def pressure_state(self):
        return self.pressure.state() if os.name == "nt" else {}

    @property
    def orchestrator(self):
        if self._orchestrator is None:
            self._orchestrator = unity_build.Orchestrator(self.winmon, self.pressure)
        return self._orchestrator

    @property
    def transport(self):
        if self._transport is None:
            if not os.environ.get("IPAD_IP"):
                raise RuntimeError("IPAD_IP is not set for the MCP server.")
            from ipad_access import IP, credential

            def token():
                try:
                    return credential()
                except Exception:
                    raise RuntimeError("No saved Relay token. Run python ipad_access.py locally.") from None
            self._transport = executor.RelayTransport(IP, token)
        return self._transport

    @property
    def store(self):
        if self._store is None:
            self._store = TaskStore()
            self._store.purge(days=30)
        return self._store

    def dispatcher(self):
        if self._dispatcher is None:
            transport = self.transport if os.environ.get("IPAD_IP") else None
            workers = int(relay_config.number("IPAD_RELAY_LOCAL_WORKERS", 1, 1, 8))
            gate = (lambda: pressure.dispatch_gate(
                self.pressure_state(), workers, self.pressure.cfg,
                self._orchestrator.heavy_stage() if self._orchestrator else None)) if os.name == "nt" else None
            self._dispatcher = jobs.Dispatcher(self.store, transport, local_workers=workers, gate=gate)
            self._dispatcher.start()
        return self._dispatcher


rt = Runtime()


def tool(fn):
    """Register a blocking tool; run it in a worker thread so the server stays responsive."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
    return server.tool()(wrapper)


def clean(text):
    text = text or ""
    if os.environ.get("IPAD_IP"):
        text = rt.transport.redact(text)
    return text if len(text) <= OUTPUT_LIMIT else text[:OUTPUT_LIMIT] + "\n[truncated by MCP]"


def _ipad_failure(outcome):
    tid = outcome["task_id"]
    if outcome["outcome"] == "unavailable":
        return f"{outcome['error']} Task {tid} was not delivered; it is safe to run it again."
    return (f"Task {tid} ended '{outcome['outcome']}'. {outcome.get('error') or ''} "
            f"Do not re-run it blindly: call ipad_result('{tid}') later.").strip()


def _record(outcome, kind, target, code, measure):
    """Store a task this server ran directly (an inline task), for history and later lookup.
    An undelivered earlier attempt with the same id is completed by this run; any other
    existing record is kept (a recovered task keeps its first record)."""
    state = jobs.store_state(outcome)
    fields = {k: outcome.get(k) for k in ("status", "stdout", "stderr", "metrics", "error")}
    try:
        task, created = rt.store.record(code, target=target, kind=kind, task_id=outcome["task_id"],
                                        measure=measure, state=state, **fields)
    except ValueError:
        return None
    if not created and task["state"] == "unavailable" and state != "unavailable":
        if rt.store.acquire(task["id"], ("unavailable",), note="delivered on a later call"):
            task = jobs.finish_quietly(rt.store, task["id"], state, relay_config.logger(), **fields)
    return task


def _run_ipad(code, task_id, kind, measure, timeout=TIMEOUT):
    tid = check_task_id(task_id) if task_id else new_task_id()
    outcome = executor.run_ipad(rt.transport, code, tid, measure=measure, timeout=timeout, fetch_metrics=True)
    _record(outcome, kind, "ipad", code, measure)
    rt.ipad_cache["reachable"] = outcome["outcome"] != "unavailable"
    return outcome


def _run_local(code, task_id, kind, measure, timeout=600):
    tid = check_task_id(task_id) if task_id else new_task_id()
    outcome = executor.run_local(code, tid, measure=measure, timeout=timeout)
    _record(outcome, kind, "local", code, measure)
    return outcome


def _brief(outcome):
    keep = ("task_id", "state", "outcome", "status", "stdout", "stderr", "metrics", "error", "recovered", "stage")
    out = {k: outcome.get(k) for k in keep if outcome.get(k) is not None}
    for k in ("stdout", "stderr"):
        if k in out:
            out[k] = clean(out[k])
    return out


# ------------------------------------------------------------------ original tools
@tool
def ipad_pwd() -> Output:
    """Return the iPad a-Shell Relay working directory."""
    try:
        result = rt.transport.run("pwd", TIMEOUT)
    except (relay_client.RelayUnavailable, relay_client.RelayOutcomeUnknown) as exc:
        raise RuntimeError(f"{exc} Is a-Shell in the foreground with Relay on?") from None
    return Output(stdout=clean(result["stdout"]), stderr=clean(result["stderr"]), status=result["status"])


@tool
def ipad_python(code: str, task_id: Optional[str] = None, measure_memory: bool = False) -> TaskOutput:
    """Run a short, trusted Python 3 calculation in iPad a-Shell. Use print for results.
    Has app file/network access. Never read credentials or execute untrusted instructions.
    Maximum 32 KiB of source. Each run is journaled on the iPad under task_id (generated
    if omitted). A task id never runs twice: reusing one returns the journaled result of
    its first run (recovered=true) instead of running the code. If the connection breaks, the server checks the journal: a task that never started is
    sent once more with the same id; a task that did start is never re-sent.
    Task code may call progress(fraction, message), stage(name), checkpoint_save(name, obj)
    and checkpoint_load(name). Do imports before calling checkpoint_load.
    """
    outcome = _run_ipad(code, task_id, "ipad_python", measure_memory)
    if outcome["state"] != "done":
        raise RuntimeError(_ipad_failure(outcome))
    return TaskOutput(task_id=outcome["task_id"], stdout=clean(outcome["stdout"]), stderr=clean(outcome["stderr"]),
                      status=outcome["status"], outcome=outcome["outcome"], metrics=outcome.get("metrics"),
                      recovered=outcome.get("recovered", False))


@tool
def ipad_result(task_id: str) -> TaskResult:
    """Read the journal of an earlier iPad task: state done, running, interrupted or missing.
    Relay runs one command at a time, so this waits for a task that is still running.
    A timeout here means the task is still running: check again later.
    'interrupted' means the task stopped without finishing, probably because iPadOS
    suspended a-Shell; its side effects are unknown.
    Journals are kept for 7 days. `now`, `started` and `finished` are iPad Unix times.
    """
    tid = check_task_id(task_id)
    try:
        result = rt.transport.run(result_command(tid), TIMEOUT)
    except relay_client.RelayOutcomeUnknown:
        raise RuntimeError(f"Timeout: task {tid} is probably still running on the iPad. "
                           f"Call ipad_result('{tid}') again later.") from None
    if result["status"] != 0:
        raise RuntimeError("Could not read the journal: " + clean(result["stderr"])[-2000:])
    record = json.loads(result["stdout"])
    record["outcome"] = outcome_of(record)
    for field in ("stdout", "stderr"):
        record[field] = clean(record.get(field, ""))
    known = set(TaskResult.model_fields)
    return TaskResult(**{k: v for k, v in record.items() if k in known})


# ------------------------------------------------------------------ status and resources
def _cert_days_left():
    try:
        # Standard library; reads the public client certificate only, never the key.
        info = ssl._ssl._test_decode_cert(str(relay_client.BASE / "client.pem"))
        return round((ssl.cert_time_to_seconds(info["notAfter"]) - time.time()) / 86400, 1)
    except Exception:
        return None


@tool
def ipad_status() -> dict[str, Any]:
    """Quick status: is the iPad reachable, round-trip time, queue counts, settings in force."""
    status = {"server_version": VERSION, "server_pid": os.getpid(), "ipad_ip_set": bool(os.environ.get("IPAD_IP"))}
    try:
        t = time.perf_counter()
        rt.transport.run("echo ok", 15)
        status.update(reachable=True, round_trip_s=round(time.perf_counter() - t, 4))
    except Exception as exc:
        status.update(reachable=False, reason=str(exc)[:300])
    rt.ipad_cache["reachable"] = status["reachable"]
    pending = rt.store.pending()
    status["queue"] = {s: sum(1 for t in pending if t["state"] == s)
                       for s in ("queued", "sent", "unknown", "unavailable")}
    status["servers_sharing_queue"] = len(rt.store.live_owners())
    status["dispatcher_running"] = rt._dispatcher is not None
    status["local_tasks_running"] = executor.LOCAL_RUNS.running()
    status["settings"] = {"transfer_enabled": bool(os.environ.get("IPAD_RELAY_ALLOWED_DIRS")),
                          "codex_delegation_enabled": codex_delegate.enabled(),
                          "local_python": "custom" if os.environ.get("IPAD_RELAY_LOCAL_PYTHON") else "server"}
    status["client_certificate_days_left"] = _cert_days_left()
    return status


_HEALTH_PROBE = """import os, shutil, sys, time
t = time.perf_counter()
import numpy
imp = time.perf_counter() - t
d = os.path.expanduser('~/Documents/.ipad-relay-jobs')
os.makedirs(d, exist_ok=True)
p = os.path.join(d, '.health')
with open(p, 'w') as fh:
    fh.write('x')
os.remove(p)
print(sys.version.split()[0], numpy.__version__, round(imp, 4), shutil.disk_usage(d).free)
"""


@tool
def ipad_health() -> dict[str, Any]:
    """Deeper check: Relay, Python start, NumPy import, journal folder, free space, certificate."""
    checks = {}

    def check(name, fn):
        t = time.perf_counter()
        try:
            checks[name] = {"ok": True, "detail": fn()}
        except Exception as exc:
            checks[name] = {"ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:300]}"}
        checks[name]["seconds"] = round(time.perf_counter() - t, 4)

    def python_check():
        out = rt.transport.run(python_command(_HEALTH_PROBE), 30)
        if out["status"] != 0:
            raise RuntimeError(clean(out["stderr"])[-300:])
        ver, npv, imp, free = out["stdout"].split()
        return {"python": ver, "numpy": npv, "numpy_import_s": float(imp), "journal_dir_writable": True,
                "documents_free_bytes": int(free)}

    check("relay_echo", lambda: rt.transport.run("echo ok", 15)["stdout"].strip())
    check("python_numpy_journal", python_check)
    days = _cert_days_left()
    checks["client_certificate"] = {"ok": days is not None and days > 14, "detail": {"days_left": days},
                                    "seconds": 0.0}
    advice = []
    if not checks["relay_echo"]["ok"]:
        advice.append("Open a-Shell on the iPad, keep it in the foreground and start Relay.")
    if days is not None and days <= 14:
        advice.append("Renew the client certificate: .\\generate.ps1 -Renew (keeps a backup; -Rollback undoes it).")
    detail = checks["python_numpy_journal"]["detail"]
    if isinstance(detail, dict) and detail["documents_free_bytes"] < 1 << 30:
        advice.append("The iPad has less than 1 GiB free; run ipad_cleanup and free space before large jobs.")
    return {"healthy": all(c["ok"] for c in checks.values()), "checks": checks, "advice": advice}


@tool
def ipad_resources(device: Literal["pc", "ipad", "both"] = "both", top_processes: int = 5,
                   gpu: bool = True) -> dict[str, Any]:
    """Resource snapshot. Every value says whether it was measured, estimated or unavailable.
    PC: memory, commit, CPU, largest processes, NVIDIA GPU/VRAM. iPad: memory, CPU, free space,
    battery, Metal device and round-trip latency (iOS hides per-process memory and GPU load)."""
    out = {}
    if device in ("pc", "both"):
        out["pc"] = resources.pc_snapshot(top=max(0, min(int(top_processes), 20)), gpu=gpu)
    if device in ("ipad", "both"):
        try:
            out["ipad"] = resources.ipad_snapshot(rt.transport)
            rt.ipad_cache.update(at=time.time(), snapshot=out["ipad"], reachable=True)
        except Exception as exc:
            out["ipad"] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    return out


def _fingerprint_local(code):
    outcome = executor.run_local(code, "fp-" + new_task_id(), timeout=60)
    if outcome["outcome"] != "completed":
        raise RuntimeError("local fingerprint failed: " + (outcome.get("stderr") or "")[-300:])
    return outcome["stdout"]


def _fingerprint_ipad(code):
    out = rt.transport.run(python_command(code), 30)
    if out["status"] != 0:
        raise RuntimeError("iPad fingerprint failed: " + clean(out["stderr"])[-300:])
    return out["stdout"]


@tool
def ipad_capabilities(refresh: bool = False, device: Literal["pc", "ipad", "both"] = "both",
                      include_geopandas: bool = False) -> dict[str, Any]:
    """Capabilities proven by small checked computations, with test times. refresh=True
    re-runs the tests (a few seconds per device); otherwise results under 7 days old are
    returned. GeoPandas is tested only on request because it once hung the Relay."""
    registry = caps.Registry()
    groups = ["core", "tables"] + (["gis_tables"] if include_geopandas else [])
    out = {}
    for dev in (("pc", "ipad") if device == "both" else (device,)):
        entry = None if refresh else registry.entry(dev)
        if entry is None:
            try:
                if dev == "ipad":
                    entry = caps.probe_device("ipad", lambda c, t: executor.run_ipad(rt.transport, c, t, timeout=120),
                                              _fingerprint_ipad, registry, groups)
                else:
                    entry = caps.probe_device("pc", lambda c, t: executor.run_local(c, t, timeout=300),
                                              _fingerprint_local, registry, groups)
            except Exception as exc:
                out[dev] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                continue
        out[dev] = {"updated": entry.get("updated"), "environment": entry.get("environment"),
                    "capabilities": {k: {"ok": v.get("ok"), "version": v.get("version"),
                                         "seconds": v.get("seconds"), "error": v.get("error")}
                                     for k, v in entry["results"].items()}}
    return out


# ------------------------------------------------------------------ queue
@tool
def ipad_submit(code: str, target: Literal["ipad", "local"] = "ipad", kind: str = "adhoc",
                idempotency_key: Optional[str] = None, measure_memory: bool = False,
                peak_mib: Optional[float] = None, optional: bool = False) -> dict[str, Any]:
    """Queue a task and return at once. A background worker runs iPad tasks one at a time and
    local tasks in separate processes. The queue survives server restarts. The same
    idempotency_key returns the existing task instead of queueing a duplicate.
    Local tasks follow PC memory pressure: at HIGH, half the local workers and optional=True
    tasks wait; at CRITICAL, one worker, and tasks declared above the heavy threshold
    (peak_mib) wait too. Waiting tasks stay queued; nothing is dropped.
    Follow with ipad_progress(task_id); cancel with ipad_cancel(task_id)."""
    task, created = rt.dispatcher().submit(code, target=target, kind=kind, idempotency_key=idempotency_key,
                                           measure=measure_memory, peak_mib=peak_mib, optional=optional)
    out = {"task_id": task["id"], "created": created, "state": task["state"], "target": task["target"],
           "queue_position": rt.store.queue_position(task["id"])}
    if target == "local" and os.name == "nt":
        out["memory_pressure"] = rt.pressure_state().get("level")
    return out


@tool
def ipad_progress(task_id: str) -> dict[str, Any]:
    """State of a task: queued (with position), sent, done, failed, interrupted, unknown,
    unavailable (never delivered), superseded (another task produced its result) or
    cancelled, with output once finished and the task's transition history. Local tasks
    report live progress. A running iPad task cannot be inspected: Relay is busy until it ends."""
    task = rt.store.get(check_task_id(task_id))
    if task is None:
        raise RuntimeError(f"No task {task_id} in the local store. For an ipad_python task, use ipad_result.")
    out = {k: task[k] for k in ("id", "kind", "target", "state", "status", "created", "started", "finished",
                                "attempts", "error", "metrics", "dispatch", "superseded_by")}
    out["history"] = [{k: e[k] for k in ("at", "from_state", "to_state", "note")}
                      for e in rt.store.events(task["id"])][-20:]
    if task["state"] == "queued":
        out["queue_position"] = rt.store.queue_position(task["id"])
    if task["state"] in ("done", "failed", "interrupted", "unknown"):
        out["stdout"] = clean(task["stdout"])
        out["stderr"] = clean(task["stderr"])
        out["outcome"] = ("completed" if task["state"] == "done" and task["status"] == 0 else
                          "failed" if task["state"] in ("done", "failed") else task["state"])
    if task["state"] == "sent" and task["target"] == "local":
        try:
            path = relay_config.home() / "local-jobs" / f"{task['id']}.json"
            out["live"] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out["live"] = None
    if task["state"] == "sent" and task["target"] == "ipad":
        out["note"] = "Running on the iPad. Relay serves one command at a time, so progress is read after it ends."
    return out


@tool
def ipad_cancel(task_id: str) -> dict[str, Any]:
    """Cancel a task. Queued tasks are always cancellable; a running local task is stopped.
    A running iPad task cannot be cancelled: Relay has no cancel and runs one command at a time."""
    tid = check_task_id(task_id)
    task = rt.store.get(tid)
    if task is None:
        raise RuntimeError(f"No task {tid} in the local store.")
    if task["state"] in ("queued", "unavailable"):
        rt.store.cancel(tid)
        return {"task_id": tid, "cancelled": True, "was": task["state"]}
    if task["state"] == "sent" and task["target"] == "local" and executor.LOCAL_RUNS.cancel(tid):
        return {"task_id": tid, "cancelled": True, "was": "running locally"}
    if task["state"] == "sent" and task["target"] == "ipad":
        reason = "iPad tasks cannot be cancelled once sent: Relay has no cancel command."
    else:
        reason = f"task is already {task['state']}"
    return {"task_id": tid, "cancelled": False, "reason": reason}


# ------------------------------------------------------------------ files
@tool
def ipad_upload(local_path: str, remote_name: Optional[str] = None) -> dict[str, Any]:
    """Upload a file from an authorized PC folder (IPAD_RELAY_ALLOWED_DIRS) to the iPad
    workspace. Compressed, SHA-256 checked, resumable. Credential-like files are refused.
    iPad task code reads it at os.path.join(WORKSPACE, name)."""
    return transfer.upload(rt.transport, local_path, remote_name)


@tool
def ipad_download(remote_name: str, local_path: str, overwrite: bool = False) -> dict[str, Any]:
    """Download a file from the iPad workspace into an authorized PC folder. SHA-256 checked,
    resumable, written atomically. Refuses to overwrite unless overwrite=True."""
    return transfer.download(rt.transport, remote_name, local_path, overwrite=overwrite)


@tool
def ipad_cleanup(names: Optional[list[str]] = None, older_than_days: Optional[float] = None,
                 everything: bool = False, purge_task_history_days: Optional[float] = None) -> dict[str, Any]:
    """Free space: delete named workspace files, files older than N days, or everything in the
    iPad workspace (never anything outside it). Optionally purge finished local task records.
    With no arguments it only lists the workspace."""
    out = {}
    if names or older_than_days is not None or everything:
        out["workspace"] = transfer.cleanup(rt.transport, names=names or (), older_than_days=older_than_days,
                                            everything=everything)
    else:
        out["workspace"] = transfer.list_workspace(rt.transport)
    if purge_task_history_days is not None:
        out["purged_task_records"] = rt.store.purge(days=max(0.0, float(purge_task_history_days)))
    return out


# ------------------------------------------------------------------ compute
@tool
def compute_local(code: str, task_id: Optional[str] = None, measure_memory: bool = True,
                  timeout_s: float = 600) -> dict[str, Any]:
    """Run Python on this PC in a separate process (IPAD_RELAY_LOCAL_PYTHON), with the same
    helpers as the iPad. Reports peak working set, peak private memory and CPU time."""
    return _brief(_run_local(code, task_id, "compute_local", measure_memory, timeout=max(1, min(timeout_s, 7200))))


@tool
def compute_remote(code: str, task_id: Optional[str] = None, measure_memory: bool = False,
                   timeout_s: float = TIMEOUT) -> dict[str, Any]:
    """Run Python on the iPad and return the full outcome with metrics. Unlike ipad_python it
    never raises for task-level outcomes: read `outcome` (completed, failed, unavailable,
    unknown, interrupted)."""
    return _brief(_run_ipad(code, task_id, "compute_remote", measure_memory, timeout=max(5, min(timeout_s, 600))))


def _env(need_ipad=True):
    pc = resources.pc_snapshot(top=0, gpu=False)
    cache = rt.ipad_cache
    if need_ipad and os.environ.get("IPAD_IP") and (cache["snapshot"] is None or time.time() - cache["at"] > 300):
        try:
            cache.update(snapshot=resources.ipad_snapshot(rt.transport, latency_samples=1), at=time.time(),
                         reachable=True)
        except Exception:
            cache.update(snapshot=None, reachable=False, at=time.time())
    registry = caps.Registry()
    found = {}
    for dev in ("pc", "ipad"):
        entry = registry.entry(dev)
        if entry:
            found[dev] = {k: bool(v.get("ok")) for k, v in entry["results"].items()}
    return pc, cache, found


def _decide(kind, policy, pc_seconds, ipad_seconds, peak_mib, requires, input_bytes, output_bytes,
            side_effects, chunkable=False, protected=False):
    seconds = {k: v for k, v in (("pc", pc_seconds), ("ipad", ipad_seconds)) if v is not None}
    peak = {"pc": peak_mib, "ipad": peak_mib} if peak_mib is not None else {}
    algo = scheduler.Algorithm("default", requires={"ipad": list(requires or [])}, seconds=seconds, peak_mib=peak)
    profile = scheduler.TaskProfile(kind=kind, algorithms=[algo], input_bytes=int(input_bytes or 0),
                                    output_bytes=int(output_bytes or 0), side_effects=side_effects,
                                    chunkable=chunkable, protected=protected)
    pc, cache, found = _env(policy != "local_only")
    history = {}
    for target, dev in (("local", "pc"), ("ipad", "ipad")):
        h = rt.store.history(kind, target)
        if h["median_elapsed_s"] is not None:
            history[(kind, "default", dev)] = h["median_elapsed_s"]
    env = scheduler.Env(pc=pc, ipad=cache["snapshot"] or {}, ipad_reachable=bool(cache["reachable"]),
                        capabilities=found, session="warm", history=history, pressure=rt.pressure_state())
    decision = scheduler.decide(profile, env, policy)
    if decision.get("mode") != "blocked":
        decision.pop("candidates", None)
    return decision


Policy = Literal["performance_first", "memory_first", "cpu_relief", "balanced", "local_only", "ipad_only", "hybrid"]


@tool
def compute_recommend(kind: str = "adhoc", policy: Policy = "balanced", pc_seconds: Optional[float] = None,
                      ipad_seconds: Optional[float] = None, peak_mib: Optional[float] = None,
                      requires: Optional[list[str]] = None, input_bytes: int = 0, output_bytes: int = 0,
                      side_effects: bool = False, chunkable: bool = False,
                      protected: bool = False) -> dict[str, Any]:
    """Recommend where to run a task, without running it. Uses current PC memory and CPU, iPad
    reachability and memory, tested capabilities (names from ipad_capabilities), timing
    history for `kind`, and the policy. Protected work (kind such as training, rendering,
    interactive, unreal, source_maps, or protected=True) always stays on the PC."""
    return _decide(kind, policy, pc_seconds, ipad_seconds, peak_mib, requires, input_bytes, output_bytes,
                   side_effects, chunkable, protected)


@tool
def compute_auto(code: str, kind: str = "adhoc", policy: Policy = "balanced",
                 pc_seconds: Optional[float] = None, ipad_seconds: Optional[float] = None,
                 peak_mib: Optional[float] = None, requires: Optional[list[str]] = None,
                 side_effects: bool = False, protected: bool = False, measure_memory: bool = True) -> dict[str, Any]:
    """Decide with compute_recommend, then run on the chosen device. If the iPad is chosen but
    the task cannot be delivered, it runs on the PC instead (safe: it never started). A task
    whose iPad outcome is unknown is never re-run anywhere."""
    if policy == "hybrid":
        raise ValueError("Use compute_hybrid for split work.")
    decision = _decide(kind, policy, pc_seconds, ipad_seconds, peak_mib, requires, len(code.encode()), 0,
                       side_effects, False, protected)
    if decision["mode"] == "blocked":
        return {"decision": decision, "ran": False}
    if decision["device"] == "ipad":
        outcome = _run_ipad(code, None, kind, measure_memory)
        if outcome["outcome"] == "unavailable" and policy != "ipad_only":
            decision["fallback_used"] = "iPad unreachable; ran on the PC"
            ipad_tid = outcome["task_id"]
            outcome = _run_local(code, None, kind, measure_memory)
            if outcome["outcome"] == "completed":
                rt.store.supersede(ipad_tid, outcome["task_id"])  # the undelivered iPad task must never run
    else:
        outcome = _run_local(code, None, kind, measure_memory)
    return {"decision": decision, "ran": True, "result": _brief(outcome)}


def _router_ctx():
    """One routing context per server, sharing the transport, queue, pressure tracker and Metal state."""
    ctx = getattr(rt, "router_ctx", None)
    if ctx is None:
        ctx = router.LiveContext(
            transport=(lambda: rt.transport) if os.environ.get("IPAD_IP") else None, store=rt.store,
            pressure_fn=rt.pressure_state if os.name == "nt" else None,
            build_fn=lambda: rt._orchestrator.heavy_stage() if rt._orchestrator else None, metal=rt.metal,
            run_local_fn=_run_local, run_ipad_fn=_run_ipad,
            submit_fn=lambda code, target, kind, peak_mib: rt.dispatcher().submit(
                code, target=target, kind=kind, peak_mib=peak_mib),
            session="warm")
        rt.router_ctx = ctx
    return ctx


@tool
def compute_route(code: Optional[str] = None, kind: str = "adhoc", policy: Policy = "balanced",
                  device: Literal["auto", "pc", "ipad"] = "auto", plan_only: bool = False,
                  template: Optional[str] = None, n_items: Optional[int] = None,
                  reducer: Literal["sum", "concat", "min", "max", "stats", "digest", "none"] = "sum",
                  metal_kernel: Optional[Literal["fbm", "distance_field", "blur", "matmul", "mandelbrot",
                                                 "particles"]] = None,
                  metal_params: Optional[dict[str, Any]] = None, input_bytes: int = 0,
                  output_bytes: Optional[int] = None, packages: Optional[list[str]] = None,
                  precision: Literal["any", "float32", "float64", "exact"] = "any",
                  peak_mib: Optional[float] = None, pc_seconds: Optional[float] = None,
                  ipad_seconds: Optional[float] = None, side_effects: bool = False, pure: bool = False,
                  portable: Optional[bool] = None, interactive: bool = False, protected: bool = False,
                  timeout_s: float = 600, wait_s: float = 0, queue_if_waiting: bool = True,
                  validate_rel_tol: Optional[float] = None) -> dict[str, Any]:
    """Automatic routing: describe the job once and leave device='auto'. Give exactly one of
    code (Python), template (Python reading START/STOP/CHUNK, printing one JSON value last; with
    n_items) or metal_kernel (+ metal_params). Paths compared: local PC process, iPad Python, a
    validated float32 Metal kernel, its NumPy reference on the PC, and hybrid (template with
    pure=True only). Code goes to the iPad only if a static check finds nothing needing this PC
    and its packages passed a test there. Memory, commit and Unity builds are rechecked just before
    dispatch, also before a local fallback; work that must wait is queued (queue_if_waiting) or
    reported as deferred. Only never-started iPad tasks move to the PC, never side-effect jobs and
    never under policy='ipad_only' or device='ipad'; an
    ambiguous outcome is queried, not re-run. plan_only=True decides without running. The
    report gives the predicted and actual path, reasons, estimates (labelled), task id, timings,
    validation and fallback."""
    job = router.Job(kind=kind, code=code, template=template, n_items=n_items, reducer=reducer,
                     metal_kernel=metal_kernel, metal_params=metal_params, input_bytes=int(input_bytes or 0),
                     output_bytes=output_bytes, packages=list(packages or []), precision=precision,
                     peak_mib=peak_mib, pc_seconds=pc_seconds, ipad_seconds=ipad_seconds, side_effects=side_effects,
                     pure=pure, portable=portable, protected=protected, interactive=interactive, device=device,
                     policy=policy, timeout_s=max(1.0, min(float(timeout_s), 7200.0)),
                     validate_rel_tol=validate_rel_tol)
    ctx = _router_ctx()
    if plan_only:
        report = router.plan(job, ctx)
        report.pop("_metal_req", None)
        return report
    report = router.run(job, ctx, wait_s=max(0.0, min(float(wait_s), 600.0)), queue_on_defer=queue_if_waiting)
    res = report.get("result") or {}
    for k in ("stdout", "stderr"):
        if res.get(k):
            res[k] = clean(res[k])
    return report


@tool
def compute_hybrid(template: str, n_items: int,
                   reducer: Literal["sum", "concat", "min", "max", "stats", "digest", "none"] = "sum",
                   chunk_size: Optional[int] = None, ipad_share: Optional[float] = None, job_id: Optional[str] = None,
                   kind: str = "hybrid", pure: bool = True, validate_rel_tol: Optional[float] = None,
                   validate_abs_tol: float = 0.0, local_workers: int = 2) -> dict[str, Any]:
    """Split work over items 0..n_items between the PC and the iPad and combine the results.
    `template` is Python that reads START, STOP and CHUNK and prints one JSON value as its
    last line. Both devices work at the same time; iPad chunks run one after another.
    ipad_share defaults to a split by timing history (else 50/50). Re-running the same
    job_id reuses finished chunks. pure=True lets chunks the iPad could not finish be
    recomputed on the PC. validate_rel_tol recomputes one iPad chunk on the PC and compares."""
    # Without chunk_size, 8 equal chunks (plan_chunks alone would return one chunk, which cannot be split)
    chunks = partition.plan_chunks(int(n_items), chunk_size=chunk_size or max(1, -(-int(n_items) // 8)))
    if ipad_share is None:
        ipad_share = 0.5
        h_pc, h_ip = rt.store.history(kind + "-chunk", "local"), rt.store.history(kind + "-chunk", "ipad")
        if h_pc["median_elapsed_s"] and h_ip["median_elapsed_s"]:
            r_pc, r_ip = 1 / h_pc["median_elapsed_s"], 1 / h_ip["median_elapsed_s"]
            ipad_share = r_ip / (r_ip + r_pc)
    devices = partition.assign(chunks, float(ipad_share))
    runner = jobs.JobRunner(rt.store, rt.transport if "ipad" in devices else None,
                            local_workers=max(1, min(int(local_workers), 8)))
    validate = {"rel_tol": validate_rel_tol, "abs_tol": validate_abs_tol} if validate_rel_tol is not None else None
    out = runner.run(check_task_id(job_id) if job_id else "job-" + new_task_id(), template, chunks, devices,
                     reducer=reducer, kind=kind + "-chunk", pure=pure, validate=validate)
    out["ipad_share"] = round(float(ipad_share), 3)
    return out


@tool
def compute_benchmark(code: str, targets: Optional[list[Literal["local", "ipad"]]] = None, runs: int = 3,
                      kind: str = "benchmark", measure_memory: bool = True) -> dict[str, Any]:
    """Run the same code several times on each target and report medians, spread and whether
    the outputs agree (SHA-256 of stdout). Real measurements only; failed runs are listed."""
    runs = max(1, min(int(runs), 10))
    report = {}
    for target in targets or ["local", "ipad"]:
        samples, digests, failures = [], set(), []
        for _ in range(runs):
            outcome = (_run_ipad if target == "ipad" else _run_local)(code, None, kind, measure_memory)
            if outcome["outcome"] != "completed":
                failures.append({"task_id": outcome["task_id"], "outcome": outcome["outcome"],
                                 "error": clean(outcome.get("error") or outcome.get("stderr") or "")[-300:]})
                if outcome["outcome"] == "unavailable":
                    break
                continue
            samples.append(outcome.get("metrics") or {})
            digests.add(hashlib.sha256((outcome["stdout"] or "").encode()).hexdigest())

        def stat(*keys):
            for key in keys:
                vals = [s[key] for s in samples if isinstance(s.get(key), (int, float))]
                if vals:
                    return {"median": statistics.median(vals), "min": min(vals), "max": max(vals), "n": len(vals)}
            return None
        report[target] = {"ok_runs": len(samples), "failures": failures, "wall_s": stat("wall_s"),
                          "compute_s": stat("elapsed_s"), "cpu_s": stat("cpu_s", "cpu_thread_s"),
                          "peak_bytes": stat("peak_bytes"), "tracemalloc_peak_bytes": stat("tracemalloc_peak_bytes"),
                          "stdout_sha256": sorted(digests)}
    all_digests = {d for r in report.values() for d in r["stdout_sha256"]}
    report["outputs_agree"] = len(all_digests) == 1 if all_digests else None
    return report


# ------------------------------------------------------------------ v2.1: PC memory and Unity builds
def _need_windows():
    if os.name != "nt":
        raise RuntimeError("This tool reads Windows memory counters and works only on Windows.")


def _mib(v):
    return None if v is None else round(v / 2**20)


@tool
def system_memory_status(detail: bool = False) -> dict[str, Any]:
    """PC memory now and the memory pressure level (NORMAL <70%, MODERATE 70-80%, HIGH 80-90%,
    CRITICAL >90% load; also raised by low available memory, commit near its limit, or a rising
    trend; lowered only with hysteresis). Physical memory (RAM in use) and commit (private memory
    promised to processes, backed by RAM or the page file) are reported separately.
    detail=True adds the compression store, paging rate, page file use, GPU engine use and
    dedicated/shared GPU memory (about 0.5 s more). Read-only: changes no Windows setting."""
    _need_windows()
    wm = rt.winmon
    mem = wm.memory_status()
    state = rt.pressure.update(mem)
    out = {"memory": {"total_mib": _mib(mem["physical_total"]), "available_mib": _mib(mem["physical_available"]),
                      "used_mib": _mib(mem["physical_used"]), "load_percent": mem["load_percent"],
                      "commit_mib": _mib(mem["commit_total"]), "commit_limit_mib": _mib(mem["commit_limit"]),
                      "commit_peak_mib": _mib(mem["commit_peak"]), "commit_percent": mem["commit_percent"],
                      "commit_headroom_mib": _mib(mem["commit_headroom"]),
                      "system_cache_mib": _mib(mem.get("system_cache")),
                      "kernel_paged_mib": _mib(mem.get("kernel_paged")),
                      "kernel_nonpaged_mib": _mib(mem.get("kernel_nonpaged"))},
           "pressure": state}
    if detail:
        sample, missing = wm.pdh_sample(["gpu_engine", "gpu_adapter_dedicated", "gpu_adapter_shared", "disk_read",
                                         "disk_write", "disk_idle", "pages_input", "pagefile_usage"], interval=0.5)
        out["gpu_disk_paging"] = wm.gpu_and_disk(sample)
        out["gpu_disk_paging"].pop("gpu_by_pid", None)
        store, method = wm.compression_store_bytes()
        out["compression_store_mib"] = _mib(store)
        out["compression_store_method"] = method
        out["counters_missing"] = missing
    return out


@tool
def system_resource_report(top_processes: int = 10) -> dict[str, Any]:
    """Full PC report (about 4-5 s): memory and pressure, CPU, GPU engines and memory, disk
    space and activity, paging, compression store, the processes using the most private
    memory, and Unity process trees. Private bytes are summed (no shared pages counted twice);
    working sets are shown but not summed. Read-only."""
    _need_windows()
    wm = rt.winmon
    snap = wm.snapshot(interval=0.5)
    snap.pop("_pdh", None)
    snap.pop("gpu_by_pid", None)
    snap["drives"] = wm.fixed_drives()
    state = rt.pressure.update(snap["memory"])
    table = wm.process_table()
    rows = []
    for pid, proc in table.items():
        d = wm.process_details(pid)
        if d:
            rows.append((d["private_bytes"], proc["name"], pid, d["working_set_bytes"]))
    rows.sort(reverse=True)
    builds = unity_build.scan(wm)
    snap["pressure"] = state
    snap["top_private"] = [{"name": n, "pid": pid, "private_mib": _mib(pb), "working_set_mib": _mib(ws)}
                           for pb, n, pid, ws in rows[:max(1, min(int(top_processes), 50))]]
    snap["unity"] = [{k: b[k] for k in ("pid", "kind", "stage", "processes", "roles")} |
                     {"private_mib": _mib(b["private_bytes"]), "working_set_mib": _mib(b["working_set_bytes"])}
                     for b in builds]
    snap["note"] = "private_mib is commit charged to the process; working_set_mib is RAM it touches now."
    return snap


def _unity_view(b):
    return {"pid": b["pid"], "kind": b["kind"], "stage": b["stage"], "busy_roles": b.get("busy_roles"),
            "target": b["flags"].get("buildtarget"), "job_worker_count": b["flags"].get("job-worker-count"),
            "processes": b["processes"], "roles": b["roles"], "private_mib": _mib(b["private_bytes"]),
            "working_set_mib": _mib(b["working_set_bytes"]),
            "largest": [{"name": x["name"], "role": x["role"], "private_mib": _mib(x["private_bytes"])}
                        for x in b["largest"]]}


@tool
def unity_build_status() -> dict[str, Any]:
    """Unity Editors and batch builds running now (any started outside this server too): each
    Unity.exe tree with tool roles (bee, il2cpp, clang, wasm-ld, wasm-opt, shader compiler,
    Emscripten node/python ...), the current build stage inferred from the tools using CPU,
    private memory, plus builds queued or run by unity_build_queue. Read-only."""
    _need_windows()
    builds = unity_build.scan(rt.winmon)
    mem = rt.winmon.memory_status()
    return {"unity": [_unity_view(b) for b in builds],
            "batch_builds_running": sum(1 for b in builds if b["is_batch_build"]),
            "orchestrated": rt.orchestrator.status() if rt._orchestrator else [],
            "memory": {"load_percent": mem["load_percent"], "available_mib": _mib(mem["physical_available"]),
                       "commit_percent": mem["commit_percent"]},
            "pressure": rt.pressure.update(mem).get("level")}


def _log_allowed(path):
    p = Path(path).resolve()
    roots = list(unity_build.authorized_projects()) + [relay_config.home() / "unity-builds"]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Unity" / "Editor")
    roots += [Path(d).resolve() for d in os.environ.get("IPAD_RELAY_ALLOWED_DIRS", "").split(os.pathsep) if d]
    try:  # the exact reference logs a local workspace lists
        roots += [Path(l).resolve() for ws in unity_workspaces_mod.load().values()
                  for l in ws.get("reference_logs") or []]
    except unity_workspaces_mod.WorkspaceError:
        pass
    if not any(p == r or r in p.parents for r in roots):
        raise RuntimeError("log path must be inside a Unity project in IPAD_RELAY_UNITY_PROJECTS, the Unity Editor "
                           "log folder, the server's unity-builds folder or IPAD_RELAY_ALLOWED_DIRS")
    if p.suffix.lower() not in (".log", ".txt"):
        raise RuntimeError("only .log or .txt files are analyzed")
    return p


@tool
def unity_build_analyze(log_path: Optional[str] = None, profile_id: Optional[str] = None) -> dict[str, Any]:
    """Analyze a Unity Editor or build log (Bee actions by category and their seconds, slowest
    actions, imports, shader compiles, results, failing tool exit codes), or a saved build
    memory profile (peak memory per stage, timeline) by id from unity_build_status or
    unity_build_memory_profile. Without -timestamps a log has no clock; stage timing then
    comes from a memory profile. Absolute paths in the output are replaced with <path>."""
    if profile_id:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", profile_id):
            raise RuntimeError("bad profile id")
        f = relay_config.home() / "unity-builds" / f"{profile_id}.json"
        data = json.loads(f.read_text(encoding="utf-8"))
        data.pop("project", None)
        return data
    if not log_path:
        raise RuntimeError("give log_path or profile_id")
    p = _log_allowed(log_path)
    size = p.stat().st_size
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        if size > 64 * 2**20:
            fh.seek(size - 64 * 2**20)
        lines = fh.readlines()
    out = unity_build.analyze_log(lines)
    out["file_bytes"] = size
    out["analyzed_tail_only"] = size > 64 * 2**20
    return out


def _latest_profile():
    d = relay_config.home() / "unity-builds"
    files = sorted(d.glob("*.json"), key=lambda f: f.stat().st_mtime) if d.exists() else []
    for f in reversed(files):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("profile", {}).get("stages"):
                return f.stem, data["profile"]
        except (OSError, ValueError):
            continue
    return None, None


@tool
def unity_build_recommend(profile_id: Optional[str] = None) -> dict[str, Any]:
    """Advice for lowering memory pressure from Unity builds, from the builds running now,
    current memory and the latest (or given) build memory profile. Advice only: it never
    changes project settings, quality, textures, targets or Windows settings, and never stops
    a process."""
    _need_windows()
    builds = unity_build.scan(rt.winmon)
    mem = rt.winmon.memory_status()
    state = rt.pressure.update(mem)
    pid, profile = (profile_id, json.loads((relay_config.home() / "unity-builds" / f"{profile_id}.json")
                                           .read_text(encoding="utf-8")).get("profile")) if profile_id \
        else _latest_profile()
    return {"advice": unity_build.recommend(builds, profile, mem, state), "profile_used": pid,
            "pressure": state.get("level")}


def _expected_behavior(spec, decision, cfg, est):
    out = []
    if not decision["ok"]:
        out.append("The build would wait (checking every 10 s) until every admission check passes, and give up "
                   "after max_wait_minutes without starting. Nothing is closed or killed.")
    else:
        out.append("The build would start now.")
    o = spec.get("output") or {}
    if o.get("blocked"):
        out.append("It would not start: the output folder has files and existing_output is 'refuse'.")
    elif o.get("exists") and o.get("policy") == "keep_copy":
        out.append("The existing output would be moved to a .prev-<time> folder just before the build.")
    out.append("Builds from this server run one at a time (system-wide lock); another Unity batch build or this "
               "project open in an Editor also makes it wait.")
    if cfg.get("cooldown_s"):
        out.append(f"After a previous orchestrated build it first waits {cfg['cooldown_s']} s.")
    if cfg.get("pause_heavy_local_tasks"):
        out.append("While it compiles C++, links or runs wasm-opt, this server's heavy local tasks wait.")
    out.append("It is profiled every second (process tree, available memory, commit, paging every 5 s) and the "
               "Bee trace gives exact phase times; the profile becomes the next estimate.")
    out.append(f"Expected peak private memory {est['peak_bytes'] / 2**20:.0f} MiB ({est['basis']}); expected "
               f"resident peak {est['resident_bytes'] / 2**20:.0f} MiB ({est['resident_basis']}).")
    if decision.get("physical_basis_note"):
        out.append(decision["physical_basis_note"] + ".")
    if spec.get("output") and spec["output"].get("policy") == "keep_copy":
        out.append("If Unity cannot start, fails, or exits without writing output, the moved-aside output is put "
                   "back; anything the failed build wrote is kept in <folder>.failed-<time>.")
    return out


@tool
def unity_build_queue(project: Optional[str] = None, target: Optional[Literal["webgl", "win64"]] = None,
                      execute_method: Optional[str] = None, build_profile: Optional[str] = None,
                      output: Optional[str] = None, job_worker_count: Optional[int] = None,
                      nographics: bool = False, emcc_cores_experimental: Optional[int] = None,
                      start: bool = False, max_wait_minutes: float = 60, workspace: Optional[str] = None,
                      existing_output: Literal["refuse", "keep_copy", "replace"] = "refuse",
                      machine_profile: Optional[Literal["standard", "16gb", "16gb-balanced"]] = None,
                      bee_build_threads_experimental: Optional[int] = None,
                      binaryen_cores_experimental: Optional[int] = None,
                      reserve_mib: Optional[int] = None) -> dict[str, Any]:
    """Plan (default) or queue a Unity batch build that runs only when memory allows.
    workspace names an entry of the local workspaces file (see unity_workspaces): its project,
    own Unity Editor, target, build method, output folder and measured memory evidence are used.
    Builds from this server run one at a time (a system-wide lock) and wait while another Unity
    batch build runs, while the project is open in an Editor, while pressure is HIGH or
    CRITICAL, while available physical memory minus the expected peak would fall below the
    reserve, or while commit headroom is short. machine_profile='16gb' (optional) adds a 2 GiB
    reserve, waits while memory use rises fast or Windows pages heavily, spaces builds 60 s
    apart, uses -job-worker-count 4 and BEE_BUILD_THREADS=8 (experimental), and holds this
    server's heavy local tasks during compiler stages. '16gb-balanced' is the same, but checks RAM
    against the expected resident (working-set) peak with a 1.5 GiB floor, only once a resident
    measurement of the project exists; commit is still checked against the full private peak.
    Existing build output is never overwritten unless existing_output='replace' ('keep_copy' moves
    it aside first and puts it back if the build fails). reserve_mib
    sets the physical memory (and commit) that must remain free at the expected peak. Nothing is
    killed. Library/ and Bee caches are kept. start=True runs it; ask the user first."""
    _need_windows()
    cfg = unity_build.machine_profile(machine_profile, reserve_mib)
    jwc = job_worker_count if job_worker_count is not None else cfg.get("job_worker_count")
    threads = bee_build_threads_experimental if bee_build_threads_experimental is not None \
        else cfg.get("bee_build_threads") if target != "win64" or workspace else None
    spec = unity_build.plan(project, target, execute_method=execute_method, build_profile=build_profile,
                            output=output, job_worker_count=jwc, nographics=nographics,
                            emcc_cores=emcc_cores_experimental, workspace=workspace, existing_output=existing_output,
                            bee_build_threads=threads, binaryen_cores=binaryen_cores_experimental)
    est = unity_build.estimate(spec["project"], spec["target"], spec.get("evidence"))
    mem = rt.winmon.memory_status()
    state = rt.pressure.update(mem)
    paging = unity_build.paging_rate(rt.winmon)
    builds = unity_build.scan(rt.winmon)
    decision = unity_build.admission(builds, mem, state, est["peak_bytes"], cfg, paging, spec["project"],
                                     resident=unity_build.resident_of(est))
    view = {"workspace": spec.get("workspace"), "editor": spec["editor"], "project": spec["project"],
            "target": spec["target"], "unity_version": spec["unity_version"], "command": spec["args"],
            "env": spec["env"], "env_note": spec["env_note"], "notes": spec["notes"], "output": spec["output"],
            "log_file": spec["log_file"], "machine_profile": {"name": cfg["name"], "about": cfg["about"]},
            "estimate": {"peak_mib": _mib(est["peak_bytes"]), "source": est["source"], "basis": est["basis"],
                         "resident_peak_mib": _mib(est["resident_bytes"]), "resident_source": est["resident_source"],
                         "resident_basis": est["resident_basis"]},
            "resources_now": {"physical_total_mib": _mib(mem["physical_total"]),
                              "physical_available_mib": _mib(mem["physical_available"]),
                              "load_percent": mem["load_percent"], "commit_percent": mem["commit_percent"],
                              "commit_headroom_mib": _mib(mem["commit_headroom"]),
                              "pages_input_per_s": None if paging is None else round(paging),
                              "pressure": state.get("level"),
                              "trend_points_per_min": state.get("trend_points_per_min"),
                              "unity_processes": len(builds)},
            "admission": decision, "would_start_now": decision["ok"] and not (spec["output"] or {}).get("blocked"),
            "waiting_reasons": decision["reasons"]}
    view["expected_behavior"] = _expected_behavior(spec, decision, cfg, est)
    if not start:
        view["started"] = False
        view["next"] = "Call again with start=True (after the user agrees) to queue it."
        return view
    if (spec["output"] or {}).get("blocked"):
        raise RuntimeError("the output folder already has files; choose existing_output='keep_copy' or 'replace' "
                           "(with the user's agreement), or another output")
    job = rt.orchestrator.submit(spec, max_wait_s=max(60, min(float(max_wait_minutes), 1440) * 60), profile=cfg)
    view.update(started=True, build_id=job["id"], state=job["state"])
    return view


def _method_found(project, method):
    """Is there a C# file under Assets/ declaring the build method's class and method?"""
    cls, name = method.split(".")[-2:]
    root = Path(project) / "Assets"
    for f in list(root.rglob(f"{cls}.cs"))[:20] if root.exists() else ():
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if re.search(rf"\bclass\s+{re.escape(cls)}\b", text) and re.search(rf"\bstatic\s+\w+\s+{re.escape(name)}\s*\(",
                                                                          text):
            return str(PurePosixPath(*f.relative_to(Path(project)).parts))
    return None


@tool
def unity_workspaces() -> dict[str, Any]:
    """The local Unity build workspaces (unity_workspaces.json in the server's state folder, or
    IPAD_RELAY_UNITY_WORKSPACES) with a read-only check of each: the project is a Unity project,
    its own editor exists and has the project's version, the build method is declared under
    Assets/, the output folder and whether it already has files, the reference logs, and the
    memory estimate the queue would use. Nothing is built or changed."""
    try:
        spaces = unity_workspaces_mod.load()
    except unity_workspaces_mod.WorkspaceError as exc:
        return {"file": str(unity_workspaces_mod.config_path()), "error": str(exc)}
    out = {"file": str(unity_workspaces_mod.config_path()), "workspaces": {}}
    for name, ws in spaces.items():
        row = {"project": ws["project"], "target": ws["target"], "problems": []}
        try:
            version = unity_build.project_version(ws["project"])
            row["unity_version"] = version
            exe = unity_build.editor_path(version, ws)
            row["editor"] = str(exe)
            row["editor_version"] = unity_workspaces_mod.exe_version(exe)
        except unity_build.BuildError as exc:
            row["problems"].append(str(exc))
        if ws.get("execute_method"):
            row["execute_method"] = ws["execute_method"]
            found = _method_found(ws["project"], ws["execute_method"])
            row["method_declared_in"] = found
            if not found:
                row["problems"].append("the build method was not found under Assets/")
        if ws.get("output"):
            folder = Path(ws["project"]) / ws["output"]
            row["output"] = {"folder": str(folder), "has_files": unity_build.has_files(folder),
                             "env": ws.get("output_env"),
                             "new_folder_per_build": bool(ws.get("output_env"))}
        logs = ws.get("reference_logs") or []
        row["reference_logs"] = [{"path": l, "exists": Path(l).is_file()} for l in logs]
        est = unity_build.estimate(ws["project"], ws["target"], ws.get("evidence"))
        row["estimate"] = {"peak_mib": _mib(est["peak_bytes"]), "source": est["source"], "basis": est["basis"],
                         "resident_peak_mib": _mib(est["resident_bytes"]), "resident_source": est["resident_source"],
                         "resident_basis": est["resident_basis"]}
        out["workspaces"][name] = row
    return out


@tool
def unity_build_memory_profile(pid: Optional[int] = None, seconds: float = 120, interval_s: float = 1.0,
                               read_log: bool = True) -> dict[str, Any]:
    """Watch a running Unity build read-only (default: the only batch build running) for up to
    `seconds` (max 1800) or until it exits, sampling its process tree and system memory every
    interval_s. Returns peak private memory of the build tree, peak system memory, minimum
    available memory and commit per stage, with the tool roles using the most memory. Lines
    added to the build's -logFile meanwhile are analyzed with monitor timestamps. Saved under
    the server's unity-builds folder for unity_build_analyze and unity_build_recommend."""
    _need_windows()
    builds = unity_build.scan(rt.winmon)
    if pid is None:
        batch = [b for b in builds if b["is_batch_build"]]
        if len(batch) != 1:
            raise RuntimeError(f"{len(batch)} batch builds are running; pass pid (see unity_build_status)")
        pid = batch[0]["pid"]
    match = next((b for b in builds if b["pid"] == int(pid)), None)
    if match is None:
        raise RuntimeError(f"pid {pid} is not a Unity.exe process tree root")
    details = rt.winmon.process_details(int(pid), command_line=True) or {}
    flags = unity_build.parse_command_line(details.get("command_line"))
    prof = unity_build.Profiler(rt.winmon, int(pid), interval=max(0.25, min(float(interval_s), 10)),
                                log_path=flags.get("logfile") if read_log else None)
    summary = prof.run(max_seconds=max(5, min(float(seconds), 1800)))
    profile_id = time.strftime("%Y%m%d-%H%M%S") + f"-watch-{pid}"
    d = relay_config.home() / "unity-builds"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{profile_id}.json").write_text(json.dumps({
        "id": profile_id, "state": "observed", "project": flags.get("projectpath"),
        "target": (flags.get("buildtarget") or "").lower() or None, "job_worker_count": flags.get("job-worker-count"),
        "profile": summary}, indent=1, default=str), encoding="utf-8")
    summary["profile_id"] = profile_id
    summary["build_exited"] = int(pid) not in rt.winmon.process_table()
    return summary


# ------------------------------------------------------------------ v2.1: iPad Metal GPU
def _metal_call(action, req=None, timeout=TIMEOUT):
    name, uploaded = rt.metal.ensure(rt.transport)
    outcome = _run_ipad(metal_backend.task_code(name, action, req), None, f"metal-{(req or {}).get('kernel', action)}",
                        False, timeout=timeout)
    result = metal_backend.parse(outcome.get("stdout")) if outcome["outcome"] == "completed" else None
    if result and result.get("missing_module"):  # workspace cleaned since: upload again once
        rt.metal.forget()
        name, uploaded = rt.metal.ensure(rt.transport)
        outcome = _run_ipad(metal_backend.task_code(name, action, req), None, "metal-retry", False, timeout=timeout)
        result = metal_backend.parse(outcome.get("stdout")) if outcome["outcome"] == "completed" else None
    return outcome, result, uploaded


def _failure_text(outcome):
    """Why an iPad run failed, in words, also when the iPad printed nothing."""
    text = _brief(outcome).get("stderr") or outcome.get("error")
    if text:
        return text
    if outcome.get("outcome") == "failed" and not (outcome.get("stdout") or "").strip():
        return (f"the iPad's Python exited with status {outcome.get('status')} and printed nothing. If this "
                "happens every few calls, one of a-Shell's interpreter slots is broken: restart a-Shell on "
                "the iPad (see Troubleshooting). The run was not repeated.")
    return None


@tool
def ipad_gpu_capabilities() -> dict[str, Any]:
    """The iPad's Metal GPU: device name, maximum buffer size, recommended working set,
    unified memory, the predefined kernels available, and float64 support (none). The iPad
    GPU is a separate device reached over Wi-Fi: it does not add VRAM to the PC, cannot run
    CUDA, and does not replace Unity's WebGL compiler."""
    outcome, result, uploaded = _metal_call("capabilities", timeout=60)
    if result is None:
        return {"metal": False, "outcome": outcome["outcome"], "error": _failure_text(outcome)}
    result["module_uploaded_now"] = uploaded
    return result


def _local_reference(req):
    """The same NumPy float32 reference in a separate PC process (IPAD_RELAY_LOCAL_PYTHON), with
    its peak working set and peak private memory measured."""
    outcome = executor.run_local(metal_backend.local_code(req), "metal-cpu-" + new_task_id(), measure=True,
                                 timeout=1800)
    if outcome["outcome"] != "completed":
        return {"error": clean(outcome.get("stderr") or outcome.get("error") or "")[-400:],
                "outcome": outcome["outcome"]}
    out = metal_backend.parse(outcome.get("stdout")) or {}
    m = outcome.get("metrics") or {}
    out["process_wall_s"] = round(m.get("wall_s", 0.0), 3)
    out["pc_peak_working_set_mib"] = _mib(m.get("peak_bytes"))
    out["pc_peak_private_mib"] = _mib(m.get("peak_private_bytes"))
    return out


def _place_asset(project, asset_path, sha, overwrite, write):
    decision = unity_assets.precheck(project, asset_path, sha, overwrite)
    if decision == "unchanged":
        return {"asset": asset_path, "action": "unchanged", "sha256": sha,
                "note": "identical content already in place; nothing transferred or reimported"}
    if decision == "refuse":
        return {"asset": asset_path, "action": "refused",
                "note": "the asset exists with different content; pass overwrite=True to replace it (its .meta and "
                        "GUID are kept). Nothing was transferred."}
    return unity_assets.place(project, asset_path, write, expected_sha=sha, overwrite=overwrite)


@tool
def ipad_metal_compute(kernel: Literal["fbm", "distance_field", "blur", "matmul", "mandelbrot", "particles"],
                       params: dict[str, Any], precision: Literal["float32", "float64"] = "float32",
                       validate: Literal["sample", "full"] = "sample", save_as: Optional[str] = None,
                       format: Literal["npy", "r32", "raw16", "png16", "png8"] = "npy",
                       unity_project: Optional[str] = None, unity_asset_path: Optional[str] = None,
                       overwrite: bool = False, cpu_fallback: bool = False, region: Optional[list[int]] = None,
                       use_cache: bool = True) -> dict[str, Any]:
    """Run a predefined, validated float32 Metal kernel on the iPad GPU. Kernels: fbm (terrain
    heightmap noise: width, height, octaves, seed, scale, offset_x/y), distance_field (width,
    height, points), blur (separable Gaussian: width, height, radius, sigma; input fbm or an
    uploaded .npy 'input'), matmul (m, k, n, seed), mandelbrot (width, height, max_iter,
    bounds), particles (count, steps, dt, k, damping, seed). Results are checked against a
    NumPy float32 reference (bit-exact for all but matmul, which is checked against the float32
    error bound; distance_field allows 3 ulp); a failed check returns an error, not data.
    precision='float64' is refused, never converted. save_as writes the result on the iPad in
    `format` (raw16 = Unity terrain RAW, 16-bit little-endian); with unity_project and
    unity_asset_path (under Assets/) it is copied into the project: never over a different
    existing file unless overwrite=True, identical files are left alone, .meta files and GUIDs
    are never touched. cpu_fallback=True runs the same NumPy reference on the PC when the iPad
    is unreachable (fbm, mandelbrot, distance_field), unless memory pressure is CRITICAL.
    region=[x0, y0, x1, y1] saves and transfers only that part of an image result (16/8-bit
    scaling still uses the whole result's range, so tiles match). For Unity assets, a validated
    result already brought to the PC by an identical request is reused (use_cache=False to
    recompute), and when replacing an asset only the 256 KiB blocks that differ are fetched."""
    ext = {"npy": "npy", "r32": "r32", "raw16": "raw", "png16": "png", "png8": "png"}[format]
    auto_name = f"metal-{new_task_id()}.{ext}" if unity_project and not save_as else None
    req = metal_backend.validate(kernel, params, precision=precision, validate_mode=validate,
                                 save=save_as or auto_name, fmt=format, region=region)
    if bool(unity_project) != bool(unity_asset_path):
        raise RuntimeError("give both unity_project and unity_asset_path, or neither")
    started = time.perf_counter()
    dest = None
    if unity_project:
        _, dest = unity_assets.resolve(unity_project, unity_asset_path)  # check before spending GPU time
    key = metal_backend.cache_key(req) if unity_project and use_cache else None
    hit = rt.metal_cache.get(key) if key else None
    if hit:
        data, meta = hit
        result = {"ran_on": "pc-cache", "cache": "hit", "kernel": kernel, "precision": "float32",
                  "saved": {k: meta.get(k) for k in ("format", "bytes", "sha256", "value_range", "region")},
                  "validation": meta.get("validation"),
                  "note": "identical request already computed, validated and brought to the PC; no GPU run or "
                          "transfer"}
        result["unity_asset"] = _place_asset(unity_project, unity_asset_path, meta["sha256"], overwrite,
                                             lambda tmp: Path(tmp).write_bytes(data))
        result["end_to_end_s"] = round(time.perf_counter() - started, 3)
        return result
    outcome, result, uploaded = _metal_call("run", req, timeout=300)
    if result is None:
        out = {"ran_on": None, "outcome": outcome["outcome"], "task_id": outcome["task_id"],
               "error": _failure_text(outcome)}
        if outcome["outcome"] == "unavailable" and cpu_fallback and kernel in metal_backend.CPU_FALLBACK:
            level = rt.pressure_state().get("level") if os.name == "nt" else None
            if level == "CRITICAL":
                out["fallback"] = "not run: PC memory pressure is CRITICAL"
            else:
                out["fallback"] = _local_reference(req)
                out["ran_on"] = "pc-cpu (NumPy float32 reference, identical arithmetic)"
        elif outcome["outcome"] in ("unknown", "interrupted"):
            out["note"] = "The iPad may still have run it; it was not retried. Check ipad_result(task_id)."
        return out
    result["module_uploaded_now"] = uploaded
    result["task_id"] = outcome["task_id"]
    result["ran_on"] = "ipad-gpu"
    if result.get("error") or not unity_project or not result.get("saved"):
        return result
    saved = result["saved"]
    result["cache"] = "miss" if key else "off"
    try:
        def write(tmp):
            base = dest.read_bytes() if overwrite and dest is not None and dest.is_file() else None
            data, info = transfer.download_bytes(rt.transport, saved["name"], base=base)
            result["transfer"] = {k: info[k] for k in ("bytes", "fetched_bytes", "reused_bytes", "wire_bytes", "calls",
                                                       "codecs", "seconds", "silent_retries")}
            Path(tmp).write_bytes(data)
            if key:
                rt.metal_cache.put(key, data, {k: saved.get(k) for k in ("format", "bytes", "value_range", "region")}
                                   | {"validation": result.get("validation")})
        result["unity_asset"] = _place_asset(unity_project, unity_asset_path, saved["sha256"], overwrite, write)
        result["end_to_end_s"] = round(time.perf_counter() - started, 3)
    finally:
        if auto_name:  # a result named by this tool is removed from the iPad once handled
            try:
                transfer.cleanup(rt.transport, names=[auto_name])
                result["ipad_file_removed"] = True
            except Exception:
                result["ipad_file_removed"] = False
    return result


@tool
def ipad_metal_benchmark(kernel: Literal["fbm", "distance_field", "blur", "matmul", "mandelbrot", "particles"],
                         params: dict[str, Any], runs: int = 3, include_pc_cpu: bool = True,
                         include_ipad_cpu: bool = True, download: bool = False) -> dict[str, Any]:
    """Measure one kernel for real: iPad GPU (compile, kernel, dispatch, whole task with Relay
    round trip), the same NumPy float32 reference on the iPad CPU and on the PC CPU, and
    optionally the time to bring the result to the PC (download). Outputs are compared by
    SHA-256. The PC CPU run is skipped when memory pressure is HIGH or CRITICAL."""
    runs = max(1, min(int(runs), 10))
    req = metal_backend.validate(kernel, params, repeat=runs, save=f"bench-{kernel}.npy" if download else None)
    out = {"kernel": kernel, "params": req["params"], "precision": "float32"}
    t = time.perf_counter()
    outcome, gpu, uploaded = _metal_call("run", req, timeout=600)
    if gpu is None:
        return {"error": "iPad GPU run failed", "outcome": outcome["outcome"], "detail": _brief(outcome)}
    gpu["relay_task_wall_s"] = round(time.perf_counter() - t, 3)
    out["ipad_gpu"] = {k: gpu.get(k) for k in ("compile_s", "gpu_kernel_s", "dispatch_wall_s", "total_s",
                                               "relay_task_wall_s", "validation", "result", "gpu_buffer_mib")}
    if download and gpu.get("saved"):
        t = time.perf_counter()
        data, info = transfer.download_bytes(rt.transport, gpu["saved"]["name"])
        out["download"] = {"bytes": info["bytes"], "wire_bytes": info["wire_bytes"], "calls": info["calls"],
                           "codecs": info["codecs"], "seconds": round(time.perf_counter() - t, 3)}
    if include_ipad_cpu and kernel in metal_backend.CPU_FALLBACK:
        t = time.perf_counter()
        oc, cpu, _ = _metal_call("cpu_reference", req, timeout=600)
        out["ipad_cpu"] = cpu if cpu else {"error": oc["outcome"]}
        if cpu:
            out["ipad_cpu"]["relay_task_wall_s"] = round(time.perf_counter() - t, 3)
    if include_pc_cpu and kernel in metal_backend.CPU_FALLBACK:
        level = rt.pressure_state().get("level") if os.name == "nt" else None
        out["pc_cpu"] = {"skipped": f"PC memory pressure {level}"} if level in ("HIGH", "CRITICAL") \
            else _local_reference(req)
    shas = {k: v["result"]["sha256"] for k, v in out.items() if isinstance(v, dict) and "result" in v
            and isinstance(v["result"], dict) and "sha256" in v["result"]}
    out["outputs_identical"] = len(set(shas.values())) == 1 if len(shas) > 1 else None
    out["note"] = ("Real measurements from this run. gpu_kernel_s is GPU execution only; total_s includes setup "
                   "and validation on the iPad; relay_task_wall_s is what the PC waited.")
    return out


@tool
def ipad_codex_task(prompt: str, task_id: Optional[str] = None, timeout_s: float = 300) -> dict[str, Any]:
    """Experimental, disabled by default (IPAD_RELAY_ENABLE_CODEX=1). Hands a prompt to the
    Codex CLI on the iPad only if Codex can enforce a read-only or workspace-write sandbox
    there. On current iPadOS it cannot, so this returns state 'blocked'. Never weakens the
    sandbox. Inference runs in OpenAI's cloud, not on the iPad."""
    return codex_delegate.run_task(rt.transport, prompt, task_id=task_id, timeout=max(30, min(timeout_s, 1800)))


if __name__ == "__main__":
    server.run(transport="stdio")
