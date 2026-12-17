"""Predefined, validated Metal compute kernels for a-Shell on the iPad (runs ON the iPad).

Only the kernels below can run; no Metal source is accepted from a request. Every kernel is
float32 (Apple GPUs have no float64) and has a NumPy float32 reference that performs the same
operations in the same order. Fast math and multiply-add contraction are off, so the
elementwise kernels match the reference bit for bit; matmul is checked against a rigorous
float32 error bound instead (its summation order differs from BLAS).

Rules from a-Shell: import NumPy before anything else, start no threads.
"""
import ctypes
import hashlib
import os
import time

import numpy as np

VERSION = "1"
WORK = os.path.expanduser("~/Documents/.ipad-relay-work")
F32 = np.float32

HEADER = """
#pragma METAL fp contract(off)
#include <metal_stdlib>
using namespace metal;
"""

SOURCES = {
    "fbm": """
uint hash2(int x, int y, uint seed) {
    uint h = uint(x) * 374761393u + uint(y) * 668265263u + seed * 2246822519u;
    h = (h ^ (h >> 13)) * 1274126177u;
    return h ^ (h >> 16);
}
float rnd(int x, int y, uint seed) { return float(hash2(x, y, seed) & 0xFFFFFFu) * (1.0f / 16777215.0f); }
float vnoise(float x, float y, uint seed) {
    float fx = floor(x), fy = floor(y);
    int ix = int(fx), iy = int(fy);
    float tx = x - fx, ty = y - fy;
    float sx = (tx * tx) * (3.0f - 2.0f * tx);
    float sy = (ty * ty) * (3.0f - 2.0f * ty);
    float a = rnd(ix, iy, seed), b = rnd(ix + 1, iy, seed);
    float c = rnd(ix, iy + 1, seed), d = rnd(ix + 1, iy + 1, seed);
    float ab = a + (b - a) * sx;
    float cd = c + (d - c) * sx;
    return ab + (cd - ab) * sy;
}
kernel void fbm(constant float *p [[buffer(0)]], device float *out [[buffer(1)]],
                uint gid [[thread_position_in_grid]]) {
    uint w = uint(p[0]), h = uint(p[1]), octaves = uint(p[2]), seed = uint(p[3]);
    if (gid >= w * h) return;
    float x = (p[5] + float(gid % w)) * p[4];
    float y = (p[6] + float(gid / w)) * p[4];
    float amp = 0.5f, freq = 1.0f, sum = 0.0f;
    for (uint o = 0; o < octaves; o++) {
        sum = sum + amp * vnoise(x * freq, y * freq, seed + o);
        freq = freq * 2.0f;
        amp = amp * 0.5f;
    }
    out[gid] = sum;
}
""",
    "distance_field": """
kernel void distance_field(constant float *p [[buffer(0)]], constant float *pts [[buffer(1)]],
                           device float *out [[buffer(2)]], uint gid [[thread_position_in_grid]]) {
    uint w = uint(p[0]), h = uint(p[1]), n = uint(p[2]);
    if (gid >= w * h) return;
    float x = float(gid % w), y = float(gid / w);
    float best = INFINITY;
    for (uint i = 0; i < n; i++) {
        float dx = x - pts[2 * i], dy = y - pts[2 * i + 1];
        best = min(best, dx * dx + dy * dy);
    }
    out[gid] = sqrt(best);
}
""",
    "blur_h": """
kernel void blur_h(constant float *p [[buffer(0)]], constant float *wts [[buffer(1)]],
                   const device float *src [[buffer(2)]], device float *dst [[buffer(3)]],
                   uint gid [[thread_position_in_grid]]) {
    int w = int(p[0]), h = int(p[1]), r = int(p[2]);
    if (gid >= uint(w * h)) return;
    int x = int(gid) % w, y = int(gid) / w;
    float acc = 0.0f;
    for (int k = -r; k <= r; k++) {
        int xx = clamp(x + k, 0, w - 1);
        acc = acc + wts[k + r] * src[y * w + xx];
    }
    dst[gid] = acc;
}
kernel void blur_v(constant float *p [[buffer(0)]], constant float *wts [[buffer(1)]],
                   const device float *src [[buffer(2)]], device float *dst [[buffer(3)]],
                   uint gid [[thread_position_in_grid]]) {
    int w = int(p[0]), h = int(p[1]), r = int(p[2]);
    if (gid >= uint(w * h)) return;
    int x = int(gid) % w, y = int(gid) / w;
    float acc = 0.0f;
    for (int k = -r; k <= r; k++) {
        int yy = clamp(y + k, 0, h - 1);
        acc = acc + wts[k + r] * src[yy * w + x];
    }
    dst[gid] = acc;
}
""",
    "matmul": """
kernel void matmul(constant float *p [[buffer(0)]], const device float *a [[buffer(1)]],
                   const device float *b [[buffer(2)]], device float *c [[buffer(3)]],
                   uint gid [[thread_position_in_grid]]) {
    uint m = uint(p[0]), k = uint(p[1]), n = uint(p[2]);
    if (gid >= m * n) return;
    uint i = gid / n, j = gid % n;
    float acc = 0.0f;
    for (uint t = 0; t < k; t++) acc = acc + a[i * k + t] * b[t * n + j];
    c[gid] = acc;
}
""",
    "mandelbrot": """
kernel void mandelbrot(constant float *p [[buffer(0)]], device uint *out [[buffer(1)]],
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
""",
    "particles": """
kernel void particles(constant float *p [[buffer(0)]], device float *pos [[buffer(1)]],
                      device float *vel [[buffer(2)]], uint gid [[thread_position_in_grid]]) {
    uint n = uint(p[0]), steps = uint(p[1]);
    float dt = p[2], k = p[3], damp = p[4];
    if (gid >= n) return;
    float px = pos[2 * gid], py = pos[2 * gid + 1], vx = vel[2 * gid], vy = vel[2 * gid + 1];
    for (uint s = 0; s < steps; s++) {
        vx = (vx - (px * k) * dt) * damp;
        vy = (vy - (py * k) * dt) * damp;
        px = px + vx * dt;
        py = py + vy * dt;
    }
    pos[2 * gid] = px; pos[2 * gid + 1] = py; vel[2 * gid] = vx; vel[2 * gid + 1] = vy;
}
""",
}
FUNCTIONS = {"fbm": ("fbm", ["fbm"]), "distance_field": ("distance_field", ["distance_field"]),
             "blur": ("blur_h", ["blur_h", "blur_v"]), "matmul": ("matmul", ["matmul"]),
             "mandelbrot": ("mandelbrot", ["mandelbrot"]), "particles": ("particles", ["particles"])}


# ------------------------------------------------------------------ Objective-C / Metal plumbing
class _Metal:
    def __init__(self):
        self.objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        self.lib = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
        ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
        self.objc.objc_getClass.restype = ctypes.c_void_p
        self.objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self.objc.sel_registerName.restype = ctypes.c_void_p
        self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self.lib.MTLCreateSystemDefaultDevice.restype = ctypes.c_void_p
        self._send = ctypes.cast(self.objc.objc_msgSend, ctypes.c_void_p).value
        self.device = self.lib.MTLCreateSystemDefaultDevice()
        if not self.device:
            raise RuntimeError("no Metal device")
        self.queue = self.send(self.device, "newCommandQueue")
        self.pipelines = {}

    def send(self, obj, sel, *args, restype=ctypes.c_void_p, argtypes=()):
        fn = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(self._send)
        return fn(obj, self.objc.sel_registerName(sel.encode()), *args)

    def string(self, text):
        return self.send(self.objc.objc_getClass(b"NSString"), "stringWithUTF8String:", text.encode(),
                         argtypes=(ctypes.c_char_p,))

    def text(self, nsobj):
        return self.send(nsobj, "UTF8String", restype=ctypes.c_char_p).decode(errors="replace") if nsobj else ""

    def error(self, err):
        return self.text(self.send(err, "localizedDescription")) if err else "unknown error"

    def responds(self, obj, sel):
        """Ask before sending an optional selector: an unknown one raises an Objective-C
        exception, which aborts Python instead of raising."""
        return bool(self.send(obj, "respondsToSelector:", self.objc.sel_registerName(sel.encode()),
                              restype=ctypes.c_bool, argtypes=(ctypes.c_void_p,)))

    def info(self):
        U = ctypes.c_ulong
        d = self.device
        out = {"name": self.text(self.send(d, "name")),
               "max_buffer_bytes": self.send(d, "maxBufferLength", restype=U)}
        for key, sel, typ in (("unified_memory", "hasUnifiedMemory", ctypes.c_bool),
                              ("recommended_max_working_set_bytes", "recommendedMaxWorkingSetSize", ctypes.c_ulonglong),
                              ("current_allocated_bytes", "currentAllocatedSize", U)):
            out[key] = self.send(d, sel, restype=typ) if self.responds(d, sel) else None
        if out["unified_memory"] is not None:
            out["unified_memory"] = bool(out["unified_memory"])
        return out

    def pipeline(self, kernel):
        """Compile (once per process) the kernel's library; return {function: pipeline}, compile seconds."""
        if kernel in self.pipelines:
            return self.pipelines[kernel], 0.0
        V = ctypes.c_void_p
        t = time.perf_counter()
        options = self.send(self.send(self.objc.objc_getClass(b"MTLCompileOptions"), "alloc"), "init")
        self.send(options, "setFastMathEnabled:", False, restype=None, argtypes=(ctypes.c_bool,))
        err = V()
        src = HEADER + SOURCES[FUNCTIONS[kernel][0]]
        library = self.send(self.device, "newLibraryWithSource:options:error:", self.string(src), options,
                            ctypes.byref(err), argtypes=(V, V, ctypes.POINTER(V)))
        if not library:
            raise RuntimeError("Metal compile failed: " + self.error(err))
        pipes = {}
        for name in FUNCTIONS[kernel][1]:
            fn = self.send(library, "newFunctionWithName:", self.string(name), argtypes=(V,))
            pipe = self.send(self.device, "newComputePipelineStateWithFunction:error:", fn, ctypes.byref(err),
                             argtypes=(V, ctypes.POINTER(V)))
            if not pipe:
                raise RuntimeError("Metal pipeline failed: " + self.error(err))
            pipes[name] = pipe
        self.pipelines[kernel] = pipes
        return pipes, time.perf_counter() - t

    def buffer(self, array=None, nbytes=None):
        U, P = ctypes.c_ulong, ctypes.c_void_p
        if array is not None:
            array = np.ascontiguousarray(array)
            buf = self.send(self.device, "newBufferWithBytes:length:options:", array.ctypes.data, array.nbytes, 0,
                            argtypes=(P, U, U))
        else:
            buf = self.send(self.device, "newBufferWithLength:options:", nbytes, 0, argtypes=(U, U))
        if not buf:
            raise MemoryError("Metal buffer allocation failed")
        return buf

    def read(self, buf, dtype, count):
        ptr = self.send(buf, "contents")
        ctype = {np.float32: ctypes.c_float, np.uint32: ctypes.c_uint32}[dtype]
        return np.ctypeslib.as_array(ctypes.cast(ptr, ctypes.POINTER(ctype)), shape=(count,)).copy()

    def dispatch(self, steps, n):
        """steps: [(pipeline, [buffers])] encoded in one command buffer. Returns (wall, gpu) seconds."""
        V, U = ctypes.c_void_p, ctypes.c_ulong

        class Size(ctypes.Structure):
            _fields_ = [("w", U), ("h", U), ("d", U)]

        t = time.perf_counter()
        cmd = self.send(self.queue, "commandBuffer")
        for pipe, bufs in steps:
            enc = self.send(cmd, "computeCommandEncoder")
            self.send(enc, "setComputePipelineState:", pipe, restype=None, argtypes=(V,))
            for i, b in enumerate(bufs):
                self.send(enc, "setBuffer:offset:atIndex:", b, 0, i, restype=None, argtypes=(V, U, U))
            width = self.send(pipe, "threadExecutionWidth", restype=U)
            maxt = self.send(pipe, "maxTotalThreadsPerThreadgroup", restype=U)
            group = max(width, min(maxt, 256) // width * width)
            self.send(enc, "dispatchThreadgroups:threadsPerThreadgroup:", Size((n + group - 1) // group, 1, 1),
                      Size(group, 1, 1), restype=None, argtypes=(Size, Size))
            self.send(enc, "endEncoding", restype=None)
        self.send(cmd, "commit", restype=None)
        self.send(cmd, "waitUntilCompleted", restype=None)
        wall = time.perf_counter() - t
        status = self.send(cmd, "status", restype=U)
        if status != 4:  # MTLCommandBufferStatusCompleted
            raise RuntimeError(f"Metal command buffer ended with status {status}")
        gpu = self.send(cmd, "GPUEndTime", restype=ctypes.c_double) - self.send(cmd, "GPUStartTime",
                                                                                 restype=ctypes.c_double)
        return wall, gpu

    def release(self, *objs):
        for o in objs:
            if o:
                self.send(o, "release", restype=None)


_M = None


def metal():
    global _M
    if _M is None:
        _M = _Metal()
    return _M


# ------------------------------------------------------------------ NumPy float32 references
def _hash2(x, y, seed):
    with np.errstate(over="ignore"):
        h = (x.astype(np.uint32) * np.uint32(374761393) + y.astype(np.uint32) * np.uint32(668265263)
             + np.uint32(seed) * np.uint32(2246822519))
        h = (h ^ (h >> np.uint32(13))) * np.uint32(1274126177)
        return h ^ (h >> np.uint32(16))


def _rnd(x, y, seed):
    return (_hash2(x, y, seed) & np.uint32(0xFFFFFF)).astype(F32) * (F32(1.0) / F32(16777215.0))


def _vnoise(x, y, seed):
    fx, fy = np.floor(x), np.floor(y)
    ix, iy = fx.astype(np.int64), fy.astype(np.int64)
    tx, ty = x - fx, y - fy
    sx = (tx * tx) * (F32(3) - F32(2) * tx)
    sy = (ty * ty) * (F32(3) - F32(2) * ty)
    a, b = _rnd(ix, iy, seed), _rnd(ix + 1, iy, seed)
    c, d = _rnd(ix, iy + 1, seed), _rnd(ix + 1, iy + 1, seed)
    ab = a + (b - a) * sx
    cd = c + (d - c) * sx
    return ab + (cd - ab) * sy


def ref_fbm(w, h, octaves, seed, scale, ox=0.0, oy=0.0, rows=None):
    rows = np.arange(h) if rows is None else np.asarray(rows)
    gx = np.arange(w, dtype=F32)[None, :]
    gy = rows.astype(F32)[:, None]
    x = (F32(ox) + gx) * F32(scale) + np.zeros_like(gy)
    y = (F32(oy) + gy) * F32(scale) + np.zeros_like(gx)
    amp, freq, total = F32(0.5), F32(1.0), np.zeros((len(rows), w), F32)
    for o in range(octaves):
        total = total + amp * _vnoise(x * freq, y * freq, seed + o)
        freq = freq * F32(2)
        amp = amp * F32(0.5)
    return total


def ref_distance(w, h, pts, rows=None):
    rows = np.arange(h) if rows is None else np.asarray(rows)
    x = np.arange(w, dtype=F32)[None, :]
    y = rows.astype(F32)[:, None]
    best = np.full((len(rows), w), np.inf, F32)
    for px, py in pts.reshape(-1, 2):
        dx, dy = x - px, y - py
        best = np.minimum(best, dx * dx + dy * dy)
    return np.sqrt(best)


def ref_blur(img, wts, rows=None):
    h, w = img.shape
    r = (len(wts) - 1) // 2
    rows = np.arange(h) if rows is None else np.asarray(rows)
    need = sorted({min(max(y + k, 0), h - 1) for y in rows for k in range(-r, r + 1)})
    tmp = {}
    cols = np.arange(w)
    for y in need:
        acc = np.zeros(w, F32)
        for k in range(-r, r + 1):
            acc = acc + wts[k + r] * img[y, np.clip(cols + k, 0, w - 1)]
        tmp[y] = acc
    out = np.zeros((len(rows), w), F32)
    for i, y in enumerate(rows):
        acc = np.zeros(w, F32)
        for k in range(-r, r + 1):
            acc = acc + wts[k + r] * tmp[min(max(y + k, 0), h - 1)]
        out[i] = acc
    return out


def ref_mandelbrot(w, h, maxit, x0, y0, dx, dy, rows=None):
    rows = np.arange(h) if rows is None else np.asarray(rows)
    cr = (F32(x0) + np.arange(w, dtype=F32)[None, :] * F32(dx)) + np.zeros((len(rows), 1), F32)
    ci = (F32(y0) + rows.astype(F32)[:, None] * F32(dy)) + np.zeros((1, w), F32)
    zr, zi = np.zeros_like(cr), np.zeros_like(cr)
    n = np.zeros(cr.shape, np.uint32)
    live = np.ones(cr.shape, bool)
    for _ in range(maxit):
        live = live & (zr * zr + zi * zi <= F32(4))
        if not live.any():
            break
        t = zr * zr - zi * zi + cr
        zi = np.where(live, F32(2) * zr * zi + ci, zi)
        zr = np.where(live, t, zr)
        n += live
    return n


def ref_particles(pos, vel, steps, dt, k, damp, idx=None):
    idx = np.arange(len(pos) // 2) if idx is None else np.asarray(idx)
    p = pos.reshape(-1, 2)[idx].copy()
    v = vel.reshape(-1, 2)[idx].copy()
    dt, k, damp = F32(dt), F32(k), F32(damp)
    for _ in range(steps):
        v = (v - (p * k) * dt) * damp
        p = p + v * dt
    return p, v


# ------------------------------------------------------------------ requests
def _rows(h, sample_rows):
    if sample_rows is None or sample_rows >= h:
        return None
    return np.unique(np.linspace(0, h - 1, sample_rows).astype(np.int64))


def _compare(gpu, ref, exact, rel_tol, abs_tol):
    gpu = np.asarray(gpu)
    ref = np.asarray(ref)
    if exact:
        diff = gpu != ref
        return {"mode": "exact", "values": int(gpu.size), "mismatches": int(diff.sum()),
                "ok": not bool(diff.any())}
    g, r = gpu.astype(np.float64), ref.astype(np.float64)
    err = np.abs(g - r)
    bound = abs_tol + rel_tol * np.abs(r)
    bad = err > bound
    ulp = np.abs(gpu.view(np.int32).astype(np.int64) - ref.astype(F32).view(np.int32).astype(np.int64)) \
        if gpu.dtype == F32 else None
    return {"mode": f"tolerance rel {rel_tol:g} abs {abs_tol:g}", "values": int(gpu.size),
            "max_abs_error": float(err.max()) if err.size else 0.0,
            "max_ulp": int(ulp.max()) if ulp is not None and ulp.size else None,
            "violations": int(bad.sum()), "ok": not bool(bad.any())}


def _stats(arr):
    a = np.asarray(arr)
    f = a.astype(np.float64)
    return {"shape": list(a.shape), "dtype": str(a.dtype), "min": float(f.min()), "max": float(f.max()),
            "mean": float(f.mean()), "std": float(f.std()),
            "sha256": hashlib.sha256(np.ascontiguousarray(a).tobytes()).hexdigest()}


def _save(arr, name, fmt, lo=None, hi=None):
    """Write the result in the final file format, on the iPad, into the transfer workspace."""
    os.makedirs(WORK, exist_ok=True)
    path = os.path.join(WORK, name)
    a = np.asarray(arr)
    if fmt in ("raw16", "png16", "png8"):
        lo = float(a.min()) if lo is None else lo
        hi = float(a.max()) if hi is None else hi
        span = (hi - lo) or 1.0
        scaled = np.clip((a.astype(np.float64) - lo) / span, 0.0, 1.0)
        if fmt == "png8":
            data = np.round(scaled * 255).astype(np.uint8)
        else:
            data = np.round(scaled * 65535).astype("<u2")
        if fmt == "raw16":  # Unity terrain RAW: 16-bit little-endian, row by row
            with open(path + ".tmp", "wb") as fh:
                fh.write(data.tobytes())
        else:
            from PIL import Image
            img = Image.fromarray(data)  # uint8 -> L, uint16 -> I;16
            img.save(path + ".tmp", format="PNG")
        mapping = {"min": lo, "max": hi}
    elif fmt == "r32":
        with open(path + ".tmp", "wb") as fh:
            fh.write(np.ascontiguousarray(a, dtype="<f4").tobytes())
        mapping = None
    elif fmt == "npy":
        with open(path + ".tmp", "wb") as fh:
            np.save(fh, a)
        mapping = None
    else:
        raise ValueError(f"unknown format {fmt}")
    os.replace(path + ".tmp", path)
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    return {"name": name, "format": fmt, "bytes": os.path.getsize(path), "sha256": digest, "value_range": mapping}


def capabilities():
    t = time.perf_counter()
    try:
        m = metal()
    except Exception as exc:
        return {"metal": False, "error": f"{type(exc).__name__}: {exc}"}
    info = m.info()
    info.update(metal=True, float64=False, kernels=sorted(FUNCTIONS), module_version=VERSION,
                setup_s=round(time.perf_counter() - t, 4))
    return info


def run(req):
    """req: {"kernel", "params", "precision", "validate", "sample_rows", "max_mib", "save", "format",
    "repeat"}. Returns a JSON-able dict. float64 is refused, never converted."""
    if req.get("precision", "float32") != "float32":
        raise ValueError("Metal kernels run in float32 only; float64 is not available on this GPU and is never "
                         "converted silently. Use a CPU path for float64.")
    kernel = req["kernel"]
    if kernel not in FUNCTIONS:
        raise ValueError(f"unknown kernel {kernel}; available: {sorted(FUNCTIONS)}")
    p = req.get("params", {})
    validate = req.get("validate", "sample")
    sample_rows = None if validate == "full" else int(req.get("sample_rows", 16))
    repeat = max(1, int(req.get("repeat", 1)))
    out = {"kernel": kernel, "precision": "float32", "module_version": VERSION}
    t0 = time.perf_counter()
    m = metal()
    info = m.info()
    pipes, compile_s = m.pipeline(kernel)
    out["device"] = info["name"]
    out["compile_s"] = round(compile_s, 4)
    limit = min(info["max_buffer_bytes"], int(float(req.get("max_mib", 768)) * 1024 * 1024))
    bufs, inputs = [], {}

    def need(nbytes):
        total = sum(b for b in inputs.values()) + nbytes
        if total > limit:
            raise MemoryError(f"needs {total / 2**20:.0f} MiB of GPU buffers; the limit is {limit / 2**20:.0f} MiB")
        inputs[len(inputs)] = nbytes

    try:
        timings = []
        if kernel in ("fbm", "mandelbrot", "distance_field", "blur"):
            w, h = int(p["width"]), int(p["height"])
            n = w * h
        if kernel == "fbm":
            prm = np.array([w, h, p.get("octaves", 6), p.get("seed", 1), p.get("scale", 0.01), p.get("offset_x", 0.0),
                            p.get("offset_y", 0.0)], F32)
            if prm[3] >= 2**24:
                raise ValueError("seed must be below 2**24 (it travels as float32)")
            need(n * 4)
            pb, ob = m.buffer(prm), m.buffer(nbytes=n * 4)
            bufs += [pb, ob]
            for _ in range(repeat):
                timings.append(m.dispatch([(pipes["fbm"], [pb, ob])], n))
            result = m.read(ob, F32, n).reshape(h, w)
            rows = _rows(h, sample_rows)
            ref = ref_fbm(w, h, int(prm[2]), int(prm[3]), float(prm[4]), float(prm[5]), float(prm[6]), rows)
            check = _compare(result if rows is None else result[rows], ref, True, 0, 0)
        elif kernel == "mandelbrot":
            x0, y0, x1, y1 = p.get("bounds", [-2.0, -1.2, 0.8, 1.2])
            prm = np.array([w, h, p.get("max_iter", 256), x0, y0, (x1 - x0) / w, (y1 - y0) / h], F32)
            need(n * 4)
            pb, ob = m.buffer(prm), m.buffer(nbytes=n * 4)
            bufs += [pb, ob]
            for _ in range(repeat):
                timings.append(m.dispatch([(pipes["mandelbrot"], [pb, ob])], n))
            result = m.read(ob, np.uint32, n).reshape(h, w)
            rows = _rows(h, sample_rows)
            ref = ref_mandelbrot(w, h, int(prm[2]), *[float(v) for v in prm[3:7]], rows=rows)
            check = _compare(result if rows is None else result[rows], ref, True, 0, 0)
        elif kernel == "distance_field":
            pts = np.asarray(p["points"], F32).reshape(-1, 2)
            if len(pts) == 0 or len(pts) > 65536:
                raise ValueError("distance_field needs 1 to 65536 points")
            prm = np.array([w, h, len(pts)], F32)
            need(n * 4 + pts.nbytes)
            pb, qb, ob = m.buffer(prm), m.buffer(pts), m.buffer(nbytes=n * 4)
            bufs += [pb, qb, ob]
            for _ in range(repeat):
                timings.append(m.dispatch([(pipes["distance_field"], [pb, qb, ob])], n))
            result = m.read(ob, F32, n).reshape(h, w)
            rows = _rows(h, sample_rows)
            ref = ref_distance(w, h, pts, rows)
            # metal::sqrt is not required to be correctly rounded; allow 3 float32 ulps (relative)
            check = _compare(result if rows is None else result[rows], ref, False, 3 * 2.0 ** -23, 0.0)
        elif kernel == "blur":
            r = int(p.get("radius", 4))
            sigma = float(p.get("sigma", max(r / 2.0, 0.5)))
            ks = np.arange(-r, r + 1, dtype=np.float64)
            wts = np.exp(-(ks * ks) / (2 * sigma * sigma))
            wts = (wts / wts.sum()).astype(F32)
            src = p.get("source", "fbm")
            if src != "fbm":
                raise ValueError("blur input: 'fbm' (generated on the iPad) or an uploaded .npy via 'input'")
            img = ref_fbm(w, h, int(p.get("octaves", 5)), int(p.get("seed", 1)), float(p.get("scale", 0.01))) \
                if "input" not in p else np.load(os.path.join(WORK, os.path.basename(p["input"]))).astype(F32)
            if img.shape != (h, w):
                raise ValueError("input shape does not match width and height")
            prm = np.array([w, h, r], F32)
            need(3 * n * 4)
            pb, wb, ib = m.buffer(prm), m.buffer(wts), m.buffer(img)
            tb, ob = m.buffer(nbytes=n * 4), m.buffer(nbytes=n * 4)
            bufs += [pb, wb, ib, tb, ob]
            for _ in range(repeat):
                timings.append(m.dispatch([(pipes["blur_h"], [pb, wb, ib, tb]), (pipes["blur_v"], [pb, wb, tb, ob])], n))
            result = m.read(ob, F32, n).reshape(h, w)
            rows = _rows(h, sample_rows)
            ref = ref_blur(img, wts, rows)
            check = _compare(result if rows is None else result[rows], ref, True, 0, 0)
        elif kernel == "matmul":
            mm, kk, nn = int(p["m"]), int(p["k"]), int(p["n"])
            rng = np.random.default_rng(int(p.get("seed", 1)))
            a = rng.standard_normal((mm, kk)).astype(F32)
            b = rng.standard_normal((kk, nn)).astype(F32)
            prm = np.array([mm, kk, nn], F32)
            need(4 * (mm * kk + kk * nn + mm * nn))
            pb, ab, bb, cb = m.buffer(prm), m.buffer(a), m.buffer(b), m.buffer(nbytes=mm * nn * 4)
            bufs += [pb, ab, bb, cb]
            for _ in range(repeat):
                timings.append(m.dispatch([(pipes["matmul"], [pb, ab, bb, cb])], mm * nn))
            result = m.read(cb, F32, mm * nn).reshape(mm, nn)
            rows = _rows(mm, sample_rows)
            sel = slice(None) if rows is None else rows
            exact = a[sel].astype(np.float64) @ b.astype(np.float64)
            # Any float32 summation order satisfies |error| <= gamma_k * (|A| |B|), gamma_k = k u / (1 - k u).
            u = 2.0 ** -24
            gamma = kk * u / (1 - kk * u)
            bound = gamma * (np.abs(a[sel]).astype(np.float64) @ np.abs(b).astype(np.float64))
            err = np.abs(result[sel].astype(np.float64) - exact)
            check = {"mode": "float32 error bound gamma_k*|A||B|", "values": int(err.size),
                     "max_error_over_bound": float((err / np.maximum(bound, 1e-300)).max()),
                     "violations": int((err > bound).sum()), "ok": bool((err <= bound).all())}
        elif kernel == "particles":
            nparts = int(p["count"])
            rng = np.random.default_rng(int(p.get("seed", 1)))
            pos = rng.uniform(-1, 1, 2 * nparts).astype(F32)
            vel = rng.uniform(-0.1, 0.1, 2 * nparts).astype(F32)
            steps = int(p.get("steps", 100))
            prm = np.array([nparts, steps, p.get("dt", 0.01), p.get("k", 1.0), p.get("damping", 0.999)], F32)
            need(4 * 4 * nparts)
            pb, posb, velb = m.buffer(prm), m.buffer(pos), m.buffer(vel)
            bufs += [pb, posb, velb]
            timings.append(m.dispatch([(pipes["particles"], [pb, posb, velb])], nparts))
            if repeat > 1:
                out["note"] = "particles integrates in place, so it runs once per request"
            result = m.read(posb, F32, 2 * nparts).reshape(-1, 2)
            idx = None if sample_rows is None else np.unique(np.linspace(0, nparts - 1, sample_rows * 64).astype(np.int64))
            ref_p, _ = ref_particles(pos, vel, steps, *[float(v) for v in prm[2:5]], idx=idx)
            check = _compare(result if idx is None else result[idx], ref_p, True, 0, 0)
        walls = sorted(w_ for w_, _ in timings)
        gpus = sorted(g for _, g in timings)
        out["dispatch_wall_s"] = round(walls[len(walls) // 2], 6)
        out["gpu_kernel_s"] = round(gpus[len(gpus) // 2], 6)
        out["runs"] = len(timings)
        out["validation"] = dict(check, scope="full" if sample_rows is None else f"{sample_rows} sampled rows")
        out["result"] = _stats(result)
        out["gpu_buffer_mib"] = round(sum(inputs.values()) / 2**20, 2)
        if not check["ok"]:
            out["error"] = "GPU result failed validation against the NumPy float32 reference"
        elif req.get("save"):
            data, lo, hi = result, p.get("range_min"), p.get("range_max")
            reg = req.get("region")
            if reg:  # only this part is saved and transferred; 16/8-bit scaling uses the whole result's range
                if req.get("format") in ("raw16", "png16", "png8"):
                    lo = float(result.min()) if lo is None else lo
                    hi = float(result.max()) if hi is None else hi
                data = result[reg[1]:reg[3], reg[0]:reg[2]]
            out["saved"] = _save(data, os.path.basename(req["save"]), req.get("format", "npy"), lo, hi)
            if reg:
                out["saved"]["region"] = reg
    finally:
        m.release(*bufs)
    out["total_s"] = round(time.perf_counter() - t0, 4)
    return out


def cpu_reference(req):
    """The NumPy float32 reference on the CPU for the same request (fallback and benchmarks)."""
    p = req.get("params", {})
    k = req["kernel"]
    t = time.perf_counter()
    if k == "fbm":
        r = ref_fbm(int(p["width"]), int(p["height"]), int(p.get("octaves", 6)), int(p.get("seed", 1)),
                    float(p.get("scale", 0.01)), float(p.get("offset_x", 0)), float(p.get("offset_y", 0)))
    elif k == "mandelbrot":
        w, h = int(p["width"]), int(p["height"])
        x0, y0, x1, y1 = p.get("bounds", [-2.0, -1.2, 0.8, 1.2])
        r = ref_mandelbrot(w, h, int(p.get("max_iter", 256)), F32(x0), F32(y0), F32((x1 - x0) / w), F32((y1 - y0) / h))
    elif k == "distance_field":
        r = ref_distance(int(p["width"]), int(p["height"]), np.asarray(p["points"], F32))
    else:
        raise ValueError(f"no CPU reference runner for {k}")
    return {"kernel": k, "device": "cpu (NumPy float32)", "total_s": round(time.perf_counter() - t, 4),
            "result": _stats(r)}
