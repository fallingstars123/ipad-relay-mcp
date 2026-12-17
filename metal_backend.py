"""PC side of the iPad Metal backend: validates requests, keeps the kernel module on the iPad
(uploaded once per version, addressed by its SHA-256), builds the task code and reads results.

Only the predefined kernels in metal/ipad_metal.py can run. Requests carry parameters, never
Metal source. Precision is float32 and stated in every result; a float64 request is refused.
"""
import hashlib
import json
import os
from pathlib import Path

import relay_config
import transfer

MODULE = Path(__file__).resolve().parent / "metal" / "ipad_metal.py"
KERNELS = ("fbm", "distance_field", "blur", "matmul", "mandelbrot", "particles")
FORMATS = ("npy", "r32", "raw16", "png16", "png8")
MAX_PIXELS = 4096 * 4096
MAX_MATMUL = 2048
MAX_PARTICLES = 4_000_000


class MetalRequestError(ValueError):
    pass


def module():
    data = MODULE.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    return data, sha, f"ipad_metal_{sha[:12]}.py"


def _int(params, key, lo, hi, default=None):
    v = params.get(key, default)
    if v is None:
        raise MetalRequestError(f"'{key}' is required")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v or not lo <= v <= hi:
        raise MetalRequestError(f"'{key}' must be an integer from {lo} to {hi}")
    return int(v)


def _num(params, key, lo, hi, default):
    v = params.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise MetalRequestError(f"'{key}' must be a number from {lo} to {hi}")
    return float(v)


def validate(kernel, params=None, precision="float32", validate_mode="sample", sample_rows=16, save=None,
             fmt="npy", repeat=1, max_mib=768, region=None):
    """Return a clean request dict or raise MetalRequestError. Nothing is converted silently."""
    if precision != "float32":
        raise MetalRequestError("The iPad GPU has no float64; Metal kernels run in float32 only. float64 work "
                                "is never converted: run it on a CPU (compute_local or compute_remote).")
    if kernel not in KERNELS:
        raise MetalRequestError(f"unknown kernel '{kernel}'; available: {', '.join(KERNELS)}")
    p = dict(params or {})
    clean = {}
    if kernel in ("fbm", "distance_field", "blur", "mandelbrot"):
        clean["width"] = _int(p, "width", 1, 8192)
        clean["height"] = _int(p, "height", 1, 8192)
        if clean["width"] * clean["height"] > MAX_PIXELS:
            raise MetalRequestError(f"at most {MAX_PIXELS} pixels per request; split larger grids into tiles")
    if kernel in ("fbm", "blur"):
        clean["octaves"] = _int(p, "octaves", 1, 16, 6 if kernel == "fbm" else 5)
        clean["seed"] = _int(p, "seed", 0, 2**24 - 1, 1)
        clean["scale"] = _num(p, "scale", 1e-6, 1e3, 0.01)
    if kernel == "fbm":
        clean["offset_x"] = _num(p, "offset_x", -1e6, 1e6, 0.0)
        clean["offset_y"] = _num(p, "offset_y", -1e6, 1e6, 0.0)
    if kernel == "blur":
        clean["radius"] = _int(p, "radius", 1, 32, 4)
        clean["sigma"] = _num(p, "sigma", 0.1, 64.0, max(clean["radius"] / 2.0, 0.5))
        if "input" in p:
            clean["input"] = transfer.check_remote_name(p["input"])
    if kernel == "distance_field":
        pts = p.get("points")
        if not isinstance(pts, list) or not 1 <= len(pts) <= 65536:
            raise MetalRequestError("'points' must be a list of 1 to 65536 [x, y] pairs (pixel units)")
        try:
            clean["points"] = [[float(a), float(b)] for a, b in pts]
        except (TypeError, ValueError):
            raise MetalRequestError("each point must be [x, y]") from None
    if kernel == "mandelbrot":
        clean["max_iter"] = _int(p, "max_iter", 1, 100000, 256)
        b = p.get("bounds", [-2.0, -1.2, 0.8, 1.2])
        if not (isinstance(b, list) and len(b) == 4 and all(isinstance(v, (int, float)) for v in b)
                and b[0] < b[2] and b[1] < b[3]):
            raise MetalRequestError("'bounds' must be [x0, y0, x1, y1] with x0 < x1 and y0 < y1")
        clean["bounds"] = [float(v) for v in b]
    if kernel == "matmul":
        for k in ("m", "k", "n"):
            clean[k] = _int(p, k, 1, MAX_MATMUL)
        clean["seed"] = _int(p, "seed", 0, 2**31 - 1, 1)
    if kernel == "particles":
        clean["count"] = _int(p, "count", 1, MAX_PARTICLES)
        clean["steps"] = _int(p, "steps", 1, 100000, 100)
        clean["seed"] = _int(p, "seed", 0, 2**31 - 1, 1)
        clean["dt"] = _num(p, "dt", 1e-6, 1.0, 0.01)
        clean["k"] = _num(p, "k", 0.0, 1e3, 1.0)
        clean["damping"] = _num(p, "damping", 0.0, 1.0, 0.999)
    for key in ("range_min", "range_max"):
        if key in p:
            clean[key] = _num(p, key, -1e30, 1e30, 0.0)
    unknown = set(p) - set(clean) - {"input"}
    if unknown:
        raise MetalRequestError(f"unknown parameters for {kernel}: {', '.join(sorted(unknown))}")
    if validate_mode not in ("sample", "full"):
        raise MetalRequestError("validate must be 'sample' or 'full'")
    if fmt not in FORMATS:
        raise MetalRequestError(f"format must be one of {FORMATS}")
    if fmt in ("raw16", "png16", "png8") and kernel in ("matmul", "particles"):
        raise MetalRequestError(f"{fmt} is an image format; use npy or r32 for {kernel}")
    req = {"kernel": kernel, "params": clean, "precision": "float32", "validate": validate_mode,
           "sample_rows": max(1, min(int(sample_rows), 4096)), "repeat": max(1, min(int(repeat), 20)),
           "max_mib": max(16, min(float(max_mib), 4096)), "format": fmt}
    if save:
        req["save"] = transfer.check_remote_name(save)
    if region is not None:
        if kernel not in ("fbm", "distance_field", "blur", "mandelbrot"):
            raise MetalRequestError("region applies to image kernels (fbm, distance_field, blur, mandelbrot)")
        if not save:
            raise MetalRequestError("region selects what is saved and transferred; give save_as or a Unity asset")
        try:
            x0, y0, x1, y1 = (int(v) for v in region)
        except (TypeError, ValueError):
            raise MetalRequestError("region must be [x0, y0, x1, y1] in pixels") from None
        if not (0 <= x0 < x1 <= clean["width"] and 0 <= y0 < y1 <= clean["height"]):
            raise MetalRequestError(f"region must lie within the {clean['width']}x{clean['height']} result "
                                    "with x0 < x1 and y0 < y1")
        req["region"] = [x0, y0, x1, y1]
    return req


def cache_key(req):
    """Key for a finished, validated result kept on the PC: kernel, parameters, format, region and
    the exact kernel module. None when the result depends on an uploaded input file."""
    if "input" in req["params"]:
        return None
    _, sha, _ = module()
    key = {"kernel": req["kernel"], "params": req["params"], "format": req["format"],
           "region": req.get("region"), "module": sha}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:32]


class ResultCache:
    """Validated GPU results already brought to the PC, so an identical request needs neither the
    GPU nor a transfer. Each entry is checked against its SHA-256 when read. Oldest entries go
    first once the cache exceeds IPAD_RELAY_METAL_CACHE_MB (default 256)."""

    def __init__(self, root=None, max_bytes=None):
        self.root = Path(root) if root else relay_config.home() / "metal-cache"
        self.max_bytes = max_bytes if max_bytes is not None else int(
            relay_config.number("IPAD_RELAY_METAL_CACHE_MB", 256, 0, 65536) * 2**20)

    def get(self, key):
        data_f, meta_f = self.root / f"{key}.bin", self.root / f"{key}.json"
        try:
            meta = json.loads(meta_f.read_text(encoding="utf-8"))
            data = data_f.read_bytes()
        except (OSError, ValueError):
            return None
        if hashlib.sha256(data).hexdigest() != meta.get("sha256"):
            for f in (data_f, meta_f):
                f.unlink(missing_ok=True)
            return None
        os.utime(data_f)
        return data, meta

    def put(self, key, data, meta):
        if self.max_bytes <= 0 or len(data) > self.max_bytes:
            return False
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f"{key}.bin.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, self.root / f"{key}.bin")
        (self.root / f"{key}.json").write_text(json.dumps(dict(meta, sha256=hashlib.sha256(data).hexdigest())),
                                              encoding="utf-8")
        files = sorted(self.root.glob("*.bin"), key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in files)
        while total > self.max_bytes and files:
            f = files.pop(0)
            total -= f.stat().st_size
            f.unlink(missing_ok=True)
            f.with_suffix(".json").unlink(missing_ok=True)
        return True


def task_code(module_name, action, req=None):
    """Task source for the iPad. NumPy is imported first (a-Shell). The request travels as a
    JSON string literal, so it is data, never code."""
    payload = repr(json.dumps(req or {}))
    return (
        "import numpy\n"
        "import json, os, sys\n"
        "work = os.path.expanduser('~/Documents/.ipad-relay-work')\n"
        f"if not os.path.exists(os.path.join(work, {module_name!r})):\n"
        "    print(json.dumps({'error': 'module missing', 'missing_module': True}))\n"
        "    raise SystemExit(0)\n"
        "sys.path.insert(0, work)\n"
        f"M = __import__({module_name[:-3]!r})\n"
        f"req = json.loads({payload})\n"
        "try:\n"
        f"    out = M.{action}(req) if {action!r} != 'capabilities' else M.capabilities()\n"
        "except (ValueError, MemoryError) as exc:\n"
        "    out = {'error': type(exc).__name__ + ': ' + str(exc)}\n"
        "print(json.dumps(out))\n"
    )


def local_code(req):
    """Task source for the PC (CPU fallback): the same NumPy float32 reference."""
    return (
        "import numpy\n"
        "import json, sys\n"
        f"sys.path.insert(0, {str(MODULE.parent)!r})\n"
        "import ipad_metal as M\n"
        f"print(json.dumps(M.cpu_reference(json.loads({repr(json.dumps(req))}))))\n"
    )


CPU_FALLBACK = ("fbm", "mandelbrot", "distance_field")


def parse(stdout):
    lines = (stdout or "").strip().splitlines()
    if not lines:
        return None
    try:
        return json.loads(lines[-1])
    except ValueError:
        return None


class Backend:
    """Holds which module versions are known to be on the iPad (per server process)."""

    def __init__(self):
        self.present = set()

    def ensure(self, transport):
        data, sha, name = module()
        if name in self.present:
            return name, False
        listing = transfer.list_workspace(transport)
        names = [f["name"] for f in listing.get("files", [])]
        if name not in names:
            transfer.upload_bytes(transport, data, name)
            old = [n for n in names if n.startswith("ipad_metal_") and n.endswith(".py") and n != name]
            if old:  # earlier versions of the module are no longer used
                transfer.cleanup(transport, names=old)
            self.present.add(name)
            return name, True
        self.present.add(name)
        return name, False

    def forget(self):
        self.present.clear()
