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
import unity_workspaces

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
def resident_of(est):
    """The resident part of an estimate, in the form admission() takes."""
    return {"bytes": est.get("resident_bytes"), "source": est.get("resident_source"),
            "floor_breaches": est.get("floor_breaches", 0)}


def _remove_empty_tree(folder):
    """Remove a folder that holds only empty folders; raise OSError if any file is found."""
    for d in sorted((p for p in Path(folder).rglob("*")), key=lambda p: -len(p.parts)):
        if d.is_dir():
            d.rmdir()
        else:
            raise OSError(f"{d} is a file")
    Path(folder).rmdir()


class Profiler:
    """Samples one Unity build tree until it exits (or max_seconds). Read-only."""

    def __init__(self, winmon, root_pid, interval=1.0, log_path=None, private_ws_every=10, paging_every=5):
        self.winmon, self.root, self.interval = winmon, root_pid, interval
        self.paging_every = paging_every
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
            agg = by_role.setdefault(key, {"count": 0, "private_bytes": 0, "working_set_bytes": 0,
                                           "largest_private_bytes": 0})
            agg["count"] += 1
            agg["private_bytes"] += priv
            agg["working_set_bytes"] += ws
            agg["largest_private_bytes"] = max(agg["largest_private_bytes"], priv)
        paging = paging_rate(self.winmon) if self.paging_every and n % self.paging_every == 0 else None
        self.samples.append({
            "t": time.time(), "stage": proc_stage or log_stage or (self.samples[-1]["stage"] if self.samples else
                                                                  "editor startup / import"),
            "stage_source": "processes" if proc_stage else "log" if log_stage else "previous",
            "system_used": mem["physical_used"], "available": mem["physical_available"],
            "load_percent": mem["load_percent"], "commit_total": mem["commit_total"],
            "commit_limit": mem["commit_limit"],
            "tree_private": sum(p[2] for p in procs), "tree_ws": sum(p[3] for p in procs),
            "tree_private_ws": sum(p[4] or 0 for p in procs) if pws else None,
            "processes": len(procs), "by_role": by_role, "pages_input_per_s": paging,
            "commit_percent": round(100.0 * mem["commit_total"] / mem["commit_limit"], 1)})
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
        "measures": "tree_private = sum of PrivateUsage over the build's process tree (commit charge: no "
                    "shared pages, includes paged-out and compressed memory); tree_resident = the tree's private "
                    "working set (resident in RAM), or its whole working set where the private one is not "
                    "available; system_used = total - available physical memory.",
    }
    resident = [(s.get("tree_private_ws") if s.get("tree_private_ws") else s.get("tree_ws"), s) for s in samples]
    resident = [(r, s) for r, s in resident if r is not None]
    if resident:
        r, s = max(resident, key=lambda x: x[0])
        out["peak_tree_resident_bytes"], out["peak_tree_resident_stage"] = r, s["stage"]
        out["resident_source"] = "private working set" if samples[0].get("tree_private_ws") else "working set"
    out["available_at_start_bytes"] = samples[0]["available"]
    out["max_physical_drawdown_bytes"] = max(0, samples[0]["available"] - out["min_available_bytes"])
    largest, concurrent = {}, {}
    for s in samples:
        for role, agg in s["by_role"].items():
            largest[role] = max(largest.get(role, 0), agg.get("largest_private_bytes", 0))
            concurrent[role] = max(concurrent.get(role, 0), agg["count"])
    out["largest_process_mib_by_role"] = {r: round(b / MiB) for r, b in sorted(largest.items(), key=lambda x: -x[1])[:8]}
    out["max_concurrent_by_role"] = dict(sorted(concurrent.items(), key=lambda x: -x[1])[:8])
    pg = [(s["t"], s["pages_input_per_s"]) for s in samples if s.get("pages_input_per_s") is not None]
    if pg:
        out["paging"] = {"max_pages_input_per_s": round(max(v for _, v in pg)),
                         "samples_over_1000_per_s": sum(1 for _, v in pg if v > 1000), "samples": len(pg)}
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
        if stage in ("wasm-opt optimization", "WebAssembly linking", "WebAssembly link + wasm-opt"):
            add("medium", "Check the WebGL Code Optimization of the build profile: 'Shorter Build Time' "
                          "(BuildTimes) links with -O2 and no LTO, the lightest of Unity's five modes; the LTO modes "
                          "add link-time optimization of the whole program. Reducing the code that reaches IL2CPP "
                          "(unused packages, managed stripping) lowers this peak without changing runtime speed. "
                          "Unity settings are left to you.",
                f"The peak ({peak:.1f} GiB) came during {stage}, a single large process (wasm-opt holds the whole "
                "module in memory).")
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
    if profile:
        pg = profile.get("paging") or {}
        if pg.get("samples_over_1000_per_s", 0) >= 3 and profile.get("min_available_bytes", 0) < 3 * GiB:
            add("high", "The build made Windows page heavily: free physical memory before the next build (close "
                        "applications of your choice) or use a smaller bee_build_threads.",
                f"{pg['samples_over_1000_per_s']} samples read over 1000 pages/s from the page file "
                f"(max {pg['max_pages_input_per_s']}/s).")
        conc = (profile.get("max_concurrent_by_role") or {}).get("clang")
        if mem and mem.get("physical_total") and conc:
            t = recommend_threads(profile, mem["physical_total"])
            if t and t["bee_build_threads"] < conc:
                add("medium", f"Try bee_build_threads={t['bee_build_threads']} (experimental) for the next build.",
                    f"Up to {conc} compiler processes ran at once, the largest {t['largest_compiler_mib']} MiB; "
                    f"{t['basis']}.")
    if not tips:
        add("info", "No memory risks found in the current state.", "Nothing exceeded the thresholds.")
    return tips


# ------------------------------------------------------------------ orchestrator
class BuildError(RuntimeError):
    pass


def authorized_projects():
    """IPAD_RELAY_UNITY_PROJECTS plus the project folders of local workspaces (unity_workspaces.py)."""
    raw = os.environ.get("IPAD_RELAY_UNITY_PROJECTS", "")
    out = [Path(p).resolve() for p in raw.split(os.pathsep) if p.strip()]
    return out + [w for w in unity_workspaces.projects() if w not in out]


def project_version(project):
    f = Path(project) / "ProjectSettings" / "ProjectVersion.txt"
    if not f.exists():
        raise BuildError("not a Unity project (no ProjectSettings/ProjectVersion.txt)")
    m = re.search(r"m_EditorVersion:\s*(\S+)", f.read_text(encoding="utf-8", errors="replace"))
    if not m:
        raise BuildError("ProjectVersion.txt has no m_EditorVersion")
    return m.group(1)


def editor_path(version, workspace=None):
    """The workspace's own editor if it names one, else IPAD_RELAY_UNITY_EDITOR, else Unity Hub's."""
    if workspace and workspace.get("editor"):
        try:
            unity_workspaces.check_editor(workspace["editor"], version)
        except unity_workspaces.WorkspaceError as exc:
            raise BuildError(str(exc)) from None
        return Path(workspace["editor"])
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


OUTPUT_POLICIES = ("refuse", "keep_copy", "replace")
EXPERIMENTAL_ENV = {
    "EMCC_CORES": "read by the bundled Emscripten (tools/shared.py) for its own parallel steps",
    "BEE_BUILD_THREADS": "read by Unity's bee_backend.exe (number of build threads, so how many compiler "
                         "processes run at once)",
    "BINARYEN_CORES": "read by the bundled wasm-opt.exe (its worker threads)",
}


SUCCESS_RESULTS = {"succeeded", "success", "exiting batchmode successfully now!"}


def logged_failure(results):
    """The build result lines (from analyze_log) that report a failure, if any."""
    return [r for r in results if r.strip().lower() not in SUCCESS_RESULTS]


def check_output(target, folder):
    """What is missing from a build output for `target`. An empty list means the expected player
    artifacts are present and non-empty. Checks names and sizes only; it does not run the player."""
    folder = Path(folder)
    if not folder.is_dir():
        return [f"{folder.name} does not exist"]
    problems = []

    def present(pattern, where=folder, label=None):
        found = [f for f in where.glob(pattern) if f.is_file() and f.stat().st_size > 0]
        if not found:
            problems.append(f"no non-empty {label or pattern} in {where.name}")
        return found
    if target == "win64":
        exes = [f for f in present("*.exe", label="player .exe") if f.name.lower() != "unitycrashhandler64.exe"]
        if not exes and not any("player .exe" in x for x in problems):
            problems.append("no player .exe (only the crash handler)")
        if exes and not any((folder / (e.stem + "_Data")).is_dir() for e in exes):
            problems.append("no <Game>_Data folder next to the player .exe")
        present("UnityPlayer.dll")
    elif target == "webgl":
        present("index.html")
        build = folder / "Build"
        if not build.is_dir():
            problems.append("no Build folder")
        else:
            for pattern, label in (("*.loader.js", "loader (.loader.js)"), ("*.wasm*", "WebAssembly (.wasm)"),
                                   ("*.data*", "data file (.data)"), ("*.framework.js*", "framework (.framework.js)")):
                present(pattern, build, label)
    elif not has_files(folder):
        problems.append("the output folder has no files")
    return problems


def _move(src, dst, wait_s=10.0):
    """Rename an output folder. Windows refuses for a moment while a virus scanner still has a new
    .exe inside open (about 0.4 s measured), so access errors are retried until wait_s is over."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return os.replace(src, dst)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def has_files(path):
    """True for a file or a non-empty folder. The directory handle is closed before returning
    (an open handle would block renaming the folder on Windows)."""
    p = Path(path)
    if p.is_file():
        return True
    if not p.is_dir():
        return False
    with os.scandir(p) as it:
        return any(True for _ in it)


def _output_state(root, rel):
    out = (root / rel).resolve()
    if root != out and root not in out.parents:
        raise BuildError("the output folder must be inside the project")
    return out, has_files(out)


def plan(project=None, target=None, *, execute_method=None, build_profile=None, output=None, log_file=None,
         job_worker_count=None, timestamps=True, nographics=False, emcc_cores=None, workspace=None,
         existing_output="refuse", bee_build_threads=None, binaryen_cores=None):
    """Validate a build request and return the exact command line, without running anything.
    `workspace` (a name from the local workspaces file) supplies the project, editor, target,
    build method, output and memory evidence; explicit arguments must agree with it."""
    ws = None
    if workspace:
        try:
            ws = unity_workspaces.find(workspace)
        except unity_workspaces.WorkspaceError as exc:
            raise BuildError(str(exc)) from None
        if ws is None:
            raise BuildError(f"no workspace '{workspace}' in {unity_workspaces.config_path().name}")
        project = project or ws["project"]
        target = target or ws["target"]
        if Path(project).resolve() != Path(ws["project"]) or target != ws["target"]:
            raise BuildError("project and target must match the workspace")
        if not execute_method and not build_profile:
            execute_method, build_profile = ws.get("execute_method"), ws.get("build_profile")
        if job_worker_count is None:
            job_worker_count = ws.get("job_worker_count")
    if not project:
        raise BuildError("give a project folder or a workspace")
    root = Path(project).resolve()
    if ws is None:
        try:
            ws = unity_workspaces.find(str(root))
        except unity_workspaces.WorkspaceError:
            ws = None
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
    if existing_output not in OUTPUT_POLICIES:
        raise BuildError(f"existing_output must be one of {OUTPUT_POLICIES}")
    version = project_version(root)
    exe = editor_path(version, ws)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log = Path(log_file) if log_file else relay_config.home() / "unity-builds" / f"{stamp}-{target}.log"
    args = [str(exe), "-batchmode", "-quit", "-projectPath", str(root), "-buildTarget", TARGETS[target],
            "-logFile", str(log)]
    env, env_notes = {}, []
    out_info = None
    if execute_method:
        args += ["-executeMethod", execute_method]
        if ws and ws.get("output"):
            rel = output or ws["output"]
            if ws.get("output_env") and not output:
                rel = f"{ws['output']}-{stamp}"  # a new folder for every build: nothing is overwritten
            out_dir, exists = _output_state(root, rel)
            out_info = {"folder": str(out_dir), "exists": exists, "chosen_by": "this request" if output else (
                "a new folder per build" if ws.get("output_env") else "the build method (fixed)")}
            if ws.get("output_env"):
                env[ws["output_env"]] = str(Path(rel))
                out_info["via_env"] = ws["output_env"]
            elif output and Path(output) != Path(ws["output"]):
                raise BuildError("this build method writes to a fixed folder; it cannot be redirected")
    else:
        args += ["-activeBuildProfile", str(build_profile), "-build", str(output)]
        out_dir, exists = _output_state(root, Path(output).parent if Path(output).suffix else output)
        out_info = {"folder": str(out_dir), "exists": exists, "chosen_by": "this request"}
    if out_info:
        out_info["policy"] = existing_output
        if out_info["exists"]:
            out_info["blocked"] = existing_output == "refuse"
            out_info["note"] = {
                "refuse": "the output folder already has files; the build will not start (existing_output="
                          "'keep_copy' moves them aside first, 'replace' lets the build overwrite them)",
                "keep_copy": "existing files are moved to a .prev-<time> folder just before the build starts",
                "replace": "the build will overwrite the existing files"}[existing_output]
    if job_worker_count is not None:
        args += ["-job-worker-count", str(max(1, int(job_worker_count)))]
    if timestamps:
        args.append("-timestamps")
    if nographics:
        args.append("-nographics")
    for name, value in (("EMCC_CORES", emcc_cores), ("BEE_BUILD_THREADS", bee_build_threads),
                        ("BINARYEN_CORES", binaryen_cores)):
        if value is not None:
            env[name] = str(max(1, int(value)))
            env_notes.append(f"{name}={env[name]}: {EXPERIMENTAL_ENV[name]}")
    env_note = None
    if env_notes:
        env_note = ("EXPERIMENTAL: " + "; ".join(env_notes) + ". These change how many threads or processes run, "
                    "not the generated code. The variable names were found in the installed binaries; their effect "
                    "on peak memory is measured by the build profile, not assumed.")
    notes = ["-job-worker-count limits Unity's job workers only, not Bee/IL2CPP/clang/Emscripten."] \
        if job_worker_count is not None else []
    if out_info is None and execute_method:
        notes.append("The build method decides where it writes, so existing output cannot be protected; describe "
                     "this project as a workspace (output, output_env) to protect it.")
    return {"project": str(root), "unity_version": version, "editor": str(exe), "target": target, "args": args,
            "log_file": str(log), "env": env, "env_note": env_note, "notes": notes, "output": out_info,
            "workspace": ws["name"] if ws else None, "evidence": ws.get("evidence") if ws else None}


def history_peak(project, target, home=None):
    """Median peak tree private bytes of earlier profiled builds of this project and target,
    with the largest and the count: (median, "history", runs, largest)."""
    d = Path(home or relay_config.home()) / "unity-builds"
    peaks = []
    for f in d.glob("*.json") if d.exists() else ():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("project") == str(project) and data.get("target") == target and data.get("state") != "failed":
            p = (data.get("profile") or {}).get("peak_tree_private_bytes")
            if p and (data.get("profile") or {}).get("complete", True):
                peaks.append(p)
    return (statistics.median(peaks), "history", len(peaks), max(peaks)) if peaks else None


def history_resident(project, target, home=None):
    """Resident (working-set) evidence from earlier profiled builds of this project and target:
    {"largest": bytes or None, "runs": n, "floor_breaches": n}. A breach is a balanced-profile build
    during which available memory fell below that profile's floor."""
    d = Path(home or relay_config.home()) / "unity-builds"
    largest, runs, breaches = None, 0, 0
    for f in d.glob("*.json") if d.exists() else ():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("project") != str(project) or data.get("target") != target:
            continue
        prof = data.get("profile") or {}
        if prof.get("physical_floor_breached"):
            breaches += 1
        r = prof.get("peak_tree_resident_bytes")
        if r and data.get("state") != "failed" and prof.get("complete", True):
            runs += 1
            largest = r if largest is None else max(largest, r)
    return {"largest": largest, "runs": runs, "floor_breaches": breaches}


# Assumptions until a build of the project has been measured. WebGL: one measured build of a
# mid-size URP project peaked at 7.7 GiB (wasm-opt 3.9 GiB + Editor 3.3 GiB), so 8 GiB.
DEFAULT_PEAK = {"webgl": 8 * GiB, "win64": 4 * GiB}
HISTORY_MARGIN = 0.10   # on the largest profiled peak
PARTIAL_EVIDENCE_MARGIN = 0.15  # evidence that did not cover every stage


def estimate(project, target, evidence=None, home=None):
    """Expected peak private memory of the build's process tree, and where the number comes from.
    Order: this server's own profiles of the project (largest + 10 %), then measured evidence from
    the workspace (+10 %, or +15 % when it did not cover every stage), then DEFAULT_PEAK."""
    est = _estimate_private(project, target, evidence, home)
    res = history_resident(project, target, home)
    est["floor_breaches"] = res["floor_breaches"]
    if res["largest"]:
        est.update(resident_bytes=int(res["largest"] * (1 + HISTORY_MARGIN)), resident_source="history",
                   resident_basis=f"largest resident peak of {res['runs']} profiled build(s) "
                                  f"{res['largest'] / MiB:.0f} MiB + {HISTORY_MARGIN:.0%}")
    elif evidence and evidence.get("peak_resident_mib"):
        partial = evidence.get("coverage") == "partial"
        margin = PARTIAL_EVIDENCE_MARGIN if partial else HISTORY_MARGIN
        est.update(resident_bytes=int(float(evidence["peak_resident_mib"]) * MiB * (1 + margin)),
                   resident_source="workspace evidence",
                   resident_basis=f"measured resident {float(evidence['peak_resident_mib']):.0f} MiB + {margin:.0%}"
                                  + (" (partial: " + (evidence.get("resident_note") or evidence.get("note") or "")
                                     + ")" if partial else ""))
    else:
        est.update(resident_bytes=est["peak_bytes"], resident_source="not measured",
                   resident_basis="no resident measurement: assumed equal to the private estimate")
    return est


def _estimate_private(project, target, evidence=None, home=None):
    hist = history_peak(project, target, home)
    if hist:
        median, _, runs, largest = hist
        return {"peak_bytes": int(largest * (1 + HISTORY_MARGIN)), "source": "history", "runs": runs,
                "basis": f"largest of {runs} profiled build(s) {largest / MiB:.0f} MiB (median {median / MiB:.0f}) "
                         f"+ {HISTORY_MARGIN:.0%}"}
    if evidence:
        mib = float(evidence["peak_tree_private_mib"])
        partial = evidence.get("coverage") == "partial"
        margin = PARTIAL_EVIDENCE_MARGIN if partial else HISTORY_MARGIN
        basis = f"measured {mib:.0f} MiB + {margin:.0%}"
        if partial:
            basis += " (the measurement did not cover every stage: " + (evidence.get("note") or "partial") + ")"
        return {"peak_bytes": int(mib * MiB * (1 + margin)), "source": "workspace evidence", "runs": 0,
                "basis": basis}
    return {"peak_bytes": DEFAULT_PEAK[target], "source": "assumed default", "runs": 0,
            "basis": "no measurement of this project yet"}


MACHINE_PROFILES = {  # physical_basis: which expected peak must fit in available RAM
    "standard": {
        "reserve_mib": 1024, "commit_reserve_mib": 1024, "max_rising_points_per_min": None,
        "paging_pages_per_s": None, "cooldown_s": 0, "job_worker_count": None, "bee_build_threads": None,
        "binaryen_cores": None, "pause_heavy_local_tasks": False,
        "about": "Default: one build at a time, waits for physical memory, commit headroom and pressure."},
    "16gb": {
        "reserve_mib": 2048, "commit_reserve_mib": 2048, "max_rising_points_per_min": 2.0,
        "paging_pages_per_s": 1000, "paging_low_available_mib": 3072, "cooldown_s": 60, "job_worker_count": 4, "bee_build_threads": 8,
        "binaryen_cores": None, "pause_heavy_local_tasks": True,
        "about": "Optional profile for a 16 GB workstation: a 2 GiB reserve of physical memory and commit, "
                 "no start while memory use is rising or the system is paging heavily, 60 s between builds, "
                 "Unity job workers 4, Bee build threads 8 (experimental; caps how many compilers run at once), "
                 "and heavy local tasks of this server paused during the build's memory-heavy stages."},
    "16gb-balanced": {"_from": "16gb", "physical_basis": "resident", "reserve_mib": 1536,
                      "about": "Like 16gb, but RAM is checked against the build's expected resident (working-set) "
                               "peak instead of its private memory, which includes memory Windows keeps paged "
                               "out or compressed. Commit headroom is still checked against the full private "
                               "peak plus 2 GiB. Used only with a resident measurement of this project; without "
                               "one, or after a balanced build fell below its 1.5 GiB floor, it checks like 16gb."}
}


for _name, _p in list(MACHINE_PROFILES.items()):
    if "_from" in _p:
        MACHINE_PROFILES[_name] = dict(MACHINE_PROFILES[_p["_from"]], **{k: v for k, v in _p.items() if k != "_from"})


def machine_profile(name=None, reserve_mib=None):
    """A machine profile; reserve_mib (or IPAD_RELAY_BUILD_RESERVE_MIB) replaces its physical-memory and
    commit reserve, never below 512 MiB."""
    name = name or os.environ.get("IPAD_RELAY_BUILD_MACHINE_PROFILE") or "standard"
    if name not in MACHINE_PROFILES:
        raise BuildError(f"machine profile must be one of {sorted(MACHINE_PROFILES)}")
    cfg = dict(MACHINE_PROFILES[name], name=name)
    if reserve_mib is None and os.environ.get("IPAD_RELAY_BUILD_RESERVE_MIB"):
        reserve_mib = relay_config.number("IPAD_RELAY_BUILD_RESERVE_MIB", cfg["reserve_mib"], 512, 65536)
    if reserve_mib is not None:
        cfg["reserve_mib"] = cfg["commit_reserve_mib"] = max(512, int(reserve_mib))
    return cfg


def admission(builds, mem, pressure_state, estimate_bytes, profile=None, paging=None, project=None,
              allow_concurrent=False, resident=None):
    """Can a new build start now? Every check is reported, passed or not. Never stops anything.

    Physical memory: the build is expected to add `estimate_bytes` of private memory; it may start
    only if available physical memory minus that still leaves the reserve. Commit headroom alone
    is not enough: Windows can commit far more than fits in RAM, and the rest is paging."""
    cfg = profile or machine_profile("standard")
    reserve, creserve = cfg["reserve_mib"] * MiB, cfg["commit_reserve_mib"] * MiB
    checks, reasons = [], []

    def check(name, ok, value, need, why):
        checks.append({"check": name, "ok": bool(ok), "value": value, "need": need})
        if not ok:
            reasons.append(why)

    running = [b for b in builds if b.get("is_batch_build")]
    check("one build at a time", allow_concurrent or not running, len(running), 0,
          f"{len(running)} Unity batch build(s) already running; waiting for them to finish")
    if project:
        root = str(Path(project).resolve()).lower()
        open_here = [b for b in builds if b.get("interactive") and b.get("project") and
                     str(Path(b["project"]).resolve()).lower() == root]
        check("project not open in an Editor", not open_here, len(open_here), 0,
              "this project is open in a Unity Editor; Unity allows one instance per project, so close that "
              "Editor first (your choice)")
    level = (pressure_state or {}).get("level")
    check("memory pressure below HIGH", level not in ("HIGH", "CRITICAL"), level, "NORMAL or MODERATE",
          f"memory pressure {level}")
    rising = (pressure_state or {}).get("trend_points_per_min")
    if cfg.get("max_rising_points_per_min") is not None:
        check("memory use not rising fast", rising is None or rising <= cfg["max_rising_points_per_min"], rising,
              f"<= {cfg['max_rising_points_per_min']} points/min",
              f"memory load is rising {rising} points per minute")
    avail = mem.get("physical_available", 0)
    demand, basis, basis_note = estimate_bytes, "private", None
    if cfg.get("physical_basis") == "resident":
        r = resident or {}
        if not r.get("bytes") or r.get("source") == "not measured":
            basis_note = ("balanced profile not calibrated for this project (no resident measurement): RAM is "
                          "checked against the private estimate, as in 16gb")
        elif r.get("floor_breaches"):
            basis_note = (f"a previous balanced build fell below the {cfg['reserve_mib']} MiB floor: RAM is checked "
                          "against the private estimate again")
        else:
            demand, basis = r["bytes"], "resident"
        if basis == "private":
            # Restore the conservative reserve too, respecting explicit overrides.
            reserve = max(reserve, creserve)
    after = avail - demand
    label = "resident (working-set)" if basis == "resident" else "private"
    check(f"physical memory after the build's expected {label} peak", after >= reserve, round(after / MiB),
          f">= {reserve // MiB} MiB",
          f"{avail / GiB:.1f} GiB physical memory is available; the build is expected to need "
          f"{demand / GiB:.1f} GiB more ({label}), which would leave {after / GiB:.1f} GiB, less than the "
          f"{reserve / GiB:.1f} GiB reserve (free {max(0.0, (reserve - after) / GiB):.1f} GiB, your choice how)")
    headroom = mem.get("commit_headroom", 0)
    check("commit headroom", headroom >= estimate_bytes + creserve, round(headroom / MiB),
          f">= {round((estimate_bytes + creserve) / MiB)} MiB",
          f"commit headroom {headroom / GiB:.1f} GiB is below the estimated build peak "
          f"{estimate_bytes / GiB:.1f} GiB plus a {creserve / GiB:.1f} GiB reserve")
    if cfg.get("paging_pages_per_s") is not None and paging is not None:
        # Pages Input/sec also counts memory-mapped file reads (programs starting, file scans), so a high
        # rate alone is not thrashing; it counts only while physical memory is also low.
        low = avail < cfg.get("paging_low_available_mib", 3072) * MiB
        check("not paging heavily", paging <= cfg["paging_pages_per_s"] or not low, round(paging),
              f"<= {cfg['paging_pages_per_s']} pages/s while under {cfg.get('paging_low_available_mib', 3072)} MiB "
              "is available", f"the system is reading {paging:.0f} pages/s from disk while only "
              f"{avail / GiB:.1f} GiB is available")
    return {"ok": not reasons, "reasons": reasons, "checks": checks,
            "expected_additional_mib": round(demand / MiB), "projected_available_mib": round(after / MiB),
            "expected_private_mib": round(estimate_bytes / MiB),
            "expected_resident_mib": round(((resident or {}).get("bytes") or estimate_bytes) / MiB),
            "physical_basis": basis, "physical_basis_note": basis_note,
            "machine_profile": cfg.get("name", "standard")}


def admit(builds, mem, pressure_state, estimate_bytes, reserve_bytes=1 * GiB, allow_concurrent=False):
    """(ok, reasons) with the standard profile; kept for callers of version 2.1."""
    cfg = dict(MACHINE_PROFILES["standard"], reserve_mib=reserve_bytes // MiB, commit_reserve_mib=reserve_bytes // MiB)
    d = admission(builds, mem, pressure_state, estimate_bytes, cfg, allow_concurrent=allow_concurrent)
    return d["ok"], d["reasons"]


def paging_rate(winmon):
    """Pages read from disk per second (\\Memory\\Pages Input/sec), or None."""
    try:
        s, _ = winmon.pdh_sample(["pages_input"], interval=0.25)
        vals = [v for _, v in s.get("pages_input", [])]
        return vals[0] if vals else None
    except Exception:  # noqa: BLE001 - a missing counter only skips this check
        return None


# ------------------------------------------------------------------ Bee trace phases
BEE_PHASES = {
    "C_WebGL_wasm": "C++ compilation (clang)", "C_": "C++ compilation (clang)",
    "Link_WebGL_wasm": "WebAssembly link + wasm-opt", "Lib_WebGL_wasm": "static library",
    "IL2CPP_CodeGen": "IL2CPP code generation", "UnityLinker": "managed code stripping (UnityLinker)",
    "Csc": "C# compilation", "ILPostProcess": "C# IL post-processing", "7z": "compression",
    "GzipMarker": "compression",
}
HEAVY_STAGES = {"C++ compilation", "C++ compilation (clang)", "WebAssembly linking", "WebAssembly link + wasm-opt",
                "wasm-opt optimization", "IL2CPP code generation"}


def _phase_of(name):
    if name in BEE_PHASES:
        return BEE_PHASES[name]
    for prefix in ("C_", "Link_", "Lib_"):
        if name.startswith(prefix):
            return BEE_PHASES.get(prefix, name)
    return None


def bee_phases(project, since, until=None):
    """Exact timing of the build's Bee actions from Library/Bee/*.traceevents written after `since`
    (epoch seconds): per phase its start, end, wall seconds, action count and how many ran at once."""
    bee = Path(project) / "Library" / "Bee"
    until = until or time.time() + 1
    groups = {}
    for f in sorted(bee.glob("backend*.traceevents")) if bee.exists() else ():
        try:
            if f.stat().st_mtime < since - 2:  # file times can lag the clock slightly; events are filtered below
                continue
            text = f.read_text(encoding="utf-8", errors="replace").strip()
            events = json.loads("[" + text.lstrip("[").rstrip(",\n ]") + "]")
        except (OSError, ValueError):
            continue
        for e in events:
            if e.get("ph") != "X" or not e.get("ts"):
                continue
            start = e["ts"] / 1e6
            end = start + e.get("dur", 0) / 1e6
            if start < since or start > until:
                continue
            phase = _phase_of(e.get("name", ""))
            if phase:
                groups.setdefault(phase, []).append((start, end))
    out = {}
    for phase, spans in groups.items():
        edges = sorted([(a, 1) for a, _ in spans] + [(b, -1) for _, b in spans])
        cur = most = 0
        for _, d in edges:
            cur += d
            most = max(most, cur)
        s0, s1 = min(a for a, _ in spans), max(b for _, b in spans)
        out[phase] = {"start": s0, "end": s1, "wall_s": round(s1 - s0, 1), "actions": len(spans),
                      "max_parallel": most, "busy_s": round(sum(b - a for a, b in spans), 1)}
    return out


def phase_memory(phases, samples):
    """Peak build-tree private memory, lowest available memory and the largest process counts by
    role while each Bee phase ran."""
    for ph in phases.values():
        inside = [s for s in samples if ph["start"] - 0.5 <= s["t"] <= ph["end"] + 0.5]
        if not inside:
            continue
        ph["peak_tree_private_mib"] = round(max(s["tree_private"] for s in inside) / MiB)
        ph["min_available_mib"] = round(min(s["available"] for s in inside) / MiB)
        counts = {}
        for s in inside:
            for role, agg in s["by_role"].items():
                counts[role] = max(counts.get(role, 0), agg["count"])
        ph["max_processes_by_role"] = dict(sorted(counts.items(), key=lambda x: -x[1])[:5])
        pg = [s["pages_input_per_s"] for s in inside if s.get("pages_input_per_s") is not None]
        if pg:
            ph["max_pages_input_per_s"] = round(max(pg))
    return phases


def recommend_threads(profile, physical_total, reserve=2 * GiB):
    """Bee build threads that would have kept the measured C++ compilation within memory: the
    memory left after the Editor and the reserve, divided by the largest compiler process seen.
    None when the profile has no compiler processes."""
    largest = (profile or {}).get("largest_process_mib_by_role") or {}
    per_clang, editor = largest.get("clang", 0), largest.get("editor", 0)
    if not per_clang:
        return None
    budget = physical_total / MiB - editor - reserve / MiB - 1024  # 1 GiB for Bee and the system
    return {"bee_build_threads": max(1, int(budget // per_clang)), "largest_compiler_mib": per_clang,
            "editor_mib": editor, "basis": "memory left after the Editor, Bee/system (1 GiB) and the reserve, divided by "
                                           "the largest compiler process measured"}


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
        self.last_finished = None
        try:
            self.recovered = self.recover_interrupted()
        except Exception as exc:  # never block the orchestrator on recovery
            self.recovered = [{"error": f"recovery check failed: {type(exc).__name__}: {exc}"}]

    def recover_interrupted(self):
        """Builds recorded as running whose Unity process is gone were interrupted (server or PC
        stopped mid-build). For each: if keep_copy moved the previous output aside and the current
        output is incomplete, move the incomplete output to <folder>.interrupted-<time> and put the
        previous output back. A still-running Unity process is left alone. Nothing is deleted."""
        d = relay_config.home() / "unity-builds"
        if not d.is_dir():
            return []
        try:
            alive = {pid: p["name"].lower() for pid, p in self.winmon.process_table().items()}
        except Exception:
            return [{"error": "process table unavailable; interrupted builds were not checked"}]
        out = []
        for f in sorted(d.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("state") != "running":
                continue
            pid = data.get("pid")
            if pid and alive.get(pid) == "unity.exe":
                out.append({"id": data["id"], "state": "still running", "pid": pid,
                            "note": "a Unity process from an earlier server is still building; left alone"})
                continue
            entry = {"id": data["id"], "state": "interrupted"}
            kept, folder = data.get("output_kept_as"), data.get("output_folder")
            if kept and folder and Path(kept).exists():
                missing = check_output(data.get("target"), folder)
                if missing:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    try:
                        moved = None
                        if Path(folder).exists():
                            if has_files(folder):
                                moved = str(Path(folder).with_name(Path(folder).name + ".interrupted-" + stamp))
                                _move(folder, moved)
                            else:
                                _remove_empty_tree(folder)
                        _move(kept, folder)
                        entry["output_restored"] = {"restored": folder, "from": kept, "incomplete_output_kept_as": moved,
                                                    "missing": missing}
                    except OSError as exc:
                        entry["output_restore_error"] = f"previous output is still in {kept} ({exc}); nothing deleted"
                else:
                    entry["note"] = f"the output looks complete; the previous output stays in {kept}"
            data.update(state="interrupted", recovered_at=time.time(),
                        **{k: v for k, v in entry.items() if k.startswith("output_")})
            f.write_text(json.dumps(data, indent=1), encoding="utf-8")
            out.append(entry)
        return out

    def submit(self, spec, max_wait_s=3600, allow_concurrent=False, profile=None):
        build_id = time.strftime("%Y%m%d-%H%M%S") + f"-{spec['target']}"
        while build_id in self.jobs:
            build_id += "x"
        job = {"id": build_id, "spec": spec, "state": "queued", "submitted": time.time(), "reasons": [],
               "max_wait_s": max_wait_s, "allow_concurrent": allow_concurrent,
               "machine_profile": profile or machine_profile("standard")}
        with self._lock:
            self.jobs[build_id] = job
            self._queue.append(build_id)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run_queue, daemon=True, name="unity-builds")
                self._worker.start()
        return job

    def heavy_stage(self):
        """The memory-heavy stage an orchestrated build is in right now, or None."""
        for job in self.jobs.values():
            prof = job.get("profiler")
            if job["state"] == "running" and prof and prof.samples and prof.samples[-1]["stage"] in HEAVY_STAGES:
                return {"build": job["id"], "stage": prof.samples[-1]["stage"],
                        "pause_heavy_local_tasks": job["machine_profile"].get("pause_heavy_local_tasks", False)}
        return None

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

    def _wait(self, job, until):
        while time.time() < until:
            if time.time() - job["submitted"] > job["max_wait_s"]:
                return False
            time.sleep(min(self.poll_s, max(0.05, until - time.time())))
        return True

    def _prepare_output(self, job):
        out = job["spec"].get("output")
        if not out:
            return True
        folder = Path(out["folder"])
        exists = has_files(folder)
        if exists and out["policy"] == "refuse":
            job.update(state="not started", reasons=["the output folder already has files and existing_output is "
                                                      "'refuse'; nothing was overwritten"])
            return False
        if exists and out["policy"] == "keep_copy":
            kept = folder.with_name(folder.name + ".prev-" + time.strftime("%Y%m%d-%H%M%S"))
            for attempt in range(10):  # a virus scanner may hold a just-written file for a moment
                try:
                    os.replace(folder, kept)
                    break
                except PermissionError:
                    if attempt == 9:
                        job.update(state="not started", reasons=["the existing output could not be moved aside "
                                                                  "(a file in it is in use); nothing was overwritten"])
                        return False
                    time.sleep(1.0)
            job["output_kept_as"] = str(kept)
        return True

    def _restore_output(self, job):
        """After a failed build, put the output that keep_copy moved aside back in place. Whatever the
        failed build wrote is kept too, in <folder>.failed-<time>. Nothing is deleted except an empty
        folder."""
        kept = job.get("output_kept_as")
        if not kept or not Path(kept).exists():
            return
        folder = Path(job["spec"]["output"]["folder"])
        stamp = time.strftime("%Y%m%d-%H%M%S")
        failed_as = None
        for attempt in range(10):  # a virus scanner or a closing Unity may hold a file for a moment
            try:
                if folder.exists():
                    if has_files(folder):
                        failed_as = folder.with_name(folder.name + ".failed-" + stamp)
                        os.replace(folder, failed_as)
                    else:
                        _remove_empty_tree(folder)
                os.replace(kept, folder)
                job["output_restored"] = {"restored": str(folder), "from": kept,
                                          "failed_output_kept_as": str(failed_as) if failed_as else None}
                return
            except OSError as exc:
                if attempt == 9:
                    job["output_restore_error"] = (f"the previous output is still in {kept} and could not be put "
                                                   f"back ({exc}); nothing was deleted")
                    return
                time.sleep(1.0)

    def _run(self, job):
        spec, cfg = job["spec"], job["machine_profile"]
        k32, mutex = self._mutex()
        try:
            job["state"] = "waiting for the build lock"
            while k32.WaitForSingleObject(ctypes_handle(mutex), int(self.poll_s * 1000)) == 0x102:  # TIMEOUT
                if time.time() - job["submitted"] > job["max_wait_s"]:
                    job.update(state="not started", reasons=["another orchestrated build held the lock too long"])
                    return
            try:
                if cfg.get("cooldown_s") and self.last_finished:
                    job["state"] = "cooling down after the previous build"
                    if not self._wait(job, self.last_finished + cfg["cooldown_s"]):
                        job["state"] = "not started"
                        return
                est = estimate(spec["project"], spec["target"], spec.get("evidence"))
                job["estimate"] = est
                while True:
                    mem = self.winmon.memory_status()
                    state = self.pressure.update(mem) if self.pressure else None
                    paging = paging_rate(self.winmon) if cfg.get("paging_pages_per_s") is not None else None
                    decision = admission(scan(self.winmon), mem, state, est["peak_bytes"], cfg, paging,
                                         spec["project"], allow_concurrent=job["allow_concurrent"],
                                         resident=resident_of(est))
                    job["reasons"], job["admission"] = decision["reasons"], decision
                    if decision["ok"]:
                        break
                    job["state"] = "waiting for memory"
                    if time.time() - job["submitted"] > job["max_wait_s"]:
                        job["state"] = "not started"
                        return
                    time.sleep(self.poll_s)
                if not self._prepare_output(job):
                    return
                job["state"] = "running"
                job["started"] = time.time()
                Path(spec["log_file"]).parent.mkdir(parents=True, exist_ok=True)
                env = dict(os.environ, **spec.get("env", {}))
                try:
                    proc = subprocess.Popen(spec["args"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, env=env)
                except OSError as exc:
                    job.update(state="failed", reasons=[f"Unity could not be started: {exc}"],
                               finished=time.time())
                    self._restore_output(job)
                    self._save(job)
                    return
                job["pid"] = proc.pid
                self._save(job)  # a running record: lets recover_interrupted() act after a crash
                profiler = Profiler(self.winmon, proc.pid, interval=1.0, log_path=spec["log_file"])
                job["profiler"] = profiler
                profile = profiler.run()
                job["exit_code"] = proc.wait()
                job["finished"] = self.last_finished = time.time()
                job["state"] = "succeeded" if job["exit_code"] == 0 else "failed"
                try:
                    lines = Path(spec["log_file"]).read_text(encoding="utf-8", errors="replace").splitlines()
                    profile["log"] = analyze_log(lines, None)
                except OSError:
                    pass
                out = spec.get("output")
                failed_results = logged_failure((profile.get("log") or {}).get("results", []))
                if job["state"] == "succeeded" and failed_results:
                    job["state"] = "failed"  # the build method logged a failure but Unity still exited 0
                    job["reasons"] = [f"Unity exited with code 0 but the log reports: {', '.join(failed_results)}"]
                elif job["state"] == "succeeded" and out and not has_files(Path(out["folder"])):
                    job["state"] = "failed"  # Unity can exit 0 when the build method only logged an error
                    job["reasons"] = ["Unity exited with code 0 but the output folder has no files"]
                elif job["state"] == "succeeded" and out:
                    missing = check_output(spec["target"], out["folder"])
                    if missing:
                        job["state"] = "failed"
                        job["reasons"] = ["incomplete output: " + "; ".join(missing)]
                if job["state"] == "failed":
                    self._restore_output(job)
                phases = bee_phases(spec["project"], job["started"], job["finished"])
                if phases:
                    profile["bee_phases"] = {k: {kk: vv for kk, vv in v.items() if kk not in ("start", "end")}
                                             for k, v in phase_memory(phases, profiler.samples).items()}
                profile["complete"] = True
                if cfg.get("physical_basis") == "resident" and job.get("admission", {}).get("physical_basis") \
                        == "resident":
                    profile["physical_floor_breached"] = profile.get("min_available_bytes", 0) < cfg["reserve_mib"] * MiB
                job["profile"] = profile
                self._save(job)
            finally:
                k32.ReleaseMutex(ctypes_handle(mutex))
        finally:
            k32.CloseHandle(ctypes_handle(mutex))

    def _save(self, job):
        d = relay_config.home() / "unity-builds"
        d.mkdir(parents=True, exist_ok=True)
        data = {k: job[k] for k in ("id", "state", "submitted", "started", "finished", "exit_code", "estimate",
                                    "admission", "output_kept_as", "output_restored", "output_restore_error")
                 if k in job}
        data.update(pid=job.get("pid"), output_folder=(job["spec"].get("output") or {}).get("folder"),
                    project=job["spec"]["project"], target=job["spec"]["target"],
                    workspace=job["spec"].get("workspace"), env=job["spec"].get("env"),
                    machine_profile=job["machine_profile"].get("name"),
                    unity_version=job["spec"]["unity_version"], profile=job.get("profile"))
        (d / f"{job['id']}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")

    def status(self):
        out = [dict(r, recovered_on_start=True) for r in getattr(self, "recovered", []) if r]
        for job in self.jobs.values():
            row = {k: job.get(k) for k in ("id", "state", "reasons", "submitted", "started", "finished", "exit_code",
                                           "pid", "output_kept_as", "output_restored", "output_restore_error")}
            est = job.get("estimate")
            row["estimate"] = {"peak_mib": round(est["peak_bytes"] / MiB), "source": est["source"],
                               "basis": est["basis"]} if est else None
            row["target"] = job["spec"]["target"]
            row["workspace"] = job["spec"].get("workspace")
            row["machine_profile"] = job["machine_profile"].get("name")
            prof = job.get("profiler")
            if job["state"] == "running" and prof and prof.samples:
                last = prof.samples[-1]
                row["live"] = {"stage": last["stage"], "tree_private_mib": round(last["tree_private"] / MiB),
                               "load_percent": last["load_percent"], "commit_percent": last.get("commit_percent")}
            if job.get("profile"):
                row["peak_tree_private_mib"] = round(job["profile"].get("peak_tree_private_bytes", 0) / MiB)
                row["peak_stage"] = job["profile"].get("peak_tree_private_stage")
            out.append(row)
        return out


def ctypes_handle(value):
    import ctypes
    return ctypes.c_void_p(value)
