"""Local stdio smoke test using the MCP client SDK."""
import asyncio
import os
from pathlib import Path
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    config = StdioServerParameters(env={k: os.environ[k] for k in ("IPAD_IP", "LOCALAPPDATA")}, command=sys.executable, args=["-B", str(Path(__file__).with_name("ipad_mcp.py"))])
    async with stdio_client(config) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            names = [tool.name for tool in (await client.list_tools()).tools]
            print(names, flush=True)
            assert {"ipad_pwd", "ipad_python"} <= set(names)
            if "--list" in sys.argv:
                return
            for name, args in [("ipad_pwd", {}), ("ipad_python", {"code":"import sys, math\nprint(sys.version.split()[0])\nprint(math.factorial(20))"})]:
                result = await client.call_tool(name, args)
                if result.isError:
                    raise RuntimeError(result.content[0].text)
                data = result.structuredContent
                print(name, ascii(data), flush=True)
                assert data["status"] == 0
                if name == "ipad_python":
                    assert data["stdout"].strip().endswith("2432902008176640000")
                else:
                    assert data["stdout"].strip()

if __name__ == "__main__":
    asyncio.run(main())
