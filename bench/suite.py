"""Benchmark suite: real runs on this PC and the iPad, medians and spread, correctness checks.

  set IPAD_IP=...                         (the iPad's LAN address)
  set IPAD_RELAY_LOCAL_PYTHON=...         (a Python with NumPy, SciPy, networkx for PC runs)
  <relay venv python> bench\\suite.py [--runs 3] [--sections workloads,transport,algorithms,hybrid]
                                        [--only matrix,knn]

Run it with the Relay venv's Python (it has mcp and win32cred). Writes
bench/results/suite.json (every sample) and bench/results/report.md (tables). Nothing is
estimated: a failed run is recorded as failed and left out of the medians.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
os.environ.setdefault("IPAD_RELAY_LOG_LEVEL", "OFF")

import executor  # noqa: E402
import jobs  # noqa: E402
import partition  # noqa: E402
import resources  # noqa: E402
import winmem  # noqa: E402
import workloads as W  # noqa: E402
from ipad_commands import journaled_command, new_task_id  # noqa: E402
from task_store import TaskStore  # noqa: E402

MiB = 2**20


def med(values):
    values = [v for v in values if isinstance(v, (int, float))]
    if not values:
        return None
    return {"median": statistics.median(values), "min": min(values), "max": max(values), "n": len(values),
            "cv": (statistics.pstdev(values) / statistics.mean(values)) if len(values) > 1 and statistics.mean(values) else 0.0}


def parse(stdout):
    try:
        return json.loads(stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def agree(spec, a, b):
    """Compare two summaries: exact keys must be equal, the rest within rel_tol."""
    if a is None or b is None:
        return {"ok": False, "reason": "missing result"}
    exact = {k: a.get(k) == b.get(k) for k in spec["exact"]}
    rest = {k: a[k] for k in a if k not in spec["exact"]}
    diffs = partition.compare(rest, {k: b.get(k) for k in rest}, rel_tol=spec["rel_tol"] or 1e-15, abs_tol=0.0)
    if spec["rel_tol"] == 0:
        diffs = [d for d in diffs if d.get("a") != d.get("b")]
    return {"ok": all(exact.values()) and not diffs, "exact_mismatch": [k for k, v in exact.items() if not v],
            "differences": diffs[:5]}


class Suite:
    def __init__(self, runs):
        from ipad_access import IP, credential
        self.runs = runs
        self.transport = executor.RelayTransport(IP, credential)
        self.samples = []

    def add(self, **row):
        row["time"] = time.time()
        self.samples.append(row)
        brief = {k: row.get(k) for k in ("section", "workload", "strategy", "device", "outcome")}
        print(json.dumps(brief), round(row.get("wall_s") or 0, 3), flush=True)

    def local(self, section, workload, strategy, code):
        out = executor.run_local(code, "b-" + new_task_id(), measure=False, timeout=900)
        m = out.get("metrics") or {}
        self.add(section=section, workload=workload, strategy=strategy, device="pc", outcome=out["outcome"],
                 wall_s=m.get("wall_s"), compute_s=m.get("elapsed_s"), cpu_s=m.get("cpu_s"),
                 pc_peak_ws=m.get("peak_bytes"), pc_peak_private=m.get("peak_private_bytes"),
                 result=parse(out["stdout"]), error=(out.get("stderr") or "")[-300:] if out["outcome"] != "completed" else None)

    def ipad(self, section, workload, strategy, code):
        tid = "b-" + new_task_id()
        before = winmem.counters()
        command_bytes = len(journaled_command(code, tid, measure_memory=True).encode())
        out = executor.run_ipad(self.transport, code, tid, measure=True, timeout=120, fetch_metrics=True)
        after = winmem.counters()
        m = out.get("metrics") or {}
        self.add(section=section, workload=workload, strategy=strategy, device="ipad", outcome=out["outcome"],
                 wall_s=m.get("wall_s"), compute_s=m.get("elapsed_s"), cpu_s=m.get("cpu_thread_s"),
                 ipad_tracemalloc_peak=m.get("tracemalloc_peak_bytes"),
                 client_ws_delta=(after.get("working_set", 0) - before.get("working_set", 0)) if after else None,
                 bytes_sent=command_bytes, bytes_received=len((out.get("stdout") or "").encode()),
                 result=parse(out.get("stdout") or ""),
                 error=(out.get("error") or out.get("stderr") or "")[-300:] if out["outcome"] != "completed" else None)

    # ------------------------------------------------------------ sections
    def workloads(self, only):
        for name, spec in W.WORKLOADS.items():
            if only and name not in only:
                continue
            for _ in range(self.runs):
                self.local("workloads", name, "pc_process", spec["code"])
                self.ipad("workloads", name, "ipad_persistent", spec["code"])

    def transport_section(self):
        for name in ("monte_carlo", "mandelbrot"):
            code = W.WORKLOADS[name]["code"]
            for _ in range(self.runs):
                for mode, args in (("direct_relay_cold", ["direct"]), ("mcp", ["mcp", "4"])):
                    t = time.perf_counter()
                    p = subprocess.run([sys.executable, "-B", str(HERE / "cold_clients.py"), *args], input=code,
                                       capture_output=True, text=True, timeout=300)
                    wall = time.perf_counter() - t
                    data = parse(p.stdout)
                    if p.returncode != 0 or data is None:
                        self.add(section="transport", workload=name, strategy=mode, device="ipad", outcome="failed",
                                 wall_s=wall, error=p.stderr[-300:])
                        continue
                    client = data["client"]
                    if mode == "direct_relay_cold":
                        self.add(section="transport", workload=name, strategy=mode, device="ipad",
                                 outcome="completed" if data["status"] == 0 else "failed", wall_s=wall,
                                 call_s=data["call_s"], pc_peak_ws=client.get("peak_working_set"),
                                 pc_peak_private=client.get("peak_private"), result=parse(data["stdout"]))
                    else:
                        calls = data["calls"]
                        server = data["server"]
                        self.add(section="transport", workload=name, strategy="mcp_cold_first_call", device="ipad",
                                 outcome="completed" if calls[0]["status"] == 0 else "failed", wall_s=wall,
                                 start_s=data["start_s"], call_s=calls[0]["call_s"],
                                 pc_peak_ws=(client.get("peak_working_set") or 0) + (server.get("peak_working_set") or 0),
                                 pc_peak_private=(client.get("peak_private") or 0) + (server.get("peak_private") or 0),
                                 server_peak_ws=server.get("peak_working_set"), client_peak_ws=client.get("peak_working_set"),
                                 result=parse(calls[0]["stdout"]))
                        for c in calls[1:]:
                            self.add(section="transport", workload=name, strategy="mcp_persistent_call", device="ipad",
                                     outcome="completed" if c["status"] == 0 else "failed", wall_s=c["call_s"],
                                     call_s=c["call_s"], server_ws_delta=c["server_ws_delta"], result=parse(c["stdout"]))

    def algorithms(self):
        variants = [("turning_clearance_small", "original_loops", W.geometry(360, 600, "loops")),
                    ("turning_clearance_small", "optimized_vector", W.geometry(360, 600)),
                    ("turning_clearance_small", "chunked_vector", W.geometry(360, 600, chunk=24)),
                    ("mandelbrot", "whole_grid", W.mandelbrot(912)),
                    ("mandelbrot", "chunked_16_rows", W.mandelbrot(16))]
        for _ in range(self.runs):
            for name, strategy, code in variants:
                self.local("algorithms", name, strategy, code)
                self.ipad("algorithms", name, strategy, code)

    def hybrid(self):
        template = ("import json\nimport numpy as np\ninside = 0\nfor k in range(START, STOP):\n"
                    "    rng = np.random.default_rng(1000 + k)\n    xy = rng.random((200_000, 2))\n"
                    "    inside += int((np.einsum('ij,ij->i', xy, xy) <= 1.0).sum())\n"
                    "print(json.dumps([inside, (STOP - START) * 200_000]))")
        chunks = partition.plan_chunks(40, chunk_size=5)
        plans = {"pc_only": ["pc"] * 8, "ipad_only": ["ipad"] * 8, "hybrid_50_50": partition.assign(chunks, 0.5)}
        for _ in range(self.runs):
            for strategy, devices in plans.items():
                with tempfile.TemporaryDirectory() as tmp:
                    store = TaskStore(Path(tmp) / "t.sqlite3")
                    runner = jobs.JobRunner(store, self.transport, local_workers=2)
                    out = runner.run("h-" + new_task_id(), template, chunks, devices, reducer="sum")
                    store.close()
                self.add(section="hybrid", workload="monte_carlo_40_chunks", strategy=strategy,
                         device="+".join(sorted(set(devices))), outcome=out["state"], wall_s=out["wall_s"],
                         busy_s=out["busy_s"], result={"inside": out["result"][0], "n": out["result"][1]}
                         if out["result"] else None, digest=out.get("digest"))


def environment():
    pc = resources.pc_snapshot(top=3)
    flat = resources.compact(pc)
    env = {"pc": {"os": platform.platform(terse=True), "cpu": platform.processor(),
                  "logical_cpus": flat.get("cpu_logical"), "ram_bytes": flat.get("memory.total_bytes"),
                  "available_bytes_at_start": flat.get("memory.available_bytes"),
                  "memory_load_percent_at_start": flat.get("memory.load_percent"),
                  "cpu_percent_at_start": flat.get("cpu_percent"),
                  "gpu": [g.get("name") for g in pc["gpu"]] if isinstance(pc.get("gpu"), list) else None}}
    try:
        out = executor.run_local("import sys, numpy, scipy, networkx\nprint(sys.version.split()[0], numpy.__version__, "
                                 "scipy.__version__, networkx.__version__)", "env-" + new_task_id(), timeout=60)
        env["pc"]["python_numpy_scipy_networkx"] = out["stdout"].split()
    except Exception as exc:
        env["pc"]["python_numpy_scipy_networkx"] = str(exc)
    return env


def summarize(samples):
    groups = {}
    for s in samples:
        groups.setdefault((s["section"], s["workload"], s["strategy"], s["device"]), []).append(s)
    rows = []
    for (section, workload, strategy, device), items in groups.items():
        ok = [i for i in items if i["outcome"] == "completed"]
        row = {"section": section, "workload": workload, "strategy": strategy, "device": device,
               "runs": len(items), "ok": len(ok)}
        for key in ("wall_s", "compute_s", "cpu_s", "call_s", "start_s", "pc_peak_ws", "pc_peak_private",
                    "ipad_tracemalloc_peak", "client_ws_delta", "server_ws_delta", "bytes_sent", "bytes_received",
                    "server_peak_ws", "client_peak_ws"):
            stat = med([i.get(key) for i in ok])
            if stat:
                row[key] = stat
        results = {json.dumps(i.get("result"), sort_keys=True) for i in ok}
        row["stable_result"] = len(results) == 1
        row["result"] = ok[0].get("result") if ok else None
        rows.append(row)
    return rows


def correctness(rows):
    out = {}
    by = {(r["workload"], r["strategy"], r["device"]): r for r in rows}
    for name, spec in W.WORKLOADS.items():
        pc, ip = by.get((name, "pc_process", "pc")), by.get((name, "ipad_persistent", "ipad"))
        if pc and ip:
            out[name] = agree(spec, pc["result"], ip["result"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--sections", default="workloads,transport,algorithms,hybrid")
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default=str(HERE / "results" / "suite.json"))
    args = ap.parse_args()
    if args.runs < 1:
        sys.exit("--runs must be at least 1")
    suite = Suite(args.runs)
    started = time.time()
    env = environment()
    try:
        env["ipad"] = resources.compact(resources.ipad_snapshot(suite.transport))
    except Exception as exc:
        env["ipad"] = {"error": str(exc)}
    sections = args.sections.split(",")
    only = [x for x in args.only.split(",") if x]
    if "workloads" in sections:
        suite.workloads(only)
    if "transport" in sections:
        suite.transport_section()
    if "algorithms" in sections:
        suite.algorithms()
    if "hybrid" in sections:
        suite.hybrid()
    rows = summarize(suite.samples)
    result = {"started": started, "finished": time.time(), "runs_per_case": args.runs, "environment": env,
              "summary": rows, "correctness": correctness(rows), "samples": suite.samples}
    keep = {"ipad": {k: v for k, v in env.get("ipad", {}).items()
                     if k.startswith(("memory.", "cpu", "gpu.name", "gpu.recommended", "python", "machine",
                                      "relay_round_trip", "battery.percent", "disk.free"))}}
    result["environment"]["ipad"] = keep["ipad"]
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    print("wrote", args.out)


if __name__ == "__main__":
    main()
