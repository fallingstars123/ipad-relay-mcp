"""End-to-end iPad GPU -> PC -> Unity asset timing, through the real MCP server and Relay.

Runs against throwaway stand-in Unity projects in temporary folders (never a real project):

  python bench/transfer_e2e.py --repeat 5 --baseline-ref 6fd3b07 --out bench/results/v22_transfer.json

Needs IPAD_IP and the paired Relay (run it with the Relay venv's Python). Under normal conditions:
no retries, no pauses, no request alignment. A failed request is recorded and the round goes on.

Each round starts a fresh server (and so an empty PC cache) for every version, in alternating
order, after one small untimed warm-up request (which also uploads that version's GPU module).
  - download only: one 2049x2049 RAW16 heightmap, 256 KiB zlib reads (as 2.1) and the default reads;
  - whole requests: create the asset, replace it with a new seed; for the current version also the
    identical request again (PC cache) and a 1025x1025 region tile.
With --baseline-ref, the same whole requests run on that git commit (extracted with git archive).
Every number is a wall-clock measurement of this run; nothing is estimated.
"""
import argparse
import asyncio
import io
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PARAMS = {"width": 2049, "height": 2049, "octaves": 8, "seed": 7, "scale": 0.004}
WARMUP = {"width": 8, "height": 8}


def fake_project(root):
    (root / "Assets" / "Terrain").mkdir(parents=True)
    (root / "ProjectSettings").mkdir()
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.23f1\n")
    return root


def extract(ref, dest):
    data = subprocess.run(["git", "-C", str(ROOT), "archive", ref], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        t.extractall(dest)
    return dest


async def session(server_dir, tmp, steps):
    """Start one server, warm it up, run `steps` [(label, args)], return {label: row}."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    project = fake_project(tmp / "StandInProject")
    env = dict(os.environ, IPAD_RELAY_UNITY_PROJECTS=str(project), IPAD_RELAY_HOME=str(tmp / "home"))
    params = StdioServerParameters(command=sys.executable, args=["-B", str(server_dir / "ipad_mcp.py")], env=env,
                                   cwd=str(server_dir))
    rows = {}
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as c:
            await c.initialize()

            async def call(name, args):
                t = time.perf_counter()
                res = await c.call_tool(name, args)
                wall = time.perf_counter() - t
                if res.isError:
                    return None, wall, res.content[0].text[:300]
                data = res.structuredContent or json.loads(res.content[0].text)
                if isinstance(data, dict) and set(data) == {"result"}:  # the MCP wrapper, not the tool's key
                    data = data["result"]
                return data, wall, None

            _, _, err = await call("ipad_metal_compute", {"kernel": "fbm", "params": WARMUP})
            rows["warmup_error"] = err
            for label, args in steps:
                args = dict(args)
                asset = args.pop("asset", "Assets/Terrain/bench.raw")
                res, wall, err = await call("ipad_metal_compute", dict(
                    kernel="fbm", format="raw16", unity_project=str(project), unity_asset_path=asset, **args))
                ok = err is None and res is not None and not res.get("error") and \
                    (res.get("unity_asset") or {}).get("action") in ("created", "replaced", "unchanged")
                rows[label] = {"ok": ok, "tool_wall_s": round(wall, 3),
                               "error": err or (res or {}).get("error"),
                               "ran_on": (res or {}).get("ran_on"), "cache": (res or {}).get("cache"),
                               "gpu_kernel_s": (res or {}).get("gpu_kernel_s"),
                               "transfer": (res or {}).get("transfer"),
                               "asset_action": ((res or {}).get("unity_asset") or {}).get("action")}
    return rows


def download_round(tr, transfer):
    """The same iPad file read the 2.1 way and the default way (current transfer code)."""
    out = {}
    try:
        meta = transfer.list_workspace(tr)
        del meta
    except Exception as exc:  # recorded, not retried
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}
    for label, kw in (("old_256KiB_zlib", {"chunk_bytes": 256 * 1024, "codec": "zlib"}), ("new_default", {})):
        t = time.perf_counter()
        try:
            _, info = transfer.download_bytes(tr, "bench-terrain.raw", **kw)
            out[label] = {"ok": True, "seconds": round(time.perf_counter() - t, 3), "calls": info["calls"],
                          "wire_bytes": info["wire_bytes"], "silent_retries": info.get("silent_retries", 0)}
        except Exception as exc:
            out[label] = {"ok": False, "seconds": round(time.perf_counter() - t, 3),
                          "error": f"{type(exc).__name__}: {exc}"[:200]}
    return out


def stats(values):
    v = [x for x in values if x is not None]
    if not v:
        return None
    return {"median": round(statistics.median(v), 3), "min": round(min(v), 3), "max": round(max(v), 3), "n": len(v)}


async def main(args):
    import executor
    import metal_backend
    import transfer
    from ipad_access import IP, credential
    tr = executor.RelayTransport(IP, credential)
    current_steps = [("create", {"params": PARAMS}),
                     ("identical_again", {"params": PARAMS}),
                     ("changed_seed_replace", {"params": dict(PARAMS, seed=8), "overwrite": True}),
                     ("region_tile_1025", {"params": dict(PARAMS, seed=8), "region": [0, 0, 1025, 1025],
                                           "asset": "Assets/Terrain/tile.raw"})]
    baseline_steps = [("create", {"params": PARAMS}),
                      ("changed_seed_replace", {"params": dict(PARAMS, seed=8), "overwrite": True})]
    rounds = []
    with tempfile.TemporaryDirectory() as base_tmp:
        base_tmp = Path(base_tmp)
        baseline_dir = extract(args.baseline_ref, base_tmp / "baseline") if args.baseline_ref else None
        for i in range(args.repeat):
            rnd = {"round": i}
            order = [("current", ROOT, current_steps)]
            if baseline_dir:
                order.append(("baseline", baseline_dir, baseline_steps))
                if i % 2:
                    order.reverse()
            for name, server_dir, steps in order:
                with tempfile.TemporaryDirectory() as tmp:
                    rnd[name] = await session(server_dir, Path(tmp), steps)
            # download only: generate the file with the current module through a plain task
            try:
                name, _ = metal_backend.Backend().ensure(tr)
                req = metal_backend.validate("fbm", PARAMS, save="bench-terrain.raw", fmt="raw16")
                outcome = tr.run(executor_code(metal_backend, name, req), 300)
                rnd["download_only"] = download_round(tr, transfer) if outcome["status"] == 0 else \
                    {"error": "generating the file failed: " + (outcome["stderr"] or "no output")[-200:]}
                transfer.cleanup(tr, names=["bench-terrain.raw"])
            except Exception as exc:
                rnd["download_only"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
            rounds.append(rnd)
            print(f"round {i + 1}/{args.repeat} done", file=sys.stderr, flush=True)

    def collect(version, label, key="tool_wall_s"):
        return [r[version][label][key] for r in rounds if version in r and r[version].get(label, {}).get("ok")]

    summary = {"current": {l: stats(collect("current", l)) for l, _ in current_steps}}
    if args.baseline_ref:
        summary["baseline"] = {l: stats(collect("baseline", l)) for l, _ in baseline_steps}
    summary["download_only"] = {l: stats([r["download_only"].get(l, {}).get("seconds") for r in rounds
                                          if r["download_only"].get(l, {}).get("ok")])
                                for l in ("old_256KiB_zlib", "new_default")}
    failures = [(r["round"], v, l, s.get("error")) for r in rounds for v in ("current", "baseline") if v in r
                for l, s in r[v].items() if isinstance(s, dict) and not s.get("ok")]
    failures += [(r["round"], "download_only", l, s.get("error")) for r in rounds
                 for l, s in r["download_only"].items() if isinstance(s, dict) and not s.get("ok")]
    retries = sum((s.get("transfer") or {}).get("silent_retries") or 0 for r in rounds
                  for v in ("current",) for s in r[v].values() if isinstance(s, dict))
    retries += sum(s.get("silent_retries", 0) for r in rounds for s in r["download_only"].values()
                   if isinstance(s, dict))
    results = {"date": time.strftime("%Y-%m-%d %H:%M"), "conditions": "no retries in the harness, no pauses, "
               "no request alignment; fresh server and empty PC cache per round and version; versions alternate",
               "heightmap": "2049x2049 fbm, 8 octaves, RAW16 (8,396,802 bytes)", "rounds_requested": args.repeat,
               "baseline_ref": args.baseline_ref, "summary": summary, "failed_requests": failures,
               "silent_retries_by_current_version": retries, "rounds": rounds,
               "notes": ["tool_wall_s is what the MCP client waited for the whole request (GPU run, validation, "
                         "transfer, placing the file).",
                         "Warm-up requests are untimed; they upload each version's GPU module when needed."]}
    text = json.dumps(results, indent=1)
    print(json.dumps({k: results[k] for k in ("summary", "failed_requests", "silent_retries_by_current_version")},
                     indent=1))
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")


def executor_code(metal_backend, name, req):
    from ipad_commands import _wrap
    return _wrap(metal_backend.task_code(name, "run", req))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--baseline-ref", help="git commit of the previous version to compare against")
    ap.add_argument("--out")
    asyncio.run(main(ap.parse_args()))
