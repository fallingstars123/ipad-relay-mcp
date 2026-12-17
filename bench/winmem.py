"""Windows process memory counters through ctypes (standard library only)."""
import ctypes
import os
import sys
from ctypes import wintypes


class _Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
        (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                       "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                                       "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                                       "PrivateUsage")]


def counters(pid=None):
    """{working_set, peak_working_set, private, peak_private} in bytes, or {} off Windows."""
    if sys.platform != "win32":
        return {}
    k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    own = pid is None or pid == os.getpid()
    handle = k32.GetCurrentProcess() if own else k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return {}
    try:
        c = _Counters(cb=ctypes.sizeof(_Counters))
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(c), c.cb):
            return {}
        return {"working_set": c.WorkingSetSize, "peak_working_set": c.PeakWorkingSetSize,
                "private": c.PrivateUsage, "peak_private": c.PeakPagefileUsage}
    finally:
        if not own:
            k32.CloseHandle(handle)
