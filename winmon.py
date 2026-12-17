"""Windows memory, CPU, GPU and disk monitoring through ctypes only (no psutil).

What each number means, so that memory is not double-counted:
  private_bytes        PrivateUsage: memory committed for this process alone (charged to the
                       commit limit). Never shared, so summing it over processes is safe. It can
                       exceed what is in RAM (some of it may be paged out or compressed).
  private_ws_bytes     "Working Set - Private" (PDH): this process's pages that are in RAM now and
                       not shared. The best measure of physical memory a process itself uses.
  working_set_bytes    all pages in RAM, including shared DLLs and mapped files. Summing working
                       sets over processes counts shared pages more than once.
System-wide numbers come from GlobalMemoryStatusEx and GetPerformanceInfo. The compression store
is the working set of the "Memory Compression" process, when Windows lets us read it.
"""
import ctypes
from ctypes import wintypes
import os
import shutil
import sys
import time

IS_WINDOWS = sys.platform == "win32"
MiB = 1024 * 1024

if IS_WINDOWS:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    try:
        pdh = ctypes.WinDLL("pdh")
    except OSError:  # pragma: no cover - PDH ships with every supported Windows
        pdh = None

    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    psapi.GetPerformanceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                                                ctypes.POINTER(ctypes.c_ulong)]

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class PERFORMANCE_INFORMATION(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD)] + [(n, ctypes.c_size_t) for n in (
        "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable", "SystemCache",
        "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize")] + [
        ("HandleCount", wintypes.DWORD), ("ProcessCount", wintypes.DWORD), ("ThreadCount", wintypes.DWORD)]


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
        (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                       "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                                       "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                                       "PrivateUsage")]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


def _ft(ft):
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


# ------------------------------------------------------------------ system memory
def memory_status():
    """System memory in bytes: physical, commit, pagefile (approximate), cache, kernel."""
    if not IS_WINDOWS:
        raise OSError("Windows only")
    ms = MEMORYSTATUSEX(dwLength=ctypes.sizeof(MEMORYSTATUSEX))
    if not k32.GlobalMemoryStatusEx(ctypes.byref(ms)):
        raise ctypes.WinError(ctypes.get_last_error())
    pi = PERFORMANCE_INFORMATION(cb=ctypes.sizeof(PERFORMANCE_INFORMATION))
    if not psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    page = pi.PageSize
    total, avail = ms.ullTotalPhys, ms.ullAvailPhys
    commit_total, commit_limit = pi.CommitTotal * page, pi.CommitLimit * page
    return {
        "time": time.time(),
        "physical_total": total,
        "physical_available": avail,
        "physical_used": total - avail,
        "load_percent": round(100.0 * (total - avail) / total, 2) if total else None,
        "commit_total": commit_total,
        "commit_limit": commit_limit,
        "commit_peak": pi.CommitPeak * page,
        "commit_headroom": commit_limit - commit_total,
        "commit_percent": round(100.0 * commit_total / commit_limit, 2) if commit_limit else None,
        # The commit limit is RAM plus all paging files, so this is the paging files' combined size.
        "pagefile_size_approx": max(0, commit_limit - pi.PhysicalTotal * page),
        "system_cache": pi.SystemCache * page,
        "kernel_paged": pi.KernelPaged * page,
        "kernel_nonpaged": pi.KernelNonpaged * page,
        "process_count": pi.ProcessCount,
    }


def cpu_times():
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    return _ft(idle), _ft(kernel), _ft(user)


def cpu_percent(before, after):
    (i0, k0, u0), (i1, k1, u1) = before, after
    total = (k1 - k0) + (u1 - u0)  # kernel time includes idle time
    return None if total <= 0 else round(100.0 * (total - (i1 - i0)) / total, 1)


# ------------------------------------------------------------------ processes
def process_table():
    """All processes: {pid: {pid, ppid, name}} from a Toolhelp snapshot (no handles needed)."""
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snap in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    table = {}
    try:
        entry = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            table[entry.th32ProcessID] = {"pid": entry.th32ProcessID, "ppid": entry.th32ParentProcessID,
                                          "name": entry.szExeFile, "threads": entry.cntThreads}
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return table


def _command_line(handle):
    size = ctypes.c_ulong(0)
    ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(size))  # ProcessCommandLineInformation
    if not size.value or size.value > 1 << 20:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if ntdll.NtQueryInformationProcess(handle, 60, buf, size, ctypes.byref(size)) != 0:
        return None

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort), ("Buffer", ctypes.c_void_p)]

    us = UNICODE_STRING.from_buffer(buf)
    return ctypes.wstring_at(us.Buffer, us.Length // 2) if us.Buffer else None


def process_details(pid, command_line=False):
    """Memory counters, image path, creation time (and optionally the command line) of one
    process. Returns None when Windows refuses access (other users, protected processes)."""
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
    try:
        c = PROCESS_MEMORY_COUNTERS_EX(cb=ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX))
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(c), c.cb):
            return None
        buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        image = buf.value if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(n)) else None
        times = [wintypes.FILETIME() for _ in range(4)]
        created = _ft(times[0]) if k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]) else None
        info = {"pid": pid, "image": image, "created": created, "kernel_100ns": _ft(times[2]),
                "user_100ns": _ft(times[3]), "working_set_bytes": c.WorkingSetSize,
                "peak_working_set_bytes": c.PeakWorkingSetSize, "private_bytes": c.PrivateUsage,
                "peak_private_bytes": c.PeakPagefileUsage, "page_faults": c.PageFaultCount}
        if command_line:
            info["command_line"] = _command_line(handle)
        return info
    finally:
        k32.CloseHandle(handle)


def descendants(table, root_pid, details=None):
    """pids in the process tree under root_pid (inclusive). A child is only accepted when it
    was created after its parent, which guards against reused process ids."""
    children = {}
    for p in table.values():
        children.setdefault(p["ppid"], []).append(p["pid"])
    out, stack = [], [root_pid]
    while stack:
        pid = stack.pop()
        if pid in out:
            continue
        out.append(pid)
        for child in children.get(pid, []):
            if child == pid:
                continue
            if details is not None:
                pc, cc = (details.get(pid) or {}).get("created"), (details.get(child) or {}).get("created")
                if pc and cc and cc < pc:
                    continue
            stack.append(child)
    return out


# ------------------------------------------------------------------ PDH counters
class _FmtValue(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class _FmtItem(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _FmtValue)]


PDH_MORE_DATA = 0x800007D2
PDH_FMT_DOUBLE = 0x00000200
PDH_FMT_NOCAP100 = 0x00008000

COUNTERS = {
    "gpu_engine": r"\GPU Engine(*)\Utilization Percentage",
    "gpu_adapter_dedicated": r"\GPU Adapter Memory(*)\Dedicated Usage",
    "gpu_adapter_shared": r"\GPU Adapter Memory(*)\Shared Usage",
    "gpu_process_dedicated": r"\GPU Process Memory(*)\Dedicated Usage",
    "gpu_process_shared": r"\GPU Process Memory(*)\Shared Usage",
    "proc_private_ws": r"\Process(*)\Working Set - Private",
    "proc_id": r"\Process(*)\ID Process",
    "disk_read": r"\PhysicalDisk(_Total)\Disk Read Bytes/sec",
    "disk_write": r"\PhysicalDisk(_Total)\Disk Write Bytes/sec",
    "disk_idle": r"\PhysicalDisk(_Total)\% Idle Time",
    "pages_input": r"\Memory\Pages Input/sec",
    "pagefile_usage": r"\Paging File(_Total)\% Usage",
}


def pdh_sample(names=None, interval=0.5):
    """Read PDH counters (English names, so this works on any display language). Rate
    counters need two samples, `interval` seconds apart. Returns {name: [(instance, value), ...]}
    in PDH's order, and a list of counters that could not be read. Instance names repeat (several
    processes can share a name), so values are kept as pairs, not merged into a dict."""
    if not IS_WINDOWS or pdh is None:
        return {}, ["PDH unavailable"]
    names = names or list(COUNTERS)
    query = wintypes.HANDLE()
    if pdh.PdhOpenQueryW(None, None, ctypes.byref(query)) != 0:
        return {}, ["PdhOpenQuery failed"]
    handles, missing, out = {}, [], {}
    try:
        for name in names:
            h = wintypes.HANDLE()
            if pdh.PdhAddEnglishCounterW(query, COUNTERS[name], None, ctypes.byref(h)) == 0:
                handles[name] = h
            else:
                missing.append(name)
        pdh.PdhCollectQueryData(query)
        time.sleep(interval)
        pdh.PdhCollectQueryData(query)
        for name, h in handles.items():
            size, count = wintypes.DWORD(0), wintypes.DWORD(0)
            status = pdh.PdhGetFormattedCounterArrayW(h, PDH_FMT_DOUBLE | PDH_FMT_NOCAP100, ctypes.byref(size),
                                                      ctypes.byref(count), None) & 0xFFFFFFFF  # ctypes gives a signed int
            if status != PDH_MORE_DATA or not size.value:
                missing.append(name)
                continue
            buf = ctypes.create_string_buffer(size.value)
            if pdh.PdhGetFormattedCounterArrayW(h, PDH_FMT_DOUBLE | PDH_FMT_NOCAP100, ctypes.byref(size),
                                                ctypes.byref(count), buf) != 0:
                missing.append(name)
                continue
            items = ctypes.cast(buf, ctypes.POINTER(_FmtItem))
            out[name] = [(items[i].szName, items[i].FmtValue.doubleValue if items[i].FmtValue.CStatus in (0, 1)
                          else None) for i in range(count.value)]  # 0/1: PDH_CSTATUS_VALID_DATA / NEW_DATA
    finally:
        pdh.PdhCloseQuery(query)
    return out, missing


def _pid_of(instance):
    # GPU instances look like "pid_1234_luid_0x..._phys_0_eng_3_engtype_3D"
    if instance.startswith("pid_"):
        try:
            return int(instance.split("_")[1])
        except (IndexError, ValueError):
            return None
    return None


def gpu_and_disk(sample):
    """Summaries from a pdh_sample() result."""
    engines = [(i, v) for i, v in sample.get("gpu_engine", []) if v is not None]
    by_type, by_pid = {}, {}
    for inst, value in engines:
        etype = inst.rsplit("engtype_", 1)[-1] if "engtype_" in inst else "other"
        by_type[etype] = by_type.get(etype, 0.0) + value
        pid = _pid_of(inst)
        if pid is not None:
            by_pid[pid] = by_pid.get(pid, 0.0) + value
    dedicated = [v for _, v in sample.get("gpu_adapter_dedicated", []) if v is not None]
    shared = [v for _, v in sample.get("gpu_adapter_shared", []) if v is not None]
    proc_shared = dict(sample.get("gpu_process_shared", []))
    result = {
        "gpu": {
            # Task Manager shows the busiest engine type; summing engine types would exceed 100%.
            "utilization_percent": round(min(100.0, max(by_type.values())), 1) if by_type else None,
            "utilization_by_engine": {k: round(min(100.0, v), 1) for k, v in sorted(by_type.items()) if k},
            "dedicated_used_bytes": int(sum(dedicated)) if dedicated else None,
            "shared_used_bytes": int(sum(shared)) if shared else None,
            "adapters": len(dedicated),
        },
        "gpu_by_pid": {
            pid: {"utilization_percent": round(by_pid.get(pid, 0.0), 1),
                  "dedicated_bytes": int(value or 0), "shared_bytes": int(proc_shared.get(inst) or 0)}
            for inst, value in sample.get("gpu_process_dedicated", []) for pid in [_pid_of(inst)] if pid is not None},
        "disk": {
            "read_bytes_per_s": _first(sample.get("disk_read")),
            "write_bytes_per_s": _first(sample.get("disk_write")),
            "active_percent": None if _first(sample.get("disk_idle")) is None
            else round(max(0.0, 100.0 - _first(sample.get("disk_idle"))), 1),
        },
        "paging": {
            "pages_input_per_s": _first(sample.get("pages_input")),
            "pagefile_usage_percent": _first(sample.get("pagefile_usage")),
        },
    }
    return result


def _first(pairs):
    if not pairs or pairs[0][1] is None:
        return None
    return round(pairs[0][1], 2)


def private_working_sets(sample):
    """{pid: private working set bytes} from the Process counters of a pdh_sample()."""
    ids, ws = sample.get("proc_id", []), sample.get("proc_private_ws", [])
    out = {}
    if len(ids) != len(ws):
        return out  # the two arrays come from one query; a size mismatch means they cannot be paired
    for (name_a, pid), (name_b, value) in zip(ids, ws):
        if name_a != name_b or pid is None or value is None or name_a in ("_Total", "Idle"):
            continue
        out[int(pid)] = int(value)
    return out


def compression_store_bytes(table=None, sample=None):
    """Bytes held by the memory compression store (the "Memory Compression" process).
    Returns (bytes, method) or (None, reason)."""
    if sample and "proc_private_ws" in sample:
        for inst, value in sample["proc_private_ws"]:
            if inst.lower() == "memory compression" and value is not None:
                return int(value), "PDH Process(Memory Compression) Working Set - Private"
    table = table or process_table()
    for p in table.values():
        if p["name"].lower() == "memory compression":
            d = process_details(p["pid"])
            if d:
                return d["working_set_bytes"], "working set of the Memory Compression process"
            return None, "Windows denied access to the Memory Compression process"
    return None, "no Memory Compression process (compression may be off)"


def fixed_drives():
    """Free and total space of fixed local drives."""
    drives = []
    mask = k32.GetLogicalDrives()
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f"{chr(65 + i)}:\\"
        if k32.GetDriveTypeW(root) != 3:  # DRIVE_FIXED
            continue
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        drives.append({"drive": root, "total_bytes": usage.total, "free_bytes": usage.free,
                       "free_percent": round(100.0 * usage.free / usage.total, 1) if usage.total else None})
    return drives


def snapshot(interval=0.5, counters=True):
    """One combined sample: system memory, CPU over `interval`, compression store, and
    (with counters=True) GPU, disk and paging counters."""
    before = cpu_times()
    sample, missing = pdh_sample(interval=interval) if counters else ({}, [])
    if not counters:
        time.sleep(interval)
    after = cpu_times()
    mem = memory_status()
    store, method = compression_store_bytes(sample=sample)
    snap = {"memory": mem, "cpu_percent": cpu_percent(before, after), "cpu_count": os.cpu_count(),
            "compression_store_bytes": store, "compression_store_method": method}
    if counters:
        snap.update(gpu_and_disk(sample))
        snap["counters_missing"] = missing
        snap["_pdh"] = sample
    return snap
