"""Metal backend: request validation (float64 refused, no source accepted), the task code
treats requests as data, and the NumPy float32 references are self-consistent. The GPU
kernels themselves run only on the iPad (see check_mcp.py --metal)."""
import ast
import json
import os
import unittest

from helpers import ROOT  # noqa: F401
import metal_backend as mb

try:
    import numpy as np
    import sys
    sys.path.insert(0, str(mb.MODULE.parent))
    import ipad_metal as im
except ImportError:  # the relay venv has no NumPy
    np = None


class ValidationTests(unittest.TestCase):
    def test_float64_is_refused_not_converted(self):
        with self.assertRaisesRegex(mb.MetalRequestError, "float64 work is never converted"):
            mb.validate("fbm", {"width": 8, "height": 8}, precision="float64")

    def test_only_predefined_kernels(self):
        with self.assertRaisesRegex(mb.MetalRequestError, "unknown kernel"):
            mb.validate("custom", {})
        with self.assertRaisesRegex(mb.MetalRequestError, "unknown parameters"):
            mb.validate("fbm", {"width": 8, "height": 8, "source": "kernel void f() {}"})

    def test_parameter_limits(self):
        bad = [("fbm", {"width": 0, "height": 8}), ("fbm", {"width": 8192, "height": 8192}),
               ("fbm", {"width": 8, "height": 8, "seed": 2**24}), ("fbm", {"width": True, "height": 8}),
               ("fbm", {"width": 8.5, "height": 8}), ("matmul", {"m": 4096, "k": 2, "n": 2}),
               ("distance_field", {"width": 8, "height": 8, "points": []}),
               ("distance_field", {"width": 8, "height": 8, "points": [[1]]}),
               ("mandelbrot", {"width": 8, "height": 8, "bounds": [1, 0, 0, 1]}),
               ("particles", {"count": 10**8})]
        for kernel, params in bad:
            with self.assertRaises(mb.MetalRequestError, msg=(kernel, params)):
                mb.validate(kernel, params)
        with self.assertRaises(mb.MetalRequestError):
            mb.validate("matmul", {"m": 2, "k": 2, "n": 2}, fmt="raw16")
        with self.assertRaises(Exception):
            mb.validate("fbm", {"width": 8, "height": 8}, save="relay-token.npy")
        with self.assertRaises(Exception):
            mb.validate("fbm", {"width": 8, "height": 8}, save="../x.npy")

    def test_defaults_are_explicit(self):
        r = mb.validate("fbm", {"width": 64, "height": 32})
        self.assertEqual(r["precision"], "float32")
        self.assertEqual(r["params"], {"width": 64, "height": 32, "octaves": 6, "seed": 1, "scale": 0.01,
                                       "offset_x": 0.0, "offset_y": 0.0})

    def test_task_code_carries_the_request_as_data(self):
        r = mb.validate("blur", {"width": 8, "height": 8, "input": "a'b.npy".replace("'", "")}, save="o.npy")
        r["params"]["note"] = "'); import os; os.system('x'); ('"  # even a hostile string stays a literal
        code = mb.task_code("ipad_metal_0123456789ab.py", "run", r)
        tree = ast.parse(code)
        loads = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "loads"]
        self.assertEqual(len(loads), 1)
        self.assertEqual(json.loads(loads[0].args[0].value), r)
        self.assertTrue(code.startswith("import numpy\n"))  # a-Shell: NumPy before anything else
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "system"])

    def test_module_name_follows_content(self):
        data, sha, name = mb.module()
        self.assertEqual(name, f"ipad_metal_{sha[:12]}.py")
        self.assertIn(b"fp contract(off)", data)
        self.assertNotIn(b"setFastMathEnabled:\", True", data)


@unittest.skipIf(np is None, "NumPy not installed in this interpreter")
class ReferenceTests(unittest.TestCase):
    def test_sampled_rows_equal_full_rows(self):
        rows = im._rows(37, 5)
        full = im.ref_fbm(41, 37, 5, 3, 0.05, 1.5, -2.0)
        np.testing.assert_array_equal(im.ref_fbm(41, 37, 5, 3, 0.05, 1.5, -2.0, rows), full[rows])
        m = im.ref_mandelbrot(40, 30, 64, -2.0, -1.2, 0.07, 0.08)
        np.testing.assert_array_equal(im.ref_mandelbrot(40, 30, 64, -2.0, -1.2, 0.07, 0.08, im._rows(30, 4)),
                                      m[im._rows(30, 4)])
        img = full.astype(np.float32)
        w = np.array([0.25, 0.5, 0.25], np.float32)
        b = im.ref_blur(img, w)
        np.testing.assert_array_equal(im.ref_blur(img, w, rows), b[rows])
        pts = np.array([[1, 2], [30, 20.5]], np.float32)
        np.testing.assert_array_equal(im.ref_distance(41, 37, pts, rows), im.ref_distance(41, 37, pts)[rows])

    def test_references_are_float32_and_sane(self):
        h = im.ref_fbm(64, 64, 6, 1, 0.02)
        self.assertEqual(h.dtype, np.float32)
        self.assertTrue(0.0 <= h.min() and h.max() < 1.0)
        d = im.ref_distance(16, 16, np.array([[0, 0]], np.float32))
        self.assertEqual(d[0, 0], 0.0)
        self.assertAlmostEqual(float(d[3, 4]), 5.0, places=6)
        self.assertEqual(int(im.ref_mandelbrot(1, 1, 50, 0.0, 0.0, 0.1, 0.1)[0, 0]), 50)  # 0 is in the set
        self.assertEqual(int(im.ref_mandelbrot(1, 1, 50, 2.0, 2.0, 0.1, 0.1)[0, 0]), 1)
        p, v = im.ref_particles(np.ones(4, np.float32), np.zeros(4, np.float32), 10, 0.01, 1.0, 1.0)
        self.assertEqual(p.dtype, np.float32)
        self.assertTrue((p < 1).all())

    def test_compare(self):
        a = np.array([1.0, 2.0], np.float32)
        self.assertTrue(im._compare(a, a.copy(), True, 0, 0)["ok"])
        self.assertFalse(im._compare(a, a + np.float32(1e-3), True, 0, 0)["ok"])
        nxt = np.nextafter(a, np.float32(10))
        c = im._compare(nxt, a, False, 3 * 2.0 ** -23, 0)
        self.assertTrue(c["ok"])
        self.assertEqual(c["max_ulp"], 1)
        self.assertFalse(im._compare(a * np.float32(1.01), a, False, 3 * 2.0 ** -23, 0)["ok"])

    def test_cpu_reference_is_deterministic(self):
        req = mb.validate("fbm", {"width": 32, "height": 16, "seed": 9})
        a, b = im.cpu_reference(req), im.cpu_reference(req)
        self.assertEqual(a["result"]["sha256"], b["result"]["sha256"])
        self.assertEqual(a["result"]["shape"], [16, 32])

    def test_run_refuses_float64_on_the_device_side_too(self):
        with self.assertRaisesRegex(ValueError, "float32 only"):
            im.run({"kernel": "fbm", "precision": "float64", "params": {}})
        with self.assertRaisesRegex(ValueError, "unknown kernel"):
            im.run({"kernel": "shell", "params": {}})


if __name__ == "__main__":
    unittest.main()
