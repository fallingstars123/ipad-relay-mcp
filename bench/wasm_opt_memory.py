"""Measure wasm-opt's peak memory and time for different BINARYEN_CORES, outside Unity.

  python bench/wasm_opt_memory.py --wasm-opt <Editor>/Data/PlaybackEngines/WebGLSupport/BuildTools/
         Emscripten/binaryen/bin/wasm-opt.exe --wasm <project>/Library/Bee/artifacts/WebGL/build/<config>/build.wasm
         [--cores 0 8 4 2] [--cap-mib 6144] [--out result.json]

Each run optimizes a COPY of the module with -O2 (what Unity's 'Shorter Build Time' links with)
inside a Windows job object whose memory is capped at --cap-mib, so a run that would need more is
stopped instead of exhausting the machine; the job's exact peak commit is reported. A run starts
only when available physical memory is at least the cap plus a 2 GiB reserve. Output files are
written to a temporary folder and deleted; the project is never touched.

The input is the module Unity already optimized, which is smaller than what wasm-opt receives
during the link, so absolute peaks here understate the build's; the comparison between core
counts is what this measures. cores 0 means wasm-opt's default (all logical processors).
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import winmon  # noqa: E402

MiB = 2**20


class _IO(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]


class _BASIC(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]


class _EXT(ctypes.Structure):
    _fields_ = [("Basic", _BASIC), ("Io", _IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


def run_capped(cmd, cap_mib, env):
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.OpenProcess.restype = wt.HANDLE
    job = k32.CreateJobObjectW(None, None)
    info = _EXT()
    info.Basic.LimitFlags = 0x200 | 0x2000  # JOB_OBJECT_LIMIT_JOB_MEMORY | KILL_ON_JOB_CLOSE
    info.JobMemoryLimit = cap_mib * MiB
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
    t = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env,
                            creationflags=0x4)  # CREATE_SUSPENDED: in the job before it allocates anything
    handle = k32.OpenProcess(0x1F0FFF, False, proc.pid)
    try:
        if not k32.AssignProcessToJobObject(job, handle):
            proc.kill()
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")
        ctypes.WinDLL("ntdll").NtResumeProcess(handle)
        err = proc.communicate()[1]
        seconds = time.perf_counter() - t
        q = _EXT()
        k32.QueryInformationJobObject(job, 9, ctypes.byref(q), ctypes.sizeof(q), None)
        return {"exit_code": proc.returncode, "seconds": round(seconds, 2), "peak_commit_mib": q.PeakJobMemoryUsed // MiB,
                "stopped_by_cap": proc.returncode != 0 and q.PeakJobMemoryUsed >= (cap_mib - 64) * MiB,
                "stderr_tail": err.decode(errors="replace")[-300:]}
    finally:
        k32.CloseHandle(handle)
        k32.CloseHandle(job)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--wasm-opt", required=True)
    ap.add_argument("--wasm", required=True)
    ap.add_argument("--cores", type=int, nargs="+", default=[0, 8, 4, 2])
    ap.add_argument("--cap-mib", type=int, default=6144)
    ap.add_argument("--reserve-mib", type=int, default=2048)
    ap.add_argument("--out")
    args = ap.parse_args()
    exe, src = Path(args.wasm_opt), Path(args.wasm)
    if exe.name.lower() != "wasm-opt.exe" or not exe.is_file() or not src.is_file():
        sys.exit("give the installed wasm-opt.exe and an existing .wasm file")
    version = subprocess.run([str(exe), "--version"], capture_output=True, text=True).stdout.strip()
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "input.wasm"
        shutil.copyfile(src, copy)
        for cores in args.cores:
            avail = winmon.memory_status()["physical_available"] // MiB
            if avail < args.cap_mib + args.reserve_mib:
                rows.append({"binaryen_cores": cores or "default", "skipped":
                             f"only {avail} MiB available; needs {args.cap_mib + args.reserve_mib} MiB"})
                continue
            env = dict(os.environ)
            env.pop("BINARYEN_CORES", None)
            if cores:
                env["BINARYEN_CORES"] = str(cores)
            out = Path(tmp) / f"out-{cores}.wasm"
            row = run_capped([str(exe), str(copy), "-O2", "-o", str(out)], args.cap_mib, env)
            row["binaryen_cores"] = cores or "default"
            row["output_bytes"] = out.stat().st_size if out.exists() else None
            if out.exists():
                import hashlib
                row["output_sha256"] = hashlib.sha256(out.read_bytes()).hexdigest()[:16]
                out.unlink()
            rows.append(row)
    shas = {r.get("output_sha256") for r in rows if r.get("output_sha256")}
    result = {"date": time.strftime("%Y-%m-%d"), "wasm_opt": version, "input_bytes": src.stat().st_size,
              "pass": "-O2", "cap_mib": args.cap_mib, "logical_processors": os.cpu_count(), "runs": rows,
              "outputs_identical": (len(shas) == 1) if sum(1 for r in rows if r.get("output_sha256")) > 1 else None}
    text = json.dumps(result, indent=1)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
