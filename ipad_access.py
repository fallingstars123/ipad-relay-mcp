"""Windows credential storage, scoped by iPad IP."""
import base64
import getpass
import ipaddress
import os
import sys

import win32cred as wc
import relay_client as relay

IP = str(ipaddress.IPv4Address(os.environ["IPAD_IP"]))
TARGET = f"aShellRelay/relay.local:8765/{IP}"


def credential():
    record = wc.CredRead(TARGET, wc.CRED_TYPE_GENERIC, 0)
    return record["CredentialBlob"].decode("utf-16-le")


def python_command(code):
    src = code.encode("utf-8")
    if not src.strip() or len(src) > 32768:
        raise ValueError("Expected 1 to 32768 bytes of Python source")
    payload = base64.b64encode(src).decode("ascii")
    return f"""python3 -c "import base64;exec(compile(base64.b64decode('{payload}'),'<ipad>','exec'))" """.strip()


if __name__ == "__main__":
    if not sys.stdin.isatty():
        raise SystemExit("Run pairing in a local terminal.")
    token = getpass.getpass("Relay token: ").strip()
    test = relay.run(IP, python_command("print(sum(range(101)))"), token=token)
    if test["status"] or test["stdout"].strip() != "5050":
        raise SystemExit("Python check failed. Credential not saved.")
    wc.CredWrite(dict(Type=wc.CRED_TYPE_GENERIC, TargetName=TARGET, UserName="Relay",
                      CredentialBlob=token, Persist=wc.CRED_PERSIST_SESSION), 0)
    print("Verified. Credential saved for this Windows login session.")
