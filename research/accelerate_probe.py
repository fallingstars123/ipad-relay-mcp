"""Check which Apple compute frameworks Python in a-Shell can reach, and time Accelerate BLAS
against NumPy's bundled BLAS. Prints one JSON line. Run on the iPad."""
import ctypes
import json
import time

import numpy as np

out = {"numpy": np.__version__}
objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
objc.objc_getClass.restype = ctypes.c_void_p
objc.objc_getClass.argtypes = [ctypes.c_char_p]
frameworks = {
    "Metal": ("/System/Library/Frameworks/Metal.framework/Metal", b"MTLCompileOptions"),
    "MetalPerformanceShaders": ("/System/Library/Frameworks/MetalPerformanceShaders.framework/MetalPerformanceShaders",
                                b"MPSMatrixMultiplication"),
    "CoreML": ("/System/Library/Frameworks/CoreML.framework/CoreML", b"MLModel"),
    "Accelerate": ("/System/Library/Frameworks/Accelerate.framework/Accelerate", None),
}
libs = {}
for name, (path, cls) in frameworks.items():
    try:
        libs[name] = ctypes.CDLL(path)
        out[name] = {"loaded": True, "class_found": bool(objc.objc_getClass(cls)) if cls else None}
    except OSError as exc:
        out[name] = {"loaded": False, "error": str(exc)[:200]}
try:
    import numpy._core._multiarray_umath as mu  # noqa: F401
    cfg = np.show_config(mode="dicts")
    out["numpy_blas"] = {k: cfg["Build Dependencies"]["blas"].get(k) for k in ("name", "version")}
except Exception as exc:
    out["numpy_blas"] = {"error": str(exc)[:200]}

acc = libs.get("Accelerate")
if acc is not None:
    for prefix, dtype, ctype in (("s", np.float32, ctypes.c_float), ("d", np.float64, ctypes.c_double)):
        fn = getattr(acc, f"cblas_{prefix}gemm")
        P = ctypes.c_void_p
        fn.argtypes = [ctypes.c_int] * 6 + [ctype, P, ctypes.c_int, P, ctypes.c_int, ctype, P, ctypes.c_int]
        fn.restype = None
        rng = np.random.default_rng(3)
        for n in (512, 1024):
            a = rng.random((n, n)).astype(dtype)
            b = rng.random((n, n)).astype(dtype)
            c = np.zeros((n, n), dtype=dtype)

            def accel():
                fn(101, 111, 111, n, n, n, 1.0, a.ctypes.data, n, b.ctypes.data, n, 0.0, c.ctypes.data, n)

            times = {}
            for label, call in (("accelerate", accel), ("numpy", lambda: a @ b)):
                call()
                runs = []
                for _ in range(3):
                    t = time.perf_counter()
                    call()
                    runs.append(time.perf_counter() - t)
                times[label] = sorted(runs)[1]
            ref = a.astype(np.float64) @ b.astype(np.float64)
            err = float(np.abs(c - ref).max() / np.abs(ref).max())
            out[f"{prefix}gemm_{n}"] = {"accelerate_s": times["accelerate"], "numpy_s": times["numpy"],
                                         "speedup": times["numpy"] / times["accelerate"],
                                         "gflops_accelerate": 2 * n ** 3 / times["accelerate"] / 1e9,
                                         "max_rel_err_vs_float64": err}
print(json.dumps(out))
