"""Partitioned jobs across the PC and the iPad, and the background queue worker.

Parallelism, stated plainly: the PC and the iPad compute at the same time, and the PC can
run several local chunks in separate processes. The iPad runs one chunk at a time, because
a-Shell Relay executes one command at a time. Nothing here runs two iPad chunks at once.

Every chunk is an inline task in the persistent store with the idempotency key
"job:<job_id>:<index>[:pc]". Inline tasks are held by this server while they run and are
never claimed by a dispatcher, so a chunk cannot be picked up a second time behind the
job's back. When the PC recomputes a chunk the iPad could not run, the iPad task is marked
superseded (pointing at the PC task), so it can never run later either. Running the same
job id again reuses finished chunks, including results produced by a fallback.
"""
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import executor
from task_store import OwnershipError
import partition
import relay_config


def store_state(outcome, *, queue=False):
    """Map an executor outcome to a task-store state."""
    state = outcome.get("state")
    if state in ("done", "failed", "cancelled", "interrupted"):
        return state
    if state == "unavailable":
        return "queued" if queue else "unavailable"
    return "unknown"  # running, missing after a lost delivery, unknown


def _fields(outcome):
    return {k: outcome.get(k) for k in ("status", "stdout", "stderr", "metrics", "error")}


def finish_quietly(store, task_id, state, log, **fields):
    """finish(), but if this server lost the task (its lease expired and another server took
    it over), keep the late outcome in the task's history instead of overwriting the record."""
    try:
        return store.finish(task_id, state, **fields)
    except OwnershipError as exc:
        log.warning("task %s: %s", task_id, exc)
        store.note(task_id, f"late outcome '{state}' from {store.owner} not applied: {exc}")
        return None


class JobRunner:
    def __init__(self, store, transport=None, local_workers=2, chunk_timeout=executor.DEFAULT_TIMEOUT,
                 local_timeout=600):
        self.store = store
        self.transport = transport
        self.local_workers = max(1, int(local_workers))
        self.chunk_timeout = chunk_timeout
        self.local_timeout = local_timeout
        self.log = relay_config.logger()

    def _obtain(self, key, code, target, kind, meta):
        """Get the chunk task for key, held by this server and ready to run, or decide not
        to run it. Return ("run", task), ("reuse", finished_task) or ("skip", {reason, state, id})."""
        task, created = self.store.submit(code, target=target, kind=kind, idempotency_key=key, meta=meta,
                                          state="sent")
        if created:
            return "run", task
        state = task["state"]
        if state == "done" and task["status"] == 0:
            return "reuse", task
        if state == "superseded":
            by = self.store.get(task["superseded_by"]) if task["superseded_by"] else None
            if by and by["state"] == "done" and by["status"] == 0:
                return "reuse", by
            return "skip", {"reason": f"superseded by {task['superseded_by']}, which has no successful result",
                            "state": state, "id": task["id"]}
        if state in ("unavailable", "queued", "failed", "done"):
            # Never delivered, or finished with a known error: sending it again is not ambiguous.
            held = self.store.acquire(task["id"], (state,), note="job run again")
            if held:
                return "run", held
            return "skip", {"reason": "another runner holds this chunk", "state": "busy", "id": task["id"]}
        return "skip", {"reason": f"earlier attempt ended {state}; not re-run automatically", "state": state,
                        "id": task["id"]}

    def _run_one(self, task, device, measure):
        """Run a task this server holds and record the outcome."""
        if device == "pc":
            out = executor.run_local(task["code"], task["id"], measure=measure, timeout=self.local_timeout)
        else:
            out = executor.run_ipad(self.transport, task["code"], task["id"], measure=measure,
                                    timeout=self.chunk_timeout, fetch_metrics=True)
        finish_quietly(self.store, task["id"], store_state(out), self.log, **_fields(out))
        return out

    def run(self, job_id, template, chunks, devices, *, reducer="sum", kind="job", measure=False,
            pure=True, allow_fallback=True, validate=None, progress=None):
        """Run chunks on their assigned devices and reduce the results.

        devices: one of "pc"/"ipad" per chunk. pure=True declares the template a pure
        computation, which allows a chunk the iPad could not finish to be recomputed on the PC.
        validate: {"rel_tol", "abs_tol"} to recompute one iPad chunk on the PC and compare."""
        if len(chunks) != len(devices):
            raise ValueError("one device per chunk is required")
        if "ipad" in devices and self.transport is None:
            raise ValueError("no iPad transport configured")
        started = time.perf_counter()
        report = [{"index": i, "device": d, "range": list(c)} for i, (c, d) in enumerate(zip(chunks, devices))]
        outcomes, lock = {}, threading.Lock()
        busy = {"pc": 0.0, "ipad": 0.0}
        ipad_tasks = {}
        superseded = []
        ipad_down = threading.Event()

        def record(i, device, task, out, seconds):
            with lock:
                outcomes[i] = (device, task, out)
                busy[device] += seconds
                report[i].update(device=device, task_id=task["id"] if task else None, outcome=out["outcome"],
                                 seconds=round(seconds, 4), reused=out.get("reused", False))
                if progress:
                    progress(len(outcomes), len(chunks))

        def run_chunk(i, device):
            code = partition.chunk_code(template, chunks[i][0], chunks[i][1], i)
            key = f"job:{job_id}:{i}" + (":pc" if device == "pc" else "")
            action, value = self._obtain(key, code, "local" if device == "pc" else "ipad", kind,
                                         {"job": job_id, "chunk": i})
            if device == "ipad" and action != "reuse":
                ipad_tasks[i] = value["id"]
            if action == "reuse":
                ran_on = "pc" if value["target"] == "local" else "ipad"
                record(i, ran_on, value, {"outcome": "completed", "stdout": value["stdout"], "reused": True,
                                          "metrics": value["metrics"]}, 0.0)
                return
            if action == "skip":
                # An earlier unknown/interrupted attempt keeps that outcome, so pure work may fall back.
                outcome = value["state"] if value["state"] in ("unknown", "interrupted") else "not_run"
                record(i, device, None, {"outcome": outcome, "error": value["reason"]}, 0.0)
                return
            t = time.perf_counter()
            out = self._run_one(value, device, measure)
            record(i, device, value, out, time.perf_counter() - t)

        ipad_list = [i for i, d in enumerate(devices) if d == "ipad"]
        pc_list = [i for i, d in enumerate(devices) if d == "pc"]
        pool = ThreadPoolExecutor(self.local_workers)
        futures = [pool.submit(run_chunk, i, "pc") for i in pc_list]
        for i in ipad_list:  # serial on this thread: Relay runs one command at a time
            if ipad_down.is_set():
                break
            run_chunk(i, "ipad")
            if outcomes[i][2]["outcome"] == "unavailable":
                ipad_down.set()
        for f in futures:
            f.result()
        # Fallback: chunks the iPad never ran (unreachable) or, for pure work, could not finish.
        retry = [i for i in ipad_list if i not in outcomes or (
            outcomes[i][2]["outcome"] == "unavailable" or
            (pure and outcomes[i][2]["outcome"] in ("interrupted", "unknown")))]
        fallback = retry if retry and allow_fallback else []
        if fallback:
            list(pool.map(lambda i: run_chunk(i, "pc"), fallback))
            for i in fallback:
                device, task, out = outcomes[i]
                if out["outcome"] == "completed" and i in ipad_tasks and task:
                    # The PC produced this chunk: the iPad task must never run later.
                    if self.store.supersede(ipad_tasks[i], task["id"]):
                        superseded.append(ipad_tasks[i])
        pool.shutdown()
        results, failed = [], []
        for i in range(len(chunks)):
            device, task, out = outcomes.get(i, (devices[i], None, {"outcome": "not_run"}))
            if out["outcome"] != "completed":
                failed.append({"index": i, "device": device, "outcome": out["outcome"],
                               "error": out.get("error") or (out.get("stderr") or "")[-300:]})
                continue
            try:
                results.append(partition.parse_result(out["stdout"]))
            except ValueError as exc:
                failed.append({"index": i, "device": device, "outcome": "bad_result", "error": str(exc)})
        summary = {"job_id": job_id, "chunks": report, "fallback_to_pc": fallback, "superseded": superseded,
                   "failed": failed, "wall_s": round(time.perf_counter() - started, 4),
                   "busy_s": {k: round(v, 4) for k, v in busy.items()}}
        if failed:
            summary.update(state="incomplete", result=None)
            return summary
        value = partition.reduce(results, reducer)
        summary.update(state="completed", result=value, digest=partition.digest(value))
        ran_on_ipad = [i for i in ipad_list if outcomes[i][0] == "ipad"]
        if validate and ran_on_ipad:
            summary["validation"] = self._cross_check(job_id, template, chunks, ran_on_ipad[0], results,
                                                      kind, validate)
        return summary

    def _cross_check(self, job_id, template, chunks, index, results, kind, tol):
        code = partition.chunk_code(template, chunks[index][0], chunks[index][1], index)
        action, value = self._obtain(f"job:{job_id}:{index}:check", code, "local", kind + "-check",
                                     {"job": job_id, "chunk": index, "check": True})
        if action == "run":
            out = self._run_one(value, "pc", False)
        elif action == "reuse":
            out = {"outcome": "completed", "stdout": value["stdout"]}
        else:
            out = {"outcome": "not_run"}
        if out["outcome"] != "completed":
            return {"index": index, "ok": False, "error": "PC recomputation failed"}
        ipad_value = results[index] if index < len(results) else None
        pc_value = partition.parse_result(out["stdout"])
        diffs = partition.compare(ipad_value, pc_value, rel_tol=tol.get("rel_tol", 1e-9),
                                  abs_tol=tol.get("abs_tol", 0.0))
        return {"index": index, "ok": not diffs, "differences": diffs[:20],
                "ipad_digest": partition.digest(ipad_value), "pc_digest": partition.digest(pc_value)}


class Dispatcher:
    """Background worker for queued tasks: one iPad worker (serial) and local workers.

    Several servers may share one database (several MCP clients, or a restart while the
    old process lingers). Claims are atomic in the database, and recovery only touches
    tasks whose owner stopped renewing its lease, never a live server's work."""

    def __init__(self, store, transport=None, local_workers=1, recover_every=None, gate=None):
        """gate: optional callable() -> {"local_workers": n, "max_peak_mib": m or None,
        "include_optional": bool}, consulted before each local claim (memory pressure)."""
        self.store = store
        self.gate = gate
        self.transport = transport
        self.local_workers = max(1, int(local_workers))
        self.recover_every = recover_every or store.lease_s
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.threads = []
        self.current = {"ipad": None}
        self.log = relay_config.logger()

    def start(self):
        if self.threads:
            return
        self.recover()
        targets = ([("ipad", 0)] if self.transport else []) + [("local", i) for i in range(self.local_workers)]
        for target, index in targets:
            th = threading.Thread(target=self._loop, args=(target, index), daemon=True,
                                  name=f"dispatch-{target}-{index}")
            th.start()
            self.threads.append(th)
        th = threading.Thread(target=self._recover_loop, daemon=True, name="dispatch-recover")
        th.start()
        self.threads.append(th)

    def _recover_loop(self):
        while not self.stop.wait(self.recover_every):
            try:
                self.recover()
            except Exception:
                self.log.exception("recovery pass failed")

    def recover(self):
        """Resolve tasks whose owner stopped (lease expired), and reconcile unknown iPad tasks
        with the iPad journal. Never re-runs anything that may have started. Return a list of
        (task_id, new_state)."""
        done = []
        for task in self.store.orphans():
            held = self.store.take_over(task["id"])
            if held:
                done.append((held["id"], self._resolve(held)))
        if self.transport:
            for task in self.store.pending("ipad"):
                if task["state"] == "unknown":
                    held = self.store.acquire(task["id"], ("unknown",), note="reconcile with the iPad journal",
                                              count_attempt=False)
                    if held:
                        done.append((held["id"], self._resolve(held)))
        return done

    def _resolve(self, task):
        """Decide the state of a task this server just took over. Return the new state."""
        if task["target"] == "local":
            state, fields = "interrupted", {"error": "The server running this local task stopped before it "
                                            "finished. Its child process may have run on; check its outputs."}
        elif not self.transport:
            state, fields = "unknown", {"error": "Its server stopped; the iPad journal was not checked "
                                        "(IPAD_IP is not set here)."}
        else:
            out = executor.reconcile(self.transport, task["id"])
            if out["state"] == "missing":
                # Never started on the iPad: safe to deliver later. Only queue tasks go back to the queue.
                state = "queued" if task["dispatch"] == "queue" else "unavailable"
                fields = {"error": "never started on the iPad"}
            else:
                state, fields = store_state(out), _fields(out)
        finish_quietly(self.store, task["id"], state, self.log, **fields)
        return state

    def submit(self, code, target="ipad", **kw):
        task, created = self.store.submit(code, target=target, **kw)
        self.wake.set()
        return task, created

    def _limits(self, target, index):
        """Claim filters for this worker under the gate, or None if it must not claim now."""
        if target != "local" or self.gate is None:
            return {}
        try:
            g = self.gate() or {}
        except Exception:
            self.log.warning("dispatch gate failed; using no limits", exc_info=True)
            return {}
        if index >= g.get("local_workers", self.local_workers):
            return None
        return {"max_peak_mib": g.get("max_peak_mib"), "include_optional": g.get("include_optional", True)}

    def _loop(self, target, index=0):
        while not self.stop.is_set():
            limits = self._limits(target, index)
            if limits is None:  # this worker is paused by memory pressure
                self.stop.wait(2.0)
                continue
            task = self.store.claim_next(target, **limits)
            if task is None:
                self.wake.wait(1.0)
                self.wake.clear()
                continue
            try:
                if target == "ipad":
                    self.current["ipad"] = task["id"]
                    out = executor.run_ipad(self.transport, task["code"], task["id"], measure=bool(task["measure"]),
                                            fetch_metrics=True)
                else:
                    out = executor.run_local(task["code"], task["id"], measure=bool(task["measure"]))
                finish_quietly(self.store, task["id"], store_state(out, queue=True), self.log, **_fields(out))
                if out["outcome"] == "unavailable":
                    self.stop.wait(5.0)  # iPad away: the task is queued again; back off
            except Exception as exc:  # keep the worker alive
                self.log.exception("dispatcher %s: task %s crashed", target, task["id"])
                finish_quietly(self.store, task["id"], "unknown", self.log,
                               error=f"dispatcher error: {type(exc).__name__}")
            finally:
                if target == "ipad":
                    self.current["ipad"] = None
