"""NumPy Mandelbrot benchmark: 1,344 x 912 grid, 100 iterations.

python benchmark.py [rows_per_chunk]

ROWS = 912 computes the whole grid at once, as in the original benchmark.
A smaller value computes blocks of rows and gives the same count with far less memory.
To run a chunked version on the iPad, change ROWS below before sending the file.
"""
import json
import sys
import time
import tracemalloc

import numpy as np

ROWS = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].lstrip("-").isdigit() else (
    912 if len(sys.argv) <= 1 else sys.exit(f"rows_per_chunk must be a whole number, got {sys.argv[1]!r}"))
if not 1 <= ROWS <= 912:
    sys.exit(f"rows_per_chunk must be between 1 and 912, got {ROWS}")


def peak_working_set_mib():
    """Peak working set of this process as Windows tracks it, or None elsewhere."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                "PagefileUsage", "PeakPagefileUsage")]

    counters = Counters(cb=ctypes.sizeof(Counters))
    psapi, kernel32 = ctypes.WinDLL("psapi"), ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return None
    return counters.PeakWorkingSetSize / 2**20


tracemalloc.start()
t = time.perf_counter()
u = time.process_time()
x = np.linspace(-2.14, 0.9, 1344)
y = np.linspace(-1.05, 1.05, 912)
count = 0
for start in range(0, len(y), ROWS):
    c = x + 1j * y[start:start + ROWS, None]
    z = np.zeros_like(c)
    for i in range(100):
        mask = np.abs(z) <= 2
        z[mask] = z[mask] ** 2 + c[mask]
    count += int((np.abs(z) <= 2).sum())
cpu = time.process_time() - u
elapsed = time.perf_counter() - t
peak = tracemalloc.get_traced_memory()[1] / 2**20
tracemalloc.stop()
print(json.dumps(dict(rows=ROWS, numpy=np.__version__, cpu=cpu, elapsed=elapsed, peak=peak,
                      peak_ws=peak_working_set_mib(), count=count)))
