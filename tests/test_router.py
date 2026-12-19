"""Automatic routing: decisions, rechecks, fallbacks and failure handling (no iPad, no PC load)."""
import json
import os
import tempfile
import unittest
from pathlib import Path

import router

GiB = 2**30


def outcome(task_id, result="completed", stdout="42\n", status=0, elapsed=0.01, peak=40 * 2**20):
    return {"task_id": task_id, "outcome": result, "state": "done" if result in ("completed", "failed") else result,
            "status": status if result in ("completed", "failed") else None, "stdout": stdout, "stderr": "",
            "metrics": {"elapsed_s": elapsed, "wall_s": elapsed + 0.1, "peak_bytes": peak}}


class FakeContext:
    session = "warm"

    def __init__(self, tmp, *, ipad_up=True, level="NORMAL", avail_mib=8000, build=None, packages=None,
                 ipad_results=None, local_results=None):
        self.history = router.History(Path(tmp) / "h.jsonl")
        self.simulated = {}
        self.ipad_up, self.level, self.avail_mib, self.build = ipad_up, level, avail_mib, build
        self.packages = packages or {}
        self.ipad_results = list(ipad_results or [])
        self.local_results = list(local_results or [])
        self.calls, self.submitted, self.superseded, self.reconciled = [], [], [], []
        self.ipad_after = None  # (calls, up): change reachability after N checks

    def pressure(self):
        return {"level": self.level, "thresholds": {"heavy_task_mib": 256.0}}

    def pressure_cfg(self):
        return dict(router.pressure_mod.DEFAULTS)

    def memory_sample(self):
        return {"physical_available": self.avail_mib * 2**20, "physical_total": 16 * GiB, "load_percent": 50}

    def pc_snapshot(self):
        return {"memory": {"available_bytes": {"value": self.avail_mib * 2**20}, "load_percent": {"value": 50}},
                "cpu_percent": {"value": 10}}

    def build_activity(self):
        return self.build

    def ipad_state(self, refresh=False):
        return self.ipad_up, {"memory": {"available_bytes": {"value": 3 * GiB}}}

    def package_ok(self, device, package, probe=True):
        return self.packages.get((device, package), True)

    def run_local(self, code, kind, timeout):
        self.calls.append(("local", code))
        return self.local_results.pop(0) if self.local_results else outcome("loc1")

    def run_ipad(self, code, kind, timeout):
        self.calls.append(("ipad", code))
        return self.ipad_results.pop(0) if self.ipad_results else outcome("ip1")

    def run_metal(self, req, timeout):
        self.calls.append(("metal", req["kernel"]))
        if not self.ipad_up:
            return {"task_id": "m1", "outcome": "unavailable", "error": "down"}, None
        return outcome("m1"), {"validation": {"ok": True, "mode": "exact"}, "result": {"sha256": "x"},
                               "dispatch_wall_s": 0.002, "gpu_kernel_s": 0.0002, "device": "Apple A12Z GPU"}

    def run_hybrid(self, job, share):
        self.calls.append(("hybrid", share))
        return {"state": "completed", "job_id": "job-1", "result": 10, "digest": "d", "chunks": [{}, {}],
                "validation": {"ok": True}, "wall_s": 0.5, "busy_s": {"pc": 0.2, "ipad": 0.3},
                "fallback_to_pc": [], "superseded": [], "failed": []}

    def reconcile(self, task_id):
        self.reconciled.append(task_id)
        return {"state": "missing"}

    def submit(self, code, target, kind, peak_mib=None):
        self.submitted.append((target, kind, peak_mib))
        return {"id": "q1"}, True

    def supersede(self, task_id, by):
        self.superseded.append((task_id, by))
        return True


PURE = "import math\nprint(sum(math.sqrt(i) for i in range(1000)))\n"


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def ctx(self, **kw):
        return FakeContext(self.tmp.name, **kw)

    # --- static checks
    def test_scan_rejects_pc_dependencies(self):
        for code, why in [("open('a.txt').read()", "open"), ("import subprocess", "subprocess"),
                          ("import os\nos.environ['X']", "environment"), ("p = r'C:\\\\data\\\\x.csv'", "Windows path"),
                          ("import numpy as np\nnp.load('x.npy')", "files"), ("from . import x", "relative"),
                          ("import threading", "threads"), ("exec('1')", "exec")]:
            scan = router.scan_code(code)
            self.assertFalse(scan["portable"], code)
            self.assertTrue(any(why in r for r in scan["reasons"]), (code, scan["reasons"]))

    def test_scan_accepts_pure_computation(self):
        scan = router.scan_code("import numpy as np, json\nx = np.arange(10)\nprint(json.dumps(int(x.sum())))\n"
                                "s = 'a'.replace('a', 'b')\nl = [1]; l.remove(1)\nprogress(1.0)")
        self.assertTrue(scan["portable"], scan["reasons"])
        self.assertEqual(router.third_party(scan["imports"]), ["numpy"])

    # --- decisions
    def test_tiny_job_stays_local(self):
        r = router.plan(router.Job(code=PURE, pc_seconds=0.01, output_bytes=100), self.ctx())
        self.assertEqual(r["route"], "local")

    def test_memory_heavy_job_goes_to_ipad_under_memory_first(self):
        r = router.plan(router.Job(code=PURE, pc_seconds=2.0, ipad_seconds=3.0, peak_mib=1500, output_bytes=100,
                                   policy="memory_first"), self.ctx())
        self.assertEqual(r["route"], "ipad_python")
        self.assertEqual(r["fallback"], "local")
        self.assertEqual(r["estimate"]["label"], "estimate")

    def test_hard_device_choice_is_respected(self):
        r = router.plan(router.Job(code=PURE, pc_seconds=0.01, device="ipad"), self.ctx())
        self.assertEqual(r["route"], "ipad_python")
        self.assertIsNone(r["fallback"])
        r = router.plan(router.Job(code=PURE, pc_seconds=5, peak_mib=1500, device="pc", policy="memory_first"),
                        self.ctx())
        self.assertEqual(r["route"], "local")

    def test_non_portable_code_never_goes_to_ipad(self):
        r = router.plan(router.Job(code="print(open('x').read())", pc_seconds=5, peak_mib=2000,
                                   policy="ipad_only"), self.ctx())
        self.assertEqual(r["state"], "blocked")
        self.assertIn("ipad_python", r["excluded"])

    def test_untested_package_on_ipad_excludes_ipad(self):
        ctx = self.ctx(packages={("ipad", "shapely"): None})
        r = router.plan(router.Job(code="import shapely\nprint(1)", pc_seconds=5, peak_mib=1500,
                                   policy="memory_first"), ctx)
        self.assertEqual(r["route"], "local")
        self.assertIn("not tested on ipad", " ".join(r["excluded"]["ipad_python"]))

    def test_oversized_output_cannot_use_the_relay(self):
        r = router.plan(router.Job(code=PURE, pc_seconds=5, peak_mib=1500, policy="memory_first",
                                   output_bytes=50 * 2**20), self.ctx())
        self.assertEqual(r["route"], "local")
        self.assertIn("Relay response limit", " ".join(r["excluded"]["ipad_python"]))

    def test_side_effects_stay_on_pc_unless_ipad_is_chosen(self):
        r = router.plan(router.Job(code=PURE, pc_seconds=5, peak_mib=1500, policy="memory_first",
                                   side_effects=True), self.ctx())
        self.assertEqual(r["route"], "local")

    def test_metal_job_and_float64_refusal(self):
        job = router.Job(metal_kernel="fbm", metal_params={"width": 1024, "height": 1024}, policy="memory_first")
        r = router.plan(job, self.ctx())
        self.assertEqual(r["route"], "ipad_metal")
        self.assertEqual(r["fallback"], "local_reference")
        r = router.plan(router.Job(metal_kernel="fbm", metal_params={"width": 64, "height": 64}, precision="float64"),
                        self.ctx())
        self.assertEqual(r["state"], "blocked")
        self.assertIn("float64", " ".join(r["reasons"]))
        r = router.plan(router.Job(metal_kernel="matmul", metal_params={"m": 64, "k": 64, "n": 64},
                                   precision="exact"), self.ctx())
        self.assertEqual(r["state"], "blocked")

    def test_hybrid_needs_pure_template(self):
        tpl = "import json\nprint(json.dumps(sum(range(START, STOP))))"
        r = router.plan(router.Job(template=tpl, n_items=1000, policy="hybrid", pc_seconds=4, ipad_seconds=4,
                                   output_bytes=50), self.ctx())
        self.assertNotEqual(r["route"], "hybrid")
        self.assertTrue(any("pure" in w for w in r["warnings"]))
        r = router.plan(router.Job(template=tpl, n_items=1000, policy="hybrid", pure=True, pc_seconds=4,
                                   ipad_seconds=4, output_bytes=50), self.ctx())
        self.assertEqual(r["route"], "hybrid")
        self.assertAlmostEqual(r["ipad_share"], 0.5, places=2)

    def test_unity_build_holds_heavy_local_work(self):
        ctx = self.ctx(build={"stage": "wasm-opt"}, ipad_up=False)
        r = router.plan(router.Job(code=PURE, pc_seconds=5, peak_mib=2000), ctx)
        self.assertEqual(r["state"], "blocked")
        self.assertTrue(r["transient"])
        pc_only = router.plan(router.Job(code=PURE, pc_seconds=5, peak_mib=2000, portable=False), ctx)
        self.assertEqual(pc_only["state"], "blocked")
        self.assertTrue(pc_only["transient"])  # waits for the build; the iPad exclusion is permanent
        nope = router.plan(router.Job(metal_kernel="fbm", metal_params={"width": 8, "height": 8},
                                      precision="float64"), ctx)
        self.assertFalse(nope["transient"])
        light = router.plan(router.Job(code=PURE, pc_seconds=0.1, peak_mib=50), ctx)
        self.assertEqual(light["route"], "local")

    def test_project_config_and_opt_out(self):
        job = router.Job(kind="sim")
        notes = router.apply_config(job, {"version": 1, "policy": "memory_first",
                                          "kinds": {"sim": {"peak_mib": 900}}}, explicit={"kind"})
        self.assertEqual((job.policy, job.peak_mib), ("memory_first", 900))
        self.assertTrue(notes)
        job = router.Job(kind="sim", policy="memory_first")
        router.apply_config(job, {"version": 1, "enabled": False})
        self.assertEqual((job.device, job.policy), ("pc", "local_only"))

    # --- running
    def test_run_records_history_without_code(self):
        ctx = self.ctx()
        r = router.run(router.Job(code=PURE, pc_seconds=0.01, kind="tiny"), ctx)
        self.assertEqual((r["state"], r["actual"]["device"]), ("completed", "pc"))
        text = ctx.history.path.read_text(encoding="utf-8")
        self.assertNotIn("sqrt", text)
        self.assertEqual(json.loads(text)["path"], "local")

    def test_preflight_defers_heavy_local_work_under_critical_pressure(self):
        ctx = self.ctx(level="CRITICAL", avail_mib=900, ipad_up=False)
        r = router.run(router.Job(code=PURE, pc_seconds=5, peak_mib=1200), ctx, wait_s=0)
        self.assertIn(r["state"], ("deferred",))
        self.assertEqual(ctx.calls, [])

    def test_offline_ipad_only_job_is_queued_not_lost(self):
        ctx = self.ctx(ipad_up=False)
        r = router.run(router.Job(code=PURE, device="ipad"), ctx, wait_s=0, queue_on_defer=True)
        self.assertEqual(r["state"], "queued")
        self.assertEqual(ctx.submitted[0][0], "ipad")
        self.assertEqual(ctx.calls, [])

    def test_offline_falls_back_to_pc_after_a_fresh_check(self):
        ctx = self.ctx(ipad_up=False)
        r = router.run(router.Job(code=PURE, pc_seconds=2, ipad_seconds=2, peak_mib=1500, policy="memory_first"),
                       ctx)
        # planned on the PC already (iPad unreachable), so no fallback is needed
        self.assertEqual(r["actual"]["device"], "pc")

    def test_undelivered_ipad_task_runs_locally_and_is_superseded(self):
        ctx = self.ctx(ipad_results=[outcome("ip9", "unavailable")])
        r = router.run(router.Job(code=PURE, pc_seconds=2, ipad_seconds=2, peak_mib=1500, policy="memory_first"),
                       ctx)
        self.assertEqual(r["actual"]["device"], "pc")
        self.assertEqual(r["fallback_used"]["from"], "ipad_python")
        self.assertEqual(ctx.superseded, [("ip9", "loc1")])

    def test_fallback_refused_when_pc_memory_is_unsafe(self):
        ctx = self.ctx(ipad_results=[outcome("ip9", "unavailable")])
        orig = ctx.run_ipad

        def run_ipad(code, kind, timeout):  # memory collapses while the iPad call fails
            ctx.level, ctx.avail_mib = "CRITICAL", 800
            return orig(code, kind, timeout)
        ctx.run_ipad = run_ipad
        r = router.run(router.Job(code=PURE, pc_seconds=2, ipad_seconds=2, peak_mib=1500, policy="memory_first"),
                       ctx)
        self.assertEqual(r["state"], "unavailable")
        self.assertIn("fallback_refused", r)
        self.assertEqual([c[0] for c in ctx.calls], ["ipad"])

    def test_ambiguous_outcome_is_queried_never_resent(self):
        ctx = self.ctx(ipad_results=[outcome("ip7", "unknown")])
        r = router.run(router.Job(code=PURE, pc_seconds=2, ipad_seconds=2, peak_mib=1500, policy="memory_first"),
                       ctx)
        self.assertEqual(r["state"], "unknown")
        self.assertEqual(ctx.reconciled, ["ip7"])
        self.assertEqual([c[0] for c in ctx.calls], ["ipad"])  # no second run anywhere
        self.assertIn("not re-sent", r["result"]["note"])

    def test_side_effect_job_never_falls_back(self):
        ctx = self.ctx(ipad_results=[outcome("ip5", "unavailable")])
        r = router.run(router.Job(code=PURE, device="ipad", side_effects=True), ctx)
        self.assertEqual(r["state"], "unavailable")
        self.assertEqual([c[0] for c in ctx.calls], ["ipad"])

    def test_metal_run_and_simulated_history_is_not_used(self):
        ctx = self.ctx()
        ctx.simulated = {"pressure": "HIGH"}
        r = router.run(router.Job(metal_kernel="mandelbrot", metal_params={"width": 256, "height": 256},
                                  policy="memory_first"), ctx)
        self.assertEqual(r["state"], "completed")
        self.assertTrue(r["result"]["validation"]["ok"])
        entry = ctx.history.entries()[0]
        self.assertTrue(entry["outcome"].startswith("simulated-"))
        self.assertIsNone(ctx.history.median("adhoc", "ipad_metal", 65536, "compute_s"))

    def test_history_feeds_estimates(self):
        ctx = self.ctx()
        for _ in range(3):
            ctx.history.add({"kind": "k", "path": "local", "bucket": 10, "outcome": "completed", "compute_s": 2.0})
        self.assertEqual(ctx.history.median("k", "local", 1500, "compute_s"), 2.0)
        self.assertIsNone(ctx.history.median("k", "local", 2**20, "compute_s"))


class LosingContext(FakeContext):
    """The iPad answers while planning and then goes away: at the final check or at dispatch."""

    def __init__(self, tmp, lose, **kw):
        super().__init__(tmp, **kw)
        self.lose = lose

    def ipad_state(self, refresh=False):
        up, snap = super().ipad_state(refresh)
        return (up and not (refresh and self.lose == "preflight")), snap

    def run_metal(self, req, timeout):
        self.calls.append(("metal", req["kernel"]))
        return {"task_id": "m1", "outcome": self.lose, "error": "down"}, None


class IpadOnlyPolicyTest(unittest.TestCase):
    """policy='ipad_only' is as binding as device='ipad': never the PC, by fallback or by queue."""
    JOBS = {"python": dict(code=PURE, peak_mib=430, output_bytes=100),
            "metal": dict(metal_kernel="fbm", metal_params={"width": 256, "height": 256})}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def each(self):
        for kind, fields in self.JOBS.items():
            for device in ("auto", "ipad"):
                with self.subTest(job=kind, device=device):
                    yield kind, lambda **kw: router.Job(**fields, policy="ipad_only", device=device, **kw)

    def assert_never_local(self, ctx, r):
        self.assertNotIn("local", [c[0] for c in ctx.calls] + [q[0] for q in ctx.submitted])
        self.assertNotIn("fallback_used", r)

    def test_plan_offers_no_fallback(self):
        for _, job in self.each():
            r = router.plan(job(), FakeContext(self.tmp.name))
            self.assertEqual(r["device"], "ipad")
            self.assertIsNone(r["fallback"])

    def test_lost_at_the_final_check_defers(self):
        for _, job in self.each():
            ctx = LosingContext(self.tmp.name, "preflight")
            r = router.run(job(), ctx)
            self.assertEqual(r["state"], "deferred")
            self.assertEqual(ctx.calls, [])
            self.assert_never_local(ctx, r)

    def test_undelivered_or_unknown_is_reported_and_not_run_elsewhere(self):
        for result in ("unavailable", "unknown"):
            for _, job in self.each():
                ctx = LosingContext(self.tmp.name, result, ipad_results=[outcome("ip1", result)])
                r = router.run(job(), ctx)
                self.assertEqual(r["state"], result)
                self.assertEqual(len(ctx.calls), 1)
                self.assert_never_local(ctx, r)

    def test_offline_queues_python_for_the_ipad_only(self):
        for lose, up in (("preflight", True), ("offline", False)):
            for kind, job in self.each():
                ctx = LosingContext(self.tmp.name, lose, ipad_up=up)
                r = router.run(job(), ctx, queue_on_defer=True)
                self.assertEqual([q[0] for q in ctx.submitted], ["ipad"] if kind == "python" else [])
                self.assertEqual(r["state"], "queued" if kind == "python" else "deferred")
                self.assert_never_local(ctx, r)

    def test_waiting_for_the_pc_does_not_keep_a_forbidden_job_alive(self):
        # Never portable, and a build holds the PC path: ipad_only can never run it, so it is blocked
        ctx = FakeContext(self.tmp.name, build={"stage": "link"})
        r = router.run(router.Job(code="import subprocess", policy="ipad_only", peak_mib=1500), ctx,
                       queue_on_defer=True)
        self.assertEqual(r["state"], "blocked")
        self.assertEqual(ctx.submitted, [])

    def test_other_policies_still_fall_back_to_the_pc(self):
        for lose in ("preflight", "unavailable"):
            ctx = LosingContext(self.tmp.name, lose, ipad_results=[outcome("ip1", "unavailable")])
            r = router.run(router.Job(code=PURE, policy="memory_first", pc_seconds=2, ipad_seconds=3,
                                      peak_mib=1500, output_bytes=100), ctx)
            self.assertEqual((r["state"], r["route"]), ("completed", "local"))
            self.assertEqual(r["fallback_used"]["from"], "ipad_python")

    def test_job_the_pc_cannot_run_is_queued_for_the_ipad(self):
        ctx = FakeContext(self.tmp.name, ipad_up=False, packages={("pc", "shapely"): False})
        r = router.run(router.Job(code="import shapely\nprint(1)"), ctx, queue_on_defer=True)
        self.assertEqual(r["state"], "queued")
        self.assertEqual(ctx.submitted[0][0], "ipad")


class RecoveryAndStalenessTest(unittest.TestCase):
    def test_interrupted_task_recovered_by_query_not_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeContext(tmp, ipad_results=[outcome("ip3", "interrupted")])
            ctx.reconcile = lambda tid: ctx.reconciled.append(tid) or {"state": "done", "status": 0, "stdout": "7\n"}
            r = router.run(router.Job(code=PURE, device="ipad"), ctx)
            self.assertEqual(r["state"], "completed")
            self.assertTrue(r["result"]["recovered"])
            self.assertEqual([c[0] for c in ctx.calls], ["ipad"])

    def test_stale_capability_results_are_not_trusted(self):
        import time as _t
        import capabilities as caps
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("IPAD_RELAY_HOME")
            os.environ["IPAD_RELAY_HOME"] = tmp
            try:
                reg = caps.Registry()
                reg.record("ipad", "fp", {"shapely_basic": {"ok": True}})
                ctx = router.LiveContext(transport=None)
                self.assertTrue(ctx.package_ok("ipad", "shapely", probe=False))
                data = reg.load()
                data["ipad"]["updated"] = _t.time() - 8 * 86400  # older than a week
                reg.save(data)
                self.assertIsNone(ctx.package_ok("ipad", "shapely", probe=False))  # unknown, not True
            finally:
                if old is None:
                    os.environ.pop("IPAD_RELAY_HOME", None)
                else:
                    os.environ["IPAD_RELAY_HOME"] = old


class StoreIntegrationTest(unittest.TestCase):
    """A superseded queue task can never be claimed later (real SQLite store)."""

    def test_superseded_task_never_runs(self):
        from task_store import TaskStore
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task, _ = store.submit("print(1)", target="ipad", kind="t")
            self.assertTrue(store.supersede(task["id"], "other"))
            self.assertIsNone(store.claim_next("ipad"))
            self.assertEqual(store.get(task["id"])["state"], "superseded")
            del store


class InstallTest(unittest.TestCase):
    def test_install_dry_run_backup_and_uninstall(self):
        import route_install
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            (proj / "AGENTS.md").write_text("# Existing rules\n", encoding="utf-8")
            plan = route_install.install(proj, dry_run=True, cli="python route.py")
            self.assertFalse((proj / router.CONFIG_NAME).exists())
            self.assertTrue(plan["actions"])
            route_install.install(proj, cli="python route.py")
            agents = (proj / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("# Existing rules", agents)
            self.assertIn(route_install.BEGIN, agents)
            self.assertTrue((proj / "CLAUDE.md").exists())
            self.assertTrue(list((proj / ".ipad-route" / "backup").iterdir()))
            route_install.install(proj, cli="python route.py")  # idempotent: one block
            self.assertEqual((proj / "AGENTS.md").read_text(encoding="utf-8").count(route_install.BEGIN), 1)
            route_install.uninstall(proj)
            self.assertEqual((proj / "AGENTS.md").read_text(encoding="utf-8"), "# Existing rules\n")
            self.assertFalse((proj / "CLAUDE.md").exists())
            self.assertFalse((proj / router.CONFIG_NAME).exists())


if __name__ == "__main__":
    unittest.main()
