"""Measure the IL2CPP C++ compile stage of a WebGL build outside Unity: wall time and memory at
different parallelism levels (a proxy for BEE_BUILD_THREADS: Bee runs this many compiles at once).

  python bench/clang_compile_memory.py --library-zip <archive of the project's Library> \
         --prefix <path inside the zip up to and including Library/> --files 12 --parallel 1 4 8 \
         [--cap-mib 3072] [--out result.json]
  (or --library <the project's Library folder> instead of --library-zip/--prefix)

The commands are Bee's own, read from the player build graph (Library/Bee/Player*.dag.json), so
the compiler, flags and optimization level are exactly the build's. Only the C++ sources and their
generated headers are copied to a temporary folder; object files go there too, and the folder is
deleted afterwards. The project and its Library are never written.

All compiles of one run share one Windows job object whose committed memory is capped at --cap-mib:
a run that would need more is stopped instead of exhausting the machine. A run starts only when
available physical memory is at least the cap plus a 2 GiB reserve. Reported per run: wall seconds,
the job's exact peak commit (all compiler processes together), the lowest available physical memory
seen, and failures. Files are chosen by size (evenly spaced over the size range, deterministic).
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import winmon  # noqa: E402
from wasm_opt_memory import _EXT  # noqa: E402  (same job-object structure)

MiB = 2**20
RESERVE_MIB = 2048


def load_graph(args):
    if args.library:
        lib = Path(args.library)
        dag = next(lib.glob("Bee/Player*.dag.json"))
        return json.loads(dag.read_text(encoding="utf-8")), ("dir", lib)
    z = zipfile.ZipFile(args.library_zip)
    prefix = args.prefix.replace("\\", "/").rstrip("/") + "/"
    name = next(n for n in z.namelist() if n.startswith(prefix + "Bee/Player") and n.endswith(".dag.json"))
    return json.loads(z.read(name)), ("zip", (z, prefix))


def compile_nodes(graph):
    out = []
    for n in graph["Nodes"]:
        action = n.get("Action") or ""
        m = re.search(r'-c -xc\+\+ "([^"]+il2cppOutput/cpp/([^"/]+\.cpp))"', action)
        if m and "emcc" in action:
            out.append({"action": action, "source": m.group(1), "file": m.group(2),
                        "env": {e["Key"]: e["Value"] for e in n.get("Env", [])}})
    return out


def copy_sources(src, work):
    """Copy il2cppOutput/cpp (sources and generated headers) into work/cpp."""
    dest = work / "cpp"
    dest.mkdir(parents=True)
    kind, where = src
    if kind == "dir":
        shutil.copytree(where / "Bee/artifacts/WebGL/il2cppOutput/cpp", dest, dirs_exist_ok=True)
    else:
        z, prefix = where
        base = prefix + "Bee/artifacts/WebGL/il2cppOutput/cpp/"
        for info in z.infolist():
            if info.filename.startswith(base) and not info.is_dir():
                rel = info.filename[len(base):]
                if ".." in Path(rel).parts:
                    continue
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as fsrc, open(target, "wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst, 1 << 20)
    return dest


def choose(nodes, cpp_dir, count, skip_largest=0):
    sized = sorted(((cpp_dir / n["file"]).stat().st_size, n["file"], n) for n in nodes
                   if (cpp_dir / n["file"]).exists() and (cpp_dir / n["file"]).stat().st_size > 0)
    if skip_largest:
        sized = sized[:-skip_largest]
    if count >= len(sized):
        return [s[2] for s in sized]
    step = (len(sized) - 1) / (count - 1)
    return [sized[round(i * step)][2] for i in range(count)]


def rewrite(node, cpp_dir, obj_dir, i):
    orig = node["source"].rsplit("/", 1)[0]
    cmd = node["action"].replace(orig, cpp_dir.as_posix())
    cmd = re.sub(r'-o "[^"]+"', f'-o "{(obj_dir / f"{i}.o").as_posix()}"', cmd, count=1)
    return cmd


def run_batch(commands, parallel, cap_mib, env, cwd):
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.OpenProcess.restype = wt.HANDLE
    job = k32.CreateJobObjectW(None, None)
    info = _EXT()
    info.Basic.LimitFlags = 0x200 | 0x2000  # JOB_OBJECT_LIMIT_JOB_MEMORY | KILL_ON_JOB_CLOSE
    info.JobMemoryLimit = cap_mib * MiB
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
    pending, results, lock = list(enumerate(commands)), [], threading.Lock()
    low = {"avail_mib": None}
    stop = threading.Event()

    def sampler():
        while not stop.is_set():
            a = winmon.memory_status()["physical_available"] // MiB
            low["avail_mib"] = a if low["avail_mib"] is None else min(low["avail_mib"], a)
            stop.wait(0.5)

    def worker():
        while True:
            with lock:
                if not pending:
                    return
                i, cmd = pending.pop(0)
            t = time.perf_counter()
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    creationflags=0x4, shell=False)  # suspended until it is in the job
            handle = k32.OpenProcess(0x1F0FFF, False, proc.pid)
            try:
                if not k32.AssignProcessToJobObject(job, handle):
                    proc.kill()
                    raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")
                ctypes.WinDLL("ntdll").NtResumeProcess(handle)
                err = proc.communicate()[1]
            finally:
                k32.CloseHandle(handle)
            with lock:
                results.append({"index": i, "exit_code": proc.returncode, "seconds": round(time.perf_counter() - t, 2),
                                "stderr_tail": err.decode(errors="replace")[-200:] if proc.returncode else ""})

    threading.Thread(target=sampler, daemon=True).start()
    t0 = time.perf_counter()
    threads = [threading.Thread(target=worker) for _ in range(parallel)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    wall = time.perf_counter() - t0
    stop.set()
    q = _EXT()
    k32.QueryInformationJobObject(job, 9, ctypes.byref(q), ctypes.sizeof(q), None)
    k32.CloseHandle(job)
    failed = [r for r in results if r["exit_code"] != 0]
    return {"parallel": parallel, "files": len(commands), "wall_s": round(wall, 2),
            "peak_job_commit_mib": q.PeakJobMemoryUsed // MiB, "peak_process_commit_mib": q.PeakProcessMemoryUsed // MiB,
            "min_available_mib": low["avail_mib"], "failed": len(failed),
            "stopped_by_cap": bool(failed) and q.PeakJobMemoryUsed >= (cap_mib - 64) * MiB,
            "failure_examples": [f["stderr_tail"] for f in failed[:2]],
            "per_file_s": sorted(r["seconds"] for r in results)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--library")
    ap.add_argument("--library-zip")
    ap.add_argument("--prefix", help="path inside the zip up to and including Library/")
    ap.add_argument("--files", type=int, default=12)
    ap.add_argument("--parallel", type=int, nargs="+", default=[1, 4, 8])
    ap.add_argument("--cap-mib", type=int, default=3072)
    ap.add_argument("--skip-largest", type=int, default=0,
                    help="leave out the N largest files (one huge file otherwise dominates the peak)")
    ap.add_argument("--out")
    args = ap.parse_args()
    graph, src = load_graph(args)
    nodes = compile_nodes(graph)
    report = {"compile_actions_in_graph": len(nodes), "cap_mib": args.cap_mib, "reserve_mib": RESERVE_MIB,
              "runs": [], "note": "proxy for BEE_BUILD_THREADS: the same compile commands at N at once; not a Bee run"}
    with tempfile.TemporaryDirectory(prefix="clang-bench-") as tmp:
        work = Path(tmp)
        t = time.perf_counter()
        cpp_dir = copy_sources(src, work)
        report["copy_s"] = round(time.perf_counter() - t, 1)
        chosen = choose(nodes, cpp_dir, args.files, args.skip_largest)
        report["skip_largest"] = args.skip_largest
        report["files"] = [{"file": n["file"], "kib": (cpp_dir / n["file"]).stat().st_size // 1024} for n in chosen]
        flags = re.search(r" -(O[0-3sz])\b", chosen[0]["action"])
        report["optimization"] = flags.group(1) if flags else None
        env = dict(os.environ, **chosen[0]["env"])
        for parallel in args.parallel:
            avail = winmon.memory_status()["physical_available"] // MiB
            if avail < args.cap_mib + RESERVE_MIB:
                report["runs"].append({"parallel": parallel, "skipped": f"only {avail} MiB available; needs "
                                                                         f"{args.cap_mib + RESERVE_MIB}"})
                continue
            obj = work / f"obj{parallel}"
            obj.mkdir()
            cmds = [rewrite(n, cpp_dir, obj, i) for i, n in enumerate(chosen)]
            run = run_batch(cmds, parallel, args.cap_mib, env, work)
            run["available_before_mib"] = avail
            report["runs"].append(run)
            print(json.dumps(run), flush=True)
            shutil.rmtree(obj, ignore_errors=True)
            time.sleep(5)  # let memory settle between runs
    text = json.dumps(report, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
