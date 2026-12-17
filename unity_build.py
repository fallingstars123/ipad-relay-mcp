"""Unity build monitoring, log analysis and a low-memory build orchestrator (Windows).

What it does
  - finds Unity processes and their build trees (bee_backend, il2cpp, clang, wasm-ld, wasm-opt,
    UnityShaderCompiler, dotnet, Emscripten's node/python ...) and reads their memory
  - infers the current build stage from which tools are alive, and from the Editor log
  - records a memory profile per stage (peak system use, peak private memory of the tree)
  - analyzes Editor logs (Bee actions, imports, shaders, results), with or without -timestamps
  - runs builds one at a time behind a named mutex, admitting a build only when memory allows

What it never does
  - terminate or suspend any process
  - change project settings, quality, textures, scripting backend, optimization level or targets
  - start a build unless asked (unity_build_queue with start=true), and only for projects listed
    in IPAD_RELAY_UNITY_PROJECTS

Command-line flags used are documented for Unity 6000.3 and were found in the installed
Unity.dll of 6000.3.23f1: -batchmode -quit -projectPath -logFile -buildTarget -executeMethod
-activeBuildProfile -build -job-worker-count -gc-helper-count -timestamps. -job-worker-count
sets Unity's job worker threads only; it does not limit Bee, IL2CPP, clang or Emscripten.
"""
from collections import Counter
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import threading
import time

import relay_config

MiB = 1024 * 1024
GiB = 1024 * MiB

ROLES = {
    "unity.exe": "editor", "unityshadercompiler.exe": "shader_compiler", "bee_backend.exe": "bee",
    "dotnet.exe": "dotnet", "csc.exe": "csc", "il2cpp.exe": "il2cpp", "clang.exe": "clang",
    "clang++.exe": "clang", "clang-cl.exe": "clang", "wasm-ld.exe": "wasm_ld", "lld.exe": "wasm_ld",
    "lld-link.exe": "linker", "link.exe": "linker", "wasm-opt.exe": "wasm_opt", "node.exe": "node",
    "python.exe": "python", "unity.ilpp.runner.exe": "ilpp", "webglplayerbuildprogram.exe": "build_program",
    "unitypackagemanager.exe": "package_manager", "unity.licensing.client.exe": "licensing",
    "unitycrashhandler64.exe": "crash_handler", "netcorerun.exe": "dotnet", "unityautoquitter.exe": "auto_quitter", "cl.exe": "msvc",
    "conhost.exe": "console",
}

# Highest first: when several tools are alive, the build is in the latest of these stages.
STAGES_BY_PROCESS = (
    ("wasm_opt", "wasm-opt optimization"),
    ("wasm_ld", "WebAssembly linking"),
    ("linker", "native linking"),
    ("clang", "C++ compilation"),
    ("msvc", "C++ compilation"),
    ("il2cpp", "IL2CPP conversion"),
    ("node", "Emscripten tooling"),
    ("python", "Emscripten tooling"),
    ("csc", "C# compilation"),
    ("dotnet", "managed build tools (dotnet)"),
    ("shader_compiler", "shader compilation"),
    ("bee", "Bee build"),
)
# These stay alive between steps, so they only mark a stage while they use CPU.
PERSISTENT_ROLES = {"shader_compiler", "dotnet", "bee", "ilpp", "package_manager", "licensing", "editor"}
ACTIVE_CPU_FRACTION = 0.05  # of one core over the sampling interval

BEE_LINE = re.compile(r"\[\s*(\d+)/\s*(\d+)\s+(\d+)s\]\s+(\S+)(?:\s+(.*))?")
TIMESTAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z?\|?")
LOG_MARKERS = (
    (re.compile(r"^Start importing .* using Guid"), "asset import"),
    (re.compile(r"Asset Pipeline Refresh"), "asset refresh"),
    (re.compile(r"Compil(?:ing|ed) shader", re.I), "shader compilation"),
    (re.compile(r"\bBuildPlayer\b|Building [Pp]layer|Build player"), "player build"),
    (re.compile(r"[Cc]ompress(?:ing|ion)\b.*(?:brotli|gzip|\.br|\.gz)", re.I), "compression and packaging"),
)
RESULT = re.compile(r"Build Finished, Result: (\w+)|Build completed with a result of '(\w+)'|"
                    r"(Exiting batchmode successfully now!)|(Aborting batchmode due to failure)")


def bee_category(action):
    a = action.lower()
    if a.startswith("csc") or "csc" == a:
        return "C# compilation"
    if a.startswith("ilpostprocess") or a.startswith("ilpp"):
        return "C# IL post-processing"
    if "il2cpp" in a:
        return "IL2CPP conversion"
    if a.startswith("c_") or a.startswith("compile") or a.startswith("cxx") or a.startswith("cpp"):
        return "C++ compilation"
    if a.startswith("link") or "wasm-ld" in a:
        return "linking"
    if "wasmopt" in a or "wasm-opt" in a or "optimiz" in a:
        return "wasm-opt optimization"
    if "brotli" in a or "gzip" in a or "compress" in a:
        return "compression and packaging"
    if "shader" in a:
        return "shader compilation"
    return "other build actions"


def role_of(name, image=None):
    role = ROLES.get((name or "").lower())
    if role in ("node", "python") and image and "emscripten" not in image.lower() and "unity" not in image.lower():
        return None  # an unrelated node/python, not Emscripten's
    return role


def active_roles(procs, before, after, seconds):
    """Roles that count for stage inference. procs: [(pid, role)]; before/after: {pid: cpu 100ns}."""
    out = []
    for pid, role in procs:
        if role is None or role == "editor":
            continue
        if role in PERSISTENT_ROLES:
            if pid not in before or pid not in after or seconds <= 0:
                continue
            if (after[pid] - before[pid]) / 1e7 < ACTIVE_CPU_FRACTION * seconds:
                continue
        out.append(role)
    return out


def _cpu(d):
    return (d.get("kernel_100ns") or 0) + (d.get("user_100ns") or 0)


def stage_from_roles(roles):
    present = set(roles)
    for role, stage in STAGES_BY_PROCESS:
        if role in present:
            return stage
    return None


# ------------------------------------------------------------------ command lines
def parse_command_line(cmd):
    """Unity flags from a command line string (quoted paths allowed)."""
    if not cmd:
        return {}
    tokens = re.findall(r'"([^"]*)"|(\S+)', cmd)
    args = [a or b for a, b in tokens]
    out = {"batchmode": "-batchmode" in [a.lower() for a in args]}
    for i, a in enumerate(args):
        low = a.lower()
        if i + 1 < len(args):
            for flag in ("-projectpath", "-buildtarget", "-logfile", "-executemethod", "-activebuildprofile",
                         "-build", "-job-worker-count", "-buildwindows64player"):
                if low == flag:
                    out[flag.lstrip("-")] = args[i + 1]
    out["timestamps"] = "-timestamps" in [a.lower() for a in args]
    out["is_build"] = out["batchmode"] and any(k in out for k in ("executemethod", "build", "buildwindows64player"))
    return out


# ------------------------------------------------------------------ live view of builds
def scan(winmon, include_private_ws=False):
    """Unity processes now: one entry per Unity.exe, with its tree, roles, memory and stage."""
    table = winmon.process_table()
    details = {}
    unity = {p["pid"] for p in table.values() if p["name"].lower() == "unity.exe"}

    def under_unity(pid):  # a Unity.exe started by another Unity.exe belongs to the parent's tree
        seen, cur = set(), table.get(pid, {}).get("ppid")
        while cur in table and cur not in seen:
            if cur in unity:
                return True
            seen.add(cur)
            cur = table[cur]["ppid"]
        return False

    roots = [table[pid] for pid in unity if not under_unity(pid)]
    pws = {}
    if include_private_ws:
        sample, _ = winmon.pdh_sample(["proc_private_ws", "proc_id"], interval=0.05)
        pws = winmon.private_working_sets(sample)
    builds = []
    for root in roots:
        info = winmon.process_details(root["pid"], command_line=True)
        if info is None:
            continue
        details[root["pid"]] = info
        tree = winmon.descendants(table, root["pid"])
        procs = []
        for pid in tree:
            d = details.get(pid) or winmon.process_details(pid)
            if d is None:
                continue
            details[pid] = d
            name = table[pid]["name"] if pid in table else "?"
            procs.append({"pid": pid, "name": name, "role": role_of(name, d.get("image")),
                          "private_bytes": d["private_bytes"], "working_set_bytes": d["working_set_bytes"],
                          "peak_private_bytes": d["peak_private_bytes"],
                          "private_ws_bytes": pws.get(pid)})
        before = {p["pid"]: _cpu(details[p["pid"]]) for p in procs}
        time.sleep(0.4)
        after = {}
        for p in procs:
            d = winmon.process_details(p["pid"])
            if d:
                after[p["pid"]] = _cpu(d)
        busy = active_roles([(p["pid"], p["role"]) for p in procs if p["pid"] != root["pid"]], before, after, 0.4)
        flags = parse_command_line(info.get("command_line"))
        kind = ("build" if flags.get("is_build") else "batch (not a build: an import worker or tool)"
                if flags.get("batchmode") else "interactive editor")
        builds.append({
            "pid": root["pid"], "flags": {k: v for k, v in flags.items() if k != "projectpath"},
            "project": flags.get("projectpath"), "is_batch_build": flags.get("is_build", False),
            "interactive": not flags.get("batchmode", False), "kind": kind,
            "stage": stage_from_roles(busy) if flags.get("is_build") else None,
            "busy_roles": sorted(set(busy)),
            "processes": len(procs),
            "roles": dict(Counter(p["role"] or "other" for p in procs)),
            "private_bytes": sum(p["private_bytes"] for p in procs),
            "working_set_bytes": sum(p["working_set_bytes"] for p in procs),
            "private_ws_bytes": sum(p["private_ws_bytes"] or 0 for p in procs) if include_private_ws else None,
            "largest": sorted(({k: p[k] for k in ("name", "role", "private_bytes", "working_set_bytes",
                                                  "private_ws_bytes")} for p in procs),
                              key=lambda p: -p["private_bytes"])[:6],
        })
    return builds


# ------------------------------------------------------------------ log analysis
def analyze_log(lines, read_times=None):
    """Analyze Editor log lines. read_times (optional, one per line) are the wall-clock times
    the monitor saw each line; with -timestamps the log's own times are used instead."""
    bee = Counter()
    bee_seconds = Counter()
    slow = []
    markers = Counter()
    stages, results, exit_codes = [], [], []
    has_ts = False
    first_t = last_t = None
    for i, raw in enumerate(lines):
        line = raw.rstrip("\n")
        t = None
        m = TIMESTAMP.match(line)
        if m:
            has_ts = True
            try:
                t = time.mktime(time.strptime(m.group(1)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S"))
                if "." in m.group(1):
                    t += float("0." + m.group(1).split(".")[1])
            except ValueError:
                t = None
            line = line[m.end():].split("|", 1)[-1] if "|" in line[m.end():][:20] else line[m.end():]
        elif read_times:
            t = read_times[i]
        if t is not None:
            first_t = t if first_t is None else first_t
            last_t = t
        stage = None
        b = BEE_LINE.search(line)
        if b:
            action, seconds = b.group(4), int(b.group(3))
            stage = bee_category(action)
            bee[stage] += 1
            bee_seconds[stage] += seconds
            if seconds >= 5:
                slow.append({"action": action, "category": stage, "seconds": seconds,
                             "target": _short(b.group(5)), "progress": f"{b.group(1)}/{b.group(2)}"})
        else:
            for pattern, name in LOG_MARKERS:
                if pattern.search(line):
                    stage = name
                    markers[name] += 1
                    break
        r = RESULT.search(line)
        if r:
            results.append(next(g for g in r.groups() if g))
        e = re.search(r"ExitCode: (\d+) Duration: (\S+)", line)
        if e:
            exit_codes.append(int(e.group(1)))
        if stage and (not stages or stages[-1]["stage"] != stage):
            stages.append({"stage": stage, "first_line": i + 1, "start": t})
        elif stage and t is not None:
            stages[-1]["end"] = t
    for s in stages:
        if s.get("start") is not None and s.get("end") is not None:
            s["seconds"] = round(s["end"] - s["start"], 3)
    slow.sort(key=lambda x: -x["seconds"])
    return {
        "lines": len(lines),
        "timestamps": "log (-timestamps)" if has_ts else ("monitor read times" if read_times else "none"),
        "duration_s": None if first_t is None or last_t is None else round(last_t - first_t, 3),
        "bee_actions": dict(bee), "bee_seconds_by_category": dict(bee_seconds),
        "slowest_bee_actions": slow[:15], "markers": dict(markers),
        "stage_sequence": _merge_stages(stages)[:200], "results": results,
        "nonzero_tool_exit_codes": [c for c in exit_codes if c != 0],
        "note": "Bee's [n/m Xs] reports the seconds each action took. Without -timestamps the log has no "
                "clock, so stage durations need the live monitor.",
    }


def _short(text):
    if not text:
        return None
    text = re.sub(r"[A-Za-z]:[\\/][^\s]*", "<path>", text)
    return text[:120]


def _merge_stages(stages):
    out = []
    for s in stages:
        if out and out[-1]["stage"] == s["stage"]:
            continue
        out.append(s)
    return out


# ------------------------------------------------------------------ memory profiling
class Profiler:
    """Samples one Unity build tree until it exits (or max_seconds). Read-only."""

    def __init__(self, winmon, root_pid, interval=1.0, log_path=None, private_ws_every=10):
        self.winmon, self.root, self.interval = winmon, root_pid, interval
        self.log_path = Path(log_path) if log_path else None
        self.private_ws_every = private_ws_every
        self.samples = []
        self.log_lines, self.log_times = [], []
        self._log_pos = None
        self._cpu = {}
        self._cpu_t = None
        self.stop = threading.Event()

    def _read_log(self):
        if not self.log_path or not self.log_path.exists():
            return None
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
                if self._log_pos is None:
                    fh.seek(0, os.SEEK_END)  # only new lines: earlier ones have no reliable time
                    self._log_pos = fh.tell()
                    return None
                fh.seek(self._log_pos)
                new = fh.readlines()
                self._log_pos = fh.tell()
        except OSError:
            return None
        now = time.time()
        stage = None
        for line in new:
            self.log_lines.append(line)
            self.log_times.append(now)
            b = BEE_LINE.search(line)
            if b:
                stage = bee_category(b.group(4))
            else:
                for pattern, name in LOG_MARKERS:
                    if pattern.search(line):
                        stage = name
                        break
        return stage

    def sample_once(self, n):
        table = self.winmon.process_table()
        if self.root not in table:
            return False
        tree = self.winmon.descendants(table, self.root)
        pws = {}
        if self.private_ws_every and n % self.private_ws_every == 0:
            s, _ = self.winmon.pdh_sample(["proc_private_ws", "proc_id"], interval=0.05)
            pws = self.winmon.private_working_sets(s)
        procs, cpu, roles = [], {}, []
        for pid in tree:
            d = self.winmon.process_details(pid)
            if d:
                name = table[pid]["name"]
                role = role_of(name, d.get("image"))
                procs.append((name, role, d["private_bytes"], d["working_set_bytes"], pws.get(pid)))
                cpu[pid] = _cpu(d)
                if pid != self.root:
                    roles.append((pid, role))
        now = time.time()
        busy = active_roles(roles, self._cpu, cpu, now - self._cpu_t) if self._cpu_t else \
            [r for _, r in roles if r and r not in PERSISTENT_ROLES]
        self._cpu, self._cpu_t = cpu, now
        mem = self.winmon.memory_status()
        log_stage = self._read_log()
        proc_stage = stage_from_roles(busy)
        by_role = {}
        for name, role, priv, ws, pw in procs:
            key = role or name.lower()
            agg = by_role.setdefault(key, {"count": 0, "private_bytes": 0, "working_set_bytes": 0})
            agg["count"] += 1
            agg["private_bytes"] += priv
            agg["working_set_bytes"] += ws
        self.samples.append({
            "t": time.time(), "stage": proc_stage or log_stage or (self.samples[-1]["stage"] if self.samples else
                                                                  "editor startup / import"),
            "stage_source": "processes" if proc_stage else "log" if log_stage else "previous",
            "system_used": mem["physical_used"], "available": mem["physical_available"],
            "load_percent": mem["load_percent"], "commit_total": mem["commit_total"],
            "commit_limit": mem["commit_limit"],
            "tree_private": sum(p[2] for p in procs), "tree_ws": sum(p[3] for p in procs),
            "tree_private_ws": sum(p[4] or 0 for p in procs) if pws else None,
            "processes": len(procs), "by_role": by_role})
        return True

    def run(self, max_seconds=None):
        started = time.time()
        n = 0
        while not self.stop.is_set():
            if not self.sample_once(n):
                break
            n += 1
            if max_seconds and time.time() - started >= max_seconds:
                break
            self.stop.wait(self.interval)
        return self.summary()

    def summary(self):
        return summarize(self.samples, self.log_lines, self.log_times)


def summarize(samples, log_lines=(), log_times=()):
    if not samples:
        return {"samples": 0, "note": "no samples (the process was not found or exited)"}
    stages = []
    for s in samples:
        if not stages or stages[-1]["stage"] != s["stage"]:
            stages.append({"stage": s["stage"], "start": s["t"], "end": s["t"], "samples": 0,
                           "peak_system_used": 0, "peak_tree_private": 0, "min_available": None,
                           "peak_by_role": {}})
        st = stages[-1]
        st["end"] = s["t"]
        st["samples"] += 1
        st["peak_system_used"] = max(st["peak_system_used"], s["system_used"])
        st["peak_tree_private"] = max(st["peak_tree_private"], s["tree_private"])
        st["min_available"] = s["available"] if st["min_available"] is None else min(st["min_available"],
                                                                                       s["available"])
        for role, agg in s["by_role"].items():
            st["peak_by_role"][role] = max(st["peak_by_role"].get(role, 0), agg["private_bytes"])
    # merge repeated stages into per-stage totals
    per_stage = {}
    for st in stages:
        agg = per_stage.setdefault(st["stage"], {"seconds": 0.0, "peak_system_used": 0, "peak_tree_private": 0,
                                                 "min_available": None, "peak_by_role": {}})
        agg["seconds"] += st["end"] - st["start"]
        agg["peak_system_used"] = max(agg["peak_system_used"], st["peak_system_used"])
        agg["peak_tree_private"] = max(agg["peak_tree_private"], st["peak_tree_private"])
        if st["min_available"] is not None:
            agg["min_available"] = st["min_available"] if agg["min_available"] is None else min(
                agg["min_available"], st["min_available"])
        for role, v in st["peak_by_role"].items():
            agg["peak_by_role"][role] = max(agg["peak_by_role"].get(role, 0), v)
    peak = max(samples, key=lambda s: s["tree_private"])
    peak_sys = max(samples, key=lambda s: s["system_used"])
    out = {
        "samples": len(samples), "duration_s": round(samples[-1]["t"] - samples[0]["t"], 1),
        "peak_tree_private_bytes": peak["tree_private"], "peak_tree_private_stage": peak["stage"],
        "peak_system_used_bytes": peak_sys["system_used"], "peak_system_used_stage": peak_sys["stage"],
        "min_available_bytes": min(s["available"] for s in samples),
        "max_load_percent": max(s["load_percent"] for s in samples),
        "max_commit_percent": round(max(100.0 * s["commit_total"] / s["commit_limit"] for s in samples), 1),
        "stages": {k: {"seconds": round(v["seconds"], 1), "peak_system_used_mib": round(v["peak_system_used"] / MiB),
                       "peak_tree_private_mib": round(v["peak_tree_private"] / MiB),
                       "min_available_mib": None if v["min_available"] is None else round(v["min_available"] / MiB),
                       "peak_private_mib_by_role": {r: round(b / MiB) for r, b in
                                                    sorted(v["peak_by_role"].items(), key=lambda x: -x[1])[:6]}}
                   for k, v in per_stage.items()},
        "timeline": [{"stage": st["stage"], "seconds": round(st["end"] - st["start"], 1),
                      "peak_tree_private_mib": round(st["peak_tree_private"] / MiB)} for st in stages][:200],
        "measures": "tree_private = sum of PrivateUsage over the build's process tree (no shared pages, may "
                    "include paged-out memory); system_used = total - available physical memory.",
    }
    if log_lines:
        out["log"] = analyze_log(list(log_lines), list(log_times))
    return out


# ------------------------------------------------------------------ recommendations
def recommend(builds=None, profile=None, mem=None, pressure_state=None):
    """Actionable advice from the current builds, a profile and memory. Advice only: nothing
    here changes settings or stops processes."""
    tips = []

    def add(priority, text, why):
        tips.append({"priority": priority, "advice": text, "why": why})

    builds = builds or []
    batch = [b for b in builds if b["is_batch_build"]]
    if len(batch) > 1:
        add("high", "Run these Unity builds one after another (unity_build_queue serializes them).",
            f"{len(batch)} batch builds are running at once, using about "
            f"{sum(b['private_bytes'] for b in batch) / GiB:.1f} GiB private memory together.")
    projects = Counter(b["project"] for b in builds if b["project"])
    interactive = [b for b in builds if b["interactive"]]
    if batch and interactive:
        add("medium", "Close Unity Editor windows you are not using while a batch build runs.",
            f"{len(interactive)} interactive Editor(s) hold {sum(b['private_bytes'] for b in interactive) / GiB:.1f} "
            "GiB private memory alongside the build.")
    if mem:
        headroom = mem.get("commit_headroom")
        if headroom is not None and headroom < 2 * GiB:
            add("high", "Free commit charge before the next build: close large applications (your choice which).",
                f"Only {headroom / GiB:.1f} GiB of commit is left; allocations can fail when it runs out.")
        if mem.get("load_percent", 0) >= 90:
            add("high", "Do not start another build now; wait for the current one to finish.",
                f"Physical memory load is {mem['load_percent']:.0f}%.")
    if pressure_state and pressure_state.get("level") in ("HIGH", "CRITICAL"):
        add("medium", "Keep offloadable numerical work on the iPad until pressure drops.",
            f"Memory pressure is {pressure_state['level']}.")
    if profile and profile.get("stages"):
        stage = profile.get("peak_tree_private_stage")
        peak = profile.get("peak_tree_private_bytes", 0) / GiB
        if stage in ("wasm-opt optimization", "WebAssembly linking"):
            add("medium", "Compare a Development or 'Build Time' code-optimization build against this one with "
                          "unity_build_memory_profile before choosing; Unity settings are left to you.",
                f"The peak ({peak:.1f} GiB) came during {stage}, a single large process; whole-program "
                "optimization is usually the memory-heavy step of WebGL release builds.")
        elif stage == "C++ compilation":
            add("medium", "Avoid other memory-heavy work during C++ compilation; it runs many clang processes.",
                f"The peak ({peak:.1f} GiB) came during C++ compilation. Unity documents no setting that limits "
                "Bee's compile parallelism; EMCC_CORES only affects Emscripten's own steps (experimental).")
        elif stage in ("asset import", "asset refresh"):
            add("medium", "Keep the Library folder between builds; a clean Library re-imports every asset.",
                f"The peak ({peak:.1f} GiB) came during asset import.")
        elif stage == "shader compilation":
            add("low", "Consider shader variant stripping (a project decision) if shader compilation dominates.",
                f"The peak ({peak:.1f} GiB) came during shader compilation.")
        if profile.get("max_commit_percent", 0) >= 90:
            add("high", "Your commit charge came close to the limit during the build.",
                f"It reached {profile['max_commit_percent']}% of the commit limit.")
    if not tips:
        add("info", "No memory risks found in the current state.", "Nothing exceeded the thresholds.")
    return tips


# ------------------------------------------------------------------ orchestrator
class BuildError(RuntimeError):
    pass


def authorized_projects():
    raw = os.environ.get("IPAD_RELAY_UNITY_PROJECTS", "")
    return [Path(p).resolve() for p in raw.split(os.pathsep) if p.strip()]


def project_version(project):
    f = Path(project) / "ProjectSettings" / "ProjectVersion.txt"
    if not f.exists():
        raise BuildError("not a Unity project (no ProjectSettings/ProjectVersion.txt)")
    m = re.search(r"m_EditorVersion:\s*(\S+)", f.read_text(encoding="utf-8", errors="replace"))
    if not m:
        raise BuildError("ProjectVersion.txt has no m_EditorVersion")
    return m.group(1)


def editor_path(version):
    explicit = os.environ.get("IPAD_RELAY_UNITY_EDITOR")
    candidates = [Path(explicit)] if explicit else []
    candidates.append(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Unity" / "Hub" / "Editor" /
                      version / "Editor" / "Unity.exe")
    for c in candidates:
        if c.exists():
            return c
    raise BuildError(f"Unity {version} not found; install it with Unity Hub or set IPAD_RELAY_UNITY_EDITOR")


TARGETS = {"webgl": "webgl", "win64": "win64"}
EXTRA_FLAGS = {"-nographics": 0, "-timestamps": 0, "-job-worker-count": 1, "-gc-helper-count": 1}


def plan(project, target, *, execute_method=None, build_profile=None, output=None, log_file=None,
         job_worker_count=None, timestamps=True, nographics=False, emcc_cores=None):
    """Validate a build request and return the exact command line, without running anything."""
    root = Path(project).resolve()
    allowed = authorized_projects()
    if not allowed:
        raise BuildError("Unity builds are disabled: set IPAD_RELAY_UNITY_PROJECTS to the project folders "
                         "this server may build")
    if not any(root == a or a in root.parents for a in allowed):
        raise BuildError("this project is not in IPAD_RELAY_UNITY_PROJECTS")
    target = (target or "").lower()
    if target not in TARGETS:
        raise BuildError(f"target must be one of {sorted(TARGETS)}")
    if bool(execute_method) == bool(build_profile):
        raise BuildError("give exactly one of execute_method (a static method in the project) or "
                         "build_profile (with output)")
    if build_profile and not output:
        raise BuildError("build_profile needs an output path (-build)")
    if execute_method and not re.fullmatch(r"[A-Za-z_][\w.]*\.[A-Za-z_]\w*", execute_method):
        raise BuildError("execute_method must look like Namespace.Class.Method")
    version = project_version(root)
    exe = editor_path(version)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log = Path(log_file) if log_file else relay_config.home() / "unity-builds" / f"{stamp}-{target}.log"
    args = [str(exe), "-batchmode", "-quit", "-projectPath", str(root), "-buildTarget", TARGETS[target],
            "-logFile", str(log)]
    if execute_method:
        args += ["-executeMethod", execute_method]
    else:
        args += ["-activeBuildProfile", str(build_profile), "-build", str(output)]
    if job_worker_count is not None:
        args += ["-job-worker-count", str(max(1, int(job_worker_count)))]
    if timestamps:
        args.append("-timestamps")
    if nographics:
        args.append("-nographics")
    env_note = None
    env = {}
    if emcc_cores is not None:
        env["EMCC_CORES"] = str(max(1, int(emcc_cores)))
        env_note = ("EXPERIMENTAL: EMCC_CORES is read by the bundled Emscripten (tools/shared.py) for its own "
                    "parallel steps. Whether it lowers the memory of Unity's Bee-driven WebGL build is not verified.")
    return {"project": str(root), "unity_version": version, "editor": str(exe), "target": target, "args": args,
            "log_file": str(log), "env": env, "env_note": env_note,
            "notes": ["-job-worker-count limits Unity's job workers only, not Bee/IL2CPP/clang/Emscripten."]
            if job_worker_count is not None else []}


def history_peak(project, target, home=None):
    """Median peak tree private bytes of earlier profiled builds of this project and target."""
    d = Path(home or relay_config.home()) / "unity-builds"
    peaks = []
    for f in d.glob("*.json") if d.exists() else ():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("project") == str(project) and data.get("target") == target:
            p = (data.get("profile") or {}).get("peak_tree_private_bytes")
            if p:
                peaks.append(p)
    return (statistics.median(peaks), "history", len(peaks)) if peaks else None


DEFAULT_PEAK = {"webgl": 6 * GiB, "win64": 4 * GiB}  # assumptions until a build has been profiled


def admit(builds, mem, pressure_state, estimate_bytes, reserve_bytes=1 * GiB, allow_concurrent=False):
    """Can a new build start now? Returns (ok, reasons). Never stops anything."""
    reasons = []
    running = [b for b in builds if b["is_batch_build"]]
    if running and not allow_concurrent:
        reasons.append(f"{len(running)} Unity batch build(s) already running; waiting for them to finish")
    level = (pressure_state or {}).get("level")
    if level in ("HIGH", "CRITICAL"):
        reasons.append(f"memory pressure {level}")
    avail = mem.get("physical_available", 0)
    headroom = mem.get("commit_headroom", 0)
    if avail + 0 < reserve_bytes:
        reasons.append(f"only {avail / GiB:.1f} GiB physical memory available")
    if headroom < estimate_bytes + reserve_bytes:
        reasons.append(f"commit headroom {headroom / GiB:.1f} GiB is below the estimated build peak "
                       f"{estimate_bytes / GiB:.1f} GiB plus a {reserve_bytes / GiB:.1f} GiB reserve")
    return not reasons, reasons


class Orchestrator:
    """Runs requested builds one at a time. A Windows named mutex serializes builds across
    every server process; admission waits (never kills) until memory allows."""

    MUTEX = "Local\\ipad-relay-unity-build"

    def __init__(self, winmon, pressure_tracker=None, poll_s=10.0):
        self.winmon, self.pressure, self.poll_s = winmon, pressure_tracker, poll_s
        self.jobs = {}
        self._lock = threading.Lock()
        self._queue = []
        self._worker = None

    def submit(self, spec, max_wait_s=3600, allow_concurrent=False):
        build_id = time.strftime("%Y%m%d-%H%M%S") + f"-{spec['target']}"
        job = {"id": build_id, "spec": spec, "state": "queued", "submitted": time.time(), "reasons": [],
               "max_wait_s": max_wait_s, "allow_concurrent": allow_concurrent}
        with self._lock:
            self.jobs[build_id] = job
            self._queue.append(build_id)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run_queue, daemon=True, name="unity-builds")
                self._worker.start()
        return job

    def _mutex(self):
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        handle = k32.CreateMutexW(None, False, self.MUTEX)
        return k32, handle

    def _run_queue(self):
        while True:
            with self._lock:
                if not self._queue:
                    self._worker = None
                    return
                build_id = self._queue.pop(0)
            self._run(self.jobs[build_id])

    def _run(self, job):
        spec = job["spec"]
        k32, mutex = self._mutex()
        try:
            job["state"] = "waiting for the build lock"
            while k32.WaitForSingleObject(ctypes_handle(mutex), int(self.poll_s * 1000)) == 0x102:  # TIMEOUT
                if time.time() - job["submitted"] > job["max_wait_s"]:
                    job.update(state="not started", reasons=["another orchestrated build held the lock too long"])
                    return
            try:
                est = history_peak(spec["project"], spec["target"])
                estimate = est[0] if est else DEFAULT_PEAK[spec["target"]]
                job["estimate"] = {"peak_bytes": estimate, "source": est[1] if est else "assumed default",
                                   "runs": est[2] if est else 0}
                while True:
                    mem = self.winmon.memory_status()
                    state = self.pressure.update(mem) if self.pressure else None
                    ok, reasons = admit(scan(self.winmon), mem, state, estimate,
                                        allow_concurrent=job["allow_concurrent"])
                    job["reasons"] = reasons
                    if ok:
                        break
                    job["state"] = "waiting for memory"
                    if time.time() - job["submitted"] > job["max_wait_s"]:
                        job["state"] = "not started"
                        return
                    time.sleep(self.poll_s)
                job["state"] = "running"
                job["started"] = time.time()
                Path(spec["log_file"]).parent.mkdir(parents=True, exist_ok=True)
                env = dict(os.environ, **spec.get("env", {}))
                proc = subprocess.Popen(spec["args"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, env=env)
                job["pid"] = proc.pid
                profiler = Profiler(self.winmon, proc.pid, interval=1.0, log_path=spec["log_file"])
                job["profiler"] = profiler
                profile = profiler.run()
                job["exit_code"] = proc.wait()
                job["finished"] = time.time()
                job["state"] = "succeeded" if job["exit_code"] == 0 else "failed"
                try:
                    lines = Path(spec["log_file"]).read_text(encoding="utf-8", errors="replace").splitlines()
                    profile["log"] = analyze_log(lines, None)
                except OSError:
                    pass
                job["profile"] = profile
                self._save(job)
            finally:
                k32.ReleaseMutex(ctypes_handle(mutex))
        finally:
            k32.CloseHandle(ctypes_handle(mutex))

    def _save(self, job):
        d = relay_config.home() / "unity-builds"
        d.mkdir(parents=True, exist_ok=True)
        data = {k: job[k] for k in ("id", "state", "submitted", "started", "finished", "exit_code", "estimate")
                if k in job}
        data.update(project=job["spec"]["project"], target=job["spec"]["target"],
                    unity_version=job["spec"]["unity_version"], profile=job.get("profile"))
        (d / f"{job['id']}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")

    def status(self):
        out = []
        for job in self.jobs.values():
            row = {k: job.get(k) for k in ("id", "state", "reasons", "submitted", "started", "finished", "exit_code",
                                           "estimate", "pid")}
            row["target"] = job["spec"]["target"]
            prof = job.get("profiler")
            if job["state"] == "running" and prof and prof.samples:
                last = prof.samples[-1]
                row["live"] = {"stage": last["stage"], "tree_private_mib": round(last["tree_private"] / MiB),
                               "load_percent": last["load_percent"]}
            if job.get("profile"):
                row["peak_tree_private_mib"] = round(job["profile"].get("peak_tree_private_bytes", 0) / MiB)
                row["peak_stage"] = job["profile"].get("peak_tree_private_stage")
            out.append(row)
        return out


def ctypes_handle(value):
    import ctypes
    return ctypes.c_void_p(value)
