"""ipad-route: send a calculation through the automatic router from PowerShell.

  ipad-route run   [job] SCRIPT.py         plan, recheck and run; prints the decision and result
  ipad-route plan  [job] SCRIPT.py         decide only; nothing runs (imports may be probed)
  ipad-route run   --metal fbm --param width=1024 --param height=1024
  ipad-route run   --template chunk.py --items 100000 --pure --reducer sum
  ipad-route status TASK_ID                a task in the shared queue or an inline run
  ipad-route history [--kind KIND]         recent routing decisions (numbers only)
  ipad-route install   --project DIR [--dry-run]   opt a project in (reversible)
  ipad-route uninstall --project DIR [--dry-run]

Job options: --kind, --policy, --device auto|pc|ipad, --input-bytes, --output-bytes, --peak-mib,
--pc-seconds, --ipad-seconds, --packages a,b, --precision any|float32|float64|exact,
--side-effects, --pure, --portable / --pc-only, --interactive, --timeout, --wait SECONDS,
--queue (queue instead of giving up when it must wait), --no-probe, --json.
Project defaults come from the nearest .ipad-route.json above the script (or the current folder).
Boundary tests: --simulate-pressure LEVEL, --simulate-offline, --simulate-build STAGE; every
report and history entry made with them is labelled simulated.

The iPad address comes from IPAD_IP, or from "ipad_ip" in route_settings.json in the runtime
home. Without it, everything runs on this PC.
"""
import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import relay_config  # noqa: E402
import router  # noqa: E402

JOB_FIELDS = {"kind": "kind", "policy": "policy", "device": "device", "input_bytes": "input_bytes",
              "output_bytes": "output_bytes", "peak_mib": "peak_mib", "pc_seconds": "pc_seconds",
              "ipad_seconds": "ipad_seconds", "precision": "precision", "timeout": "timeout_s",
              "reducer": "reducer", "items": "n_items", "validate_rel_tol": "validate_rel_tol"}


def _settings_ip():
    try:
        data = json.loads((relay_config.home() / "route_settings.json").read_text(encoding="utf-8"))
        return data.get("ipad_ip")
    except (OSError, ValueError):
        return None


def context(args):
    ip = os.environ.get("IPAD_IP") or _settings_ip()
    transport = None
    if ip and not args.simulate_offline:
        os.environ["IPAD_IP"] = ip

        def transport():  # created on first use: no token is read for local-only work
            import executor
            from ipad_access import IP, credential
            return executor.RelayTransport(IP, credential)
    simulate = {k: v for k, v in (("pressure", args.simulate_pressure), ("build", args.simulate_build),
                                  ("ipad_offline", args.simulate_offline or None)) if v}
    return router.LiveContext(transport=transport, simulate=simulate, session="warm")


def build_job(args):
    job = router.Job()
    explicit = set()
    for opt, attr in JOB_FIELDS.items():
        value = getattr(args, opt, None)
        if value is not None:
            setattr(job, attr, value)
            explicit.add(attr)
    for flag in ("side_effects", "pure", "interactive", "protected"):
        if getattr(args, flag):
            setattr(job, flag, True)
            explicit.add(flag)
    if args.portable:
        job.portable, _ = True, explicit.add("portable")
    if args.pc_only:
        job.portable, _ = False, explicit.add("portable")
    if args.packages:
        job.packages = [p.strip() for p in args.packages.split(",") if p.strip()]
        explicit.add("packages")
    where = Path.cwd()
    if args.metal:
        job.metal_kernel = args.metal
        job.metal_params = {}
        for item in args.param or []:
            key, _, raw = item.partition("=")
            try:
                job.metal_params[key] = json.loads(raw)
            except ValueError:
                job.metal_params[key] = raw
    elif args.template:
        job.template = Path(args.template).read_text(encoding="utf-8")
        where = Path(args.template).resolve().parent
    elif args.code is not None:
        job.code = args.code
    elif args.script:
        job.code = Path(args.script).read_text(encoding="utf-8")
        where = Path(args.script).resolve().parent
        if "kind" not in explicit:
            job.kind = Path(args.script).stem
    else:
        raise SystemExit("give a script, -c CODE, --template FILE --items N, or --metal KERNEL")
    notes = []
    cfg_path = router.find_config(where)
    if cfg_path:
        cfg = router.load_config(cfg_path)
        notes = router.apply_config(job, cfg, explicit)
        if args.wait is None:
            args.wait = float(cfg.get("max_wait_s", 0))
        notes.insert(0, f"project policy: {cfg_path.name} in folder '{cfg_path.parent.name}'")
    return job, notes


def show(report, as_json):
    if as_json:
        print(json.dumps(report, indent=1, default=str))
        return
    state, route = report.get("state"), report.get("route")
    sim = " [SIMULATED: " + ", ".join(f"{k}={v}" for k, v in report["simulated"].items()) + "]" \
        if report.get("simulated") else ""
    print(f"route: {route or '-'} ({report.get('device') or '-'})  state: {state}{sim}")
    for r in report.get("reasons") or []:
        print(f"  why: {r}")
    est = report.get("estimate") or {}
    if est.get("time_s") is not None:
        print(f"  estimate: {est['time_s']:.2f} s end to end, PC memory about {est.get('pc_mib', 0):.0f} MiB "
              f"({est.get('compute_source', 'estimate')})")
    for path, why in (report.get("excluded") or {}).items():
        print(f"  not {path}: {'; '.join(why)}")
    for w in (report.get("warnings") or []) + (report.get("assumptions") or []):
        print(f"  note: {w}")
    if report.get("fallback_used"):
        f = report["fallback_used"]
        print(f"  fallback: {f['from']} -> {f['to']} ({'; '.join(f['why'])})")
    if report.get("queued"):
        print(f"  queued as task {report['queued']['task_id']} ({report['queued']['target']})")
    if report.get("note"):
        print(f"  {report['note']}")
    res = report.get("result") or {}
    if res:
        a = report.get("actual") or {}
        print(f"  ran on: {a.get('device')}  task: {res.get('task_id')}  total {a.get('total_s')} s"
              + (f", compute {res['compute_s']:.3f} s" if isinstance(res.get('compute_s'), (int, float)) else "")
              + (f", PC peak {res['pc_peak_mib']} MiB" if res.get("pc_peak_mib") else ""))
        if res.get("validation") is not None:
            print(f"  validation: {json.dumps(res['validation'])[:300]}")
        if res.get("note"):
            print(f"  {res['note']}")
        if res.get("value") is not None:
            print(f"  value: {json.dumps(res['value'])[:2000]}")
        if res.get("stdout"):
            sys.stdout.write(res["stdout"] if res["stdout"].endswith("\n") else res["stdout"] + "\n")
        if res.get("stderr"):
            sys.stderr.write(res["stderr"][-2000:])
        if res.get("error"):
            print(f"  error: {res['error']}")


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="ipad-route", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("run", "plan"):
        s = sub.add_parser(name)
        s.add_argument("script", nargs="?")
        s.add_argument("-c", "--code")
        s.add_argument("--template")
        s.add_argument("--items", type=int)
        s.add_argument("--reducer")
        s.add_argument("--metal", choices=router.metal_backend.KERNELS)
        s.add_argument("--param", action="append", help="KEY=JSON value for --metal")
        s.add_argument("--kind")
        s.add_argument("--policy", choices=router.POLICIES)
        s.add_argument("--device", choices=("auto", "pc", "ipad"))
        for opt in ("input-bytes", "output-bytes"):
            s.add_argument("--" + opt, type=int)
        for opt in ("peak-mib", "pc-seconds", "ipad-seconds", "timeout", "validate-rel-tol"):
            s.add_argument("--" + opt, type=float)
        s.add_argument("--packages")
        s.add_argument("--precision", choices=("any", "float32", "float64", "exact"))
        for flag in ("side-effects", "pure", "interactive", "protected", "portable", "pc-only", "queue",
                     "no-probe", "json", "simulate-offline"):
            s.add_argument("--" + flag, action="store_true")
        s.add_argument("--wait", type=float, help="seconds to wait when it is not safe to start (default: "
                                                  "project max_wait_s, else 0)")
        s.add_argument("--simulate-pressure", choices=("NORMAL", "MODERATE", "HIGH", "CRITICAL"))
        s.add_argument("--simulate-build")
    s = sub.add_parser("status")
    s.add_argument("task_id")
    s = sub.add_parser("history")
    s.add_argument("--kind")
    s.add_argument("--limit", type=int, default=20)
    for name in ("install", "uninstall"):
        s = sub.add_parser(name)
        s.add_argument("--project", required=True)
        s.add_argument("--dry-run", action="store_true")
        if name == "install":
            s.add_argument("--policy", default="balanced", choices=router.POLICIES)
    args = p.parse_args(argv)

    if args.cmd in ("install", "uninstall"):
        import route_install
        out = route_install.install(args.project, dry_run=args.dry_run, policy=args.policy) \
            if args.cmd == "install" else route_install.uninstall(args.project, dry_run=args.dry_run)
        for a in out["actions"]:
            print("  " + ", ".join(f"{k}: {v}" for k, v in a.items()))
        if out.get("block"):
            print("\nBlock that would be added:\n" + out["block"])
        print("(dry run: nothing changed)" if args.dry_run else "done")
        return 0
    if args.cmd == "history":
        for e in router.History().entries(args.kind, args.limit):
            print(json.dumps(e))
        return 0
    if args.cmd == "status":
        from task_store import TaskStore
        task = TaskStore().get(args.task_id)
        if task is None:
            print("No such task in the local store. For an iPad inline run, the iPad journal may still have it.")
            return 1
        print(json.dumps({k: task[k] for k in ("id", "kind", "target", "state", "status", "error",
                                                "superseded_by")}, indent=1))
        if task["stdout"]:
            print(task["stdout"])
        return 0
    job, notes = build_job(args)
    ctx = context(args)
    if args.cmd == "plan":
        report = router.plan(job, ctx, probe=not args.no_probe, notes=notes)
        report.pop("_metal_req", None)
    else:
        report = router.run(job, ctx, wait_s=args.wait or 0.0, queue_on_defer=args.queue,
                            probe=not args.no_probe, notes=notes)
    show(report, args.json)
    return 0 if report.get("state") in ("completed", "planned", "queued") else 2


if __name__ == "__main__":
    sys.exit(main())
