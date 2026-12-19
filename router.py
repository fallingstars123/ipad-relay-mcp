"""Automatic compute routing: describe a job once, the router chooses where and how it runs.

Paths
  local            Python in a separate process on this PC
  ipad_python      Python on the iPad over the Relay
  ipad_metal       a predefined, validated float32 Metal kernel on the iPad GPU
  local_reference  the NumPy float32 reference of that kernel on this PC
  hybrid           an explicitly splittable template on both devices at once

Rules no policy overrides
  - A hard device choice (device="pc" or "ipad") is respected; such a job never moves.
  - Arbitrary code goes to the iPad only when a conservative static check finds nothing that
    needs this PC (Windows paths, file access, processes, environment, network, threads, dynamic
    code) and every third-party package it imports passed a test on the iPad. portable=True
    declares the code portable and skips the static check (packages are still checked).
  - Hybrid needs a template with START/STOP and pure=True. The router never assumes code is pure.
  - Memory, commit and a running Unity build are checked again immediately before dispatch,
    also before a local fallback. Heavy local work waits instead of starting under pressure.
  - Only a task that never started (outcome unavailable) moves to the other device, and never a
    job declared with side effects. An ambiguous outcome is queried once and never re-run.
  - Estimates are labelled as estimates. Routing history keeps numbers only: kind, path, scale
    bucket, timings, outcome. No code, inputs, outputs or credentials.
"""
import ast
import json
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import metal_backend
import partition
import pressure as pressure_mod
import relay_config
import scheduler
from ipad_commands import new_task_id

MiB = 2**20
PATHS = ("local", "ipad_python", "ipad_metal", "local_reference", "hybrid")
DEVICE = {"local": "pc", "local_reference": "pc", "ipad_python": "ipad", "ipad_metal": "ipad", "hybrid": "pc+ipad"}
POLICIES = scheduler.POLICIES
# Measured: Relay responses of 7 MiB pass and 8 MiB are refused (HTTP 413). A margin is kept.
RELAY_MAX_RESPONSE = 6 * MiB
SHORT_S = 0.3              # a job estimated below this many local seconds stays local
DEFAULT_OUTPUT = 64 * 1024  # assumed when the caller does not say (reported as an assumption)
CONFIG_NAME = ".ipad-route.json"
HISTORY_KEEP = 2000

# Third-party import name -> capability test in capabilities.py (a real operation, not an import).
PACKAGE_TESTS = {"numpy": "numpy_linalg", "scipy": "scipy_spatial", "shapely": "shapely_basic",
                 "networkx": "networkx_routing", "sklearn": "sklearn_knn", "pyproj": "pyproj_transform",
                 "rasterio": "rasterio_rasterize", "PIL": "pillow_array", "pandas": "pandas_basic",
                 "geopandas": "geopandas_basic"}
NEEDS_THIS_PC = {"subprocess": "starts processes", "multiprocessing": "starts processes",
                 "ctypes": "calls native code", "winreg": "reads the Windows registry", "msvcrt": "Windows only",
                 "_winapi": "Windows only", "socket": "opens network connections",
                 "requests": "uses the network", "urllib": "uses the network", "http": "uses the network",
                 "threading": "uses threads (avoided in a-Shell numerical jobs)",
                 "concurrent": "uses threads or processes", "getpass": "reads the user account",
                 "tkinter": "opens windows", "sqlite3": "opens database files", "shutil": "manages files",
                 "glob": "lists files", "tempfile": "creates files"}
FILE_CALLS = {"loadtxt", "genfromtxt", "fromfile", "read_csv", "read_excel", "read_json", "read_parquet",
              "read_file", "read_text", "read_bytes", "write_text", "write_bytes", "savez", "savez_compressed",
              "savetxt", "tofile", "to_csv", "to_json", "to_parquet", "to_file", "imread", "imwrite",
              "mkdir", "makedirs", "unlink", "rmtree", "listdir", "scandir", "walk", "startfile", "system",
              "popen", "chdir", "memmap"}
OS_FILE_CALLS = {"remove", "rename", "replace", "rmdir", "open", "stat"}
DYNAMIC = {"exec", "eval", "compile", "__import__", "open", "input", "breakpoint"}
WIN_PATH = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]|^\\\\")
HELPERS = {"progress", "stage", "checkpoint_save", "checkpoint_load", "peak_memory"}
# Unity build tools whose presence means a build is running on this PC, from any client.
BUILD_TOOLS = {"bee_backend.exe": "Bee build", "il2cpp.exe": "IL2CPP conversion", "wasm-opt.exe": "wasm-opt",
               "wasm-ld.exe": "WebAssembly linking", "webglplayerbuildprogram.exe": "WebGL build program",
               "unity.ilpp.runner.exe": "IL post-processing"}
TRANSIENT = ("not reachable", "pressure", "available", "Unity build", "offline")


@dataclass
class Job:
    """What the caller knows about a job. Unknown values stay None; nothing is guessed silently."""
    kind: str = "adhoc"
    code: str | None = None               # Python run whole on one device
    template: str | None = None           # Python reading START, STOP, CHUNK; prints one JSON value last
    n_items: int | None = None
    reducer: str = "sum"
    metal_kernel: str | None = None
    metal_params: dict | None = None
    input_bytes: int = 0
    output_bytes: int | None = None
    packages: list = field(default_factory=list)   # extra packages, beyond the code's own imports
    precision: str = "any"                # any, float32, float64, exact
    peak_mib: float | None = None
    pc_seconds: float | None = None
    ipad_seconds: float | None = None
    side_effects: bool = False
    pure: bool = False                    # declared: same inputs give the same output, nothing else changes
    portable: bool | None = None          # None: static check; True: declared portable; False: PC only
    protected: bool = False
    interactive: bool = False
    device: str = "auto"                  # auto, pc, ipad
    policy: str = "balanced"
    timeout_s: float = 600.0
    validate_rel_tol: float | None = None
    validate_abs_tol: float = 0.0

    def check(self):
        if sum(x is not None for x in (self.code, self.template, self.metal_kernel)) != 1:
            raise ValueError("give exactly one of code, template (with n_items) or metal_kernel")
        if self.template is not None and not (isinstance(self.n_items, int) and self.n_items > 0):
            raise ValueError("a template needs n_items > 0")
        if self.device not in ("auto", "pc", "ipad"):
            raise ValueError("device must be auto, pc or ipad")
        if self.policy not in POLICIES:
            raise ValueError(f"policy must be one of {', '.join(POLICIES)}")
        if self.precision not in ("any", "float32", "float64", "exact"):
            raise ValueError("precision must be any, float32, float64 or exact")
        if self.reducer not in partition.REDUCERS:
            raise ValueError(f"reducer must be one of {', '.join(partition.REDUCERS)}")
        return self


# ------------------------------------------------------------------ project opt-in
def find_config(start):
    """The nearest .ipad-route.json at or above `start`, or None."""
    p = Path(start).resolve()
    for folder in [p] + list(p.parents):
        cand = folder / CONFIG_NAME
        if cand.is_file():
            return cand
    return None


def load_config(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"{path}: expected a JSON object with \"version\": 1")
    return data


def apply_config(job, config, explicit=()):
    """Fill fields the caller did not set from the project's defaults and its entry for job.kind.
    `explicit` names fields the caller set; those always win. Returns notes."""
    notes = []
    if os.environ.get("IPAD_ROUTE_DISABLE") == "1" or config.get("enabled") is False:
        job.device, job.policy = "pc", "local_only"
        return ["routing disabled for this project (enabled: false or IPAD_ROUTE_DISABLE=1): runs on this PC"]
    defaults = {k: v for k, v in config.items() if k in ("policy", "precision")}
    defaults.update((config.get("kinds") or {}).get(job.kind) or {})
    for key, value in defaults.items():
        if key in explicit or not hasattr(job, key) or key in ("code", "template", "kind"):
            continue
        setattr(job, key, value)
        notes.append(f"{key}={value!r} from the project's routing policy")
    if config.get("never_ipad") and "device" not in explicit:
        job.device = "pc"
        notes.append("the project's policy keeps work on this PC (never_ipad)")
    return notes


# ------------------------------------------------------------------ static checks
def scan_code(code):
    """Conservative check of whether code needs this PC. Returns portable, reasons, imports.
    It does not prove portability; it rejects what it can see."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return {"portable": False, "reasons": [f"code does not parse: {exc.msg} (line {exc.lineno})"], "imports": []}
    imports, reasons = set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                reasons.append("imports local modules (relative import)")
            elif node.module:
                imports.add(node.module.split(".")[0])
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and WIN_PATH.search(node.value):
            reasons.append("contains a Windows path")
        elif isinstance(node, ast.Name) and node.id == "__file__":
            reasons.append("uses __file__")
        elif isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv", "putenv") \
                and isinstance(node.value, ast.Name) and node.value.id == "os":
            reasons.append("reads environment variables")
        elif isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in DYNAMIC:
                reasons.append(f"calls {f.id}() (files, input or dynamic code)")
            elif isinstance(f, ast.Attribute):
                base = f.value.id if isinstance(f.value, ast.Name) else None
                if f.attr in FILE_CALLS or (base in ("os", "Path", "pathlib") and f.attr in OS_FILE_CALLS) \
                        or (f.attr in ("load", "save") and base in ("np", "numpy", "pickle", "json", "torch")):
                    reasons.append(f"accesses files ({f.attr})")
    for mod in sorted(imports):
        if mod in NEEDS_THIS_PC:
            reasons.append(f"imports {mod} ({NEEDS_THIS_PC[mod]})")
    return {"portable": not reasons, "reasons": sorted(set(reasons)), "imports": sorted(imports)}


def third_party(imports):
    std = getattr(sys, "stdlib_module_names", set())
    return sorted(m for m in imports if m not in std and m not in HELPERS and m != "__future__")


def scale_of(job):
    """A size for history buckets: pixels or operations for Metal, items for templates, else bytes."""
    p = job.metal_params or {}
    if job.metal_kernel == "matmul":
        return int(p.get("m", 1)) * int(p.get("k", 1)) * int(p.get("n", 1))
    if job.metal_kernel == "particles":
        return int(p.get("count", 1)) * int(p.get("steps", 1))
    if job.metal_kernel:
        return int(p.get("width", 1)) * int(p.get("height", 1))
    if job.template is not None:
        return int(job.n_items)
    return int(job.input_bytes or 0) + int(job.output_bytes or 0)


def bucket(x):
    return 0 if not x or x <= 1 else int(math.log2(x))


# ------------------------------------------------------------------ Metal estimates
EXACT_KERNELS = {"fbm", "mandelbrot", "blur", "particles"}  # bit-exact against the NumPy reference


def metal_estimate(req):
    """Rough seconds and PC memory for a kernel; replaced by history after one run (labelled)."""
    p, k = req["params"], req["kernel"]
    px = int(p.get("width", 0)) * int(p.get("height", 0))
    if k == "fbm":
        pc = px * int(p.get("octaves", 6)) * 1.5e-8
    elif k == "mandelbrot":
        pc = px * int(p.get("max_iter", 256)) * 2e-9
    elif k == "distance_field":
        pc = px * len(p.get("points") or [1]) * 3e-9
    else:
        pc = None
    values = px or int(p.get("m", 0)) * int(p.get("n", 0)) or int(p.get("count", 0)) * 3
    ipad = 0.15 + values * 4e-9 + (pc or 0.0) * 16 / max(1, int(p.get("height", 16)))  # GPU + sampled check
    return {"pc_s": pc, "ipad_s": ipad, "pc_peak_mib": 30.0 + values * 4 * 8 / MiB}


# ------------------------------------------------------------------ history
class History:
    """Routing outcomes, one JSON object per line. Numbers and labels only."""

    def __init__(self, path=None):
        self.path = Path(path) if path else relay_config.home() / "route_history.jsonl"

    def add(self, entry):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
            if len(lines) > HISTORY_KEEP * 1.25:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text("\n".join(lines[-HISTORY_KEEP:]) + "\n", encoding="utf-8")
                tmp.replace(self.path)
        except OSError:
            pass

    def entries(self, kind=None, limit=200):
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in reversed(lines):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if kind is None or e.get("kind") == kind:
                out.append(e)
                if len(out) >= limit:
                    break
        return out

    def median(self, kind, path, scale, key):
        """Median of `key` for completed runs of kind on path within one size bucket either side."""
        b = bucket(scale)
        vals = [e[key] for e in self.entries(kind) if e.get("path") == path and e.get("outcome") == "completed"
                and abs(e.get("bucket", -99) - b) <= 1 and isinstance(e.get(key), (int, float))][:20]
        return statistics.median(vals) if vals else None


# ------------------------------------------------------------------ planning
def _packages(ctx, job, scan, probe):
    """Third-party packages the job needs and whether each passed a test on each device."""
    needed = sorted(set(third_party(scan["imports"] if scan else [])) | set(job.packages or []))
    status = {"pc": {}, "ipad": {}}
    for dev in ("pc", "ipad"):
        for pkg in needed:
            status[dev][pkg] = ctx.package_ok(dev, pkg, probe=probe)
    return needed, status


def plan(job, ctx, *, probe=True, notes=()):
    """Decide without running anything. Returns the routing report (route None when blocked)."""
    job.check()
    started = time.perf_counter()
    policy = {"pc": "local_only", "ipad": "ipad_only"}.get(job.device, job.policy)
    excluded = {}          # path -> [reasons]
    warnings, assumptions = [], []
    scale = scale_of(job)
    pressure_state = ctx.pressure()
    build = ctx.build_activity()
    ipad_up, ipad_snap = ctx.ipad_state()
    algos = []
    checks = {}

    # Python (code, or a template run whole on one device)
    if job.code is not None or job.template is not None:
        code = job.code if job.code is not None else partition.chunk_code(job.template, 0, job.n_items, 0)
        scan = scan_code(code)
        checks["static_check"] = {k: scan[k] for k in ("portable", "reasons")}
        needed, pkg = _packages(ctx, job, scan, probe)
        checks["packages"] = {"needed": needed, "pc": pkg["pc"], "ipad": pkg["ipad"]}
        devices = ["pc", "ipad"]
        if job.portable is False:
            excluded["ipad_python"] = ["declared PC-only (portable=False)"]
        elif job.portable is None and not scan["portable"]:
            excluded["ipad_python"] = [f"needs this PC: {r}" for r in scan["reasons"]]
        if job.side_effects and job.device != "ipad":
            excluded.setdefault("ipad_python", []).append(
                "declared side effects: the router does not move such work off this PC unless device='ipad'")
        out_bytes = job.output_bytes
        if out_bytes is None:
            out_bytes = DEFAULT_OUTPUT
            assumptions.append(f"output size not given; assumed {DEFAULT_OUTPUT // 1024} KiB")
        if out_bytes > RELAY_MAX_RESPONSE:
            excluded.setdefault("ipad_python", []).append(
                f"expected output {out_bytes / MiB:.1f} MiB exceeds the Relay response limit "
                f"({RELAY_MAX_RESPONSE // MiB} MiB); save results to a file on the iPad and download it")
        for dev, path in (("pc", "local"), ("ipad", "ipad_python")):
            missing = [p for p, ok in pkg[dev].items() if ok is not True]
            if missing:
                excluded.setdefault(path, []).append(
                    f"package{'s' if len(missing) > 1 else ''} {', '.join(missing)} "
                    f"{'not tested' if any(pkg[dev][m] is None for m in missing) else 'failed a test'} on {dev}")
        if job.precision == "exact":
            warnings.append("exact results across devices are not guaranteed for transcendental functions; "
                            "compare digests when it matters")
        devices = [d for d, p in (("pc", "local"), ("ipad", "ipad_python")) if p not in excluded]
        if devices:
            seconds = {k: v for k, v in (("pc", job.pc_seconds), ("ipad", job.ipad_seconds)) if v is not None}
            peak = job.peak_mib
            if peak is None:
                peak = ctx.history.median(job.kind, "local", scale, "pc_peak_mib")
                if peak is not None:
                    assumptions.append(f"peak memory {peak:.0f} MiB from routing history")
            algos.append(scheduler.Algorithm("python", devices=tuple(devices),
                                             seconds=seconds, peak_mib={"pc": peak, "ipad": peak} if peak else {},
                                             source="caller estimate" if seconds else "unknown"))
        out_for_cost = out_bytes
    # Metal kernel
    metal_req = None
    if job.metal_kernel is not None:
        prec = "float32" if job.precision in ("any", "float32", "exact") else job.precision
        try:
            metal_req = metal_backend.validate(job.metal_kernel, job.metal_params or {}, precision=prec)
        except metal_backend.MetalRequestError as exc:
            excluded["ipad_metal"] = [str(exc)]
            excluded["local_reference"] = ["no float64 reference path for Metal kernels; write it as Python code"] \
                if prec != "float32" else [str(exc)]
        if metal_req is not None:
            est = metal_estimate(metal_req)
            devices = ["ipad"]
            if job.precision == "exact" and job.metal_kernel not in EXACT_KERNELS:
                excluded["ipad_metal"] = [f"{job.metal_kernel} is validated to a tolerance, not bit-exact"]
                devices = []
            if job.metal_kernel in metal_backend.CPU_FALLBACK:
                devices.append("pc")
            else:
                excluded["local_reference"] = [f"no PC reference runner for {job.metal_kernel}"]
            if devices:
                algos.append(scheduler.Algorithm(
                    "metal", devices=tuple(devices),
                    seconds={k: v for k, v in (("pc", job.pc_seconds or est["pc_s"]),
                                               ("ipad", job.ipad_seconds or est["ipad_s"])) if v is not None},
                    peak_mib={"pc": job.peak_mib or est["pc_peak_mib"], "ipad": job.peak_mib or est["pc_peak_mib"]},
                    source="caller estimate" if job.pc_seconds or job.ipad_seconds else "rough estimate"))
            out_for_cost = 4096  # summary statistics and validation, not the array
            checks["metal"] = {"kernel": job.metal_kernel, "precision": "float32",
                               "validation": "bit-exact" if job.metal_kernel in EXACT_KERNELS else "tolerance"}
    # Unity build in progress: heavy local work waits, portable work prefers the iPad
    heavy_mib = (pressure_state.get("thresholds") or {}).get("heavy_task_mib", pressure_mod.DEFAULTS["heavy_task_mib"])
    if build:
        checks["unity_build"] = build
        for a in algos:
            pk = a.peak_mib.get("pc")
            if "pc" in a.devices and pk is not None and pk >= heavy_mib:
                a.devices = tuple(d for d in a.devices if d != "pc")
                path = "local" if a.name == "python" else "local_reference"
                excluded.setdefault(path, []).append(
                    f"Unity build running ({build.get('stage') or 'detected'}): heavy local work "
                    f"(about {pk:.0f} MiB) waits until it ends")
        if policy == "balanced":
            policy = "memory_first"
            warnings.append("Unity build running: balanced applied as memory_first")
    algos = [a for a in algos if a.devices]

    history = {}
    for a in algos:
        for dev in a.devices:
            path = _path(a.name, dev)
            h = ctx.history.median(job.kind, path, scale, "compute_s")
            if h is not None:
                history[(job.kind, a.name, dev)] = h
    env = scheduler.Env(pc=ctx.pc_snapshot(), ipad=ipad_snap or {}, ipad_reachable=bool(ipad_up),
                        capabilities={}, session=ctx.session, history=history, pressure=pressure_state)
    report = {"job": {"kind": job.kind, "policy": job.policy, "device": job.device, "scale": scale,
                      "bucket": bucket(scale)},
              "policy_applied": policy, "route": None, "device": None, "excluded": excluded, "checks": checks,
              "warnings": warnings + list(notes), "assumptions": assumptions}
    if ctx.simulated:
        report["simulated"] = dict(ctx.simulated)
    if not algos:
        report.update(state="blocked", reasons=[r for rs in excluded.values() for r in rs])
        report["waiting_for"] = _waiting_paths(excluded, [], policy)
        report["transient"] = bool(report["waiting_for"])
        report["plan_s"] = round(time.perf_counter() - started, 3)
        return report
    profile = scheduler.TaskProfile(kind=job.kind, algorithms=algos, input_bytes=int(job.input_bytes or 0),
                                    output_bytes=int(out_for_cost), chunkable=job.template is not None and job.pure,
                                    side_effects=job.side_effects, protected=job.protected)
    sched_policy = "balanced" if policy == "hybrid" else policy
    d = scheduler.decide(profile, env, sched_policy)
    report["candidates"] = [_compact(c) for c in d.get("candidates", [])]
    report["warnings"] += d.get("warnings", [])
    if d["mode"] == "blocked":
        report.update(state="blocked", reasons=d["reasons"] + [r for rs in excluded.values() for r in rs])
        report["waiting_for"] = _waiting_paths(excluded, d.get("candidates", []), policy)
        report["transient"] = bool(report["waiting_for"])
        report["plan_s"] = round(time.perf_counter() - started, 3)
        return report
    route = _path(d["algorithm"], d["device"])
    reasons = list(d.get("reasons") or [])
    # Short or interactive work stays local when the PC can run it
    local = next((c for c in d["candidates"] if c["device"] == "pc" and c["feasible"]), None)
    if route not in ("local", "local_reference") and local and job.device == "auto" and (
            policy in ("balanced", "performance_first")) and (
            job.interactive or (local["compute_s"] is not None and local["compute_s"] <= SHORT_S
                                and pressure_state.get("level", "NORMAL") in ("NORMAL", "MODERATE"))):
        route = _path(local["algorithm"], "pc")
        reasons = ["short or interactive work stays on this PC"] + reasons[:1]
        d["estimate"] = {k: local[k] for k in ("time_s", "pc_mib", "pc_cpu_s", "compute_source")}
    report.update(state="planned", route=route, device=DEVICE[route], reasons=reasons,
                  estimate=dict(d.get("estimate") or {}, label="estimate"))
    if d.get("savings_vs_best_local") and route.startswith("ipad"):
        report["estimate"]["savings_vs_best_local"] = d["savings_vs_best_local"]
    # Hybrid: only an explicit, pure template with both devices available
    hyb = _consider_hybrid(job, policy, d, report)
    if hyb:
        report.update(hyb)
    report["fallback"] = _fallback_path(job, report, d)
    report["plan_s"] = round(time.perf_counter() - started, 3)
    if metal_req is not None:
        report["_metal_req"] = metal_req
    return report


def _path(algorithm, device):
    if algorithm == "metal":
        return "ipad_metal" if device == "ipad" else "local_reference"
    return "ipad_python" if device == "ipad" else "local"


def _compact(c):
    return {"path": _path(c["algorithm"], c["device"]), "feasible": c["feasible"],
            "time_s": None if c["time_s"] is None else round(c["time_s"], 3), "pc_mib": round(c["pc_mib"], 1),
            "source": c["compute_source"], "blocked_by": c["blocked_by"]}


NEUTRAL = ("ipad_only: no local fallback", "has no pc implementation", "has no ipad implementation")


def _transient(reasons):
    """True when every reason that blocks the job can clear by itself (memory, a build, the iPad).
    Reasons that only restate an exclusion listed elsewhere are ignored."""
    real = [r for r in reasons if not any(n in r for n in NEUTRAL)]
    return bool(real) and all(any(t in r for t in TRANSIENT) for r in real)


def _waiting_paths(excluded, candidates, policy):
    """Paths held only by reasons that clear by themselves, so waiting can help. A path excluded for
    good (not portable, float64 on Metal) or forbidden by the applied policy does not count."""
    allowed = {"ipad_only": ("ipad",), "local_only": ("pc",)}.get(policy, ("pc", "ipad"))
    per_path = {p: list(r) for p, r in excluded.items()}
    for c in candidates:
        per_path.setdefault(_path(c["algorithm"], c["device"]), []).extend(c["blocked_by"])
    return [p for p, reasons in per_path.items() if DEVICE[p] in allowed and _transient(reasons)]


def _consider_hybrid(job, policy, d, report):
    if job.template is None:
        if policy == "hybrid":
            report["warnings"].append("hybrid needs a template with n_items; used the balanced choice")
        return None
    feasible = {c["device"]: c for c in d["candidates"] if c["feasible"] and c["algorithm"] == "python"}
    if not job.pure or job.side_effects:
        if policy == "hybrid":
            report["warnings"].append("hybrid needs pure=True and no side effects; used the balanced choice")
        return None
    if job.device != "auto" or set(feasible) != {"pc", "ipad"}:
        if policy == "hybrid":
            report["warnings"].append("hybrid needs both devices available; used the single-device choice")
        return None
    pc, ip = feasible["pc"], feasible["ipad"]
    if pc["compute_s"] and ip["compute_s"]:
        rate_pc, rate_ip = 1 / pc["compute_s"], 1 / ip["compute_s"]
        share = rate_ip / (rate_pc + rate_ip)
        est = max(pc["compute_s"] * (1 - share), ip["compute_s"] * share + ip["overhead_s"])
    else:
        share, est = 0.5, None
    if policy != "hybrid":
        best = min(c["time_s"] for c in (pc, ip) if c["time_s"] is not None) if (pc["time_s"] or ip["time_s"]) else None
        if est is None or best is None or est > 0.75 * best:
            return None  # automatic hybrid only when timings predict a clear gain
    return {"route": "hybrid", "device": "pc+ipad", "ipad_share": round(share, 3),
            "reasons": [f"split by speed: iPad {share:.0%}, PC {1 - share:.0%}" if est else
                        "split 50/50: no timings yet"],
            "estimate": {"time_s": None if est is None else round(est, 3), "label": "estimate"}}


def _fallback_path(job, report, d):
    """Where an undelivered iPad job may run instead, or None. The applied policy decides: it is
    ipad_only for device='ipad' and for policy='ipad_only' with device='auto' alike."""
    if not report["route"] or not report["route"].startswith("ipad") or job.side_effects or \
            report["policy_applied"] == "ipad_only":
        return None
    local = [c for c in d["candidates"] if c["device"] == "pc" and c["feasible"]]
    return _path(local[0]["algorithm"], "pc") if local else None


# ------------------------------------------------------------------ running
def preflight(route, job, report, ctx):
    """Recheck immediately before dispatch. Returns None to go ahead, or the reasons to wait."""
    reasons = []
    if DEVICE[route] in ("pc", "pc+ipad"):
        state, sample = ctx.pressure(), ctx.memory_sample()
        cand = next((c for c in report.get("candidates", []) if c["path"] in ("local", "local_reference")), None)
        peak = job.peak_mib if job.peak_mib is not None else (cand["pc_mib"] if cand else None)
        if sample:
            adm = pressure_mod.admission(state, sample, task_peak_mib=peak, cfg=ctx.pressure_cfg())
            if adm["decision"] == "defer":
                reasons += adm["reasons"]
        build = ctx.build_activity()
        heavy = (state.get("thresholds") or {}).get("heavy_task_mib", pressure_mod.DEFAULTS["heavy_task_mib"])
        if build and peak is not None and peak >= heavy:
            reasons.append(f"Unity build running ({build.get('stage') or 'detected'}): heavy local work waits")
    if DEVICE[route] in ("ipad", "pc+ipad") and not ctx.ipad_state(refresh=True)[0]:
        reasons.append("iPad not reachable (a-Shell closed, asleep or offline)")
    return reasons or None


def run(job, ctx, *, wait_s=0.0, poll_s=5.0, queue_on_defer=False, probe=True, notes=()):
    """Plan, recheck, dispatch, validate and record. Never re-runs an ambiguous task."""
    t0 = time.perf_counter()
    waited = 0.0
    report = plan(job, ctx, probe=probe, notes=notes)
    deadline = time.monotonic() + max(0.0, float(wait_s))
    while True:
        if report["route"] is not None:
            wait_reasons = preflight(report["route"], job, report, ctx)
            if wait_reasons and report.get("fallback") and all("iPad" in r for r in wait_reasons):
                fb = report["fallback"]
                fb_wait = preflight(fb, job, report, ctx)
                if fb_wait is None:
                    report["fallback_used"] = {"from": report["route"], "to": fb, "why": wait_reasons}
                    report["route"], report["device"] = fb, DEVICE[fb]
                    wait_reasons = None
                else:
                    wait_reasons = wait_reasons + fb_wait
            if wait_reasons is None:
                break
            report["preflight"] = wait_reasons
            transient = True
        else:
            wait_reasons, transient = report["reasons"], report.get("transient", False)
        if not transient or time.monotonic() + poll_s > deadline:
            return _deferred(job, ctx, report, wait_reasons, transient, waited, queue_on_defer, t0)
        time.sleep(poll_s)
        waited += poll_s
        report = plan(job, ctx, probe=probe, notes=notes)
    report["waited_s"] = round(waited, 1)
    dispatched = time.perf_counter()
    result = _dispatch(report["route"], job, report, ctx)
    # An undelivered iPad task (never started) may run on the PC, after a fresh memory check
    if result["outcome"] == "unavailable" and report.get("fallback") and report["route"].startswith("ipad"):
        fb = report["fallback"]
        fb_wait = preflight(fb, job, report, ctx)
        if fb_wait is None:
            ipad_tid = result.get("task_id")
            report["fallback_used"] = {"from": report["route"], "to": fb, "why": ["iPad unreachable at dispatch"]}
            report["route"], report["device"] = fb, DEVICE[fb]
            result = _dispatch(fb, job, report, ctx)
            if result["outcome"] == "completed" and ipad_tid:
                report["superseded"] = ipad_tid if ctx.supersede(ipad_tid, result.get("task_id")) else None
        else:
            report["fallback_refused"] = fb_wait
    if result["outcome"] in ("unknown", "interrupted") and result.get("task_id") and report["route"] == "ipad_python":
        checked = ctx.reconcile(result["task_id"])  # query first; never send it again
        result["queried"] = checked.get("state")
        if checked.get("state") == "done":
            result.update(outcome="completed" if checked.get("status") == 0 else "failed",
                          stdout=checked.get("stdout"), stderr=checked.get("stderr"), recovered=True)
        else:
            result["note"] = ("The outcome is uncertain: the task may still run or have run on the iPad. It was "
                              f"not re-sent. Check it later with ipad_result('{result['task_id']}').")
    report.update(state=result["outcome"], result=result)
    device = DEVICE[report["route"]]
    if report["route"] == "hybrid" and result.get("ran_on"):
        device = "+".join(result["ran_on"])  # where the chunks really ran (after any fallback)
    report["actual"] = {"path": report["route"], "device": device,
                        "dispatch_s": round(time.perf_counter() - dispatched, 3),
                        "total_s": round(time.perf_counter() - t0, 3), "waited_s": round(waited, 1),
                        "compute_s": result.get("compute_s"), "pc_peak_mib": result.get("pc_peak_mib")}
    _remember(job, ctx, report)
    report.pop("_metal_req", None)
    return report


def _queue_target(report):
    """The device a waiting job is queued for; never one the applied policy forbids."""
    if report["policy_applied"] in ("ipad_only", "local_only"):
        return "ipad" if report["policy_applied"] == "ipad_only" else "local"
    if report.get("route"):
        return "ipad" if report["route"] == "ipad_python" else "local"
    return "ipad" if report.get("waiting_for") == ["ipad_python"] else "local"


def _deferred(job, ctx, report, reasons, transient, waited, queue_on_defer, t0):
    report.pop("_metal_req", None)
    report.update(state="deferred" if transient else "blocked", reasons=reasons, waited_s=round(waited, 1))
    if transient and queue_on_defer and (job.code is not None or job.template is not None):
        code = job.code if job.code is not None else partition.chunk_code(job.template, 0, job.n_items, 0)
        target = _queue_target(report)
        task, created = ctx.submit(code, target=target, kind=job.kind, peak_mib=job.peak_mib)
        report.update(state="queued", queued={"task_id": task["id"], "target": target, "created": created,
                                              "note": "held in the shared queue until it is safe; follow it with "
                                                      "ipad_progress"})
    elif transient:
        report["note"] = "Not run. Nothing was sent; run it again later or allow waiting."
    report["actual"] = {"path": None, "total_s": round(time.perf_counter() - t0, 3)}
    _remember(job, ctx, report)
    return report


def _dispatch(route, job, report, ctx):
    timeout = float(job.timeout_s)
    if route in ("local", "ipad_python"):
        code = job.code if job.code is not None else partition.chunk_code(job.template, 0, job.n_items, 0)
        out = (ctx.run_local if route == "local" else ctx.run_ipad)(code, job.kind, timeout)
        return _from_outcome(out, route)
    if route == "hybrid":
        out = ctx.run_hybrid(job, report.get("ipad_share", 0.5))
        val = out.get("validation")
        ran = sorted({c.get("device") for c in out.get("chunks", []) if c.get("outcome") == "completed"})
        return {"ran_on": ran, "outcome": "completed" if out.get("state") == "completed" and (not val or val.get("ok")) else
                "failed", "task_id": out.get("job_id"), "value": out.get("result"), "digest": out.get("digest"),
                "validation": val, "chunks": len(out.get("chunks", [])), "fallback_to_pc": out.get("fallback_to_pc"),
                "superseded": out.get("superseded"), "failed": out.get("failed"), "compute_s": out.get("wall_s"),
                "busy_s": out.get("busy_s")}
    req = report["_metal_req"]
    if route == "ipad_metal":
        outcome, res = ctx.run_metal(req, timeout)
        if res is None or res.get("error"):
            r = _from_outcome(outcome, route)
            if r["outcome"] == "completed":
                r["outcome"] = "failed"
            r["error"] = (res or {}).get("error") or r.get("error")
            return r
        val = res.get("validation") or {}
        return {"outcome": "completed" if val.get("ok") else "failed", "task_id": outcome["task_id"],
                "value": res.get("result"), "validation": val, "compute_s": res.get("dispatch_wall_s"),
                "gpu_kernel_s": res.get("gpu_kernel_s"), "device_name": res.get("device")}
    out = ctx.run_local(metal_backend.local_code(req), job.kind, timeout)  # local_reference
    r = _from_outcome(out, route)
    parsed = metal_backend.parse(out.get("stdout")) if r["outcome"] == "completed" else None
    if isinstance(parsed, dict):
        r["value"] = parsed.get("result")
        r["validation"] = {"mode": "is the reference", "ok": True}
    return r


def _from_outcome(out, route):
    m = out.get("metrics") or {}
    r = {"outcome": out.get("outcome"), "task_id": out.get("task_id"), "status": out.get("status"),
         "stdout": out.get("stdout"), "stderr": out.get("stderr"), "error": out.get("error"),
         "compute_s": m.get("elapsed_s"), "wall_s": m.get("wall_s")}
    if route in ("local", "local_reference") and m.get("peak_bytes"):
        r["pc_peak_mib"] = round(m["peak_bytes"] / MiB, 1)
        if m.get("peak_private_bytes"):
            r["pc_peak_private_mib"] = round(m["peak_private_bytes"] / MiB, 1)
    return {k: v for k, v in r.items() if v is not None}


def _remember(job, ctx, report):
    a = report.get("actual") or {}
    entry = {"at": round(time.time(), 1), "kind": job.kind, "policy": job.policy, "device_choice": job.device,
             "scale": report["job"]["scale"], "bucket": report["job"]["bucket"],
             "predicted": (report.get("fallback_used") or {}).get("from") or report.get("route"),
             "path": a.get("path"), "outcome": report.get("state"),
             "est_s": (report.get("estimate") or {}).get("time_s"), "total_s": a.get("total_s"),
             "dispatch_s": a.get("dispatch_s"), "compute_s": a.get("compute_s"), "pc_peak_mib": a.get("pc_peak_mib"),
             "waited_s": a.get("waited_s"), "fallback": bool(report.get("fallback_used")),
             "validated": ((report.get("result") or {}).get("validation") or {}).get("ok"),
             "simulated": bool(report.get("simulated"))}
    if entry["simulated"]:
        entry["outcome"] = "simulated-" + str(entry["outcome"])  # never used for estimates
    try:
        ctx.history.add({k: v for k, v in entry.items() if v is not None})
    except OSError:
        pass


# ------------------------------------------------------------------ live context
class LiveContext:
    """The router's view of this PC and the iPad. The MCP server passes its shared objects; the
    CLI builds its own. `simulate` overrides observations for boundary tests and is reported."""

    def __init__(self, *, transport=None, store=None, pressure_fn=None, build_fn=None, metal=None,
                 run_local_fn=None, run_ipad_fn=None, submit_fn=None, history=None, simulate=None,
                 session="warm", ipad_cache_s=60.0):
        self._transport = transport          # object or zero-argument callable; None: iPad not configured
        self._store = store
        self._pressure_fn = pressure_fn
        self._build_fn = build_fn
        self._metal = metal
        self._run_local_fn, self._run_ipad_fn, self._submit_fn = run_local_fn, run_ipad_fn, submit_fn
        self.history = history or History()
        self.simulated = dict(simulate or {})
        self.session = session
        self._ipad = {"at": 0.0, "up": None, "snap": None}
        self._ipad_cache_s = ipad_cache_s
        self._tracker = None
        self._pkg_path = relay_config.home() / "route_packages.json"

    # observations
    @property
    def transport(self):
        t = self._transport
        if callable(t) and not hasattr(t, "run"):
            t = self._transport = t()
        return t

    @property
    def store(self):
        if self._store is None:
            from task_store import TaskStore
            self._store = TaskStore()
        return self._store

    def pc_snapshot(self):
        import resources
        return resources.pc_snapshot(top=0, gpu=False)

    def memory_sample(self):
        if os.name != "nt":
            return {}
        import winmon
        return winmon.memory_status()

    def pressure_cfg(self):
        return self._tracker.cfg if self._tracker else pressure_mod.load_config()

    def pressure(self):
        if self._pressure_fn:
            state = dict(self._pressure_fn() or {})
        elif os.name == "nt":
            if self._tracker is None:
                self._tracker = pressure_mod.Tracker()
            self._tracker.update(self.memory_sample())
            state = dict(self._tracker.state())
        else:
            state = {}
        if self.simulated.get("pressure"):
            state["level"] = self.simulated["pressure"]
        return state

    def build_activity(self):
        if self.simulated.get("build"):
            return {"stage": self.simulated["build"], "source": "simulated"}
        found = self._build_fn() if self._build_fn else None
        if found:
            return dict(found, source="orchestrator")
        if os.name != "nt":
            return None
        try:
            import winmon
            names = {p["name"].lower() for p in winmon.process_table().values()}
        except Exception:
            return None
        tools = sorted(BUILD_TOOLS[n] for n in names if n in BUILD_TOOLS)
        return {"stage": ", ".join(tools), "source": "process scan"} if tools else None

    def ipad_state(self, refresh=False):
        if self.simulated.get("ipad_offline"):
            return False, None
        t = self._transport
        if t is None:
            return False, None
        now = time.time()
        if refresh or self._ipad["up"] is None or now - self._ipad["at"] > self._ipad_cache_s:
            import relay_client
            import resources
            try:
                if self._ipad["snap"] is None or now - self._ipad["at"] > 300:
                    snap = resources.ipad_snapshot(self.transport, latency_samples=1)
                    self._ipad.update(snap=snap)
                else:
                    self.transport.run("pwd", 10)
                self._ipad.update(up=True, at=now)
            except (relay_client.RelayUnavailable, relay_client.RelayOutcomeUnknown, OSError, RuntimeError):
                self._ipad.update(up=False, at=now)
            except Exception:
                self._ipad.update(up=False, at=now)
        return bool(self._ipad["up"]), self._ipad["snap"]

    def package_ok(self, device, package, probe=True):
        """True/False from a capability test (a real operation) or an isolated import probe."""
        import capabilities as caps
        test = PACKAGE_TESTS.get(package)
        if test:
            entry = caps.Registry().entry(device)
            if entry and test in entry["results"]:
                return bool(entry["results"][test].get("ok"))
        cache = self._pkg_cache()
        hit = cache.get(device, {}).get(package)
        if hit and time.time() - hit.get("at", 0) < 7 * 86400:
            return hit["ok"]
        if not probe or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", package):
            return None
        if device == "ipad" and not self.ipad_state()[0]:
            return None
        code = (f"import importlib, json\nm = importlib.import_module({package!r})\n"
                "print(json.dumps({'ok': True, 'version': str(getattr(m, '__version__', ''))}))")
        out = (self._probe_local if device == "pc" else self._probe_ipad)(code)
        if out.get("outcome") not in ("completed", "failed"):
            return None  # not delivered or uncertain: unknown, not False
        ok = out.get("outcome") == "completed" and '"ok": true' in (out.get("stdout") or "")
        cache.setdefault(device, {})[package] = {"ok": ok, "at": time.time(), "method": "import in isolation"}
        self._save_pkg_cache(cache)
        return ok

    def _pkg_cache(self):
        try:
            return json.loads(self._pkg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_pkg_cache(self, data):
        self._pkg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._pkg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(self._pkg_path)

    def _probe_local(self, code):
        import executor
        return executor.run_local(code, "probe-" + new_task_id(), timeout=60)

    def _probe_ipad(self, code):
        import executor
        return executor.run_ipad(self.transport, code, "probe-" + new_task_id(), timeout=60)

    # actions
    def run_local(self, code, kind, timeout):
        if self._run_local_fn:
            return self._run_local_fn(code, None, kind, True, timeout)
        import executor
        out = executor.run_local(code, new_task_id(), measure=True, timeout=timeout)
        self._record(out, kind, "local", code, True)
        return out

    def run_ipad(self, code, kind, timeout):
        timeout = min(float(timeout), 600.0)  # the iPad side never waits longer than 600 s
        if self._run_ipad_fn:
            out = self._run_ipad_fn(code, None, kind, False, timeout)
        else:
            import executor
            out = executor.run_ipad(self.transport, code, new_task_id(), timeout=timeout,
                                    fetch_metrics=True)
            self._record(out, kind, "ipad", code, False)
        if out.get("outcome") == "unavailable":
            self._ipad.update(up=False, at=time.time())
        return out

    def run_metal(self, req, timeout):
        if self._metal is None:
            self._metal = metal_backend.Backend()
        name, _ = self._metal.ensure(self.transport)
        out = self.run_ipad(metal_backend.task_code(name, "run", req), f"metal-{req['kernel']}", min(timeout, 300))
        res = metal_backend.parse(out.get("stdout")) if out.get("outcome") == "completed" else None
        if res and res.get("missing_module"):  # workspace cleaned since: upload once more
            self._metal.forget()
            name, _ = self._metal.ensure(self.transport)
            out = self.run_ipad(metal_backend.task_code(name, "run", req), "metal-retry", min(timeout, 300))
            res = metal_backend.parse(out.get("stdout")) if out.get("outcome") == "completed" else None
        return out, res

    def run_hybrid(self, job, share):
        import jobs
        n = int(job.n_items)
        chunks = partition.plan_chunks(n, chunk_size=max(1, math.ceil(n / 8)))
        devices = partition.assign(chunks, float(share))
        runner = jobs.JobRunner(self.store, self.transport if "ipad" in devices else None, local_workers=2)
        validate = {"rel_tol": job.validate_rel_tol, "abs_tol": job.validate_abs_tol} \
            if job.validate_rel_tol is not None else None
        return runner.run("job-" + new_task_id(), job.template, chunks, devices, reducer=job.reducer,
                          kind=job.kind + "-chunk", pure=True, validate=validate)

    def reconcile(self, task_id):
        import executor
        try:
            return executor.reconcile(self.transport, task_id)
        except Exception as exc:
            return {"state": "unknown", "error": type(exc).__name__}

    def submit(self, code, target, kind, peak_mib=None):
        if self._submit_fn:
            return self._submit_fn(code, target=target, kind=kind, peak_mib=peak_mib)
        return self.store.submit(code, target=target, kind=kind, peak_mib=peak_mib)

    def supersede(self, task_id, by):
        try:
            return self.store.supersede(task_id, by, note="produced on the PC after the iPad was unreachable")
        except Exception:
            return None

    def _record(self, outcome, kind, target, code, measure):
        import jobs
        fields = {k: outcome.get(k) for k in ("status", "stdout", "stderr", "metrics", "error")}
        try:
            self.store.record(code, target=target, kind=kind, task_id=outcome["task_id"], measure=measure,
                              state=jobs.store_state(outcome), **fields)
        except ValueError:
            pass
