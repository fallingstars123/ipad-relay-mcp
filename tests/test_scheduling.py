"""Scheduler policies, partitioning, validation and partitioned jobs."""
import os
from pathlib import Path
import tempfile
import time
import unittest

from helpers import FakeTransport
import jobs
import partition
import scheduler as sch
from task_store import TaskStore

GiB = 2**30


def snap(avail_gib, load, cpu):
    return {"memory": {"available_bytes": {"value": avail_gib * GiB}, "load_percent": {"value": load}},
            "cpu_percent": {"value": cpu}}


IPAD = {"memory": {"available_bytes": {"value": 2 * GiB}}}
CAPS = {"ipad": {"numpy_linalg": True, "shapely2_vectorized": False, "shapely_basic": True}}


def env(pc=None, **kw):
    kw.setdefault("ipad_reachable", True)
    kw.setdefault("capabilities", CAPS)
    return sch.Env(pc=pc or snap(8, 40, 20), ipad=IPAD, **kw)


class SchedulerTests(unittest.TestCase):
    def test_small_task_stays_local_under_balanced(self):
        p = sch.TaskProfile(kind="alloc", algorithms=[sch.Algorithm("alloc", seconds={"pc": 0.29, "ipad": 0.3},
                                                                    peak_mib={"pc": 27})])
        d = sch.decide(p, env(session="cold_direct"), "balanced")
        self.assertEqual(d["device"], "pc")

    def test_memory_first_offloads_when_warm(self):
        p = sch.TaskProfile(kind="raster", algorithms=[sch.Algorithm("edt", seconds={"pc": 1.08, "ipad": 1.0},
                                                                     peak_mib={"pc": 63})])
        d = sch.decide(p, env(), "memory_first")
        self.assertEqual(d["device"], "ipad")
        self.assertGreater(d["savings_vs_best_local"]["pc_mib"], 50)
        self.assertEqual(d["fallback"]["device"], "pc")

    def test_cold_mcp_makes_offload_cost_memory(self):
        p = sch.TaskProfile(kind="raster", algorithms=[sch.Algorithm("edt", seconds={"pc": 1.08, "ipad": 1.0},
                                                                     peak_mib={"pc": 63})])
        d = sch.decide(p, env(session="cold_mcp"), "memory_first")
        self.assertEqual(d["device"], "pc")  # 144 MiB client > 63 MiB task

    def test_algorithm_selection_prefers_optimized_local(self):
        portable = sch.Algorithm("portable", seconds={"pc": 7.59, "ipad": 3.90}, peak_mib={"pc": 70},
                                 requires={"ipad": ["shapely_basic"]})
        vectorized = sch.Algorithm("vectorized", devices=("pc",), seconds={"pc": 2.72}, peak_mib={"pc": 71})
        p = sch.TaskProfile(kind="geometry", algorithms=[portable, vectorized])
        d = sch.decide(p, env(), "performance_first")
        self.assertEqual((d["device"], d["algorithm"]), ("pc", "vectorized"))
        d = sch.decide(p, env(), "memory_first")
        self.assertEqual((d["device"], d["algorithm"]), ("ipad", "portable"))

    def test_capability_and_reachability_block_ipad(self):
        algo = sch.Algorithm("v2", seconds={"pc": 5, "ipad": 1}, requires={"ipad": ["shapely2_vectorized"]})
        d = sch.decide(sch.TaskProfile(algorithms=[algo]), env(), "ipad_only")
        self.assertEqual(d["mode"], "blocked")
        self.assertTrue(any("failed its test" in r for r in d["reasons"]))
        algo = sch.Algorithm("x", seconds={"pc": 5, "ipad": 1}, requires={"ipad": ["sklearn_knn"]})
        d = sch.decide(sch.TaskProfile(algorithms=[algo]), env(), "performance_first")
        self.assertEqual(d["device"], "pc")  # untested capability blocks the iPad
        d = sch.decide(sch.TaskProfile(algorithms=[sch.Algorithm("y", seconds={"pc": 5, "ipad": 1})]),
                       env(ipad_reachable=False), "performance_first")
        self.assertEqual(d["device"], "pc")

    def test_protected_workloads_stay_local(self):
        p = sch.TaskProfile(kind="training", algorithms=[sch.Algorithm("t", seconds={"pc": 100, "ipad": 1})])
        for policy in ("performance_first", "memory_first", "cpu_relief", "balanced"):
            self.assertEqual(sch.decide(p, env(), policy)["device"], "pc")
        self.assertEqual(sch.decide(p, env(), "ipad_only")["mode"], "blocked")

    def test_cpu_relief_and_pressure(self):
        p = sch.TaskProfile(kind="mc", algorithms=[sch.Algorithm("mc", seconds={"pc": 2.0, "ipad": 2.5},
                                                                 peak_mib={"pc": 40})])
        self.assertEqual(sch.decide(p, env(), "cpu_relief")["device"], "ipad")
        self.assertEqual(sch.decide(p, env(), "performance_first")["device"], "pc")
        self.assertEqual(sch.decide(p, env(pc=snap(1.2, 92, 85)), "balanced")["device"], "ipad")

    def test_pc_memory_rejection(self):
        p = sch.TaskProfile(algorithms=[sch.Algorithm("big", seconds={"pc": 1, "ipad": 1}, peak_mib={"pc": 900})])
        d = sch.decide(p, env(pc=snap(0.5, 97, 10)), "performance_first")
        self.assertEqual(d["device"], "ipad")
        d = sch.decide(p, env(pc=snap(0.5, 97, 10)), "local_only")
        self.assertEqual(d["mode"], "blocked")

    def test_hybrid_split(self):
        p = sch.TaskProfile(kind="mc", chunkable=True,
                            algorithms=[sch.Algorithm("mc", seconds={"pc": 4.0, "ipad": 4.0})])
        d = sch.decide(p, env(), "hybrid")
        self.assertEqual(d["mode"], "hybrid")
        self.assertAlmostEqual(d["ipad_share"], 0.5, places=2)
        d = sch.decide(sch.TaskProfile(algorithms=p.algorithms), env(), "hybrid")
        self.assertNotEqual(d["mode"], "hybrid")

    def test_history_overrides_estimates(self):
        p = sch.TaskProfile(kind="k", algorithms=[sch.Algorithm("a", seconds={"pc": 1, "ipad": 10})])
        e = env(history={("k", "a", "ipad"): 0.2})
        d = sch.decide(p, e, "performance_first")
        self.assertEqual(d["device"], "ipad")
        self.assertEqual(d["estimate"]["compute_source"], "history median")

    def test_bad_policy(self):
        with self.assertRaises(ValueError):
            sch.decide(sch.TaskProfile(), env(), "fastest")


class PartitionTests(unittest.TestCase):
    def test_plan_chunks(self):
        self.assertEqual(partition.plan_chunks(10, chunk_size=4), [(0, 4), (4, 8), (8, 10)])
        self.assertEqual(len(partition.plan_chunks(1000, bytes_per_item=1000, memory_budget_bytes=100_000)), 10)
        self.assertEqual(len(partition.plan_chunks(1000, chunk_size=1, max_chunks=4)), 4)
        for bad in (dict(n_items=0), dict(n_items=5, chunk_size=0), dict(n_items=5, chunk_size=-2)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                partition.plan_chunks(**bad)

    def test_assign_share(self):
        chunks = partition.plan_chunks(100, chunk_size=10)
        devs = partition.assign(chunks, 0.3)
        self.assertEqual(devs.count("ipad"), 3)
        self.assertEqual(partition.assign(chunks, 0.0), ["pc"] * 10)

    def test_reducers(self):
        self.assertEqual(partition.reduce([[1, 2], [3, 4]], "sum"), [4, 6])
        self.assertEqual(partition.reduce([[1], [2, 3]], "concat"), [1, 2, 3])
        s = partition.reduce([{"n": 2, "sum": 3.0, "sumsq": 5.0, "min": 1.0},
                              {"n": 1, "sum": 3.0, "sumsq": 9.0, "min": 3.0}], "stats")
        self.assertEqual((s["n"], s["mean"], s["min"]), (3, 2.0, 1.0))
        self.assertAlmostEqual(s["variance"], 1.0)
        with self.assertRaises(ValueError):
            partition.reduce([[1], [1, 2]], "sum")

    def test_compare_and_borderline(self):
        self.assertEqual(partition.compare({"a": 1.0, "b": [1, 2]}, {"a": 1.0 + 1e-12, "b": [1, 2]}), [])
        self.assertTrue(partition.compare(1.0, 1.001, rel_tol=1e-6))
        self.assertTrue(partition.compare(3, 4))
        r = partition.borderline([0.64634, 0.65100, 0.65216, 0.70], 0.65, 0.002)
        self.assertEqual([f["index"] for f in r["fail"]], [0])
        self.assertEqual([b["index"] for b in r["borderline"]], [1])
        self.assertFalse(r["ok"])
        self.assertEqual(partition.digest({"b": 1, "a": 2}), partition.digest({"a": 2, "b": 1}))


TEMPLATE = ("import json\ntotal = sum(range(START, STOP))\n"
            "print(json.dumps(total))")


class JobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        os.environ["IPAD_RELAY_HOME"] = str(self.home / "pc")
        self.store = TaskStore(self.home / "pc" / "t.sqlite3")

    def tearDown(self):
        self.store.close()
        os.environ.pop("IPAD_RELAY_HOME", None)
        self.tmp.cleanup()

    def test_hybrid_job_correct_and_resumable(self):
        chunks = partition.plan_chunks(1000, chunk_size=250)
        devices = partition.assign(chunks, 0.5)
        runner = jobs.JobRunner(self.store, FakeTransport(self.home), local_workers=2)
        out = runner.run("j1", TEMPLATE, chunks, devices, validate={"rel_tol": 0})
        self.assertEqual((out["state"], out["result"]), ("completed", sum(range(1000))))
        self.assertTrue(out["validation"]["ok"])
        again = runner.run("j1", TEMPLATE, chunks, devices)
        self.assertTrue(all(c["reused"] for c in again["chunks"]))
        self.assertEqual(again["digest"], out["digest"])

    def test_ipad_down_falls_back_to_pc(self):
        chunks = partition.plan_chunks(100, chunk_size=25)
        t = FakeTransport(self.home, ["down"] * 10)
        out = jobs.JobRunner(self.store, t).run("j2", TEMPLATE, chunks, ["ipad"] * 4)
        self.assertEqual((out["state"], out["result"]), ("completed", sum(range(100))))
        self.assertEqual(sorted(out["fallback_to_pc"]), [0, 1, 2, 3])
        self.assertEqual(t.calls, ["down"])  # stopped sending after the first failure

    def test_no_fallback_reports_incomplete(self):
        chunks = partition.plan_chunks(10, chunk_size=5)
        out = jobs.JobRunner(self.store, FakeTransport(self.home, ["down"] * 5)).run(
            "j3", TEMPLATE, chunks, ["ipad", "ipad"], allow_fallback=False)
        self.assertEqual(out["state"], "incomplete")

    def test_dispatcher_queue(self):
        d = jobs.Dispatcher(self.store, FakeTransport(self.home))
        d.start()
        try:
            task, _ = d.submit("print(7 * 6)", target="ipad", kind="q")
            local, _ = d.submit("print(1 + 1)", target="local", kind="q")
            for _ in range(200):
                if all(self.store.get(t["id"])["state"] == "done" for t in (task, local)):
                    break
                time.sleep(0.1)
            self.assertEqual(self.store.get(task["id"])["stdout"], "42\n")
            self.assertEqual(self.store.get(local["id"])["stdout"], "2\n")
        finally:
            d.stop.set()


if __name__ == "__main__":
    unittest.main()
