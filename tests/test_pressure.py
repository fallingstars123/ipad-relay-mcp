"""Memory pressure levels, hysteresis, trends, admission, the dispatch gate and the scheduler
under pressure. Synthetic samples only: nothing here reads or changes the real system."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from helpers import ROOT  # noqa: F401  (puts the project on sys.path)
import jobs
import pressure
import scheduler
from task_store import TaskStore

GiB = 2**30
MiB = 2**20


def sample(load, t, avail_gib=None, commit=50.0):
    total = 16 * GiB
    avail = int(total * (1 - load / 100)) if avail_gib is None else int(avail_gib * GiB)
    return {"time": t, "load_percent": load, "physical_available": avail, "commit_percent": commit}


def tracker(**cfg):
    c = dict(pressure.DEFAULTS, sources=["test"])
    c.update(cfg)
    return pressure.Tracker(c)


class LevelTests(unittest.TestCase):
    def test_load_thresholds(self):
        for load, level in ((50, "NORMAL"), (69.9, "NORMAL"), (70, "MODERATE"), (79.9, "MODERATE"),
                            (80, "HIGH"), (89.9, "HIGH"), (90, "CRITICAL"), (97, "CRITICAL")):
            self.assertEqual(tracker().update(sample(load, 0, avail_gib=8))["level"], level, load)

    def test_available_memory_and_commit_raise_the_level(self):
        self.assertEqual(tracker().update(sample(60, 0, avail_gib=0.8))["level"], "CRITICAL")
        self.assertEqual(tracker().update(sample(60, 0, avail_gib=1.5))["level"], "HIGH")
        self.assertEqual(tracker().update(sample(60, 0, avail_gib=6, commit=96))["level"], "CRITICAL")
        state = tracker().update(sample(60, 0, avail_gib=6, commit=91))
        self.assertEqual(state["level"], "HIGH")
        self.assertTrue(any("commit" in r for r in state["reasons"]))

    def test_going_up_is_immediate(self):
        tr = tracker()
        tr.update(sample(50, 0, avail_gib=8))
        self.assertEqual(tr.update(sample(93, 1, avail_gib=4))["level"], "CRITICAL")

    def test_going_down_needs_margin_and_dwell_and_steps_one_level(self):
        tr = tracker()
        tr.update(sample(92, 0, avail_gib=4))
        self.assertEqual(tr.update(sample(89, 5, avail_gib=4))["level"], "CRITICAL")    # inside margin
        self.assertEqual(tr.update(sample(84, 10, avail_gib=4))["level"], "CRITICAL")   # dwell not met
        self.assertEqual(tr.update(sample(60, 31, avail_gib=6))["level"], "HIGH")        # one step only
        self.assertEqual(tr.update(sample(60, 40, avail_gib=6))["level"], "HIGH")        # dwell again
        self.assertEqual(tr.update(sample(60, 62, avail_gib=6))["level"], "MODERATE")
        self.assertEqual(tr.update(sample(60, 93, avail_gib=6))["level"], "NORMAL")
        self.assertEqual([c["to"] for c in tr.changes], ["HIGH", "MODERATE", "NORMAL"])

    def test_no_flapping_around_a_threshold(self):
        tr = tracker()
        for i in range(200):
            tr.update(sample(89.5 if i % 2 else 90.5, i, avail_gib=4))
        self.assertEqual(tr.state()["level"], "CRITICAL")
        self.assertEqual(tr.changes, [])

    def test_rising_trend_raises_one_level(self):
        tr = tracker()
        state = None
        for i in range(13):  # 60% to 69.6% over 60 s: about +9.6 points in the next 60 s
            state = tr.update(sample(60 + 0.8 * i, 5 * i, avail_gib=6))
        self.assertEqual(state["raw_level"], "MODERATE")
        self.assertGreater(state["trend_points_per_min"], 5)
        self.assertTrue(any("rising" in r for r in state["reasons"]))

    def test_short_bursts_are_not_a_trend(self):
        tr = tracker()
        for i in range(10):  # +2 points in 2 s, which would extrapolate to +60 a minute
            state = tr.update(sample(65 + 0.2 * i, 0.2 * i, avail_gib=6))
        self.assertEqual(state["level"], "NORMAL")
        self.assertIsNone(state["trend_points_per_min"])

    def test_config_from_env_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = dict(os.environ)
            try:
                os.environ["IPAD_RELAY_HOME"] = tmp
                os.environ["IPAD_RELAY_PRESSURE"] = json.dumps({"moderate": 60, "high": 75, "critical": 85,
                                                                "unknown": 1, "hysteresis": "x"})
                cfg = pressure.load_config()
                self.assertEqual((cfg["moderate"], cfg["high"], cfg["critical"]), (60, 75, 85))
                self.assertEqual(cfg["hysteresis"], pressure.DEFAULTS["hysteresis"])
                self.assertNotIn("unknown", cfg)
                os.environ["IPAD_RELAY_PRESSURE"] = json.dumps({"moderate": 90, "high": 80})
                with self.assertRaises(ValueError):
                    pressure.load_config()
                os.environ["IPAD_RELAY_PRESSURE"] = "{not json"
                self.assertEqual(pressure.load_config()["sources"], ["defaults"])
                del os.environ["IPAD_RELAY_PRESSURE"]
                Path(tmp, "pressure.json").write_text(json.dumps({"critical": 95}), encoding="utf-8")
                self.assertEqual(pressure.load_config()["critical"], 95)
            finally:
                os.environ.clear()
                os.environ.update(old)


class AdmissionTests(unittest.TestCase):
    def test_decisions(self):
        mem = sample(50, 0, avail_gib=6)
        self.assertEqual(pressure.admission({"level": "NORMAL"}, mem, 100)["decision"], "run")
        self.assertEqual(pressure.admission({"level": "HIGH"}, mem, 100)["decision"], "prefer_ipad")
        self.assertEqual(pressure.admission({"level": "HIGH"}, mem, 100, optional=True)["decision"], "defer")
        self.assertEqual(pressure.admission({"level": "CRITICAL"}, mem, 512)["decision"], "defer")
        self.assertEqual(pressure.admission({"level": "CRITICAL"}, mem, 64)["decision"], "prefer_ipad")
        low = sample(50, 0, avail_gib=1.5)
        self.assertEqual(pressure.admission({"level": "NORMAL"}, low, 700)["decision"], "defer")

    def test_dispatch_gate(self):
        self.assertEqual(pressure.dispatch_gate({"level": "NORMAL"}, 4)["local_workers"], 4)
        self.assertEqual(pressure.dispatch_gate({"level": "MODERATE"}, 4)["include_optional"], True)
        high = pressure.dispatch_gate({"level": "HIGH"}, 4)
        self.assertEqual((high["local_workers"], high["include_optional"], high["max_peak_mib"]), (2, False, None))
        self.assertEqual(pressure.dispatch_gate({"level": "HIGH"}, 1)["local_workers"], 1)
        crit = pressure.dispatch_gate({"level": "CRITICAL"}, 4)
        self.assertEqual((crit["local_workers"], crit["max_peak_mib"]), (1, pressure.DEFAULTS["heavy_task_mib"]))
        self.assertEqual(pressure.dispatch_gate({}, 3)["local_workers"], 3)


class QueueGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["IPAD_RELAY_HOME"] = self.tmp.name
        self.store = TaskStore(Path(self.tmp.name) / "t.sqlite3", heartbeat=False)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_claim_filters_skip_heavy_and_optional_tasks_but_keep_them(self):
        heavy, _ = self.store.submit("print(1)", target="local", peak_mib=2048)
        opt, _ = self.store.submit("print(2)", target="local", optional=True)
        light, _ = self.store.submit("print(3)", target="local", peak_mib=32)
        unknown, _ = self.store.submit("print(4)", target="local")
        got = self.store.claim_next("local", max_peak_mib=256, include_optional=False)
        self.assertEqual(got["id"], light["id"])
        got = self.store.claim_next("local", max_peak_mib=256, include_optional=False)
        self.assertEqual(got["id"], unknown["id"])
        self.assertIsNone(self.store.claim_next("local", max_peak_mib=256, include_optional=False))
        self.assertEqual(self.store.get(heavy["id"])["state"], "queued")
        self.assertEqual(self.store.claim_next("local")["id"], heavy["id"])  # pressure gone: runs in order
        self.assertEqual(self.store.claim_next("local")["id"], opt["id"])

    def test_dispatcher_pauses_workers_beyond_the_gate(self):
        state = {"level": "HIGH"}
        d = jobs.Dispatcher(self.store, None, local_workers=4, gate=lambda: pressure.dispatch_gate(state, 4))
        self.assertEqual(d._limits("local", 0), {"max_peak_mib": None, "include_optional": False})
        self.assertIsNone(d._limits("local", 2))
        state["level"] = "CRITICAL"
        self.assertIsNone(d._limits("local", 1))
        self.assertEqual(d._limits("local", 0)["max_peak_mib"], pressure.DEFAULTS["heavy_task_mib"])
        self.assertEqual(d._limits("ipad", 0), {})  # the iPad worker is never limited by PC memory

    def test_a_failing_gate_does_not_stop_the_queue(self):
        def broken():
            raise RuntimeError("counter read failed")
        d = jobs.Dispatcher(self.store, None, local_workers=1, gate=broken)
        self.assertEqual(d._limits("local", 0), {})


class SchedulerUnderPressureTests(unittest.TestCase):
    def profile(self, peak=512):
        algo = scheduler.Algorithm("default", seconds={"pc": 1.0, "ipad": 4.0}, peak_mib={"pc": peak, "ipad": peak})
        return scheduler.TaskProfile(kind="noise", algorithms=[algo])

    def env(self, level):
        mem = {"memory": {"available_bytes": {"value": 6 * GiB}, "load_percent": {"value": 60}}}
        ipad = {"memory": {"available_bytes": {"value": 3 * GiB}}}
        return scheduler.Env(pc=mem, ipad=ipad, ipad_reachable=True,
                             pressure={"level": level, "thresholds": {"heavy_task_mib": 256}} if level else None)

    def test_normal_keeps_the_faster_pc(self):
        self.assertEqual(scheduler.decide(self.profile(), self.env("NORMAL"))["device"], "pc")

    def test_high_turns_balanced_into_memory_first(self):
        d = scheduler.decide(self.profile(), self.env("HIGH"))
        self.assertEqual((d["device"], d["policy"], d["requested_policy"]), ("ipad", "memory_first", "balanced"))
        self.assertEqual(d["memory_pressure"], "HIGH")

    def test_critical_blocks_heavy_local_work_only(self):
        d = scheduler.decide(self.profile(), self.env("CRITICAL"), "performance_first")
        self.assertEqual(d["device"], "ipad")
        pc = next(c for c in d.get("candidates", []) if c["device"] == "pc") if "candidates" in d else None
        if pc:
            self.assertFalse(pc["feasible"])
        light = scheduler.decide(self.profile(peak=50), self.env("CRITICAL"), "performance_first")
        self.assertEqual(light["device"], "pc")

    def test_local_only_is_respected_with_a_warning(self):
        d = scheduler.decide(self.profile(), self.env("CRITICAL"), "local_only")
        self.assertEqual(d["device"], "pc")
        self.assertTrue(any("CRITICAL" in w for w in d["warnings"]))

    def test_no_pressure_information_changes_nothing(self):
        d = scheduler.decide(self.profile(), self.env(None))
        self.assertNotIn("memory_pressure", d)
        self.assertEqual(d["device"], "pc")


if __name__ == "__main__":
    unittest.main()
