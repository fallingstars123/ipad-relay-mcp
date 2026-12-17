"""Metal compute from Python in a-Shell, through ctypes and the Objective-C runtime.

Proof of concept, not a product feature. It compiles a Metal kernel from source at run time,
runs a float32 Mandelbrot escape-count grid on the GPU, and compares the counts with NumPy
float32 and float64 on the CPU. Prints one JSON line. Needs only NumPy and the system
frameworks. Run it on the iPad: python3 metal_poc.py [width height max_iter]

Precision: Metal on Apple GPUs has no float64. Fast math is off and multiply-add fusion is
off (#pragma METAL fp contract(off)); with both, the GPU counts match NumPy float32 exactly.
With fusion on (the compiler default), about 0.3% of pixels differ. float32 still differs
from float64 near the set's boundary, on the GPU and in NumPy alike, so float64 work must
not be moved to Metal.
"""
import ctypes
import json
import sys
import time

import numpy as np

W, H, MAXIT = (int(a) for a in sys.argv[1:4]) if len(sys.argv) >= 4 else (1024, 768, 256)
X0, Y0, X1, Y1 = -2.0, -1.2, 0.8, 1.2

objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
metal = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
objc.objc_getClass.restype = ctypes.c_void_p
objc.objc_getClass.argtypes = [ctypes.c_char_p]
objc.sel_registerName.restype = ctypes.c_void_p
objc.sel_registerName.argtypes = [ctypes.c_char_p]
metal.MTLCreateSystemDefaultDevice.restype = ctypes.c_void_p
_SEND = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
V, U, P = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p


class MTLSize(ctypes.Structure):
    _fields_ = [("width", U), ("height", U), ("depth", U)]


def send(obj, selector, *args, restype=V, argtypes=()):
    """objc_msgSend with an exact signature (required on arm64)."""
    fn = ctypes.CFUNCTYPE(restype, V, V, *argtypes)(_SEND)
    return fn(obj, objc.sel_registerName(selector.encode()), *args)


def nsstring(text):
    return send(objc.objc_getClass(b"NSString"), "stringWithUTF8String:", text.encode(), argtypes=(ctypes.c_char_p,))


def describe(error):
    if not error:
        return "unknown error"
    desc = send(error, "localizedDescription")
    return send(desc, "UTF8String", restype=ctypes.c_char_p).decode(errors="replace")


KERNEL = """
#pragma METAL fp contract(off)
#include <metal_stdlib>
using namespace metal;
kernel void mandel(constant float *p [[buffer(0)]], device uint *out [[buffer(1)]],
                   uint gid [[thread_position_in_grid]]) {
    uint w = uint(p[0]), h = uint(p[1]), maxit = uint(p[2]);
    if (gid >= w * h) return;
    float cr = p[3] + float(gid % w) * p[5];
    float ci = p[4] + float(gid / w) * p[6];
    float zr = 0.0f, zi = 0.0f;
    uint n = 0;
    while (n < maxit && zr * zr + zi * zi <= 4.0f) {
        float t = zr * zr - zi * zi + cr;
        zi = 2.0f * zr * zi + ci;
        zr = t;
        n++;
    }
    out[gid] = n;
}
"""


def gpu_counts():
    t = {}
    start = time.perf_counter()
    device = metal.MTLCreateSystemDefaultDevice()
    if not device:
        raise RuntimeError("no Metal device")
    name = send(send(device, "name"), "UTF8String", restype=ctypes.c_char_p).decode()
    options = send(send(objc.objc_getClass(b"MTLCompileOptions"), "alloc"), "init")
    send(options, "setFastMathEnabled:", False, restype=None, argtypes=(ctypes.c_bool,))
    err = V()
    library = send(device, "newLibraryWithSource:options:error:", nsstring(KERNEL), options, ctypes.byref(err),
                   argtypes=(V, V, ctypes.POINTER(V)))
    if not library:
        raise RuntimeError("compile failed: " + describe(err))
    function = send(library, "newFunctionWithName:", nsstring("mandel"), argtypes=(V,))
    pipeline = send(device, "newComputePipelineStateWithFunction:error:", function, ctypes.byref(err),
                    argtypes=(V, ctypes.POINTER(V)))
    if not pipeline:
        raise RuntimeError("pipeline failed: " + describe(err))
    queue = send(device, "newCommandQueue")
    t["setup_compile_s"] = time.perf_counter() - start

    params = np.array([W, H, MAXIT, X0, Y0, (X1 - X0) / W, (Y1 - Y0) / H], dtype=np.float32)
    n = W * H
    start = time.perf_counter()
    pbuf = send(device, "newBufferWithBytes:length:options:", params.ctypes.data, params.nbytes, 0,
                argtypes=(P, U, U))
    obuf = send(device, "newBufferWithLength:options:", n * 4, 0, argtypes=(U, U))  # shared storage
    t["buffers_s"] = time.perf_counter() - start

    width = send(pipeline, "threadExecutionWidth", restype=U)
    max_threads = send(pipeline, "maxTotalThreadsPerThreadgroup", restype=U)
    group = max(width, min(max_threads, 256) // width * width)
    runs = []
    for _ in range(3):
        start = time.perf_counter()
        cmd = send(queue, "commandBuffer")
        enc = send(cmd, "computeCommandEncoder")
        send(enc, "setComputePipelineState:", pipeline, restype=None, argtypes=(V,))
        send(enc, "setBuffer:offset:atIndex:", pbuf, 0, 0, restype=None, argtypes=(V, U, U))
        send(enc, "setBuffer:offset:atIndex:", obuf, 0, 1, restype=None, argtypes=(V, U, U))
        send(enc, "dispatchThreadgroups:threadsPerThreadgroup:", MTLSize((n + group - 1) // group, 1, 1),
             MTLSize(group, 1, 1), restype=None, argtypes=(MTLSize, MTLSize))
        send(enc, "endEncoding", restype=None)
        send(cmd, "commit", restype=None)
        send(cmd, "waitUntilCompleted", restype=None)
        wall = time.perf_counter() - start
        status = send(cmd, "status", restype=U)
        gpu = send(cmd, "GPUEndTime", restype=ctypes.c_double) - send(cmd, "GPUStartTime", restype=ctypes.c_double)
        if status != 4:  # MTLCommandBufferStatusCompleted
            raise RuntimeError(f"command buffer status {status}")
        runs.append((wall, gpu))
    pointer = send(obuf, "contents")
    counts = np.ctypeslib.as_array(ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32)), shape=(n,)).copy()
    for obj in (obuf, pbuf, queue, pipeline, function, library, options):
        send(obj, "release", restype=None)
    t["dispatch_wall_s"] = sorted(r[0] for r in runs)[1]
    t["gpu_kernel_s"] = sorted(r[1] for r in runs)[1]
    t["threadgroup"] = group
    return name, counts.reshape(H, W), t


def cpu_counts(dtype):
    xs = (X0 + np.arange(W, dtype=dtype) * dtype((X1 - X0) / W)).astype(dtype)
    ys = (Y0 + np.arange(H, dtype=dtype) * dtype((Y1 - Y0) / H)).astype(dtype)
    cr = np.broadcast_to(xs, (H, W)).copy()
    ci = np.broadcast_to(ys[:, None], (H, W)).copy()
    zr = np.zeros_like(cr)
    zi = np.zeros_like(cr)
    counts = np.zeros((H, W), dtype=np.uint32)
    active = np.ones((H, W), dtype=bool)
    two, four = dtype(2), dtype(4)
    for _ in range(MAXIT):
        live = active & (zr * zr + zi * zi <= four)
        if not live.any():
            break
        t = zr * zr - zi * zi + cr
        zi = np.where(live, two * zr * zi + ci, zi)
        zr = np.where(live, t, zr)
        counts += live
        active = live
    return counts


result = {"grid": [W, H], "max_iter": MAXIT, "numpy": np.__version__}
try:
    name, gpu, timing = gpu_counts()
    result.update(device=name, metal=timing)
    for label, dtype in (("float32", np.float32), ("float64", np.float64)):
        start = time.perf_counter()
        cpu = cpu_counts(dtype)
        result[f"numpy_{label}_s"] = time.perf_counter() - start
        diff = gpu != cpu
        result[f"mismatch_vs_numpy_{label}"] = {"pixels": int(diff.sum()), "fraction": float(diff.mean()),
                                                "max_abs_count_diff": int(np.abs(gpu.astype(np.int64) - cpu).max())}
    result["gpu_total_iterations"] = int(gpu.sum())
    result["ok"] = True
except Exception as exc:  # report, never hide
    result.update(ok=False, error=f"{type(exc).__name__}: {exc}")
print(json.dumps(result))
