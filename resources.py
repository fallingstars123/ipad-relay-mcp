"""Resource snapshots of the PC and the iPad. Standard library only on the PC side.

Every value is a metric: {"value", "unit", "source", "method"[, "note"]} where source is
  measured     read from the operating system or a device API at snapshot time
  estimated    derived from other values or a model, with the method stated
  unavailable  not exposed on this platform (value is None and note says why)
Nothing is filled in from assumptions about the hardware.
"""
import json
import os
import shutil
import statistics
import subprocess
import sys
import time

from ipad_commands import python_command


def metric(value, unit=None, source="measured", method="", note=None):
    data = {"value": value, "unit": unit, "source": source, "method": method}
    if note:
        data["note"] = note
    return data


def unavailable(note, unit=None):
    return metric(None, unit, "unavailable", "", note)


# ------------------------------------------------------------------ Windows (ctypes)

def _win_memory():
    import ctypes
    from ctypes import wintypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = MEMORYSTATUSEX(dwLength=ctypes.sizeof(MEMORYSTATUSEX))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    m = "GlobalMemoryStatusEx"
    return {"total_bytes": metric(status.ullTotalPhys, "bytes", method=m),
            "available_bytes": metric(status.ullAvailPhys, "bytes", method=m),
            "load_percent": metric(status.dwMemoryLoad, "%", method=m),
            "commit_limit_bytes": metric(status.ullTotalPageFile, "bytes", method=m),
            "commit_available_bytes": metric(status.ullAvailPageFile, "bytes", method=m)}


def _win_cpu_percent(interval=0.25):
    import ctypes
    from ctypes import wintypes

    def times():
        idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        as_int = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime  # noqa: E731
        return as_int(idle), as_int(kernel), as_int(user)

    i0, k0, u0 = times()
    time.sleep(interval)
    i1, k1, u1 = times()
    busy_total = (k1 - k0) + (u1 - u0)  # kernel time includes idle time
    if busy_total <= 0:
        return None
    return round(100.0 * (busy_total - (i1 - i0)) / busy_total, 1)


def _win_processes(top=5):
    """Largest processes by working set, via EnumProcesses and GetProcessMemoryInfo."""
    import ctypes
    from ctypes import wintypes
    psapi, k32 = ctypes.WinDLL("psapi"), ctypes.WinDLL("kernel32")

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                           "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                                           "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                                           "PrivateUsage")]

    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    pids = (wintypes.DWORD * 8192)()
    needed = wintypes.DWORD()
    if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(needed)):
        raise OSError("EnumProcesses failed")
    rows, denied = [], 0
    for pid in pids[:needed.value // ctypes.sizeof(wintypes.DWORD)]:
        handle = k32.OpenProcess(0x1000 | 0x0010, False, pid)  # QUERY_LIMITED_INFORMATION | VM_READ
        if not handle:
            denied += 1
            continue
        try:
            c = Counters(cb=ctypes.sizeof(Counters))
            if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(c), c.cb):
                denied += 1
                continue
            buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            name = os.path.basename(buf.value) if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else "?"
            rows.append({"pid": pid, "name": name, "working_set_bytes": c.WorkingSetSize,
                         "private_bytes": c.PrivateUsage})
        finally:
            k32.CloseHandle(handle)
    rows.sort(key=lambda r: r["working_set_bytes"], reverse=True)
    return rows[:top], denied


def _nvidia():
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {"gpu": unavailable("nvidia-smi not found; no NVIDIA GPU data on this PC")}
    q = ["name", "utilization.gpu", "memory.total", "memory.used", "memory.free"]
    try:
        out = subprocess.run(stdin=subprocess.DEVNULL, args=[exe, f"--query-gpu={','.join(q)}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return {"gpu": unavailable(f"nvidia-smi failed: {type(exc).__name__}")}
    gpus = []
    for line in out.strip().splitlines():
        name, util, total, used, free = [v.strip() for v in line.split(",")]
        num = lambda v: None if v in ("[N/A]", "N/A", "") else float(v)  # noqa: E731
        m = "nvidia-smi --query-gpu"
        gpus.append({"name": name, "utilization_percent": metric(num(util), "%", method=m),
                     "vram_total_mib": metric(num(total), "MiB", method=m),
                     "vram_used_mib": metric(num(used), "MiB", method=m),
                     "vram_free_mib": metric(num(free), "MiB", method=m)})
    procs = []
    try:
        apps = subprocess.run(stdin=subprocess.DEVNULL, args=[exe, "--query-compute-apps=pid,process_name,used_gpu_memory",
                               "--format=csv,noheader,nounits"], capture_output=True, text=True,
                              timeout=10, check=True).stdout
        for line in apps.strip().splitlines():
            pid, name, used = [v.strip() for v in line.split(",")]
            procs.append({"pid": int(pid), "name": os.path.basename(name),
                          "vram_mib": None if "N/A" in used else float(used)})
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return {"gpu": gpus, "gpu_processes": metric(procs, None, method="nvidia-smi --query-compute-apps",
                                                 note="Per-process VRAM is often N/A under Windows WDDM; "
                                                      "graphics-only processes are not listed.")}


def pc_snapshot(top=5, gpu=True):
    snap = {"device": "pc", "time": time.time(), "platform": sys.platform,
            "cpu_logical": metric(os.cpu_count(), "cores", method="os.cpu_count")}
    if sys.platform == "win32":
        try:
            snap["memory"] = _win_memory()
        except OSError as exc:
            snap["memory"] = unavailable(str(exc))
        pct = _win_cpu_percent()
        snap["cpu_percent"] = metric(pct, "%", method="GetSystemTimes over 0.25 s") if pct is not None \
            else unavailable("GetSystemTimes returned no change")
        try:
            rows, denied = _win_processes(top)
            snap["top_processes"] = metric(rows, None, method="EnumProcesses + GetProcessMemoryInfo",
                                           note=f"{denied} processes could not be opened without elevation")
        except OSError as exc:
            snap["top_processes"] = unavailable(str(exc))
    else:
        snap["memory"] = unavailable("PC snapshot is implemented for Windows")
        load = os.getloadavg() if hasattr(os, "getloadavg") else None
        snap["cpu_percent"] = unavailable("CPU percent is implemented for Windows") if load is None else \
            metric(round(100 * load[0] / (os.cpu_count() or 1), 1), "%", "estimated", "1-min load / cores")
    if gpu:
        snap.update(_nvidia())
    return snap


# ------------------------------------------------------------------ iPad

IPAD_PROBE = r'''
import json, os, platform, sys, time
def m(value, unit=None, method="", note=None, source="measured"):
    d = {"value": value, "unit": unit, "source": source, "method": method}
    if note: d["note"] = note
    return d
def na(note, unit=None):
    return {"value": None, "unit": unit, "source": "unavailable", "method": "", "note": note}
out = {"device": "ipad", "time": time.time(), "machine": platform.machine(),
       "python": sys.version.split()[0]}
try:
    import psutil
    vm = psutil.virtual_memory()
    out["memory"] = {"total_bytes": m(vm.total, "bytes", "psutil.virtual_memory"),
                     "available_bytes": m(vm.available, "bytes", "psutil.virtual_memory"),
                     "load_percent": m(vm.percent, "%", "psutil.virtual_memory")}
    out["cpu_percent"] = m(psutil.cpu_percent(0.3), "%", "psutil.cpu_percent over 0.3 s")
    out["cpu_physical"] = m(psutil.cpu_count(False), "cores", "psutil.cpu_count(logical=False)")
    try:
        b = psutil.sensors_battery()
        out["battery"] = m(None if b is None else {"percent": b.percent, "plugged": b.power_plugged},
                           None, "psutil.sensors_battery")
    except Exception as e:
        out["battery"] = na(type(e).__name__)
except Exception as e:
    out["memory"] = na("psutil unavailable: " + type(e).__name__)
    out["cpu_percent"] = na("psutil unavailable")
out["app_process_memory"] = na("iOS denies per-process memory queries (psutil AccessDenied)")
try:
    import resource
    out["app_peak_rss_bytes"] = m(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "bytes",
        "getrusage ru_maxrss", "Peak of the whole a-Shell app, not of one task")
except Exception as e:
    out["app_peak_rss_bytes"] = na(type(e).__name__)
try:
    d = os.statvfs(os.path.expanduser("~/Documents"))
    out["documents_free_bytes"] = m(d.f_bavail * d.f_frsize, "bytes", "statvfs ~/Documents")
except Exception as e:
    out["documents_free_bytes"] = na(type(e).__name__)
out["cpu_frequency"] = na("not exposed on iOS")
out["swap"] = na("not exposed on iOS")
try:
    import ctypes
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    metal = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
    metal.MTLCreateSystemDefaultDevice.restype = ctypes.c_void_p
    dev = metal.MTLCreateSystemDefaultDevice()
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    def send(ret, obj, sel):
        f = ctypes.CFUNCTYPE(ret, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        return f(obj, objc.sel_registerName(sel))
    if dev:
        name = send(ctypes.c_void_p, dev, b"name")
        out["gpu"] = {"name": send(ctypes.c_char_p, name, b"UTF8String").decode(),
            "recommended_working_set_bytes": m(send(ctypes.c_uint64, dev, b"recommendedMaxWorkingSetSize"),
                "bytes", "MTLDevice.recommendedMaxWorkingSetSize", "Shared with the CPU (unified memory)"),
            "unified_memory": m(bool(send(ctypes.c_bool, dev, b"hasUnifiedMemory")), None, "MTLDevice.hasUnifiedMemory"),
            "utilization_percent": na("iOS exposes no GPU utilization counter to apps")}
    else:
        out["gpu"] = na("MTLCreateSystemDefaultDevice returned nil")
except Exception as e:
    out["gpu"] = na("Metal not reachable: " + type(e).__name__)
print(json.dumps(out))
'''


def ipad_snapshot(transport, latency_samples=3, timeout=30):
    """Run the probe on the iPad and add PC-measured round-trip latency."""
    rtts = []
    for _ in range(max(1, latency_samples)):
        t = time.perf_counter()
        transport.run("echo ok", timeout)
        rtts.append(time.perf_counter() - t)
    t = time.perf_counter()
    result = transport.run(python_command(IPAD_PROBE), timeout)
    probe_s = time.perf_counter() - t
    if result["status"] != 0:
        raise RuntimeError("iPad probe failed: " + transport.redact(result["stderr"])[-500:])
    snap = json.loads(result["stdout"])
    snap["relay_round_trip_s"] = metric(round(statistics.median(rtts), 4), "s",
                                        method=f"median of {len(rtts)} 'echo' calls from the PC")
    snap["python_call_s"] = metric(round(probe_s, 4), "s", method="probe call including Python start")
    return snap


def compact(snap):
    """Flatten a snapshot to {path: value} for logs and scheduler inputs."""
    flat = {}

    def walk(node, prefix):
        if isinstance(node, dict) and "source" in node and "value" in node:
            flat[prefix] = node["value"]
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{prefix}.{k}" if prefix else k)
        elif not isinstance(node, list):
            flat[prefix] = node

    walk(snap, "")
    return flat
