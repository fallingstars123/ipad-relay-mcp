"""Task lifecycle regressions: fallback never leaves a runnable duplicate, claims are atomic
across connections and processes, recovery never touches a live server's work, ownership
is enforced, and the database stays consistent after a hard kill."""
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from helpers import FakeTransport, ROOT
import jobs
import partition
import task_store
from task_store import OwnershipError, TaskStore, _SCHEMA_V1

WORKER = str(Path(__file__).with_name("lifecycle_worker.py"))
TEMPLATE = "import json\ntotal = sum(range(START, STOP))\nprint(json.dumps(total))"


def wait_for(check, timeout=30.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(step)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        os.environ["IPAD_RELAY_HOME"] = str(self.home / "pc")
        self.db = self.home / "pc" / "t.sqlite3"
        self.stores, self.procs, self.dispatchers = [], [], []

    def tearDown(self):
        for d in self.dispatchers:
            d.stop.set()
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)
            for f in (p.stdin, p.stdout):
                if f:
                    f.close()
        for d in self.dispatchers:
            for th in d.threads:
                th.join(timeout=10)
        for s in self.stores:
            try:
                s.close()
            except sqlite3.ProgrammingError:
                pass
        os.environ.pop("IPAD_RELAY_HOME", None)
        self.tmp.cleanup()

    def store(self, **kw):
        s = TaskStore(self.db, **kw)
        self.stores.append(s)
        return s

    def worker(self, *args):
        p = subprocess.Popen([sys.executable, "-B", WORKER, *map(str, args)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, cwd=str(ROOT))
        self.procs.append(p)
        return p

    def dispatcher(self, store, transport=None, workers=1, recover_every=None):
        d = jobs.Dispatcher(store, transport, local_workers=workers, recover_every=recover_every)
        self.dispatchers.append(d)
        return d


class FallbackTests(Base):
    """The reviewer's scenario: iPad chunk unavailable, PC fallback succeeds."""

    def run_down_job(self, store, job="j2", fallback=True):
        chunks = partition.plan_chunks(100, chunk_size=25)
        out = jobs.JobRunner(store, FakeTransport(self.home, ["down"] * 10)).run(
            job, TEMPLATE, chunks, ["ipad"] * 4, allow_fallback=fallback)
        return chunks, out

    def test_successful_fallback_leaves_nothing_claimable(self):
        store = self.store()
        _, out = self.run_down_job(store)
        self.assertEqual((out["state"], out["result"]), ("completed", sum(range(100))))
        self.assertIsNone(store.claim_next("ipad"))  # the reported bug: this returned job:j2:0
        self.assertIsNone(store.claim_next("local"))
        ipad_task = store.by_key("job:j2:0")
        pc_task = store.by_key("job:j2:0:pc")
        self.assertEqual(ipad_task["state"], "superseded")
        self.assertEqual(ipad_task["superseded_by"], pc_task["id"])
        self.assertEqual((pc_task["state"], pc_task["status"]), ("done", 0))
        self.assertEqual(out["superseded"], [ipad_task["id"]])
        self.assertEqual([(e["from_state"], e["to_state"]) for e in store.events(ipad_task["id"])],
                         [(None, "sent"), ("sent", "unavailable"), ("unavailable", "superseded")])
        for i in (1, 2, 3):  # never sent once the iPad was known to be down
            self.assertIsNone(store.by_key(f"job:j2:{i}"))
        self.assertEqual(store.integrity(), [])

    def test_fallback_holds_across_restart_and_reconnection(self):
        store = self.store()
        chunks, first = self.run_down_job(store)
        store.close()
        # A new server process (new owner) starts with the iPad reachable again.
        again = self.store()
        ipad = FakeTransport(self.home)
        d = self.dispatcher(again, ipad, recover_every=0.2)
        d.start()
        time.sleep(1.0)
        self.assertEqual(ipad.calls, [])  # nothing was delivered to the iPad
        self.assertEqual(again.by_key("job:j2:0")["state"], "superseded")
        rerun = jobs.JobRunner(again, ipad).run("j2", TEMPLATE, chunks, ["ipad"] * 4)
        self.assertEqual(rerun["digest"], first["digest"])
        reused = {c["index"]: (c["reused"], c["device"]) for c in rerun["chunks"]}
        self.assertEqual(reused[0], (True, "pc"))  # the fallback result is reused, not recomputed
        self.assertEqual(again.by_key("job:j2:0")["attempts"], 1)
        self.assertEqual(again.integrity(), [])

    def test_undelivered_chunk_without_fallback_is_sent_once_later(self):
        store = self.store()
        chunks, out = self.run_down_job(store, job="j3", fallback=False)
        self.assertEqual(out["state"], "incomplete")
        self.assertEqual(store.by_key("job:j3:0")["state"], "unavailable")
        self.assertIsNone(store.claim_next("ipad"))  # undelivered inline work is never auto-claimed
        ipad = FakeTransport(self.home)
        rerun = jobs.JobRunner(store, ipad).run("j3", TEMPLATE, chunks, ["ipad"] * 4)
        self.assertEqual(rerun["result"], sum(range(100)))
        task = store.by_key("job:j3:0")
        self.assertEqual((task["state"], task["attempts"]), ("done", 2))

    def test_ambiguous_ipad_outcome_is_never_repeated_on_the_ipad(self):
        store = self.store()
        chunks = partition.plan_chunks(10, chunk_size=10)
        # Sent, then Relay stays busy: the outcome is unknown.
        busy = FakeTransport(self.home, ["busy", "busy"])
        out = jobs.JobRunner(store, busy).run("j4", TEMPLATE, chunks, ["ipad"], pure=False)
        self.assertEqual(out["state"], "incomplete")
        self.assertEqual(store.by_key("job:j4:0")["state"], "unknown")
        ipad = FakeTransport(self.home)
        rerun = jobs.JobRunner(store, ipad).run("j4", TEMPLATE, chunks, ["ipad"], pure=False)
        self.assertEqual(rerun["state"], "incomplete")
        self.assertEqual(ipad.calls, [])  # not re-sent
        # Declared pure, the PC may recompute it; the unknown iPad task is superseded, not repeated.
        pure = jobs.JobRunner(store, ipad).run("j4", TEMPLATE, chunks, ["ipad"], pure=True)
        self.assertEqual(pure["result"], sum(range(10)))
        self.assertEqual(store.by_key("job:j4:0")["state"], "superseded")
        self.assertEqual(ipad.calls, [])

    def test_compute_auto_style_supersede_only_after_success(self):
        store = self.store()
        rec, _ = store.record("print(1)", target="ipad", kind="auto", task_id="auto-1", state="unavailable",
                              error="down")
        self.assertIsNone(store.supersede("missing-id", "x"))
        done, _ = store.record("print(1)", target="local", kind="auto", task_id="auto-1-pc", state="done", status=0)
        self.assertEqual(store.supersede(rec["id"], done["id"])["state"], "superseded")
        self.assertIsNone(store.supersede(done["id"], rec["id"]))  # a done task is never superseded


class ClaimTests(Base):
    def test_independent_connections_never_claim_the_same_task(self):
        a, b = self.store(), self.store()
        ids = [a.submit(f"print({i})")[0]["id"] for i in range(40)]
        got = []
        while True:
            x, y = a.claim_next("ipad"), b.claim_next("ipad")
            got += [t["id"] for t in (x, y) if t]
            if not x and not y:
                break
        self.assertEqual(sorted(got), sorted(ids))
        self.assertEqual(len(set(got)), len(got))

    def test_concurrent_worker_processes(self):
        store = self.store()
        ids = {store.submit(f"print({i})", target="local")[0]["id"] for i in range(300)}
        workers = [self.worker("claim", self.db, "local") for _ in range(4)]
        for w in workers:
            self.assertEqual(w.stdout.readline().strip(), "ready")
        for w in workers:  # release them together
            w.stdin.write("\n")
            w.stdin.flush()
        claimed = []
        for w in workers:
            claimed.append(json.loads(w.stdout.readline()))
            w.wait(timeout=60)
        flat = [t for c in claimed for t in c]
        self.assertEqual(len(flat), len(set(flat)), "a task was claimed twice")
        self.assertEqual(set(flat), ids)
        self.assertGreater(sum(1 for c in claimed if c), 1, "only one worker got tasks; no contention tested")
        for tid in ids:
            task = store.get(tid)
            self.assertEqual(task["attempts"], 1)
            self.assertEqual(sum(1 for e in store.events(tid) if e["note"] == "claimed"), 1)
        self.assertEqual(store.integrity(), [])

    def test_two_servers_with_dispatchers_run_each_task_once(self):
        a, b = self.store(), self.store()
        da = self.dispatcher(a, FakeTransport(self.home), workers=2)
        db = self.dispatcher(b, FakeTransport(self.home), workers=2)
        da.start()
        db.start()
        tasks = [da.submit(f"print({i})", target="local", kind="multi")[0] for i in range(8)]
        tasks += [db.submit(f"print({i} * 2)", target="ipad", kind="multi")[0] for i in range(4)]
        db.wake.set()
        da.wake.set()
        self.assertTrue(wait_for(lambda: all(a.get(t["id"])["state"] == "done" for t in tasks), 90))
        owners = set()
        for t in tasks:
            got = a.get(t["id"])
            self.assertEqual(got["attempts"], 1)
            claims = [e for e in a.events(t["id"]) if e["note"] == "claimed"]
            self.assertEqual(len(claims), 1)
            owners.add(claims[0]["owner"])
        self.assertEqual(len(a.live_owners()), 2)
        self.assertEqual(a.integrity(), [])


class OwnershipTests(Base):
    def test_other_owner_cannot_finish_or_take_a_live_task(self):
        a, b = self.store(lease_s=30), self.store()
        task, _ = a.submit("print(1)", target="local", state="sent")
        with self.assertRaises(OwnershipError):
            b.finish(task["id"], "done", status=0)
        self.assertIsNone(b.take_over(task["id"]))
        self.assertIsNone(b.supersede(task["id"], "other"))
        with self.assertRaises(ValueError):
            b.cancel(task["id"])
        self.assertEqual(b.get(task["id"])["state"], "sent")
        self.assertEqual(a.finish(task["id"], "done", status=0)["state"], "done")
        with self.assertRaises(OwnershipError):  # finishing twice is refused too
            a.finish(task["id"], "failed")

    def test_expired_lease_takeover_and_late_result(self):
        a = self.store(lease_s=0.3, heartbeat=False)
        b = self.store()
        task, _ = a.submit("print(1)", target="local", state="sent")
        time.sleep(0.5)
        self.assertEqual([t["id"] for t in b.orphans()], [task["id"]])
        self.assertEqual(b.take_over(task["id"])["owner"], b.owner)
        self.assertIsNone(self.store().take_over(task["id"]))  # only one recoverer wins
        b.finish(task["id"], "interrupted", error="owner stopped")
        # The original owner wakes up late: its result is kept as history, not applied.
        self.assertIsNone(jobs.finish_quietly(a, task["id"], "done", logging.getLogger("test"),
                                              status=0, stdout="1\n"))
        final = b.get(task["id"])
        self.assertEqual(final["state"], "interrupted")
        self.assertIn("late outcome 'done'", b.events(task["id"])[-1]["note"])

    def test_heartbeat_keeps_long_tasks_owned(self):
        a = self.store(lease_s=0.4)
        task, _ = a.submit("print(1)", target="local", state="sent")
        time.sleep(1.2)  # three lease periods
        self.assertEqual(self.store().orphans(), [])
        self.assertGreater(a.get(task["id"])["lease_until"], time.time())


class RecoveryTests(Base):
    def test_recover_never_touches_a_live_servers_task(self):
        holder = self.worker("hold", self.db, "local", "inline", 0.5)
        tid = holder.stdout.readline().strip()
        other = self.store()
        d = self.dispatcher(other)
        time.sleep(1.5)  # three of the holder's lease periods
        self.assertEqual(d.recover(), [])
        self.assertEqual(other.get(tid)["state"], "sent")
        holder.kill()  # the holding server dies mid-task
        holder.wait(timeout=10)
        time.sleep(0.8)
        self.assertEqual(d.recover(), [(tid, "interrupted")])
        self.assertEqual(d.recover(), [])  # resolved once
        self.assertEqual(other.integrity(), [])

    def test_killed_worker_with_undelivered_ipad_tasks(self):
        store = self.store()
        queued, _ = store.submit("print(5)", target="ipad", kind="q")
        h1 = self.worker("hold", self.db, "ipad", "queue", 0.5)
        self.assertEqual(h1.stdout.readline().strip(), queued["id"])
        h2 = self.worker("hold", self.db, "ipad", "inline", 0.5)
        inline_id = h2.stdout.readline().strip()
        for h in (h1, h2):
            h.kill()
            h.wait(timeout=10)
        time.sleep(0.8)
        ipad = FakeTransport(self.home)  # the iPad journal has neither task: they never started
        d = self.dispatcher(store, ipad)
        self.assertEqual(sorted(d.recover()), sorted([(queued["id"], "queued"), (inline_id, "unavailable")]))
        self.assertEqual(store.claim_next("ipad")["id"], queued["id"])  # queue work goes back to the queue
        self.assertIsNone(store.claim_next("ipad"))  # inline work does not

    def test_journal_result_is_recovered_not_rerun(self):
        store = self.store(lease_s=0.3, heartbeat=False)
        ipad = FakeTransport(self.home)
        task, _ = store.submit("print(6 * 7)", target="ipad", kind="q", state="sent")
        import executor
        executor.run_ipad(ipad, task["code"], task["id"])  # it ran; then its server died before recording
        runs = len(ipad.calls)
        time.sleep(0.5)
        d = self.dispatcher(self.store(), ipad)
        self.assertEqual(d.recover(), [(task["id"], "done")])
        self.assertEqual(store.get(task["id"])["stdout"], "42\n")
        self.assertEqual(len(ipad.calls), runs + 1)  # one journal read, no second run

    def test_persistent_queue_survives_restart(self):
        first = self.store()
        tasks = [first.submit(f"print({i} + 1)", target="local", kind="persist")[0] for i in range(3)]
        first.close()
        second = self.store()
        self.dispatcher(second, workers=2).start()
        self.assertTrue(wait_for(lambda: all(second.get(t["id"])["state"] == "done" for t in tasks), 60))
        self.assertEqual([second.get(t["id"])["stdout"] for t in tasks], ["1\n", "2\n", "3\n"])


class DatabaseTests(Base):
    def test_consistent_after_hard_kill(self):
        for _ in range(2):
            p = self.worker("churn", self.db)
            self.assertEqual(p.stdout.readline().strip(), "ready")
            time.sleep(1.5)
            p.kill()  # TerminateProcess on Windows, SIGKILL elsewhere: no cleanup runs
            p.wait(timeout=10)
            store = TaskStore(self.db)
            try:
                self.assertEqual(store.integrity(), [])
                count = store._db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
                self.assertGreater(count, 0)
            finally:
                store.close()

    def test_migration_from_v1_with_backup(self):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        legacy = sqlite3.connect(str(self.db))
        legacy.executescript(_SCHEMA_V1)
        now = time.time()
        rows = [("q1", "queued", 0, None), ("s1", "sent", 1, now), ("d1", "done", 0, now)]
        for tid, state, attempts, started in rows:
            legacy.execute("INSERT INTO tasks (id, kind, target, state, code, code_sha256, created, started, attempts)"
                           " VALUES (?, 'old', 'ipad', ?, 'print(1)', 'x', ?, ?, ?)", (tid, state, now, started,
                                                                                        attempts))
        legacy.commit()
        legacy.close()
        store = self.store()
        self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], task_store.SCHEMA_VERSION)
        backup = self.db.with_name(self.db.name + ".bak-v1")
        self.assertTrue(backup.exists())
        old = sqlite3.connect(str(backup))
        self.assertEqual(old.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 3)
        self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 0)
        old.close()
        self.assertEqual(store.get("d1")["dispatch"], "inline")
        self.assertEqual(store.orphans(), [])  # a recent ownerless row is not assumed dead
        self.assertEqual(store.claim_next("ipad")["id"], "q1")
        reopened = self.store()  # opening again does not migrate twice
        self.assertEqual(reopened.get("q1")["state"], "sent")


class MigrationV3Tests(Base):
    def test_v2_database_gains_pressure_columns_with_backup(self):
        first = TaskStore(self.db, heartbeat=False)
        first.submit("print(1)", target="local")
        first.close()
        con = sqlite3.connect(self.db)
        con.execute("ALTER TABLE tasks DROP COLUMN peak_mib")
        con.execute("ALTER TABLE tasks DROP COLUMN optional")
        con.execute("PRAGMA user_version = 2")
        con.commit()
        con.close()
        store = self.store(heartbeat=False)
        cols = {r[1] for r in store._db.execute("PRAGMA table_info(tasks)")}
        self.assertTrue({"peak_mib", "optional"} <= cols)
        self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertTrue(self.db.with_name(self.db.name + ".bak-v2").exists())
        task = store.claim_next("local", max_peak_mib=10, include_optional=False)
        self.assertIsNotNone(task)  # old rows have no estimate and are not optional
        self.assertEqual(store.integrity(), [])


class RedactionTests(Base):
    def test_token_never_reaches_the_store(self):
        store = self.store()
        ipad = FakeTransport(self.home)
        leak = TEMPLATE + "\nprint('" + ipad.token + "')"
        jobs.JobRunner(store, ipad).run("leak", leak, partition.plan_chunks(5, chunk_size=5), ["ipad"])
        task = store.by_key("job:leak:0")
        self.assertIn("[redacted]", task["stdout"])
        recorded = [task["stdout"], task["stderr"] or "", task["error"] or "", json.dumps(task["metrics"])]
        recorded += [e["note"] or "" for e in store.events(task["id"])]
        self.assertFalse(any(ipad.token in r for r in recorded))


if __name__ == "__main__":
    unittest.main()
