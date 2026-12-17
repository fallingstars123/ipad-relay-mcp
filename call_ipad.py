"""Run Python source from stdin via the local iPad MCP server."""
import asyncio
import os
import json
from pathlib import Path
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    code = sys.stdin.buffer.read(32769).decode("utf-8-sig")
    if not code.strip() or len(code.encode()) > 32768:
        raise SystemExit("Supply a Python program of 1 to 32768 bytes via stdin")
    params = StdioServerParameters(env={k: os.environ[k] for k in ("IPAD_IP", "LOCALAPPDATA")}, command=sys.executable, args=["-B", str(Path(__file__).with_name("ipad_mcp.py"))])
    async with stdio_client(params) as pipes:
        async with ClientSession(*pipes) as session:
            await session.initialize()
            result = await session.call_tool("ipad_python", {"code":code})
            if result.isError:
                print(result.content[0].text, file=sys.stderr)
                return 1
            print(json.dumps(result.structuredContent))
            return int(result.structuredContent["status"] != 0)

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
