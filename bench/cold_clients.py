"""Fresh-process clients for the transport benchmark. Each run is a new Windows process.

  python cold_clients.py direct  < code.py   one journal-free Relay call, like direct.py
  python cold_clients.py mcp N   < code.py   start the MCP server, call ipad_python N times

Prints one JSON line with this process's peak memory and, for mcp, the server's.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import time

T0 = time.perf_counter()
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import winmem  # noqa: E402


def direct(code):
    from ipad_access import IP, credential, python_command, relay
    t = time.perf_counter()
    result = relay.run(IP, python_command(code), token=credential(), timeout=50)
    return {"status": result["status"], "stdout": result["stdout"], "call_s": time.perf_counter() - t}


async def mcp(code, calls):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    env = {k: os.environ[k] for k in ("IPAD_IP", "LOCALAPPDATA", "SYSTEMROOT", "PATH", "IPAD_RELAY_HOME")
           if k in os.environ}
    env["IPAD_RELAY_LOG_LEVEL"] = "OFF"
    params = StdioServerParameters(env=env, command=sys.executable, args=["-B", str(HERE.parent / "ipad_mcp.py")])
    out = {"calls": []}
    t = time.perf_counter()
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            out["start_s"] = time.perf_counter() - t
            status = (await client.call_tool("ipad_status", {})).structuredContent
            pid = status["server_pid"]
            for _ in range(calls):
                before = winmem.counters(pid).get("working_set")
                c = time.perf_counter()
                res = await client.call_tool("ipad_python", {"code": code})
                if res.isError:
                    raise RuntimeError(res.content[0].text)
                data = res.structuredContent
                out["calls"].append({"call_s": time.perf_counter() - c, "status": data["status"],
                                     "stdout": data["stdout"],
                                     "server_ws_delta": (winmem.counters(pid).get("working_set") or 0) - (before or 0)})
            out["server"] = winmem.counters(pid)
    return out


if __name__ == "__main__":
    code = sys.stdin.read()
    if sys.argv[1] == "direct":
        out = direct(code)
    else:
        out = asyncio.run(mcp(code, int(sys.argv[2]) if len(sys.argv) > 2 else 1))
    out["client"] = winmem.counters()
    out["client_total_s"] = time.perf_counter() - T0
    print(json.dumps(out))
