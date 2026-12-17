"""Capability registry built from execution tests, not module detection.

Each capability is a small real computation with a checked answer. Results are stored per
device with a timestamp and an environment fingerprint (Python, platform, install path and
every installed distribution with its version). A stored result is used only while the
fingerprint matches and it is younger than max_age; otherwise the device must be re-tested.

Risky imports run in their own group, so a hang in one (as seen with GeoPandas) cannot hide
the others. Each test saves its result as a checkpoint as soon as it finishes, so results
survive a timeout and can be recovered with the group's task id.
"""
import json
import time
from pathlib import Path

import relay_config

FINGERPRINT = r'''
import hashlib, json, os, platform, sys
try:
    import importlib.metadata as md
    dists = sorted(f"{d.metadata['Name']}=={d.version}" for d in md.distributions())
except Exception:
    dists = []
parts = [sys.version, platform.machine(), sys.platform, os.path.dirname(os.__file__)] + dists
print(json.dumps({"fingerprint": hashlib.sha256("|".join(parts).encode()).hexdigest()[:20],
                  "python": sys.version.split()[0], "machine": platform.machine(), "packages": len(dists)}))
'''

_TESTS = r'''
import json, time
RESULTS = {}


def run(name, fn):
    stage(name)
    t = time.perf_counter()
    try:
        info = fn() or {}
        RESULTS[name] = dict(ok=True, seconds=round(time.perf_counter() - t, 4), **info)
    except BaseException as e:  # a failed capability is a result, not a crash
        RESULTS[name] = {"ok": False, "seconds": round(time.perf_counter() - t, 4),
                         "error": (type(e).__name__ + ": " + str(e))[:300]}
    checkpoint_save(CKPT, RESULTS)


def numpy_linalg():
    import numpy as np
    a = np.array([[3.0, 1.0], [1.0, 2.0]])
    x = np.linalg.solve(a, [9.0, 8.0])
    assert np.allclose(x, [2.0, 3.0])
    r = np.random.default_rng(42).integers(0, 1000, 5).tolist()
    return {"version": np.__version__, "rng_check": r}


def scipy_spatial():
    import numpy as np, scipy
    from scipy.spatial import cKDTree
    from scipy.optimize import linear_sum_assignment
    from scipy.ndimage import distance_transform_edt
    d, i = cKDTree([[0, 0], [5, 5], [9, 0]]).query([[4, 4], [8, 1]])
    assert i.tolist() == [1, 2]
    rows, cols = linear_sum_assignment([[4, 1, 3], [2, 0, 5], [3, 2, 2]])
    assert cols.tolist() == [1, 0, 2]
    g = np.ones((5, 5)); g[2, 2] = 0
    assert distance_transform_edt(g)[0, 0] == 8 ** 0.5
    return {"version": scipy.__version__}


def scipy_milp():
    import numpy as np
    from scipy.optimize import milp, LinearConstraint, Bounds
    res = milp(c=[-1, -2], constraints=LinearConstraint([[1, 1]], ub=[4]), integrality=[1, 1],
               bounds=Bounds([0, 0], [3, 3]))
    assert res.success and np.allclose(res.x, [1, 3])
    return {}


def shapely_basic():
    import shapely
    from shapely.geometry import Polygon, LineString
    a = Polygon([(0, 0), (2, 0), (2, 2), (0, 2)])
    b = Polygon([(1, 1), (3, 1), (3, 3), (1, 3)])
    assert abs(a.intersection(b).area - 1.0) < 1e-12
    assert abs(LineString([(0, 0), (3, 4)]).length - 5.0) < 1e-12
    return {"version": shapely.__version__}


def shapely2_vectorized():
    import shapely
    polys = shapely.polygons([[(0, 0), (1, 0), (1, 1), (0, 1)], [(1, 0), (2, 0), (2, 1), (1, 1)]])
    assert abs(shapely.union_all(polys).area - 2.0) < 1e-12
    return {"version": shapely.__version__}


def networkx_routing():
    import networkx as nx
    g = nx.Graph()
    g.add_weighted_edges_from([("a", "b", 1), ("b", "c", 2), ("a", "c", 5)])
    assert nx.shortest_path(g, "a", "c", weight="weight") == ["a", "b", "c"]
    return {"version": nx.__version__}


def sklearn_knn():
    import sklearn
    from sklearn.neighbors import KNeighborsClassifier
    m = KNeighborsClassifier(1).fit([[0], [10]], [0, 1])
    assert m.predict([[2], [9]]).tolist() == [0, 1]
    return {"version": sklearn.__version__}


def pyproj_transform():
    import pyproj
    x, y = pyproj.Transformer.from_crs(4326, 3857, always_xy=True).transform(0.0, 0.0)
    assert abs(x) < 1e-6 and abs(y) < 1e-6
    return {"version": pyproj.__version__}


def rasterio_rasterize():
    import rasterio
    from rasterio import features
    from rasterio.transform import from_origin
    shape = {"type": "Polygon", "coordinates": [[(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)]]}
    arr = features.rasterize([(shape, 1)], out_shape=(4, 4), transform=from_origin(0, 4, 1, 1))
    assert int(arr.sum()) == 4
    return {"version": rasterio.__version__}


def pillow_array():
    import numpy as np, PIL
    from PIL import Image
    a = (np.arange(64, dtype=np.uint8).reshape(8, 8))
    assert np.array_equal(np.asarray(Image.fromarray(a)), a)
    return {"version": PIL.__version__}


def pandas_basic():
    import pandas as pd
    df = pd.DataFrame({"k": ["a", "b", "a"], "v": [1, 2, 3]})
    assert df.groupby("k")["v"].sum().to_dict() == {"a": 4, "b": 2}
    import io
    assert pd.read_csv(io.StringIO("x,y\n1,2\n"))["y"].tolist() == [2]
    return {"version": pd.__version__}


def geopandas_basic():
    import geopandas as gpd
    from shapely.geometry import Point
    s = gpd.GeoSeries([Point(0, 0), Point(3, 4)])
    assert abs(s.distance(Point(0, 0)).iloc[1] - 5.0) < 1e-12
    return {"version": gpd.__version__}


def metal_device():
    import ctypes
    metal = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
    metal.MTLCreateSystemDefaultDevice.restype = ctypes.c_void_p
    assert metal.MTLCreateSystemDefaultDevice()
    return {}


for _name in NAMES:
    run(_name, globals()[_name])
print(json.dumps(RESULTS))
'''

GROUPS = {
    "core": ["numpy_linalg", "scipy_spatial", "scipy_milp", "shapely_basic", "shapely2_vectorized",
             "networkx_routing", "sklearn_knn", "pyproj_transform", "rasterio_rasterize",
             "pillow_array", "metal_device"],
    "tables": ["pandas_basic"],
    "gis_tables": ["geopandas_basic"],
}
ALL = [name for names in GROUPS.values() for name in names]


def test_code(names, checkpoint):
    unknown = set(names) - set(ALL)
    if unknown:
        raise ValueError(f"unknown capability tests: {sorted(unknown)}")
    return f"NAMES = {list(names)!r}\nCKPT = {checkpoint!r}\n" + _TESTS


class Registry:
    def __init__(self, path=None):
        self.path = Path(path) if path else relay_config.home() / "capabilities.json"

    def load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def record(self, device, fingerprint, results, environment=None):
        data = self.load()
        entry = data.get(device, {})
        if entry.get("fingerprint") != fingerprint:
            entry = {"fingerprint": fingerprint, "results": {}}
        entry["environment"] = environment or entry.get("environment")
        now = time.time()
        for name, result in results.items():
            entry["results"][name] = dict(result, tested_at=now)
        entry["updated"] = now
        data[device] = entry
        self.save(data)
        return entry

    def entry(self, device, fingerprint=None, max_age_s=7 * 86400):
        """Return the device's results, or None when missing, stale or for another environment."""
        entry = self.load().get(device)
        if not entry:
            return None
        if fingerprint and entry.get("fingerprint") != fingerprint:
            return None
        if time.time() - entry.get("updated", 0) > max_age_s:
            return None
        return entry

    def has(self, device, capability, fingerprint=None, max_age_s=7 * 86400):
        """True or False from a valid test, None when untested or stale."""
        entry = self.entry(device, fingerprint, max_age_s)
        if not entry or capability not in entry["results"]:
            return None
        return bool(entry["results"][capability].get("ok"))


def probe_device(device, run_code, fingerprint_code_runner, registry=None, groups=None, task_prefix="cap"):
    """Test a device. run_code(code, task_id) -> outcome dict (executor.run_ipad or run_local style);
    fingerprint_code_runner(code) -> stdout. Returns the stored entry."""
    from ipad_commands import new_task_id
    registry = registry or Registry()
    env = json.loads(fingerprint_code_runner(FINGERPRINT))
    results = {}
    for group in groups or GROUPS:
        tid = f"{task_prefix}-{group}-{new_task_id()}"
        outcome = run_code(test_code(GROUPS[group], tid), tid)
        if outcome.get("outcome") == "completed":
            results.update(json.loads(outcome["stdout"].strip().splitlines()[-1]))
        else:
            for name in GROUPS[group]:
                results[name] = {"ok": False, "error": f"group {group} ended {outcome.get('outcome')}: "
                                                       f"{outcome.get('error') or ''}"[:300],
                                 "stage": outcome.get("stage"), "task_id": tid}
    return registry.record(device, env["fingerprint"], results, env)
