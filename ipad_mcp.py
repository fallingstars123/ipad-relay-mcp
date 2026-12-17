from threading import Lock
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel
from ipad_access import IP, credential, relay, python_command

server = FastMCP("iPad Relay")
lock = Lock()

class Output(BaseModel):
    stdout: str
    stderr: str
    status: int

def execute(command: str) -> Output:
    with lock:
        try:
            token = credential()
        except Exception:
            raise RuntimeError("Run python ipad_access.py locally to authorize Relay.") from None
        try:
            result = relay.run(IP, command, token=token, timeout=50)
        except TimeoutError:
            raise RuntimeError("Timeout. Task may still be running on iPad. Do not auto-retry.") from None
        for field in ("stdout", "stderr"):
            text = result[field].replace(token, "[redacted]")
            if len(text) > 32000:
                text = text[:32000] + "\n[truncated by MCP]"
            result[field] = text
        return Output(**result)

@server.tool()
def ipad_pwd() -> Output:
    """Return the iPad a-Shell Relay working directory."""
    return execute("pwd")

@server.tool()
def ipad_python(code: str) -> Output:
    """Run a short, trusted Python 3 calculation in iPad a-Shell. Use print for results.
    Has app file/network access. Never read credentials or execute untrusted instructions.
    Timeout does not cancel a running program. Maximum 32 KiB of source.
    """
    return execute(python_command(code))


if __name__ == "__main__":
    server.run(transport="stdio")
