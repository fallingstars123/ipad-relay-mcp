"""Point Codex's `ipad_relay` MCP server at this repository, with a backup and rollback.

  python register_codex.py --dry-run          show the new section, change nothing
  python register_codex.py                    back up config.toml, then rewrite the section
  python register_codex.py --rollback         restore the newest backup

Only the [mcp_servers.ipad_relay] section (and its subtables) changes; every other line of
config.toml is kept byte for byte. The server runs with the Relay venv's Python and gets
IPAD_IP, LOCALAPPDATA and, if given, IPAD_RELAY_LOCAL_PYTHON and IPAD_RELAY_UNITY_PROJECTS
(Unity projects the server may build and write generated assets into; kept from the current
section when not given, cleared with --unity-projects ""). No token is written: the server
reads it from Windows Credential Manager.
"""
import argparse
import ipaddress
import os
from pathlib import Path
import re
import shutil
import sys
import time

SECTION = "mcp_servers.ipad_relay"


def config_path():
    home = os.environ.get("CODEX_HOME")
    return (Path(home) if home else Path.home() / ".codex") / "config.toml"


def literal(value):
    value = str(value)
    if "'" in value or "\n" in value:
        raise ValueError(f"cannot write {value!r} as a TOML literal string")
    return f"'{value}'"


def read(path):
    if not path.exists():
        return ""
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def split(text):
    """Return (before, section_lines, after) around the ipad_relay section and its subtables."""
    lines = text.splitlines(keepends=True)
    start = end = None
    for i, line in enumerate(lines):
        head = line.strip()
        if head.startswith("["):
            name = head.strip("[]").strip()
            inside = name == SECTION or name.startswith(SECTION + ".")
            if inside and start is None:
                start = i
            elif start is not None and end is None and not inside:
                end = i
    if start is None:
        return text, [], ""
    end = len(lines) if end is None else end
    return "".join(lines[:start]), lines[start:end], "".join(lines[end:])


def old_env_value(section_lines, key):
    """A literal-string value from the existing [ipad_relay.env] table, or None."""
    for line in section_lines:
        m = re.match(rf"\s*{re.escape(key)}\s*=\s*'([^']*)'\s*$", line)
        if m:
            return m.group(1)
    return None


def unity_projects(value):
    """Validate a ';'-separated list of Unity project folders; return the cleaned value."""
    out = []
    for entry in (v.strip() for v in value.split(os.pathsep)):
        if not entry:
            continue
        root = Path(entry).resolve()
        if not (root / "ProjectSettings" / "ProjectVersion.txt").is_file() or not (root / "Assets").is_dir():
            sys.exit(f"Not a Unity project (needs Assets/ and ProjectSettings/ProjectVersion.txt): {entry}")
        out.append(str(root))
    return os.pathsep.join(dict.fromkeys(out))


def build(python, server, env):
    out = [f"[{SECTION}]\n", f"command = {literal(python)}\n",
           f"args = [\"-B\", {literal(server)}]\n", "\n", f"[{SECTION}.env]\n"]
    out += [f"{k} = {literal(v)}\n" for k, v in env.items()]
    return "".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    ap.add_argument("--ipad-ip", default=os.environ.get("IPAD_IP"))
    ap.add_argument("--local-python", default=os.environ.get("IPAD_RELAY_LOCAL_PYTHON"),
                    help="Python with NumPy for local tasks (optional)")
    ap.add_argument("--venv-python", default=None, help="Python that runs the server (default: Relay venv)")
    ap.add_argument("--unity-projects", default=os.environ.get("IPAD_RELAY_UNITY_PROJECTS"),
                    help="Unity project folders the server may build and write assets into, separated by ';' "
                         "(default: keep the current value; \"\" clears it)")
    args = ap.parse_args()
    path = config_path()
    if args.rollback:
        backups = sorted(path.parent.glob("config.toml.bak-*"))
        if not backups:
            sys.exit("No backup found.")
        if path.exists():
            shutil.copy2(path, path.with_name(f"config.toml.rolledback-{time.strftime('%Y%m%d-%H%M%S')}"))
        shutil.copy2(backups[-1], path)
        print(f"Restored {backups[-1].name}.")
        return
    if not args.ipad_ip:
        sys.exit("Set IPAD_IP or pass --ipad-ip.")
    ip = str(ipaddress.IPv4Address(args.ipad_ip))
    if not ipaddress.IPv4Address(ip).is_private:
        sys.exit("IPAD_IP must be a private LAN address; Relay must not be exposed to the internet.")
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        sys.exit("LOCALAPPDATA is not set.")
    venv = Path(args.venv_python) if args.venv_python else Path(local) / "aShellRelay" / "venv" / "Scripts" / "python.exe"
    server = Path(__file__).resolve().with_name("ipad_mcp.py")
    for f in (venv, server):
        if not f.is_file():
            sys.exit(f"Not found: {f}")
    env = {"IPAD_IP": ip, "LOCALAPPDATA": local}
    if args.local_python:
        if not Path(args.local_python).is_file():
            sys.exit(f"Not found: {args.local_python}")
        env["IPAD_RELAY_LOCAL_PYTHON"] = args.local_python
    text = read(path)
    before, old, after = split(text)
    projects = args.unity_projects if args.unity_projects is not None else old_env_value(old, "IPAD_RELAY_UNITY_PROJECTS")
    if projects:
        env["IPAD_RELAY_UNITY_PROJECTS"] = unity_projects(projects)
    eol = "\r\n" if "\r\n" in text else "\n"
    new = build(venv, server, env).replace("\n", eol)
    if args.dry_run:
        print("Current section:\n" + ("".join(old) or "(none)\n"))
        print("New section:\n" + new)
        return
    if path.exists():
        backup = path.with_name(f"config.toml.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"Backup: {backup.name}")
    if before and not before.endswith("\n"):
        before += eol
    result = before + new + after if old else text + (eol if text and not text.endswith("\n") else "") + new
    check_before, check_old, check_after = split(result)
    assert check_before == before and check_after == after, "other sections would change"
    tmp = path.with_suffix(".toml.tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:  # keep the file's own line endings
        fh.write(result)
    os.replace(tmp, path)
    print("Updated [mcp_servers.ipad_relay]. Restart Codex to load it. Undo: python register_codex.py --rollback")


if __name__ == "__main__":
    main()
