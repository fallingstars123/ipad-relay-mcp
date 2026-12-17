"""Local stdio smoke test using the MCP client SDK. Pass --list to skip iPad calls."""
import asyncio
import os
from pathlib import Path
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def call(client, name, args):
    result = await client.call_tool(name, args)
    if result.isError:
        raise RuntimeError(result.content[0].text)
    data = result.structuredContent
    print(name, ascii(data), flush=True)
    return data


async def main():
    config = StdioServerParameters(env={k: os.environ[k] for k in ("IPAD_IP", "LOCALAPPDATA")}, command=sys.executable, args=["-B", str(Path(__file__).with_name("ipad_mcp.py"))])
    async with stdio_client(config) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            names = [tool.name for tool in (await client.list_tools()).tools]
            print(names, flush=True)
            assert {"ipad_pwd", "ipad_python", "ipad_result"} <= set(names)
            if "--list" in sys.argv:
                return
            data = await call(client, "ipad_pwd", {})
            assert data["status"] == 0 and data["stdout"].strip()
            code = "import sys, math\nprint(sys.version.split()[0])\nprint(math.factorial(20))"
            data = await call(client, "ipad_python", {"code": code})
            assert data["status"] == 0
            assert data["stdout"].strip().endswith("2432902008176640000")
            journal = await call(client, "ipad_result", {"task_id": data["task_id"]})
            assert journal["state"] == "done" and journal["status"] == 0
            assert journal["stdout"] == data["stdout"]
            again = await call(client, "ipad_python", {"code": code, "task_id": data["task_id"]})
            assert again["status"] != 0 and "already used" in again["stderr"]
            print("MCP check passed", flush=True)

if __name__ == "__main__":
    asyncio.run(main())
