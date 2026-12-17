"""End-to-end iPad GPU -> PC -> Unity asset timing, through the real MCP server and Relay.

Runs against a throwaway stand-in Unity project in a temporary folder (never a real project):

  python bench/transfer_e2e.py [--out bench/results/v22_transfer.json]

Needs IPAD_IP and the paired Relay (run it with the Relay venv's Python). What it measures:
  1. download of one 2049x2049 RAW16 heightmap the old way (256 KiB zlib chunks) and the new way;
  2. whole requests: create the asset, the identical request again (PC cache), a changed seed
     replacing the asset, and a 1025x1025 region tile.
Every number is a wall-clock measurement of this run; nothing is estimated.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PARAMS = {"width": 2049, "height": 2049, "octaves": 8, "seed": 7, "scale": 0.004}


def fake_project(root):
    (root / "Assets" / "Terrain").mkdir(parents=True)
    (root / "ProjectSettings").mkdir()
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.23f1\n")
    return root


async def main(out_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        project = fake_project(tmp / "StandInProject")
        env = dict(os.environ, IPAD_RELAY_UNITY_PROJECTS=str(project), IPAD_RELAY_HOME=str(tmp / "home"))
        params = StdioServerParameters(command=sys.executable, args=["-B", str(ROOT / "ipad_mcp.py")], env=env)
        results = {"date": time.strftime("%Y-%m-%d"), "heightmap": "2049x2049 fbm, 8 octaves, RAW16 (8,396,802 bytes)"}
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as c:
                await c.initialize()

                async def call(name, **args):
                    t = time.perf_counter()
                    res = await c.call_tool(name, args)
                    wall = time.perf_counter() - t
                    if res.isError:
                        raise RuntimeError(res.content[0].text)
                    data = res.structuredContent or json.loads(res.content[0].text)
                    if isinstance(data, dict) and set(data) == {"result"}:  # the MCP wrapper, not the tool's own key
                        data = data["result"]
                    return data, wall

                import executor
                import transfer
                from ipad_access import IP, credential
                from ipad_commands import _wrap
                tr = executor.RelayTransport(IP, credential)
                misses = []

                def align():
                    """When one of a-Shell's Python slots is broken (every third start fails without
                    output), burn starts until one fails, so the GPU run lands on a working slot."""
                    for _ in range(3):
                        if tr.run(_wrap("pass"), 30)["status"] != 0:
                            misses.append(1)
                            return

                # 1. the same iPad file downloaded the old way and the new way
                align()
                gen, _ = await call("ipad_metal_compute", kernel="fbm", params=PARAMS, format="raw16",
                                    save_as="bench-terrain.raw")
                if not gen.get("saved"):
                    raise RuntimeError(f"the GPU run returned no file: {json.dumps(gen)[:600]}")
                rows = {}
                for label, kw in (("old_256KiB_zlib", {"chunk_bytes": 256 * 1024, "codec": "zlib"}),
                                  ("new_default", {})):
                    t = time.perf_counter()
                    data, info = transfer.download_bytes(tr, "bench-terrain.raw", **kw)
                    rows[label] = {"seconds": round(time.perf_counter() - t, 3), "calls": info["calls"],
                                   "wire_bytes": info["wire_bytes"], "codecs": info["codecs"],
                                   "sha256_ok": info["sha256"] == gen["saved"]["sha256"]}
                results["download_only"] = rows
                align()
                transfer.cleanup(tr, names=["bench-terrain.raw"])

                # 2. whole requests through the tool
                steps = {}
                asset = "Assets/Terrain/bench.raw"
                for label, args in (
                        ("create", dict(params=PARAMS)),
                        ("identical_again", dict(params=PARAMS)),
                        ("changed_seed_replace", dict(params=dict(PARAMS, seed=8), overwrite=True)),
                        ("region_tile_1025", dict(params=dict(PARAMS, seed=8), region=[0, 0, 1025, 1025],
                                                  asset="Assets/Terrain/tile.raw"))):
                    a = args.pop("asset", asset)
                    align()
                    res, wall = await call("ipad_metal_compute", kernel="fbm", format="raw16", unity_project=str(project),
                                           unity_asset_path=a, **args)
                    steps[label] = {"tool_wall_s": round(wall, 3), "ran_on": res.get("ran_on"),
                                    "cache": res.get("cache"), "gpu_kernel_s": res.get("gpu_kernel_s"),
                                    "ipad_total_s": res.get("total_s"), "transfer": res.get("transfer"),
                                    "asset_action": (res.get("unity_asset") or {}).get("action"),
                                    "bytes": (res.get("saved") or {}).get("bytes")}
                results["requests"] = steps
        results["broken_interpreter_slot_seen"] = bool(misses)
        results["notes"] = [
            "tool_wall_s is what the MCP client waited for the whole request (GPU run, validation, transfer, "
            "placing the file).",
            "The earlier version (256 KiB chunks, no cache) measured 8.45 s to create and 8.16 s to replace this "
            "asset on the same iPad on 2026-12-16."]
    text = json.dumps(results, indent=1)
    print(text)
    if out_path:
        Path(out_path).write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    asyncio.run(main(ap.parse_args().out))
