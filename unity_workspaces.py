"""Local Unity build workspaces: per-project folder, Unity Editor, build method, output and
measured memory evidence. The file is local configuration and never part of the repository:

  %LOCALAPPDATA%\\aShellRelay\\unity_workspaces.json   (or the path in IPAD_RELAY_UNITY_WORKSPACES)

  {"workspaces": {
     "web": {"project": "D:\\\\Builds\\\\Game-Web", "target": "webgl",
             "editor": "D:\\\\Builds\\\\Editor\\\\Unity.exe",
             "execute_method": "Game.EditorTools.WebBuild.BuildBatch",
             "output": "Build/Web", "output_env": "GAME_WEB_BUILD_OUTPUT",
             "job_worker_count": 4, "reference_logs": ["D:\\\\Builds\\\\web.log"],
             "evidence": {"peak_tree_private_mib": 7911, "coverage": "partial",
                          "note": "observed from wasm-opt to exit; C++ compilation not observed"}}}}

A workspace's project folder is authorized for builds and generated assets just like an entry
in IPAD_RELAY_UNITY_PROJECTS. `editor` pins that project to its own Unity.exe (its version
must match ProjectSettings/ProjectVersion.txt). `output` is where the build method writes,
relative to the project; `output_env` names the environment variable the method reads to
choose its output folder, if it has one (then each build gets a new folder and nothing is
overwritten). `evidence` is a measured peak used as the first memory estimate until this
server has profiled a build of the workspace itself; leave it out when nothing was measured.
`reference_logs` are earlier build logs of the workspace that unity_build_analyze may read.
"""
import json
import os
from pathlib import Path
import re

import relay_config

TARGETS = ("webgl", "win64")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_METHOD = re.compile(r"[A-Za-z_][\w.]*\.[A-Za-z_]\w*")
_ENV = re.compile(r"[A-Z][A-Z0-9_]{2,63}")
RESERVED_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "USERPROFILE", "HOME",
                "APPDATA", "LOCALAPPDATA", "PYTHONPATH", "PYTHONHOME", "UNITY_LICENSE", "EMCC_CORES",
                "BEE_BUILD_THREADS", "BINARYEN_CORES"}
FIELDS = {"project", "target", "editor", "execute_method", "build_profile", "output", "output_env",
          "job_worker_count", "evidence", "reference_logs", "notes"}


class WorkspaceError(ValueError):
    pass


def config_path():
    custom = os.environ.get("IPAD_RELAY_UNITY_WORKSPACES")
    return Path(custom) if custom else relay_config.home() / "unity_workspaces.json"


def _clean(name, ws):
    if not _NAME.fullmatch(name):
        raise WorkspaceError(f"workspace name '{name}': use 1-64 letters, digits, '.', '-' or '_'")
    if not isinstance(ws, dict):
        raise WorkspaceError(f"workspace '{name}' must be an object")
    unknown = set(ws) - FIELDS
    if unknown:
        raise WorkspaceError(f"workspace '{name}' has unknown fields: {', '.join(sorted(unknown))}")
    out = dict(ws)
    if not ws.get("project"):
        raise WorkspaceError(f"workspace '{name}' needs 'project'")
    out["project"] = str(Path(ws["project"]).resolve())
    if ws.get("target") not in TARGETS:
        raise WorkspaceError(f"workspace '{name}': target must be one of {TARGETS}")
    if bool(ws.get("execute_method")) == bool(ws.get("build_profile")):
        raise WorkspaceError(f"workspace '{name}': give exactly one of execute_method or build_profile")
    if ws.get("execute_method") and not _METHOD.fullmatch(ws["execute_method"]):
        raise WorkspaceError(f"workspace '{name}': execute_method must look like Namespace.Class.Method")
    if ws.get("editor"):
        out["editor"] = str(Path(ws["editor"]))
    if ws.get("output"):
        rel = Path(ws["output"])
        if rel.is_absolute() or ".." in rel.parts:
            raise WorkspaceError(f"workspace '{name}': output must be a folder inside the project")
    if ws.get("output_env"):
        if not _ENV.fullmatch(ws["output_env"]) or ws["output_env"] in RESERVED_ENV:
            raise WorkspaceError(f"workspace '{name}': output_env must be an upper-case variable name that is "
                                 "not a system or tool variable")
        if not ws.get("output"):
            raise WorkspaceError(f"workspace '{name}': output_env needs output (the default folder)")
    if ws.get("job_worker_count") is not None:
        out["job_worker_count"] = max(1, int(ws["job_worker_count"]))
    logs = ws.get("reference_logs", [])
    if not isinstance(logs, list) or not all(isinstance(l, str) and l.lower().endswith((".log", ".txt"))
                                             for l in logs):
        raise WorkspaceError(f"workspace '{name}': reference_logs is a list of .log or .txt paths")
    ev = ws.get("evidence")
    if ev is not None:
        if not isinstance(ev, dict) or not isinstance(ev.get("peak_tree_private_mib"), (int, float)) \
                or ev["peak_tree_private_mib"] <= 0:
            raise WorkspaceError(f"workspace '{name}': evidence needs a positive peak_tree_private_mib")
        r = ev.get("peak_resident_mib")
        if r is not None and (not isinstance(r, (int, float)) or r <= 0 or r > ev["peak_tree_private_mib"]):
            raise WorkspaceError(f"workspace '{name}': evidence peak_resident_mib is positive and at most "
                                 "peak_tree_private_mib")
        if ev.get("coverage", "full") not in ("full", "partial"):
            raise WorkspaceError(f"workspace '{name}': evidence coverage is 'full' or 'partial'")
    out["name"] = name
    return out


def load(path=None):
    """All workspaces from the local file, by name. A missing file means none."""
    f = Path(path) if path else config_path()
    if not f.exists():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkspaceError(f"cannot read {f.name}: {exc}") from None
    raw = data.get("workspaces") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        raise WorkspaceError(f"{f.name} must contain an object 'workspaces'")
    return {name: _clean(name, ws) for name, ws in raw.items()}


def projects():
    try:
        return [Path(ws["project"]) for ws in load().values()]
    except WorkspaceError:
        return []


def find(key):
    """A workspace by name, or by its project folder; None if there is none."""
    spaces = load()
    if key in spaces:
        return spaces[key]
    try:
        root = Path(key).resolve()
    except (OSError, ValueError):
        return None
    matches = [ws for ws in spaces.values() if Path(ws["project"]) == root]
    return matches[0] if len(matches) == 1 else None


def exe_version(path):
    """ProductVersion of a Windows executable (Unity.exe reports e.g. '6000.3.23f1_09d2ecc7fb28')."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    ver = ctypes.WinDLL("version")
    size = ver.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(str(path), 0, size, buf):
        return None
    ptr, n = ctypes.c_void_p(), wintypes.UINT()
    if not ver.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(ptr), ctypes.byref(n)) or n.value < 4:
        return None
    lang, page = ctypes.cast(ptr, ctypes.POINTER(wintypes.WORD * 2)).contents
    key = f"\\StringFileInfo\\{lang:04x}{page:04x}\\ProductVersion"
    if not ver.VerQueryValueW(buf, key, ctypes.byref(ptr), ctypes.byref(n)) or not n.value:
        return None
    return ctypes.wstring_at(ptr, n.value - 1)


def check_editor(editor, version):
    """Raise WorkspaceError unless `editor` exists and is that Unity version (when readable)."""
    p = Path(editor)
    if not p.is_file():
        raise WorkspaceError(f"the workspace editor does not exist: {p}")
    found = exe_version(p)
    if found and not found.split("_")[0] == version:
        raise WorkspaceError(f"the workspace editor is Unity {found.split('_')[0]}, the project needs {version}")
    return found
