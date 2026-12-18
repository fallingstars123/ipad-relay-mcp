"""Acceptance run for automatic routing (v2.3). Real placement and recommendations are reported
separately; cases that use simulated pressure, a simulated build or a simulated offline iPad are
labelled. Uses a temporary IPAD_RELAY_HOME unless --home is given, so the real queue and history
are not touched. Needs IPAD_IP and the paired credentials for the iPad cases.

  python bench/route_acceptance.py [--out bench/results/v23_routing.json]
"""
import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def summary(r):
    res = r.get("result") or {}
    out = {"planned_route": (r.get("fallback_used") or {}).get("from") or r.get("route"),
           "state": r.get("state"), "actual": r.get("actual"), "reasons": r.get("reasons"),
           "estimate": r.get("estimate"), "excluded": r.get("excluded") or None, "fallback_used": r.get("fallback_used"),
           "queued": r.get("queued"), "simulated": r.get("simulated"), "warnings": r.get("warnings") or None}
    for k in ("task_id", "compute_s", "pc_peak_mib", "pc_peak_private_mib", "validation", "value", "gpu_kernel_s",
              "fallback_to_pc", "busy_s", "ran_on", "note"):
        if res.get(k) is not None:
            out.setdefault("result", {})[k] = res[k]
    if res.get("stdout"):
        out.setdefault("result", {})["stdout_tail"] = res["stdout"].strip()[-120:]
    return {k: v for k, v in out.items() if v is not None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "bench" / "results" / "v23_routing.json"))
    ap.add_argument("--home")
    args = ap.parse_args()
    home = args.home or tempfile.mkdtemp(prefix="route-acceptance-")
    os.environ["IPAD_RELAY_HOME"] = home
    import executor
    import router
    from ipad_access import IP, credential
    from task_store import TaskStore

    transport = executor.RelayTransport(IP, credential)
    store = TaskStore()

    def ctx(**simulate):
        return router.LiveContext(transport=transport, store=store, simulate=simulate)

    cases = {}

    def case(name, job, *, simulate=None, compare_pc=False, **kw):
        c = ctx(**(simulate or {}))
        plan = router.plan(router.Job(**job), c)
        plan.pop("_metal_req", None)
        rep = router.run(router.Job(**job), c, **kw)
        entry = {"recommendation": {"route": plan.get("route"), "state": plan.get("state"),
                                    "estimate": plan.get("estimate"), "reasons": plan.get("reasons")},
                 "run": summary(rep)}
        if compare_pc:  # the same job forced onto this PC, measured, for the memory comparison
            forced = router.run(router.Job(**dict(job, device="pc")), ctx())
            entry["same_job_on_pc"] = summary(forced)
        cases[name] = entry
        print(f"{name}: planned {entry['recommendation']['route']} -> {rep.get('state')} on "
              f"{(rep.get('actual') or {}).get('device')}", flush=True)
        return rep

    tiny = "print(sum(range(1000)))"
    heavy = ("import numpy as np\na = np.random.default_rng(1).random((4096, 4096))\n"
             "b = a @ a[:, :64]\nprint(round(float(b.sum()), 3))")
    case("1_tiny_local", {"kind": "acc-tiny", "code": tiny, "output_bytes": 16})
    case("2_memory_heavy_remote", {"kind": "acc-heavy", "code": heavy, "output_bytes": 32, "peak_mib": 400,
                                   "pc_seconds": 0.6}, compare_pc=True)
    case("3_metal_fbm", {"kind": "acc-metal", "metal_kernel": "fbm",
                         "metal_params": {"width": 2048, "height": 2048, "octaves": 6, "seed": 7}}, compare_pc=True)
    tpl = "import json\nprint(json.dumps(sum(i * i for i in range(START, STOP))))"
    rep = case("4_hybrid_validated", {"kind": "acc-hybrid", "template": tpl, "n_items": 2_000_000, "pure": True,
                                      "policy": "hybrid", "output_bytes": 64, "validate_rel_tol": 0.0})
    cases["4_hybrid_validated"]["exact_expected"] = rep.get("result", {}).get("value") == sum(
        i * i for i in range(2_000_000))
    # Offline: an iPad-only job waits safely in the queue, then runs exactly once when the iPad is back
    rep = case("5_offline_ipad_only_queued", {"kind": "acc-offline", "code": "print(6 * 7)", "device": "ipad"},
               simulate={"ipad_offline": True}, queue_on_defer=True)
    tid = (rep.get("queued") or {}).get("task_id")
    if tid:
        import jobs
        d = jobs.Dispatcher(store, transport, local_workers=1)
        d.start()
        for _ in range(120):
            t = store.get(tid)
            if t["state"] not in ("queued", "sent"):
                break
            time.sleep(0.5)
        d.stop.set()
        t = store.get(tid)
        cases["5_offline_ipad_only_queued"]["after_ipad_back"] = {
            "state": t["state"], "attempts": t["attempts"], "stdout": (t["stdout"] or "").strip(),
            "note": "real dispatcher, real iPad; the offline part was simulated"}
    case("5b_offline_auto_falls_back", {"kind": "acc-offline-auto", "code": heavy, "output_bytes": 32,
                                        "peak_mib": 400, "pc_seconds": 0.6}, simulate={"ipad_offline": True})
    case("6_critical_pressure_heavy_local_waits", {"kind": "acc-pressure", "code": "print(1)", "device": "pc",
                                                   "peak_mib": 3000}, simulate={"pressure": "CRITICAL"})
    case("6b_critical_pressure_light_local_runs", {"kind": "acc-pressure-light", "code": "print(1)", "device": "pc",
                                                   "peak_mib": 40}, simulate={"pressure": "CRITICAL"})
    case("7_unity_build_portable_heavy_to_ipad", {"kind": "acc-build", "code": heavy, "output_bytes": 32,
                                                  "peak_mib": 400, "pc_seconds": 0.6},
         simulate={"build": "C++ compilation"})
    case("7b_unity_build_pc_only_heavy_waits", {"kind": "acc-build-pc", "code": heavy, "output_bytes": 32,
                                                "peak_mib": 400, "portable": False},
         simulate={"build": "C++ compilation"})
    case("8_ambiguity_rule_float64_metal_refused", {"kind": "acc-f64", "metal_kernel": "fbm",
                                                    "metal_params": {"width": 64, "height": 64},
                                                    "precision": "float64"})
    # An opted-in project: the CLI is called with no device or policy
    proj = Path(tempfile.mkdtemp(prefix="route-project-"))
    import route_install
    route_install.install(proj, policy="memory_first")
    (proj / "simulate_wear.py").write_text(heavy, encoding="utf-8")
    cmd = [sys.executable, "-B", str(ROOT / "route.py"), "run", "simulate_wear.py", "--peak-mib", "400",
           "--output-bytes", "32", "--json"]
    p = subprocess.run(cmd, cwd=proj, capture_output=True, text=True, encoding="utf-8", timeout=600,
                       env=dict(os.environ, IPAD_RELAY_HOME=home))
    try:
        r = json.loads(p.stdout)
        cases["9_opted_in_project_cli"] = {"command": "ipad-route run simulate_wear.py --peak-mib 400 "
                                                      "--output-bytes 32", "run": summary(r),
                                           "project_files": sorted(f.name for f in proj.iterdir())}
    except ValueError:
        cases["9_opted_in_project_cli"] = {"error": (p.stderr or p.stdout)[-800:]}
    route_install.uninstall(proj)
    print("9_opted_in_project_cli:", (cases["9_opted_in_project_cli"].get("run") or {}).get("actual"), flush=True)
    report = {"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "version": "2.3.0",
              "pc": {"python": platform.python_version(),
                     "local_python": os.environ.get("IPAD_RELAY_LOCAL_PYTHON") and "IPAD_RELAY_LOCAL_PYTHON"},
              "notes": ["recommendation = plan before running; run = what actually happened",
                        "cases with 'simulated' used a simulated observation; everything else is real",
                        "same_job_on_pc forces the job onto this PC to measure the memory it would use"],
              "cases": cases}
    Path(args.out).write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print("wrote", args.out)


if __name__ == "__main__":
    main()
