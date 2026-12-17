"""Send N lightweight Python requests to the iPad back to back and record every outcome.

No retries, no pauses, no slot alignment: each request is one Relay call that starts Python on
the iPad, prints its version and exits. Uses the existing credential() from ipad_access.

    python bench/ipad_python_stability.py --count 30 --out bench/results/ipad_python_stability.json
"""
import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor  # noqa: E402
from ipad_access import IP, credential  # noqa: E402
from ipad_commands import _wrap  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=30)
    ap.add_argument("--out")
    args = ap.parse_args()
    tr = executor.RelayTransport(IP, credential)
    calls = []
    for i in range(args.count):
        t0 = time.perf_counter()
        try:
            r = tr.run(_wrap("import sys; print(sys.version.split()[0])"), 30)
            ok = r["status"] == 0 and bool(r["stdout"].strip())
            calls.append({"i": i, "ok": ok, "status": r["status"], "s": round(time.perf_counter() - t0, 3),
                          "silent": not r["stdout"].strip() and not r["stderr"].strip()})
        except Exception as exc:  # a lost answer is recorded, not retried
            calls.append({"i": i, "ok": False, "status": None, "s": round(time.perf_counter() - t0, 3),
                          "error": type(exc).__name__})
    failed = [c["i"] for c in calls if not c["ok"]]
    times = [c["s"] for c in calls if c["ok"]]
    report = {"date": time.strftime("%Y-%m-%d %H:%M"), "count": len(calls), "failures": len(failed),
              "failed_indices": failed,
              "gaps_between_failures": [b - a for a, b in zip(failed, failed[1:])],
              "median_s": round(statistics.median(times), 3) if times else None,
              "max_s": max(times) if times else None, "calls": calls}
    print(json.dumps({k: v for k, v in report.items() if k != "calls"}, indent=1))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
