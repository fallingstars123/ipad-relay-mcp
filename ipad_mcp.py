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
import partition
import relay_client
import relay_config
import resources
import scheduler
import transfer
from ipad_commands import OUTPUT_LIMIT, check_task_id, new_task_id, outcome_of, python_command, result_command
from task_store import TaskStore

TIMEOUT = executor.DEFAULT_TIMEOUT
VERSION = "2.0.0"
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
            self._dispatcher = jobs.Dispatcher(self.store, transport, local_workers=workers)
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
                idempotency_key: Optional[str] = None, measure_memory: bool = False) -> dict[str, Any]:
    """Queue a task and return at once. A background worker runs iPad tasks one at a time and
    local tasks in separate processes. The queue survives server restarts. The same
    idempotency_key returns the existing task instead of queueing a duplicate.
    Follow with ipad_progress(task_id); cancel with ipad_cancel(task_id)."""
    task, created = rt.dispatcher().submit(code, target=target, kind=kind, idempotency_key=idempotency_key,
                                           measure=measure_memory)
    return {"task_id": task["id"], "created": created, "state": task["state"], "target": task["target"],
            "queue_position": rt.store.queue_position(task["id"])}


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
                        capabilities=found, session="warm", history=history)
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
    chunks = partition.plan_chunks(int(n_items), chunk_size=chunk_size, max_chunks=None if chunk_size else 8)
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


@tool
def ipad_codex_task(prompt: str, task_id: Optional[str] = None, timeout_s: float = 300) -> dict[str, Any]:
    """Experimental, disabled by default (IPAD_RELAY_ENABLE_CODEX=1). Hands a prompt to the
    Codex CLI on the iPad only if Codex can enforce a read-only or workspace-write sandbox
    there. On current iPadOS it cannot, so this returns state 'blocked'. Never weakens the
    sandbox. Inference runs in OpenAI's cloud, not on the iPad."""
    return codex_delegate.run_task(rt.transport, prompt, task_id=task_id, timeout=max(30, min(timeout_s, 1800)))


if __name__ == "__main__":
    server.run(transport="stdio")
