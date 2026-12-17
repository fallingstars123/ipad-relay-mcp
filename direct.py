"""Send a trusted UTF-8 Python script on stdin directly over mutual TLS."""
import json
import sys

from ipad_access import IP, credential, python_command, relay


def main():
    code = sys.stdin.buffer.read(32769).decode("utf-8-sig")
    token = credential()
    result = relay.run(IP, python_command(code), token=token, timeout=50)
    for key in ("stdout", "stderr"):
        result[key] = result[key].replace(token, "[redacted]")
    print(json.dumps(result))
    return int(result["status"] != 0)


if __name__ == "__main__":
    sys.exit(main())
