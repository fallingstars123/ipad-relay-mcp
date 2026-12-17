"""Local stdio check of the MCP server through the MCP client SDK.

  python check_mcp.py --list   list tools only (no iPad, no token)
  python check_mcp.py --multi  two servers sharing one queue (no iPad, temporary data folder)
  python check_mcp.py          also call every tool that is safe to call against the iPad,
                               then the two-server check

Set IPAD_RELAY_LOCAL_PYTHON to a Python with NumPy for the local and hybrid checks."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TOOLS = {"ipad_pwd", "ipad_python", "ipad_result", "ipad_status", "ipad_capabilities", "ipad_health",
         "ipad_resources", "ipad_submit", "ipad_progress", "ipad_cancel", "ipad_upload", "ipad_download",
         "ipad_cleanup", "compute_local", "compute_remote", "compute_auto", "compute_hybrid",
         "compute_benchmark", "compute_recommend", "ipad_codex_task"}
PASS = ("IPAD_IP", "LOCALAPPDATA", "IPAD_RELAY_HOME", "IPAD_RELAY_LOCAL_PYTHON", "SYSTEMROOT", "PATH")


async def call(client, name, args, expect_error=False):
    result = await client.call_tool(name, args)
    if result.isError and not expect_error:
        raise RuntimeError(f"{name}: {result.content[0].text}")
    if expect_error:
        assert result.isError, f"{name} should have failed"
        print(name, "-> refused as expected:", result.content[0].text[:120], flush=True)
        return None
    data = result.structuredContent
    data = data.get("result", data) if isinstance(data, dict) and set(data) == {"result"} else data
    print(name, ascii(json.dumps(data, default=str))[:300], flush=True)
    return data


def server_config(**extra):
    env = {k: os.environ[k] for k in PASS if k in os.environ}
    env.update(extra)
    return StdioServerParameters(env=env, command=sys.executable,
                                 args=["-B", str(Path(__file__).with_name("ipad_mcp.py"))])


async def multi_server_check():
    """Two real server processes share one task database: every queued task runs exactly once,
    each server sees the other as live, and each task's history shows a single claim."""
    with tempfile.TemporaryDirectory() as home:
        extra = {"IPAD_RELAY_HOME": home, "IPAD_RELAY_LOCAL_WORKERS": "2"}
        config = server_config(**extra)
        config.env.pop("IPAD_IP", None)  # local tasks only: this check never uses the iPad
        async with stdio_client(config) as (r1, w1), stdio_client(config) as (r2, w2):
            async with ClientSession(r1, w1) as a, ClientSession(r2, w2) as b:
                await a.initialize()
                await b.initialize()
                ids = []
                for i in range(6):
                    for client in (a, b):
                        sub = await call(client, "ipad_submit", {"code": f"print({i} * 3)", "target": "local",
                                                                 "kind": "multi"})
                        ids.append(sub["task_id"])
                for _ in range(240):
                    states = [(await call(a, "ipad_progress", {"task_id": t}))["state"] for t in ids]
                    if all(s == "done" for s in states):
                        break
                    await asyncio.sleep(0.5)
                assert all(s == "done" for s in states), states
                for t in ids:
                    prog = await call(b, "ipad_progress", {"task_id": t})
                    claims = [h for h in prog["history"] if h["note"] == "claimed"]
                    assert prog["attempts"] == 1 and len(claims) == 1, prog
                status = await call(a, "ipad_status", {})
                assert status["servers_sharing_queue"] == 2, status
    print("Two-server check passed", flush=True)


async def main():
    if "--multi" in sys.argv:
        await multi_server_check()
        return
    async with stdio_client(server_config()) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            names = {tool.name for tool in (await client.list_tools()).tools}
            print(sorted(names), flush=True)
            assert TOOLS <= names, TOOLS - names
            if "--list" in sys.argv:
                return
            data = await call(client, "ipad_pwd", {})
            assert data["status"] == 0 and data["stdout"].strip()
            code = "import sys, math\nprint(sys.version.split()[0])\nprint(math.factorial(20))"
            data = await call(client, "ipad_python", {"code": code})
            assert data["status"] == 0 and data["stdout"].strip().endswith("2432902008176640000")
            journal = await call(client, "ipad_result", {"task_id": data["task_id"]})
            assert journal["state"] == "done" and journal["status"] == 0 and journal["stdout"] == data["stdout"]
            again = await call(client, "ipad_python", {"code": code, "task_id": data["task_id"]})
            assert again["recovered"] and again["stdout"] == data["stdout"]

            status = await call(client, "ipad_status", {})
            assert status["reachable"]
            health = await call(client, "ipad_health", {})
            assert health["checks"]["python_numpy_journal"]["ok"]
            res = await call(client, "ipad_resources", {"device": "both", "top_processes": 3})
            assert res["pc"]["memory"]["total_bytes"]["source"] == "measured"
            await call(client, "ipad_capabilities", {})

            square = "import json\nprint(json.dumps(sum(i * i for i in range(10000))))"
            local = await call(client, "compute_local", {"code": square})
            remote = await call(client, "compute_remote", {"code": square})
            assert local["outcome"] == remote["outcome"] == "completed" and local["stdout"] == remote["stdout"]
            rec = await call(client, "compute_recommend", {"kind": "training", "policy": "memory_first",
                                                           "pc_seconds": 9, "ipad_seconds": 1})
            assert rec["device"] == "pc"
            auto = await call(client, "compute_auto", {"code": square, "kind": "check-square",
                                                       "policy": "memory_first", "pc_seconds": 0.05,
                                                       "ipad_seconds": 0.05, "peak_mib": 30})
            assert auto["result"]["outcome"] == "completed"

            sub = await call(client, "ipad_submit", {"code": "print('queued ok')", "kind": "check"})
            for _ in range(60):
                prog = await call(client, "ipad_progress", {"task_id": sub["task_id"]})
                if prog["state"] not in ("queued", "sent"):
                    break
                await asyncio.sleep(0.5)
            assert prog["outcome"] == "completed" and prog["stdout"] == "queued ok\n"
            dup = await call(client, "ipad_submit", {"code": "print('queued ok')", "kind": "check",
                                                     "idempotency_key": "check-" + sub["task_id"]})
            dup2 = await call(client, "ipad_submit", {"code": "print('queued ok')", "kind": "check",
                                                      "idempotency_key": "check-" + sub["task_id"]})
            assert dup["task_id"] == dup2["task_id"] and not dup2["created"]
            cancel = await call(client, "ipad_cancel", {"task_id": sub["task_id"]})
            assert cancel["cancelled"] is False

            hybrid = await call(client, "compute_hybrid", {
                "template": "import json\nprint(json.dumps(sum(range(START, STOP))))", "n_items": 1000,
                "chunk_size": 250, "ipad_share": 0.5, "validate_rel_tol": 0})
            assert hybrid["state"] == "completed" and hybrid["result"] == sum(range(1000))
            bench = await call(client, "compute_benchmark", {"code": square, "runs": 2})
            assert bench["outputs_agree"]
            await call(client, "ipad_cleanup", {})
            await call(client, "ipad_codex_task", {"prompt": "hello"}, expect_error=True)
            print("MCP check passed", flush=True)
    await multi_server_check()


if __name__ == "__main__":
    asyncio.run(main())
