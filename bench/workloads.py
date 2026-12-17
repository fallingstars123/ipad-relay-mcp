"""Benchmark workloads: synthetic, seeded, and runnable on the PC and the iPad.

Each workload is Python source that prints one JSON summary line. Only parameters and seeds
go to the device and only compact summaries come back, as recommended for real offloading.
Needs NumPy; some need SciPy or networkx (listed in `requires`, names from the capability
registry). `exact` keys must match bit for bit across devices; the others are compared with
`rel_tol`.
"""

_MATRIX = """
import json
import numpy as np
rng = np.random.default_rng(11)
n = 600
a = rng.random((n, n))
b = rng.random((n, n))
c = a @ b
x = np.linalg.solve(a + n * np.eye(n), b[:, 0])
print(json.dumps({"trace": float(np.trace(c)), "fro": float(np.linalg.norm(c)), "x_sum": float(x.sum())}))
"""

_MONTE_CARLO = """
import json
import numpy as np
rng = np.random.default_rng(12)
inside, batch, batches = 0, 1_000_000, 8
for _ in range(batches):
    xy = rng.random((batch, 2))
    inside += int((np.einsum("ij,ij->i", xy, xy) <= 1.0).sum())
print(json.dumps({"inside": inside, "n": batch * batches, "pi": 4 * inside / (batch * batches)}))
"""

_INTEGRATION = """
import json
import numpy as np
n = 4_000_000  # even number of intervals
x = np.linspace(0.0, 10.0, n + 1)
f = np.exp(-x * x) * np.cos(3 * x)
h = 10.0 / n
s = h / 3 * (f[0] + f[-1] + 4 * f[1:-1:2].sum() + 2 * f[2:-1:2].sum())
print(json.dumps({"integral": float(s), "points": n + 1}))
"""

# Vehicle turning clearance: a rectangle sweeps a 90-degree arc of radius R in N_SEG poses;
# clearance is the smallest distance between the vehicle outline and obstacle edges.
# Segment counts, the clearance margin and the borderline band are fixed parameters.
_GEOMETRY_COMMON = """
import json, math
import numpy as np
R, LENGTH, WIDTH, MARGIN, BAND = 12.0, 10.0, 2.5, 0.30, 0.05
rng = np.random.default_rng(14)
theta = np.linspace(0.0, math.pi / 2, N_SEG + 1)
# obstacle edges: a jagged inner curb inside the turn
ang = np.sort(rng.uniform(-0.2, math.pi / 2 + 0.2, M_EDGES + 1))
rad = R - WIDTH / 2 - 1.2 + rng.normal(0.0, 0.25, M_EDGES + 1)
pts = np.stack([rad * np.cos(ang), rad * np.sin(ang)], axis=1)
obs_a, obs_b = pts[:-1], pts[1:]
# vehicle outline per pose (4 corners), heading tangent to the arc
local = np.array([[-LENGTH / 2, -WIDTH / 2], [LENGTH / 2, -WIDTH / 2], [LENGTH / 2, WIDTH / 2], [-LENGTH / 2, WIDTH / 2]])
cx, cy = R * np.cos(theta), R * np.sin(theta)
hx, hy = -np.sin(theta), np.cos(theta)
corners = np.empty((N_SEG + 1, 4, 2))
corners[:, :, 0] = cx[:, None] + local[None, :, 0] * hx[:, None] - local[None, :, 1] * hy[:, None]
corners[:, :, 1] = cy[:, None] + local[None, :, 0] * hy[:, None] + local[None, :, 1] * hx[:, None]
"""

_GEOMETRY_REPORT = """
clear = np.asarray(clear)
fail = int((clear < MARGIN).sum())
border = int(((clear >= MARGIN) & (clear < MARGIN + BAND)).sum())
print(json.dumps({"poses": N_SEG + 1, "edges": M_EDGES, "min_clearance": float(clear.min()),
                  "argmin_pose": int(clear.argmin()), "below_margin": fail, "borderline": border}))
"""

_GEOMETRY_VECTOR = """
def pt_seg(p, a, b):
    # distance from points p (..., 2) to segments a-b (..., 2), broadcasting
    ab = b - a
    t = np.clip(((p - a) * ab).sum(-1) / np.maximum((ab * ab).sum(-1), 1e-300), 0.0, 1.0)
    d = p - (a + t[..., None] * ab)
    return np.sqrt((d * d).sum(-1))

def cross(o, a, b):
    return (a[..., 0] - o[..., 0]) * (b[..., 1] - o[..., 1]) - (a[..., 1] - o[..., 1]) * (b[..., 0] - o[..., 0])

def pose_clearance(cs):
    # cs: (k, 4, 2) vehicle corners; returns (k,) min distance to all obstacle edges
    va = cs[:, :, None, :]
    vb = np.roll(cs, -1, axis=1)[:, :, None, :]
    oa, ob = obs_a[None, None], obs_b[None, None]
    d = np.minimum(np.minimum(pt_seg(va, oa, ob), pt_seg(vb, oa, ob)),
                   np.minimum(pt_seg(oa, va, vb), pt_seg(ob, va, vb)))
    hit = ((cross(va, vb, oa) * cross(va, vb, ob) < 0) & (cross(oa, ob, va) * cross(oa, ob, vb) < 0))
    d = np.where(hit, 0.0, d)
    return d.min(axis=(1, 2))

clear = np.concatenate([pose_clearance(corners[i:i + CHUNK]) for i in range(0, N_SEG + 1, CHUNK)])
"""

_GEOMETRY_LOOPS = """
def pt_seg(px, py, ax, ay, bx, by):
    abx, aby = bx - ax, by - ay
    den = abx * abx + aby * aby
    t = 0.0 if den == 0 else max(0.0, min(1.0, ((px - ax) * abx + (py - ay) * aby) / den))
    dx, dy = px - (ax + t * abx), py - (ay + t * aby)
    return math.sqrt(dx * dx + dy * dy)

def cross(ox, oy, ax, ay, bx, by):
    return (ax - ox) * (by - oy) - (ay - oy) * (bx - ox)

A, B, C = obs_a.tolist(), obs_b.tolist(), corners.tolist()
clear = []
for cs in C:
    best = float("inf")
    for k in range(4):
        (ax, ay), (bx, by) = cs[k], cs[(k + 1) % 4]
        for (ox, oy), (qx, qy) in zip(A, B):
            if (cross(ax, ay, bx, by, ox, oy) * cross(ax, ay, bx, by, qx, qy) < 0 and
                    cross(ox, oy, qx, qy, ax, ay) * cross(ox, oy, qx, qy, bx, by) < 0):
                d = 0.0
            else:
                d = min(pt_seg(ax, ay, ox, oy, qx, qy), pt_seg(bx, by, ox, oy, qx, qy),
                        pt_seg(ox, oy, ax, ay, bx, by), pt_seg(qx, qy, ax, ay, bx, by))
            if d < best:
                best = d
    clear.append(best)
"""


def geometry(n_seg, m_edges, method="vector", chunk=None):
    head = f"N_SEG, M_EDGES, CHUNK = {n_seg}, {m_edges}, {chunk or n_seg + 1}\n"
    body = _GEOMETRY_VECTOR if method == "vector" else _GEOMETRY_LOOPS
    return head + _GEOMETRY_COMMON + body + _GEOMETRY_REPORT


_DISTANCE_FIELD = """
import json
import numpy as np
from scipy import ndimage
rng = np.random.default_rng(15)
n = 768
yy, xx = np.mgrid[0:n, 0:n]
free = np.ones((n, n), dtype=bool)
for cx, cy, r in zip(rng.integers(0, n, 60), rng.integers(0, n, 60), rng.integers(4, 30, 60)):
    free &= (xx - cx) ** 2 + (yy - cy) ** 2 > r * r
dist = ndimage.distance_transform_edt(free)
print(json.dumps({"max": float(dist.max()), "mean": float(dist.mean()), "near_px": int((dist < 5).sum()),
                  "obstacle_px": int((~free).sum())}))
"""

_RASTER_OVERLAP = """
import hashlib, json, math
import numpy as np
rng = np.random.default_rng(16)
n, polys, verts = 600, 60, 12
yy, xx = np.mgrid[0:n, 0:n] + 0.5
cover = np.zeros((n, n), dtype=np.int32)
areas = []
for _ in range(polys):
    cx, cy = rng.uniform(60, n - 60, 2)
    ang = np.sort(rng.uniform(0, 2 * math.pi, verts))
    rad = rng.uniform(20, 70, verts)
    px, py = cx + rad * np.cos(ang), cy + rad * np.sin(ang)
    inside = np.zeros((n, n), dtype=bool)
    for i in range(verts):  # even-odd rule
        x1, y1, x2, y2 = px[i], py[i], px[(i + 1) % verts], py[(i + 1) % verts]
        if y1 == y2:
            continue
        crosses = ((y1 > yy) != (y2 > yy)) & (xx < (x2 - x1) * (yy - y1) / (y2 - y1) + x1)
        inside ^= crosses
    areas.append(int(inside.sum()))
    cover += inside
print(json.dumps({"covered_px": int((cover > 0).sum()), "overlap_px": int((cover > 1).sum()),
                  "max_depth": int(cover.max()),
                  "areas_sha256": hashlib.sha256(np.array(areas, dtype=np.int64).tobytes()).hexdigest()}))
"""

_KNN = """
import hashlib, json
import numpy as np
from scipy.spatial import cKDTree
rng = np.random.default_rng(17)
pts = rng.random((200_000, 2))
q = rng.random((50_000, 2))
d, idx = cKDTree(pts).query(q, k=8)
print(json.dumps({"mean_d": float(d.mean()), "max_d": float(d.max()),
                  "idx_sha256": hashlib.sha256(idx.astype(np.int64).tobytes()).hexdigest()}))
"""

_BOOTSTRAP = """
import json
import numpy as np
rng = np.random.default_rng(18)
data = rng.lognormal(0.0, 0.8, 20_000)
means = []
for _ in range(20):  # 2000 resamples in batches of 100 keep memory small
    idx = rng.integers(0, data.size, (100, data.size))
    means.append(data[idx].mean(axis=1))
means = np.concatenate(means)
lo, hi = np.percentile(means, [2.5, 97.5])
print(json.dumps({"mean": float(data.mean()), "ci_low": float(lo), "ci_high": float(hi), "resamples": int(means.size)}))
"""

_ALLOCATION = """
import hashlib, json
import numpy as np
rng = np.random.default_rng(19)
groups, total, reps = 2000, 1_000_000, 200
checks = 0
for _ in range(reps):
    w = rng.random(groups)
    quota = w / w.sum() * total
    base = np.floor(quota).astype(np.int64)
    left = total - int(base.sum())
    order = np.lexsort((np.arange(groups), -(quota - base)))  # largest remainder, stable ties
    base[order[:left]] += 1
    checks += int(base.sum() == total)
print(json.dumps({"reps_ok": checks, "last_sha256": hashlib.sha256(base.tobytes()).hexdigest(),
                  "last_max": int(base.max())}))
"""

_ROUTING = """
import json
import networkx as nx
import numpy as np
rng = np.random.default_rng(20)
g = nx.grid_2d_graph(120, 120)
w = rng.uniform(1.0, 5.0, g.number_of_edges())
for (u, v), weight in zip(sorted(g.edges()), w):
    g[u][v]["w"] = float(weight)
dist = nx.single_source_dijkstra_path_length(g, (0, 0), weight="w")
far = max(dist, key=lambda k: (dist[k], k))
print(json.dumps({"nodes": len(dist), "total": sum(dist.values()), "far": list(far), "far_d": dist[far]}))
"""

_IMAGE = """
import json
import numpy as np
rng = np.random.default_rng(21)
n, sigma = 1024, 3.0
img = rng.random((n, n))
f = np.fft.fftfreq(n)
kernel = np.exp(-2 * (np.pi * sigma) ** 2 * (f[:, None] ** 2 + f[None, :] ** 2))
blur = np.fft.ifft2(np.fft.fft2(img) * kernel).real
gx = np.zeros_like(blur)
gy = np.zeros_like(blur)
gx[:, 1:-1] = blur[:, 2:] - blur[:, :-2]
gy[1:-1, :] = blur[2:, :] - blur[:-2, :]
mag = np.hypot(gx, gy)
print(json.dumps({"blur_mean": float(blur.mean()), "blur_std": float(blur.std()), "grad_max": float(mag.max())}))
"""

_AGGREGATION = """
import hashlib, json
import numpy as np
rng = np.random.default_rng(22)
rows, keys = 6_000_000, 10_000
k = rng.integers(0, keys, rows)
v = rng.integers(0, 1000, rows)
sums = np.bincount(k, weights=v, minlength=keys).astype(np.int64)
counts = np.bincount(k, minlength=keys)
print(json.dumps({"total": int(sums.sum()), "max_group": int(sums.argmax()), "min_count": int(counts.min()),
                  "sums_sha256": hashlib.sha256(sums.tobytes()).hexdigest()}))
"""


def mandelbrot(rows=912):
    return f"""
import json
import numpy as np
ROWS = {int(rows)}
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
print(json.dumps({{"count": count, "rows_per_chunk": ROWS}}))
"""


WORKLOADS = {
    "matrix": dict(code=_MATRIX, category="matrix", exact=[], rel_tol=1e-9, requires=["numpy_linalg"]),
    "monte_carlo": dict(code=_MONTE_CARLO, category="Monte Carlo", exact=["inside", "n"], rel_tol=0,
                        requires=[]),
    "integration": dict(code=_INTEGRATION, category="numerical integration", exact=["points"], rel_tol=1e-9,
                        requires=[]),
    "turning_clearance": dict(code=geometry(1440, 1500, chunk=96), category="computational geometry",
                              exact=["poses", "edges", "argmin_pose", "below_margin", "borderline"],
                              rel_tol=1e-9, requires=[]),
    "distance_field": dict(code=_DISTANCE_FIELD, category="static distance field",
                           exact=["near_px", "obstacle_px"], rel_tol=1e-12, requires=["scipy_spatial"]),
    "raster_overlap": dict(code=_RASTER_OVERLAP, category="raster generation / polygon overlap",
                           exact=["covered_px", "overlap_px", "max_depth", "areas_sha256"], rel_tol=0,
                           requires=[]),
    "knn": dict(code=_KNN, category="spatial index / nearest neighbour", exact=["idx_sha256"], rel_tol=1e-12,
                requires=["scipy_spatial"]),
    "bootstrap": dict(code=_BOOTSTRAP, category="statistical resampling / bootstrap CI", exact=["resamples"],
                      rel_tol=1e-9, requires=[]),
    "integer_allocation": dict(code=_ALLOCATION, category="integer allocation",
                               exact=["reps_ok", "last_sha256", "last_max"], rel_tol=0, requires=[]),
    "routing": dict(code=_ROUTING, category="network routing", exact=["nodes", "far"], rel_tol=1e-9,
                    requires=["networkx_routing"]),
    "image": dict(code=_IMAGE, category="image processing", exact=[], rel_tol=1e-9, requires=[]),
    "aggregation": dict(code=_AGGREGATION, category="large aggregation",
                        exact=["total", "max_group", "min_count", "sums_sha256"], rel_tol=0, requires=[]),
    "mandelbrot": dict(code=mandelbrot(912), category="original benchmark (Mandelbrot)", exact=["count"],
                       rel_tol=0, requires=[]),
}
