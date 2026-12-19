"""Unity build monitoring, log analysis, recommendations, build planning, admission, the
build orchestrator (with a stand-in editor, never real Unity) and safe asset placement."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

from helpers import ROOT  # noqa: F401
import unity_assets
import unity_build as ub

GiB = 2**30
MiB = 2**20


class EnvCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["IPAD_RELAY_HOME"] = str(self.root / "home")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        self.tmp.cleanup()

    def project(self, name="Proj", version="6000.3.23f1"):
        p = self.root / name
        (p / "ProjectSettings").mkdir(parents=True)
        (p / "Assets").mkdir()
        (p / "ProjectSettings" / "ProjectVersion.txt").write_text(
            f"m_EditorVersion: {version}\nm_EditorVersionWithRevision: {version} (abc)\n", encoding="utf-8")
        return p


class ClassificationTests(unittest.TestCase):
    def test_command_line(self):
        cmd = ('"C:\\Program Files\\Unity\\Hub\\Editor\\6000.3.23f1\\Editor\\Unity.exe" -batchmode -quit '
               '-projectPath "D:\\My Projects\\Game" -buildTarget WebGL -executeMethod Build.WebGL '
               '-logFile "D:\\logs\\b.log" -job-worker-count 4 -timestamps')
        f = ub.parse_command_line(cmd)
        self.assertTrue(f["batchmode"] and f["is_build"] and f["timestamps"])
        self.assertEqual(f["projectpath"], "D:\\My Projects\\Game")
        self.assertEqual((f["buildtarget"], f["job-worker-count"]), ("WebGL", "4"))
        self.assertFalse(ub.parse_command_line('Unity.exe -batchmode -logFile x.log')["is_build"])
        self.assertFalse(ub.parse_command_line('Unity.exe -projectPath p').get("batchmode"))
        self.assertEqual(ub.parse_command_line(None), {})

    def test_roles(self):
        self.assertEqual(ub.role_of("wasm-opt.exe"), "wasm_opt")
        self.assertEqual(ub.role_of("UnityShaderCompiler.exe"), "shader_compiler")
        self.assertEqual(ub.role_of("node.exe", r"C:\U\Editor\Data\PlaybackEngines\WebGLSupport\BuildTools\Emscripten"
                                                r"\node\node.exe"), "node")
        self.assertIsNone(ub.role_of("node.exe", r"C:\Program Files\nodejs\node.exe"))
        self.assertIsNone(ub.role_of("chrome.exe"))

    def test_stage_prefers_the_latest_tool(self):
        self.assertEqual(ub.stage_from_roles(["bee", "clang", "il2cpp"]), "C++ compilation")
        self.assertEqual(ub.stage_from_roles(["bee", "wasm_opt", "python"]), "wasm-opt optimization")
        self.assertIsNone(ub.stage_from_roles([]))

    def test_idle_persistent_tools_do_not_mark_a_stage(self):
        procs = [(1, "shader_compiler"), (2, "bee"), (3, "clang")]
        before = {1: 0, 2: 0, 3: 0}
        idle = ub.active_roles(procs, before, {1: 10, 2: 10, 3: 0}, 1.0)
        self.assertEqual(idle, ["clang"])  # a short-lived tool counts by being alive
        busy = ub.active_roles(procs, before, {1: 5_000_000, 2: 0, 3: 0}, 1.0)
        self.assertIn("shader_compiler", busy)
        self.assertEqual(ub.stage_from_roles(busy), "C++ compilation")


LOG = """\
Start importing Assets/Textures/a.png using Guid(0123) (TextureImporter) -> (artifact id: 'x') in 0.01 seconds
Asset Pipeline Refresh (id=1): Total: 2.1 seconds
[  10/1422  0s] Csc Library/Bee/artifacts/1900b0aE.dag/Assembly-CSharp.dll (+2 others)
[ 200/1422  7s] ILPostProcess Library/Bee/artifacts/1900b0aE.dag/post-processed/Assembly-CSharp.dll
[ 900/1422 12s] C_WebGL_wasm Library/Bee/artifacts/WebGL/il2cpp/C:/Users/someone/Game/Lump.cpp
[1400/1422 95s] Link_WebGL_wasm Library/Bee/artifacts/WebGL/build/debug_WebGL_wasm/build.js
[1420/1422 40s] WasmOpt Library/Bee/artifacts/WebGL/build.wasm
ExitCode: 4 Duration: 0s100ms
Build Finished, Result: Success.
Exiting batchmode successfully now!
"""

TS_LOG = """\
2026-12-16T10:00:00.000Z|0x1|[   1/10  0s] Csc Library/a.dll
2026-12-16T10:00:30.500Z|0x1|[   5/10 30s] C_WebGL_wasm x.cpp
2026-12-16T10:01:30.500Z|0x1|[  10/10 60s] Link_WebGL_wasm build.js
"""


class LogTests(unittest.TestCase):
    def test_bee_categories_markers_results_and_redaction(self):
        a = ub.analyze_log(LOG.splitlines(True))
        self.assertEqual(a["bee_actions"]["C# compilation"], 1)
        self.assertEqual(a["bee_actions"]["C# IL post-processing"], 1)
        self.assertEqual(a["bee_actions"]["C++ compilation"], 1)
        self.assertEqual(a["bee_actions"]["linking"], 1)
        self.assertEqual(a["bee_actions"]["wasm-opt optimization"], 1)
        self.assertEqual(a["slowest_bee_actions"][0]["seconds"], 95)
        self.assertEqual(a["markers"]["asset import"], 1)
        self.assertIn("Success", a["results"])
        self.assertEqual(a["nonzero_tool_exit_codes"], [4])
        self.assertEqual(a["timestamps"], "none")
        self.assertNotIn("someone", json.dumps(a))
        self.assertEqual([s["stage"] for s in a["stage_sequence"]][:2], ["asset import", "asset refresh"])

    def test_timestamped_log_gives_durations(self):
        a = ub.analyze_log(TS_LOG.splitlines(True))
        self.assertEqual(a["timestamps"], "log (-timestamps)")
        self.assertAlmostEqual(a["duration_s"], 90.5, places=1)
        self.assertEqual([s["stage"] for s in a["stage_sequence"]], ["C# compilation", "C++ compilation", "linking"])

    def test_monitor_read_times(self):
        lines = LOG.splitlines(True)
        a = ub.analyze_log(lines, [100.0 + i for i in range(len(lines))])
        self.assertEqual(a["timestamps"], "monitor read times")
        self.assertEqual(a["duration_s"], len(lines) - 1)


def samples():
    out = []
    t = 1000.0
    plan = [("C# compilation", 3 * GiB, 9 * GiB, 5)] + [("C++ compilation", 4 * GiB, 11 * GiB, 10)] + \
        [("wasm-opt optimization", 8 * GiB, 15 * GiB, 8)] + [("C# compilation", 3 * GiB, 9 * GiB, 2)]
    for stage, tree, used, n in plan:
        for i in range(n):
            out.append({"t": t, "stage": stage, "system_used": used + i * MiB, "available": 16 * GiB - used,
                        "load_percent": 100.0 * used / (16 * GiB), "commit_total": used + 10 * GiB,
                        "commit_limit": 40 * GiB, "tree_private": tree + i * MiB, "tree_ws": tree // 2,
                        "tree_private_ws": None, "processes": 10,
                        "by_role": {"editor": {"count": 1, "private_bytes": 3 * GiB, "working_set_bytes": 0},
                                    "wasm_opt": {"count": 1, "private_bytes": tree - 3 * GiB,
                                                 "working_set_bytes": 0}}})
            t += 1.0
    return out


class ProfileTests(unittest.TestCase):
    def test_summary_peaks_per_stage(self):
        s = ub.summarize(samples())
        self.assertEqual(s["samples"], 25)
        self.assertEqual(s["peak_tree_private_stage"], "wasm-opt optimization")
        self.assertEqual(s["peak_tree_private_bytes"], 8 * GiB + 7 * MiB)
        self.assertEqual(set(s["stages"]), {"C# compilation", "C++ compilation", "wasm-opt optimization"})
        self.assertEqual(s["stages"]["wasm-opt optimization"]["peak_tree_private_mib"], 8 * 1024 + 7)
        self.assertEqual([x["stage"] for x in s["timeline"]],
                         ["C# compilation", "C++ compilation", "wasm-opt optimization", "C# compilation"])
        self.assertEqual(s["stages"]["C# compilation"]["seconds"], 4 + 1)  # two visits: 4 s + 1 s
        self.assertEqual(ub.summarize([])["samples"], 0)

    def test_recommendations(self):
        builds = [{"is_batch_build": True, "interactive": False, "private_bytes": 5 * GiB, "project": "a"},
                  {"is_batch_build": True, "interactive": False, "private_bytes": 3 * GiB, "project": "b"}]
        tips = ub.recommend(builds, ub.summarize(samples()), {"commit_headroom": GiB, "load_percent": 93},
                            {"level": "CRITICAL"})
        text = json.dumps(tips)
        self.assertIn("one after another", text)
        self.assertIn("wasm-opt", text)
        self.assertIn("commit", text)
        self.assertTrue(all(t["priority"] in ("high", "medium", "low", "info") for t in tips))
        self.assertNotIn("kill", text.lower())
        calm = ub.recommend([], None, {"commit_headroom": 20 * GiB, "load_percent": 40}, {"level": "NORMAL"})
        self.assertEqual(calm[0]["priority"], "info")


class PlanTests(EnvCase):
    def test_disabled_until_projects_are_listed(self):
        p = self.project()
        os.environ.pop("IPAD_RELAY_UNITY_PROJECTS", None)
        with self.assertRaisesRegex(ub.BuildError, "disabled"):
            ub.plan(p, "webgl", execute_method="B.Run")
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(self.root / "Other")
        with self.assertRaisesRegex(ub.BuildError, "not in"):
            ub.plan(p, "webgl", execute_method="B.Run")

    def test_plan_uses_documented_flags_only(self):
        p = self.project()
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(p)
        os.environ["IPAD_RELAY_UNITY_EDITOR"] = sys.executable
        spec = ub.plan(p, "webgl", execute_method="Builds.WebGL", job_worker_count=4, emcc_cores=2)
        a = spec["args"]
        for flag in ("-batchmode", "-quit", "-projectPath", "-buildTarget", "-logFile", "-executeMethod",
                     "-job-worker-count", "-timestamps"):
            self.assertIn(flag, a)
        self.assertEqual(a[a.index("-buildTarget") + 1], "webgl")
        self.assertEqual(spec["unity_version"], "6000.3.23f1")
        self.assertEqual(spec["env"], {"EMCC_CORES": "2"})
        self.assertIn("EXPERIMENTAL", spec["env_note"])
        self.assertTrue(any("job workers only" in n for n in spec["notes"]))
        prof = ub.plan(p, "win64", build_profile="Assets/Settings/Build Profiles/Win.asset", output="Builds/Win/g.exe")
        self.assertIn("-activeBuildProfile", prof["args"])
        self.assertIn("-build", prof["args"])

    def test_bad_requests(self):
        p = self.project()
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(p)
        os.environ["IPAD_RELAY_UNITY_EDITOR"] = sys.executable
        for kw in ({"execute_method": "B.Run", "build_profile": "x"}, {}, {"build_profile": "x"},
                   {"execute_method": "B.Run; rm -rf"}, {"execute_method": "NoDot"}):
            with self.assertRaises(ub.BuildError, msg=kw):
                ub.plan(p, "webgl", **kw)
        with self.assertRaises(ub.BuildError):
            ub.plan(p, "android", execute_method="B.Run")
        (p / "ProjectSettings" / "ProjectVersion.txt").unlink()
        with self.assertRaisesRegex(ub.BuildError, "not a Unity project"):
            ub.plan(p, "webgl", execute_method="B.Run")

    def test_missing_editor(self):
        p = self.project(version="1234.5.6f1")
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(p)
        os.environ["IPAD_RELAY_UNITY_EDITOR"] = str(self.root / "nope.exe")
        os.environ["ProgramFiles"] = str(self.root)
        with self.assertRaisesRegex(ub.BuildError, "not found"):
            ub.plan(p, "webgl", execute_method="B.Run")

    def test_admission(self):
        mem = {"physical_available": 8 * GiB, "commit_headroom": 12 * GiB}
        self.assertEqual(ub.admit([], mem, {"level": "NORMAL"}, 6 * GiB), (True, []))
        ok, why = ub.admit([{"is_batch_build": True}], mem, {"level": "NORMAL"}, 6 * GiB)
        self.assertFalse(ok)
        self.assertIn("already running", why[0])
        self.assertFalse(ub.admit([], mem, {"level": "HIGH"}, 6 * GiB)[0])
        self.assertFalse(ub.admit([], {"physical_available": 6 * GiB, "commit_headroom": 6 * GiB}, None, 6 * GiB)[0])
        self.assertFalse(ub.admit([], {"physical_available": GiB // 2, "commit_headroom": 20 * GiB}, None, GiB)[0])

    def test_history_peak(self):
        home = Path(os.environ["IPAD_RELAY_HOME"]) / "unity-builds"
        home.mkdir(parents=True)
        for i, peak in enumerate((5 * GiB, 7 * GiB, 6 * GiB)):
            (home / f"b{i}.json").write_text(json.dumps({"project": "P", "target": "webgl",
                                                         "profile": {"peak_tree_private_bytes": peak}}))
        (home / "other.json").write_text(json.dumps({"project": "P", "target": "win64",
                                                     "profile": {"peak_tree_private_bytes": GiB}}))
        (home / "broken.json").write_text("{")
        self.assertEqual(ub.history_peak("P", "webgl"), (6 * GiB, "history", 3, 7 * GiB))
        est = ub.estimate("P", "webgl", {"peak_tree_private_mib": 100})
        self.assertEqual((est["source"], est["peak_bytes"]), ("history", int(7 * GiB * 1.1)))  # history wins
        self.assertIsNone(ub.history_peak("Q", "webgl"))


class WorkspaceTests(EnvCase):
    def write(self, spaces):
        f = self.root / "home" / "unity_workspaces.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"workspaces": spaces}), encoding="utf-8")

    def editor(self):
        e = self.root / "Editor" / "Unity.exe"  # no version resource: version check is skipped
        e.parent.mkdir(exist_ok=True)
        e.write_bytes(b"MZ stand-in")
        return e

    def test_workspace_authorizes_and_pins_its_editor(self):
        web = self.project("Web")
        os.environ.pop("IPAD_RELAY_UNITY_PROJECTS", None)
        os.environ["IPAD_RELAY_UNITY_EDITOR"] = str(self.root / "global-editor-not-used.exe")
        self.write({"web": {"project": str(web), "target": "webgl", "editor": str(self.editor()),
                            "execute_method": "Game.WebBuild.BuildBatch", "output": "Build/Web",
                            "output_env": "GAME_WEB_OUTPUT", "job_worker_count": 4,
                            "evidence": {"peak_tree_private_mib": 7911, "coverage": "partial",
                                         "note": "C++ stage not observed"}}})
        spec = ub.plan(workspace="web")
        self.assertEqual(spec["editor"], str(self.editor()))
        self.assertEqual(spec["args"][0], str(self.editor()))
        a = spec["args"]
        self.assertEqual(a[a.index("-executeMethod") + 1], "Game.WebBuild.BuildBatch")
        self.assertEqual(a[a.index("-job-worker-count") + 1], "4")
        self.assertTrue(spec["env"]["GAME_WEB_OUTPUT"].startswith(str(Path("Build/Web-"))))  # a new folder
        self.assertFalse(spec["output"]["exists"])
        self.assertEqual(spec["workspace"], "web")
        same = ub.plan(str(web), "webgl", execute_method="Game.WebBuild.BuildBatch")  # found by folder too
        self.assertEqual(same["editor"], str(self.editor()))
        est = ub.estimate(spec["project"], "webgl", spec["evidence"])
        self.assertEqual(est["source"], "workspace evidence")
        self.assertEqual(est["peak_bytes"], int(7911 * MiB * 1.15))
        self.assertIn("C++ stage not observed", est["basis"])
        with self.assertRaisesRegex(ub.BuildError, "match the workspace"):
            ub.plan(str(web), "win64", workspace="web")
        with self.assertRaisesRegex(ub.BuildError, "no workspace"):
            ub.plan(workspace="nope")

    def test_fixed_output_is_never_overwritten_by_default(self):
        win = self.project("Win")
        (win / "Build" / "Windows").mkdir(parents=True)
        (win / "Build" / "Windows" / "Game.exe").write_bytes(b"old build")
        self.write({"win": {"project": str(win), "target": "win64", "editor": str(self.editor()),
                            "execute_method": "Game.DemoBuild.BuildBatch", "output": "Build/Windows"}})
        spec = ub.plan(workspace="win")
        self.assertTrue(spec["output"]["exists"])
        self.assertTrue(spec["output"]["blocked"])
        self.assertEqual(spec["output"]["chosen_by"], "the build method (fixed)")
        with self.assertRaisesRegex(ub.BuildError, "fixed folder"):
            ub.plan(workspace="win", output="Build/Other")
        orch = ub.Orchestrator(None)
        job = {"spec": spec}
        self.assertFalse(orch._prepare_output(job))
        self.assertEqual(job["state"], "not started")
        self.assertEqual((win / "Build" / "Windows" / "Game.exe").read_bytes(), b"old build")
        kept = ub.plan(workspace="win", existing_output="keep_copy")
        job = {"spec": kept}
        self.assertTrue(orch._prepare_output(job))
        self.assertFalse((win / "Build" / "Windows").exists())
        self.assertEqual((Path(job["output_kept_as"]) / "Game.exe").read_bytes(), b"old build")

    def test_bad_workspace_files(self):
        p = self.project()
        for ws, msg in (({"project": str(p), "target": "ios", "execute_method": "A.B"}, "target"),
                        ({"project": str(p), "target": "webgl"}, "exactly one"),
                        ({"project": str(p), "target": "webgl", "execute_method": "A.B", "output": "../up"}, "inside"),
                        ({"project": str(p), "target": "webgl", "execute_method": "A.B", "output": "B",
                          "output_env": "PATH"}, "system"),
                        ({"project": str(p), "target": "webgl", "execute_method": "A.B", "token": "x"}, "unknown"),
                        ({"project": str(p), "target": "webgl", "execute_method": "A.B",
                          "evidence": {"peak_tree_private_mib": -1}}, "positive")):
            self.write({"w": ws})
            with self.assertRaisesRegex(ub.unity_workspaces.WorkspaceError, msg):
                ub.unity_workspaces.load()

    def test_editor_version_must_match(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        with self.assertRaisesRegex(ub.unity_workspaces.WorkspaceError, "Unity 3."):
            ub.unity_workspaces.check_editor(sys.executable, "6000.3.23f1")  # python.exe reports 3.x
        self.assertTrue(ub.unity_workspaces.exe_version(sys.executable).startswith("3."))


class AdmissionTests(EnvCase):
    def test_physical_memory_not_just_commit(self):
        cfg = ub.machine_profile("16gb")
        mem = {"physical_available": 5 * GiB, "commit_headroom": 40 * GiB}
        d = ub.admission([], mem, {"level": "NORMAL"}, 9 * GiB, cfg, paging=10)
        self.assertFalse(d["ok"])  # plenty of commit, but RAM would run out
        self.assertEqual(d["projected_available_mib"], -4 * 1024)
        self.assertTrue(any("physical memory" in r for r in d["reasons"]))
        ok = ub.admission([], {"physical_available": 12 * GiB, "commit_headroom": 40 * GiB}, {"level": "NORMAL"},
                          9 * GiB, cfg, paging=10)
        self.assertTrue(ok["ok"], ok["reasons"])
        names = [c["check"] for c in ok["checks"]]
        for n in ("one build at a time", "memory pressure below HIGH", "memory use not rising fast",
                  "physical memory after the build's expected private peak", "commit headroom", "not paging heavily"):
            self.assertIn(n, names)

    def test_paging_trend_and_open_project_wait(self):
        cfg = ub.machine_profile("16gb")
        mem = {"physical_available": 14 * GiB, "commit_headroom": 40 * GiB}
        self.assertTrue(ub.admission([], mem, {"level": "NORMAL"}, 4 * GiB, cfg, paging=5000)["ok"])  # RAM is ample
        low = {"physical_available": 2 * GiB, "commit_headroom": 40 * GiB}
        d = ub.admission([], low, {"level": "NORMAL"}, 0, cfg, paging=5000)
        self.assertIn("not paging heavily", [c["check"] for c in d["checks"] if not c["ok"]])
        self.assertEqual(ub.machine_profile("16gb", reserve_mib=100)["reserve_mib"], 512)  # never below 512
        os.environ["IPAD_RELAY_BUILD_RESERVE_MIB"] = "3000"
        self.assertEqual(ub.machine_profile("16gb")["commit_reserve_mib"], 3000)
        self.assertFalse(ub.admission([], mem, {"level": "NORMAL", "trend_points_per_min": 6.0}, 4 * GiB, cfg)["ok"])
        p = self.project()
        editor = [{"interactive": True, "project": str(p), "is_batch_build": False}]
        d = ub.admission(editor, mem, {"level": "NORMAL"}, 4 * GiB, cfg, project=str(p))
        self.assertFalse(d["ok"])
        self.assertIn("open in a Unity Editor", d["reasons"][0])
        std = ub.admission([], mem, {"level": "NORMAL", "trend_points_per_min": 6.0}, 4 * GiB, None, paging=5000)
        self.assertTrue(std["ok"])  # the standard profile does not use the trend or paging checks
        with self.assertRaises(ub.BuildError):
            ub.machine_profile("32gb")

    def test_default_webgl_estimate_is_8_gib(self):
        self.assertEqual(ub.estimate("Nowhere", "webgl")["peak_bytes"], 8 * GiB)
        self.assertEqual(ub.estimate("Nowhere", "win64")["source"], "assumed default")


class BeePhaseTests(EnvCase):
    def test_trace_phases_and_memory(self):
        p = self.project()
        bee = p / "Library" / "Bee"
        bee.mkdir(parents=True)
        t0 = time.time()
        us = lambda s: int((t0 + s) * 1e6)  # noqa: E731
        events = ['{ "cat":"", "pid":1, "tid":0, "ts":0, "ph":"M", "name":"process_name", "args": {} }']
        for i in range(6):  # 6 compiles, 3 at a time
            events.append('{ "pid":1, "tid":%d, "ts":%d, "dur":%d, "ph":"X", "name": "C_WebGL_wasm" }'
                          % (i % 3, us(1 + (i // 3) * 2), 2_000_000))
        events.append('{ "pid":1, "tid":0, "ts":%d, "dur":%d, "ph":"X", "name": "Link_WebGL_wasm" }' % (us(6), 4_000_000))
        events.append('{ "pid":1, "tid":0, "ts":%d, "dur":%d, "ph":"X", "name": "Link_WebGL_wasm" }' % (us(-500), 1000))
        (bee / "backend1.traceevents").write_text("\n,".join(events), encoding="utf-8")
        ph = ub.bee_phases(p, t0, t0 + 100)
        cpp, link = ph["C++ compilation (clang)"], ph["WebAssembly link + wasm-opt"]
        self.assertEqual((cpp["actions"], cpp["max_parallel"], cpp["wall_s"]), (6, 3, 4.0))
        self.assertEqual((link["actions"], link["wall_s"]), (1, 4.0))  # the old event is ignored
        samples = [{"t": t0 + s, "tree_private": (s + 1) * GiB, "available": (10 - s) * GiB,
                    "by_role": {"clang": {"count": 3 if s < 5 else 0}}, "pages_input_per_s": 10 * s}
                   for s in range(11)]
        ub.phase_memory(ph, samples)
        self.assertEqual(cpp["peak_tree_private_mib"], 6 * 1024)
        self.assertEqual(link["min_available_mib"], 0)
        self.assertEqual(cpp["max_processes_by_role"]["clang"], 3)

    def test_thread_recommendation(self):
        prof = {"largest_process_mib_by_role": {"clang": 900, "editor": 3400}, "max_concurrent_by_role": {"clang": 20}}
        rec = ub.recommend_threads(prof, 16 * GiB)
        self.assertEqual(rec["bee_build_threads"], int((16384 - 3400 - 2048 - 1024) // 900))
        self.assertIsNone(ub.recommend_threads({}, 16 * GiB))
        tips = json.dumps(ub.recommend([], prof, {"physical_total": 16 * GiB, "commit_headroom": 20 * GiB,
                                                  "load_percent": 50}, None))
        self.assertIn("bee_build_threads=11", tips)

    def test_gate_holds_heavy_tasks_during_compiler_stages(self):
        import pressure
        normal = {"level": "NORMAL"}
        self.assertIsNone(pressure.dispatch_gate(normal, 4)["max_peak_mib"])
        held = pressure.dispatch_gate(normal, 4, None, {"stage": "C++ compilation", "pause_heavy_local_tasks": True})
        self.assertEqual((held["local_workers"], held["include_optional"]), (1, False))
        self.assertEqual(held["held_for_build_stage"], "C++ compilation")
        free = pressure.dispatch_gate(normal, 4, None, {"stage": "C++ compilation", "pause_heavy_local_tasks": False})
        self.assertEqual(free["local_workers"], 4)


@unittest.skipUnless(os.name == "nt", "Windows only")
class OrchestratorTests(EnvCase):
    """Runs a stand-in 'editor' (Python) through the orchestrator. Real Unity is never started."""

    def stub(self):
        import winmon

        class Stub:
            process_details = staticmethod(winmon.process_details)
            descendants = staticmethod(winmon.descendants)
            pdh_sample = staticmethod(winmon.pdh_sample)
            private_working_sets = staticmethod(winmon.private_working_sets)

            @staticmethod
            def process_table():  # hide real Unity processes so the test never waits on them
                return {k: v for k, v in winmon.process_table().items() if v["name"].lower() != "unity.exe"}

            @staticmethod
            def memory_status():
                m = winmon.memory_status()
                m.update(physical_available=16 * GiB, commit_headroom=30 * GiB, load_percent=50.0)
                return m
        return Stub

    def test_builds_run_one_at_a_time_and_are_profiled(self):
        p = self.project()
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(p)
        script = self.root / "fake_unity.py"
        script.write_text("import sys, time\nlog = sys.argv[sys.argv.index('-logFile') + 1]\n"
                          "open(log, 'w').write('[1/2  0s] Csc a.dll\\nBuild Finished, Result: Success.\\n')\n"
                          "time.sleep(1.5)\n", encoding="utf-8")
        orch = ub.Orchestrator(self.stub(), None, poll_s=0.2)
        orch.MUTEX = "Local\\ipad-relay-unity-build-test-" + str(os.getpid())
        jobs = []
        for i in range(2):
            os.environ["IPAD_RELAY_UNITY_EDITOR"] = sys.executable
            spec = ub.plan(p, "webgl", execute_method="B.Run", log_file=str(self.root / f"b{i}.log"))
            spec["args"] = [sys.executable, str(script)] + spec["args"][1:]
            jobs.append(orch.submit(spec, max_wait_s=60))
            time.sleep(1.1)  # distinct build ids
        end = time.time() + 30
        while time.time() < end and any(j["state"] not in ("succeeded", "failed", "not started") for j in jobs):
            time.sleep(0.2)
        self.assertEqual([j["state"] for j in jobs], ["succeeded", "succeeded"])
        self.assertLessEqual(jobs[0]["finished"], jobs[1]["started"])  # never overlapped
        for j in jobs:
            self.assertEqual(j["exit_code"], 0)
            self.assertGreater(j["profile"]["samples"], 0)
            self.assertIn("Success", j["profile"]["log"]["results"])
            saved = Path(os.environ["IPAD_RELAY_HOME"]) / "unity-builds" / f"{j['id']}.json"
            self.assertTrue(saved.exists())
            self.assertEqual(j["estimate"]["source"], "assumed default" if j is jobs[0] else "history")
        status = orch.status()
        self.assertEqual(len(status), 2)

    def _keep_copy_job(self, script_body):
        win = self.project("Win")
        out = win / "Build" / "Windows"
        out.mkdir(parents=True)
        (out / "Game.exe").write_bytes(b"old build")
        editor = self.root / "Editor" / "Unity.exe"
        editor.parent.mkdir()
        editor.write_bytes(b"MZ stand-in")
        f = self.root / "home" / "unity_workspaces.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"workspaces": {"win": {
            "project": str(win), "target": "win64", "editor": str(editor),
            "execute_method": "Game.DemoBuild.BuildBatch", "output": "Build/Windows"}}}), encoding="utf-8")
        spec = ub.plan(workspace="win", existing_output="keep_copy", log_file=str(self.root / "w.log"))
        script = self.root / "fake_unity.py"
        script.write_text(script_body, encoding="utf-8")
        spec["args"] = [sys.executable, str(script), str(out)]
        orch = ub.Orchestrator(self.stub(), None, poll_s=0.1)
        orch.MUTEX = "Local\\ipad-relay-unity-build-test3-" + str(os.getpid()) + str(time.time())
        return orch, spec, out

    def _finish(self, job):
        end = time.time() + 30
        while time.time() < end and job["state"] not in ("succeeded", "failed", "not started"):
            time.sleep(0.1)
        if job["state"] != "not started":  # _restore_output (which may retry for seconds) runs before the final _save
            record = ub.relay_config.home() / "unity-builds" / f"{job['id']}.json"
            while time.time() < end:
                try:
                    if json.loads(record.read_text(encoding="utf-8"))["state"] == job["state"]:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)

    def test_keep_copy_is_put_back_when_the_build_fails(self):
        orch, spec, out = self._keep_copy_job(
            "import os, sys\nout = sys.argv[1]\nos.makedirs(out, exist_ok=True)\n"
            "open(os.path.join(out, 'partial.dll'), 'wb').write(b'half')\nsys.exit(3)\n")
        job = orch.submit(spec, max_wait_s=30)
        self._finish(job)
        self.assertEqual(job["state"], "failed")
        self.assertEqual((out / "Game.exe").read_bytes(), b"old build")  # previous output back in place
        failed = Path(job["output_restored"]["failed_output_kept_as"])
        self.assertEqual((failed / "partial.dll").read_bytes(), b"half")  # what the failed build wrote is kept
        self.assertFalse(Path(job["output_kept_as"]).exists())

    def test_keep_copy_is_put_back_when_unity_cannot_start_or_writes_nothing(self):
        orch, spec, out = self._keep_copy_job("import sys\nsys.exit(0)\n")  # exit 0, no output
        job = orch.submit(spec, max_wait_s=30)
        self._finish(job)
        self.assertEqual(job["state"], "failed")
        self.assertIn("no files", job["reasons"][0])
        self.assertEqual((out / "Game.exe").read_bytes(), b"old build")
        self.assertIsNone(job["output_restored"]["failed_output_kept_as"])
        spec2 = dict(spec, args=[str(self.root / "missing" / "Unity.exe")])
        spec2["output"] = dict(spec["output"])
        job = orch.submit(spec2, max_wait_s=30)
        self._finish(job)
        self.assertEqual(job["state"], "failed")
        self.assertIn("could not be started", job["reasons"][0])
        self.assertEqual((out / "Game.exe").read_bytes(), b"old build")
        self.assertIn("output_restored", job)

    def test_exit_zero_with_logged_failure_or_incomplete_output_restores(self):
        # writes a log that reports failure, exits 0 and leaves a complete-looking output
        body = ("import os, sys\nout = sys.argv[1]\nos.makedirs(os.path.join(out, 'Game_Data'), exist_ok=True)\n"
                "for n in ('Game.exe', 'UnityPlayer.dll'):\n    open(os.path.join(out, n), 'wb').write(b'new')\n"
                "open(os.environ['FAKE_LOG'], 'w').write('Build Finished, Result: Failure.\\n')\nsys.exit(0)\n")
        orch, spec, out = self._keep_copy_job(body)
        os.environ["FAKE_LOG"] = spec["log_file"]
        self.addCleanup(os.environ.pop, "FAKE_LOG", None)
        job = orch.submit(spec, max_wait_s=30)
        self._finish(job)
        self.assertEqual(job["state"], "failed")
        self.assertIn("log reports: Failure", job["reasons"][0])
        self.assertEqual((out / "Game.exe").read_bytes(), b"old build")
        # exit 0, no logged failure, but no UnityPlayer.dll and no _Data folder: incomplete
        orch, spec, out = self._keep_copy_job_again(
            "import os, sys\nout = sys.argv[1]\nos.makedirs(out, exist_ok=True)\n"
            "open(os.path.join(out, 'Game.exe'), 'wb').write(b'new')\nsys.exit(0)\n")
        job = orch.submit(spec, max_wait_s=30)
        self._finish(job)
        self.assertEqual(job["state"], "failed")
        self.assertIn("incomplete output", job["reasons"][0])
        self.assertEqual((out / "Game.exe").read_bytes(), b"old build")

    def _keep_copy_job_again(self, body):
        script = self.root / "fake_unity.py"
        script.write_text(body, encoding="utf-8")
        out = self.root / "Win" / "Build" / "Windows"
        spec = ub.plan(workspace="win", existing_output="keep_copy", log_file=str(self.root / "w2.log"))
        spec["args"] = [sys.executable, str(script), str(out)]
        orch = ub.Orchestrator(self.stub(), None, poll_s=0.1)
        orch.MUTEX = "Local\\ipad-relay-unity-build-test4-" + str(os.getpid()) + str(time.time())
        return orch, spec, out

    def test_complete_output_succeeds(self):
        body = ("import os, sys\nout = sys.argv[1]\nos.makedirs(os.path.join(out, 'Game_Data'), exist_ok=True)\n"
                "for n in ('Game.exe', 'UnityPlayer.dll'):\n    open(os.path.join(out, n), 'wb').write(b'new')\n"
                "sys.exit(0)\n")
        orch, spec, out = self._keep_copy_job(body)
        job = orch.submit(spec, max_wait_s=30)
        self._finish(job)
        self.assertEqual(job["state"], "succeeded", job.get("reasons"))
        self.assertEqual((out / "Game.exe").read_bytes(), b"new")
        self.assertTrue(Path(job["output_kept_as"]).exists())  # previous output kept, not deleted

    def test_check_output_webgl(self):
        root = self.root / "web"
        (root / "Build").mkdir(parents=True)
        self.assertTrue(ub.check_output("webgl", root))
        (root / "index.html").write_text("x")
        for n in ("W.loader.js", "W.wasm.br", "W.data.br", "W.framework.js.br"):
            (root / "Build" / n).write_bytes(b"x")
        self.assertEqual(ub.check_output("webgl", root), [])
        (root / "Build" / "W.wasm.br").write_bytes(b"")
        self.assertTrue(any("WebAssembly" in p for p in ub.check_output("webgl", root)))

    def test_move_retries_a_short_lock_and_reports_a_lasting_one(self):
        src, dst = self.root / "a", self.root / "b"
        src.mkdir()
        real, calls = os.replace, []

        def locked_twice(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError(5, "locked")
            return real(a, b)
        with mock.patch.object(ub.os, "replace", locked_twice):
            ub._move(src, dst)
        self.assertTrue(dst.is_dir() and not src.exists())
        with mock.patch.object(ub.os, "replace", side_effect=PermissionError(5, "locked")):
            with self.assertRaises(PermissionError):
                ub._move(dst, src, wait_s=0.2)
        self.assertTrue(dst.is_dir())

    def test_interrupted_build_is_recovered_on_start(self):
        out = self.root / "Win" / "Build" / "Windows"
        kept = out.with_name("Windows.prev-1")
        kept.mkdir(parents=True)
        (kept / "Game.exe").write_bytes(b"old build")
        out.mkdir(parents=True)
        (out / "half.dll").write_bytes(b"half")
        d = Path(os.environ["IPAD_RELAY_HOME"]) / "unity-builds"
        d.mkdir(parents=True, exist_ok=True)
        rec = {"id": "b1", "state": "running", "pid": 999999, "target": "win64", "output_kept_as": str(kept),
               "output_folder": str(out)}
        (d / "b1.json").write_text(json.dumps(rec), encoding="utf-8")
        stub = self.stub()
        stub.process_table = lambda: {}
        orch = ub.Orchestrator(stub, None, poll_s=0.1)
        self.assertEqual(orch.recovered[0]["state"], "interrupted")
        self.assertEqual((out / "Game.exe").read_bytes(), b"old build")
        moved = Path(orch.recovered[0]["output_restored"]["incomplete_output_kept_as"])
        self.assertEqual((moved / "half.dll").read_bytes(), b"half")
        self.assertEqual(json.loads((d / "b1.json").read_text(encoding="utf-8"))["state"], "interrupted")
        # a Unity process that is still alive is left alone
        rec2 = dict(rec, id="b2", pid=4242)
        (d / "b2.json").write_text(json.dumps(rec2), encoding="utf-8")
        stub.process_table = lambda: {4242: {"pid": 4242, "name": "Unity.exe"}}
        orch = ub.Orchestrator(stub, None, poll_s=0.1)
        self.assertEqual([r["state"] for r in orch.recovered], ["still running"])

    def test_waits_for_memory_and_gives_up_without_killing(self):
        p = self.project()
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(p)
        os.environ["IPAD_RELAY_UNITY_EDITOR"] = sys.executable
        stub = self.stub()

        class Tight(stub):
            @staticmethod
            def memory_status():
                m = stub.memory_status()
                m.update(commit_headroom=GiB)
                return m
        orch = ub.Orchestrator(Tight, None, poll_s=0.1)
        orch.MUTEX = "Local\\ipad-relay-unity-build-test2-" + str(os.getpid())
        spec = ub.plan(p, "webgl", execute_method="B.Run", log_file=str(self.root / "x.log"))
        spec["args"] = [sys.executable, "-c", "raise SystemExit('must not run')"]
        job = orch.submit(spec, max_wait_s=1)
        end = time.time() + 10
        while time.time() < end and job["state"] != "not started":
            time.sleep(0.1)
        self.assertEqual(job["state"], "not started")
        self.assertTrue(any("commit headroom" in r for r in job["reasons"]))
        self.assertNotIn("pid", job)


class BalancedAdmissionTests(EnvCase):
    """Resident (working-set) demand versus private memory and commit."""

    def test_summary_reports_resident_peak_and_drawdown(self):
        rows = [dict(r, tree_private_ws=r["tree_private"] // 2) for r in samples()]
        s = ub.summarize(rows)
        self.assertEqual(s["peak_tree_resident_bytes"], (8 * GiB + 7 * MiB) // 2)
        self.assertEqual(s["resident_source"], "private working set")
        self.assertEqual(s["max_physical_drawdown_bytes"], s["available_at_start_bytes"] - s["min_available_bytes"])

    def test_estimate_resident_from_evidence_or_assumed_equal(self):
        p = self.project()
        ev = {"peak_tree_private_mib": 7911, "peak_resident_mib": 4028, "coverage": "partial", "note": "x"}
        est = ub.estimate(p, "webgl", ev)
        self.assertEqual(est["resident_bytes"], int(4028 * MiB * 1.15))
        self.assertEqual(est["resident_source"], "workspace evidence")
        bare = ub.estimate(p, "webgl", {"peak_tree_private_mib": 7911, "coverage": "partial"})
        self.assertEqual(bare["resident_bytes"], bare["peak_bytes"])  # never lower without a measurement
        self.assertEqual(bare["resident_source"], "not measured")

    def test_balanced_uses_resident_only_when_calibrated(self):
        cfg = ub.machine_profile("16gb-balanced")
        self.assertEqual((cfg["reserve_mib"], cfg["commit_reserve_mib"]), (1536, 2048))
        mem = {"physical_available": 6 * GiB, "commit_headroom": 14 * GiB}
        private = 9 * GiB
        calibrated = {"bytes": 4 * GiB, "source": "workspace evidence", "floor_breaches": 0}
        d = ub.admission([], mem, {"level": "MODERATE"}, private, cfg, resident=calibrated)
        self.assertTrue(d["ok"], d["reasons"])
        self.assertEqual(d["physical_basis"], "resident")
        self.assertEqual(d["expected_private_mib"], 9 * 1024)
        # the conservative profile still waits in the same state
        self.assertFalse(ub.admission([], mem, {"level": "MODERATE"}, private, ub.machine_profile("16gb"),
                                      resident=calibrated)["ok"])
        # commit is never relaxed: the full private peak plus 2 GiB must fit
        tight = dict(mem, commit_headroom=10 * GiB)
        d = ub.admission([], tight, {"level": "MODERATE"}, private, cfg, resident=calibrated)
        self.assertIn("commit headroom", [c["check"] for c in d["checks"] if not c["ok"]])
        # no resident measurement, or a breached floor: back to the private check
        for r in ({"bytes": private, "source": "not measured", "floor_breaches": 0},
                  dict(calibrated, floor_breaches=1)):
            d = ub.admission([], mem, {"level": "MODERATE"}, private, cfg, resident=r)
            self.assertFalse(d["ok"])
            self.assertEqual(d["physical_basis"], "private")
            self.assertTrue(d["physical_basis_note"])
            # 1.75 GiB left would pass the calibrated floor but must fail fallback.
            borderline = dict(mem, physical_available=private + 1792 * ub.MiB)
            self.assertFalse(ub.admission([], borderline, {}, private, cfg, resident=r)["ok"])
            borderline["physical_available"] = private + 2 * GiB
            self.assertTrue(ub.admission([], borderline, {}, private, cfg, resident=r)["ok"])

    def test_floor_breach_in_history_disables_balanced(self):
        p = self.project()
        d = Path(os.environ["IPAD_RELAY_HOME"]) / "unity-builds"
        d.mkdir(parents=True)
        (d / "a.json").write_text(json.dumps({"project": str(p), "target": "webgl", "state": "succeeded",
                                              "profile": {"peak_tree_private_bytes": 8 * GiB,
                                                          "peak_tree_resident_bytes": 5 * GiB,
                                                          "physical_floor_breached": True}}), encoding="utf-8")
        est = ub.estimate(p, "webgl")
        self.assertEqual(est["resident_source"], "history")
        self.assertEqual(est["floor_breaches"], 1)
        self.assertEqual(ub.resident_of(est)["floor_breaches"], 1)

    def test_resident_evidence_is_validated(self):
        f = self.root / "home" / "unity_workspaces.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        p = self.project()
        f.write_text(json.dumps({"workspaces": {"w": {
            "project": str(p), "target": "webgl", "execute_method": "A.B",
            "evidence": {"peak_tree_private_mib": 100, "peak_resident_mib": 200}}}}), encoding="utf-8")
        with self.assertRaisesRegex(Exception, "peak_resident_mib"):
            ub.plan(workspace="w")


class AssetTests(EnvCase):
    def setUp(self):
        super().setUp()
        self.p = self.project()
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(self.p)

    def writer(self, data):
        return lambda path: Path(path).write_bytes(data)

    def test_refusals(self):
        for bad in ("Assets/../ProjectSettings/x.json", "ProjectSettings/x.json", "/abs/x.json", "C:/x.json",
                    "Assets/x.json.meta", "Assets/.hidden/x.json", "Assets/Tmp~/x.json", "Assets/x.exe", "Assets"):
            with self.assertRaises(unity_assets.AssetError, msg=bad):
                unity_assets.resolve(self.p, bad)
        os.environ["IPAD_RELAY_UNITY_PROJECTS"] = str(self.root / "elsewhere")
        with self.assertRaisesRegex(unity_assets.AssetError, "not in"):
            unity_assets.resolve(self.p, "Assets/x.json")
        os.environ.pop("IPAD_RELAY_UNITY_PROJECTS")
        with self.assertRaisesRegex(unity_assets.AssetError, "disabled"):
            unity_assets.resolve(self.p, "Assets/x.json")

    def test_create_unchanged_refuse_replace_keeps_meta(self):
        r = unity_assets.place(self.p, "Assets/Generated/h.raw", self.writer(b"one"))
        self.assertEqual(r["action"], "created")
        dest = self.p / "Assets" / "Generated" / "h.raw"
        meta = dest.with_name("h.raw.meta")
        meta.write_text("fileFormatVersion: 2\nguid: 0123456789abcdef0123456789abcdef\n", encoding="utf-8")
        meta_before = (meta.read_bytes(), meta.stat().st_mtime_ns)
        mtime = dest.stat().st_mtime_ns
        r = unity_assets.place(self.p, "Assets/Generated/h.raw", self.writer(b"one"))
        self.assertEqual(r["action"], "unchanged")
        self.assertEqual(dest.stat().st_mtime_ns, mtime)  # not rewritten: nothing for Unity to reimport
        with self.assertRaisesRegex(unity_assets.AssetError, "overwrite=True"):
            unity_assets.place(self.p, "Assets/Generated/h.raw", self.writer(b"two"))
        self.assertEqual(dest.read_bytes(), b"one")
        r = unity_assets.place(self.p, "Assets/Generated/h.raw", self.writer(b"two"), overwrite=True)
        self.assertEqual((r["action"], r["meta_preserved"]), ("replaced", True))
        self.assertEqual(dest.read_bytes(), b"two")
        self.assertEqual((meta.read_bytes(), meta.stat().st_mtime_ns), meta_before)
        self.assertEqual(list((self.p / "Temp" / "ipad-relay").iterdir()), [])

    def test_precheck_decides_before_any_transfer(self):
        import hashlib
        self.assertEqual(unity_assets.precheck(self.p, "Assets/b.json", "0" * 64), "write")
        unity_assets.place(self.p, "Assets/b.json", self.writer(b"[1]"))
        same = hashlib.sha256(b"[1]").hexdigest()
        self.assertEqual(unity_assets.precheck(self.p, "Assets/b.json", same), "unchanged")
        self.assertEqual(unity_assets.precheck(self.p, "Assets/b.json", "0" * 64), "refuse")
        self.assertEqual(unity_assets.precheck(self.p, "Assets/b.json", "0" * 64, overwrite=True), "write")
        with self.assertRaises(unity_assets.AssetError):
            unity_assets.precheck(self.p, "Assets/b.json.meta", same)

    def test_checksum_mismatch_writes_nothing(self):
        with self.assertRaisesRegex(unity_assets.AssetError, "SHA-256"):
            unity_assets.place(self.p, "Assets/a.json", self.writer(b"{}"), expected_sha="0" * 64)
        self.assertFalse((self.p / "Assets" / "a.json").exists())
        self.assertEqual(list((self.p / "Temp" / "ipad-relay").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
