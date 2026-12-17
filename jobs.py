"""Partitioned jobs across the PC and the iPad, and the background queue worker.

Parallelism, stated plainly: the PC and the iPad compute at the same time, and the PC can
run several local chunks in separate processes. The iPad runs one chunk at a time, because
a-Shell Relay executes one command at a time. Nothing here runs two iPad chunks at once.

Every chunk is a task in the persistent store with the idempotency key
"job:<job_id>:<index>[:pc]". Running the same job id again reuses chunks that already
finished successfully, so an interrupted job resumes instead of starting over.
"""
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import executor
import partition
import relay_config


class JobRunner:
    def __init__(self, store, transport=None, local_workers=2, chunk_timeout=executor.DEFAULT_TIMEOUT,
                 local_timeout=600):
        self.store = store
        self.transport = transport
        self.local_workers = max(1, int(local_workers))
        self.chunk_timeout = chunk_timeout
        self.local_timeout = local_timeout
        self.log = relay_config.logger()

    def _task(self, job_id, index, device, code, kind):
        key = f"job:{job_id}:{index}" + (":pc" if device == "pc" else "")
        target = "local" if device == "pc" else "ipad"
        task, created = self.store.submit(code, target=target, kind=kind, idempotency_key=key,
                                          meta={"job": job_id, "chunk": index})
        return task, created

    def _finish(self, task, outcome):
        state = {"done": "done", "unavailable": "queued", "cancelled": "cancelled"}.get(outcome["state"],
                                                                                         outcome["state"])
        if state not in ("queued", "done", "cancelled", "interrupted", "unknown", "failed"):
            state = "unknown"
        self.store.update(task["id"], state=state, status=outcome.get("status"), finished=time.time(),
                          stdout=outcome.get("stdout"), stderr=outcome.get("stderr"),
                          metrics=outcome.get("metrics"), error=outcome.get("error"))

    def _run_one(self, task, device, measure):
        self.store.update(task["id"], state="sent", started=time.time(), attempts=task["attempts"] + 1)
        if device == "pc":
            out = executor.run_local(task["code"], task["id"], measure=measure, timeout=self.local_timeout)
        else:
            out = executor.run_ipad(self.transport, task["code"], task["id"], measure=measure,
                                    timeout=self.chunk_timeout, fetch_metrics=True)
        self._finish(task, out)
        return out

    def run(self, job_id, template, chunks, devices, *, reducer="sum", kind="job", measure=False,
            pure=True, allow_fallback=True, validate=None, progress=None):
        """Run chunks on their assigned devices and reduce the results.

        devices: one of "pc"/"ipad" per chunk. pure=True declares the template a pure
        computation, which allows a chunk the iPad could not run to be recomputed on the PC.
        validate: {"rel_tol", "abs_tol"} to recompute one iPad chunk on the PC and compare."""
        if len(chunks) != len(devices):
            raise ValueError("one device per chunk is required")
        if "ipad" in devices and self.transport is None:
            raise ValueError("no iPad transport configured")
        started = time.perf_counter()
        report = [{"index": i, "device": d, "range": list(c)} for i, (c, d) in enumerate(zip(chunks, devices))]
        outcomes, lock = {}, threading.Lock()
        busy = {"pc": 0.0, "ipad": 0.0}
        fallback = []
        ipad_down = threading.Event()

        def record(i, device, task, out, seconds):
            with lock:
                outcomes[i] = (device, task, out)
                busy[device] += seconds
                report[i].update(device=device, task_id=task["id"], outcome=out["outcome"],
                                 seconds=round(seconds, 4), reused=out.get("reused", False))
                if progress:
                    progress(len(outcomes), len(chunks))

        def run_chunk(i, device):
            code = partition.chunk_code(template, chunks[i][0], chunks[i][1], i)
            task, created = self._task(job_id, i, device, code, kind)
            if not created and task["state"] == "done" and task["status"] == 0:
                record(i, device, task, {"outcome": "completed", "stdout": task["stdout"], "reused": True,
                                         "metrics": task["metrics"]}, 0.0)
                return
            if not created and task["state"] in ("unknown", "interrupted", "sent"):
                record(i, device, task, {"outcome": task["state"], "error": "earlier attempt ended "
                                         f"{task['state']}; not re-run automatically"}, 0.0)
                return
            t = time.perf_counter()
            out = self._run_one(task, device, measure)
            record(i, device, task, out, time.perf_counter() - t)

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
        if retry and allow_fallback:
            fallback = retry
            list(pool.map(lambda i: run_chunk(i, "pc"), retry))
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
        summary = {"job_id": job_id, "chunks": report, "fallback_to_pc": fallback, "failed": failed,
                   "wall_s": round(time.perf_counter() - started, 4),
                   "busy_s": {k: round(v, 4) for k, v in busy.items()}}
        if failed:
            summary.update(state="incomplete", result=None)
            return summary
        value = partition.reduce(results, reducer)
        summary.update(state="completed", result=value, digest=partition.digest(value))
        if validate and ipad_list:
            summary["validation"] = self._cross_check(job_id, template, chunks, ipad_list[0], results,
                                                      kind, validate)
        return summary

    def _cross_check(self, job_id, template, chunks, index, results, kind, tol):
        code = partition.chunk_code(template, chunks[index][0], chunks[index][1], index)
        task, _ = self.store.submit(code, target="local", kind=kind + "-check",
                                    idempotency_key=f"job:{job_id}:{index}:check")
        out = self._run_one(task, "pc", False) if task["state"] != "done" else {
            "outcome": "completed", "stdout": task["stdout"]}
        if out["outcome"] != "completed":
            return {"index": index, "ok": False, "error": "PC recomputation failed"}
        ipad_value = results[index] if index < len(results) else None
        pc_value = partition.parse_result(out["stdout"])
        diffs = partition.compare(ipad_value, pc_value, rel_tol=tol.get("rel_tol", 1e-9),
                                  abs_tol=tol.get("abs_tol", 0.0))
        return {"index": index, "ok": not diffs, "differences": diffs[:20],
                "ipad_digest": partition.digest(ipad_value), "pc_digest": partition.digest(pc_value)}


class Dispatcher:
    """Background worker for queued tasks: one iPad worker (serial) and local workers."""

    def __init__(self, store, transport=None, local_workers=1):
        self.store = store
        self.transport = transport
        self.local_workers = max(1, int(local_workers))
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.threads = []
        self.current = {"ipad": None}
        self.log = relay_config.logger()

    def start(self):
        if self.threads:
            return
        self.recover()
        targets = (["ipad"] if self.transport else []) + ["local"] * self.local_workers
        for target in targets:
            th = threading.Thread(target=self._loop, args=(target,), daemon=True, name=f"dispatch-{target}")
            th.start()
            self.threads.append(th)

    def recover(self):
        """Resolve tasks left in flight by an earlier server process. Never re-runs them."""
        for task in self.store.pending():
            if task["state"] == "queued":
                continue
            if task["target"] == "local":
                self.store.update(task["id"], state="interrupted", finished=time.time(),
                                  error="The server stopped while this local task was running.")
            elif self.transport:
                out = executor.reconcile(self.transport, task["id"])
                if out["outcome"] in ("completed", "failed"):
                    self.store.update(task["id"], state="done", status=out["status"], stdout=out["stdout"],
                                      stderr=out["stderr"], metrics=out.get("metrics"), finished=time.time())
                elif out["outcome"] == "missing":
                    self.store.requeue(task["id"])  # never started on the iPad: safe to send
                else:
                    self.store.update(task["id"], state=out["outcome"] if out["outcome"] in
                                      ("interrupted", "unknown") else "unknown", error=out.get("error"))

    def submit(self, code, target="ipad", **kw):
        task, created = self.store.submit(code, target=target, **kw)
        self.wake.set()
        return task, created

    def _loop(self, target):
        while not self.stop.is_set():
            task = self.store.claim_next(target)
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
                if out["outcome"] == "unavailable":
                    self.store.update(task["id"], state="queued", error=out["error"])
                    self.stop.wait(5.0)  # iPad away: keep the task queued and back off
                    continue
                state = {"done": "done", "cancelled": "cancelled", "failed": "failed"}.get(
                    out["state"], out["state"] if out["state"] in ("interrupted", "unknown") else "unknown")
                self.store.update(task["id"], state=state, status=out.get("status"), stdout=out.get("stdout"),
                                  stderr=out.get("stderr"), metrics=out.get("metrics"), error=out.get("error"),
                                  finished=time.time())
            except Exception as exc:  # keep the worker alive
                self.log.exception("dispatcher %s: task %s crashed", target, task["id"])
                self.store.update(task["id"], state="unknown", error=f"dispatcher error: {type(exc).__name__}")
            finally:
                self.current["ipad"] = None if target == "ipad" else self.current["ipad"]
