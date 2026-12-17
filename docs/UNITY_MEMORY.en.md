# Windows memory, Unity builds and the iPad GPU (version 2.1)

[简体中文](UNITY_MEMORY.md) · **English**

Version 2.1 targets one problem: Unity batch builds that push a 16 GB Windows workstation past 90% memory use. It adds four things:
- a memory monitor
- memory pressure levels that the scheduler and queue obey
- a build orchestrator and analyzer that only waits and advises
- a validated Metal backend on the iPad for work that can leave the PC

None of it changes Windows settings, Unity project settings, quality, textures or build targets. None of it stops a process.

## What a real WebGL build looks like

The numbers come from a read-only observation of a Unity 6000.3.23f1 WebGL batch build on the i7-13700H / 16 GB laptop (2026-12-16, sampled every second, from the wasm-opt step to exit). Raw: [v21_unity_webgl_profile.json](../bench/results/v21_unity_webgl_profile.json).

| Measured | Value |
|---|---:|
| Peak private memory of the build's process tree | 7,911 MiB, during wasm-opt |
| wasm-opt alone | 4,011 MiB private |
| Unity.exe itself in the same build | 3,342 MiB private (mostly paged out or compressed: its working set was 17 MiB) |
| Minimum available physical memory | 1,002 MiB |
| Highest memory load / commit charge | 93.8% / 94.9% of the limit |
| Time spent in wasm-opt | 92 s of the 116 s observed |

A second Unity batch process was alive at the same time with 4 GiB private memory. In that state, starting any other memory-heavy work risks running out of commit.

## Monitoring

`winmon.py` uses ctypes only (no new dependencies):

| Source | What it gives | Cost |
|---|---|---|
| `GlobalMemoryStatusEx`, `GetPerformanceInfo` | physical total/available, load, commit total/limit/peak, cache, kernel pools | under 1 ms, used every 5 s by the pressure sampler |
| `GetSystemTimes` | CPU % | two reads |
| Toolhelp snapshot + `GetProcessMemoryInfo` | process tree, private bytes (commit), working set, peaks, creation time, command line | about 0.5 s for the Unity view |
| PDH (English counter names) | GPU engine use, dedicated and shared GPU memory, disk throughput and activity, pages input/s, page file % | about 0.5 s |
| PDH `Process(*)` | private working set per process, compression store | about 3.6 s, only in `system_resource_report` |

Physical memory and commit are reported separately:
- Physical memory (RAM in use) can be relieved by paging and compression.
- Commit is memory promised to processes. When commit reaches its limit, allocations fail, however much RAM is free.

Process trees sum private bytes, which does not count shared pages twice. Working sets are shown but never summed. A child process is only accepted if it was created after its parent, so reused process ids are not attributed to the wrong tree.

Unity build trees are recognised by tool:

| Tool | Role |
|---|---|
| UnityShaderCompiler | shader compilation |
| bee_backend | build scheduling |
| dotnet / netcorerun / csc / ILPP runner | managed build tools |
| il2cpp | IL2CPP conversion |
| clang / clang++ | C++ compilation |
| wasm-ld / lld | linking |
| wasm-opt | WebAssembly optimization |
| Emscripten's node and python | Emscripten tooling |

node and python count only when their path is inside Unity or Emscripten. The current stage is taken from the latest tool that is alive and using CPU. Long-lived helpers such as the shader compiler and Bee count only while busy.

## Pressure levels

| Level | Physical memory load | Other triggers | Effect |
|---|---|---|---|
| NORMAL | under 70% | | normal scheduling |
| MODERATE | 70–80% | | prefer memory-efficient algorithms |
| HIGH | 80–90% | under 2 GiB available, or commit ≥ 90% | `balanced` scheduling becomes `memory_first`; the queue runs half the local workers; optional tasks wait |
| CRITICAL | over 90% | under 1 GiB available, or commit ≥ 95% | one local worker; tasks declared above 256 MiB and optional tasks wait; heavy local candidates are blocked unless `local_only` is requested; no Unity build is admitted |

How the level moves:
- Up: immediately.
- Trend: a rising load (least squares over the last 2 minutes, at least 30 s of samples) may raise the level by one step.
- Down: one step at a time, only when every signal is below its threshold by 5 points (25% for the MiB floors) and the level has held for 30 s. A load hovering around a threshold does not make it flap; a test alternates 89.5% and 90.5% for 200 samples without one change.

The thresholds are starting points for this laptop, not universal rules. Override them with `IPAD_RELAY_PRESSURE` (JSON, for example `{"high": 85}`) or `<home>/pressure.json`.

Waiting tasks stay queued and nothing is dropped. Tasks without a peak estimate are treated as light, so declare `peak_mib` in `ipad_submit` for heavy work.

## Builds: status, profiles, analysis, advice

- `unity_build_status`: every Unity.exe tree now (including builds started outside the server), with its kind (build, other batch process or interactive Editor), stage, busy tools, private memory and largest processes.
- `unity_build_memory_profile`: watches one running build read-only for up to 30 minutes.
  - Samples the tree and system memory once per interval.
  - Records the duration, peak tree private memory, peak system use, minimum available memory and largest roles for each stage.
  - Reads new lines of the build's `-logFile` with monitor timestamps.
  - Saves the profile under the server's `unity-builds` folder.
- `unity_build_analyze`: analyzes a log or a saved profile.
  - Log: Bee actions by category, with Bee's own per-action seconds; the slowest actions; imports, shader compiles, results and failing tool exit codes.
  - Absolute paths are replaced with `<path>`.
  - Only logs inside an authorized project, the Unity Editor log folder, the server's folder or `IPAD_RELAY_ALLOWED_DIRS` are read.
- `unity_build_recommend`: advice from the current builds, memory and the latest profile. Examples:
  - run builds one after another
  - close idle Editors during a build
  - commit is nearly exhausted
  - the peak was in wasm-opt, so compare a Development or "Build Time" optimization build with a profile before deciding

  The settings decision stays with you.

## Low-memory build orchestrator

`unity_build_queue` plans by default and runs only with `start=True`. A full build is expensive, so ask first. Safeguards:

- **Authorization.** Only projects listed in `IPAD_RELAY_UNITY_PROJECTS` (separate entries with `;`). The editor version is read from `ProjectSettings/ProjectVersion.txt` and found under Unity Hub, or set with `IPAD_RELAY_UNITY_EDITOR`.
- **Flags.** Uses `-batchmode -quit -projectPath -buildTarget -logFile -timestamps`, plus `-executeMethod` or `-activeBuildProfile` with `-build`. All are documented for Unity 6000.3 and present in the installed 6000.3.23f1 `Unity.dll`. Unity 6 has no WebGL player flag, so WebGL needs a build method or a build profile.
- **Serialization.** A system-wide named mutex means only one orchestrated build runs at a time, across every server process.
- **Admission.** A build waits, never kills, while any of these holds:
  - another Unity batch build is running
  - pressure is HIGH or CRITICAL
  - less than 1 GiB is available
  - commit headroom is below the estimated peak plus 1 GiB

  The estimate is the median peak of earlier profiled builds of the same project and target. Until then it is an assumption (6 GiB WebGL, 4 GiB Win64). If memory never allows within `max_wait_minutes`, the build is not started.
- **Profiling.** Every orchestrated build is profiled and saved, so the next estimate is measured.
- **Caches.** `Library/` and Bee caches are left alone.
- `job_worker_count` passes `-job-worker-count`, which limits Unity's job worker threads only. It does not limit Bee, IL2CPP, clang or Emscripten.
- `emcc_cores_experimental` sets `EMCC_CORES`. The bundled Emscripten reads it for its own parallel steps (`tools/shared.py`). Whether it lowers the memory of a Bee-driven WebGL build has not been verified, so it is marked experimental.

## iPad Metal backend

`metal/ipad_metal.py` runs on the iPad. It is uploaded once per version (named by its SHA-256) into the transfer workspace, and older versions are removed. Requests carry parameters, never Metal source.

| Kernel | Use | Check against the NumPy float32 reference |
|---|---|---|
| `fbm` | terrain heightmap noise (value-noise fBm) | bit-exact |
| `distance_field` | distance to points (SDF-style masks) | ≤ 3 ulp (measured 0) |
| `blur` | separable Gaussian | bit-exact |
| `matmul` | float32 matrix product | rigorous float32 error bound γₖ·\|A\|\|B\| |
| `mandelbrot` | escape counts | bit-exact |
| `particles` | damped spring integration | bit-exact |

- Precision:
  - Multiply-add contraction (`fp contract(off)`) and fast math are off, and each reference performs the same operations in the same order.
  - A failed check returns an error, not data.
  - Validation covers sampled rows by default, or every value with `validate="full"`.
  - `precision="float64"` is refused, on the PC and again on the iPad. It is never converted.
- Memory: buffers are limited to the device's `maxBufferLength` and to `max_mib` (768 MiB by default). Optional Metal selectors are checked with `respondsToSelector:` first, because an unknown selector would abort Python.
- Compile caching: pipelines are cached in the process. iPadOS also caches compiled shaders between processes; measured compile time fell from 0.28 s on the first run to 0.2 ms.
- CPU fallback: with `cpu_fallback=True`, if the iPad is unreachable, the same NumPy reference runs on the PC (fbm, mandelbrot, distance_field). It does not run when pressure is CRITICAL. An iPad outcome of `unknown` is never retried.

### Measured (2026-12-16, [v21_metal.json](../bench/results/v21_metal.json))

| Workload | iPad GPU kernel | iPad task / PC wait | iPad CPU NumPy | PC CPU NumPy | PC peak private for the PC run |
|---|---:|---:|---:|---:|---:|
| fbm 2049², 8 octaves | 4.9 ms | 0.17 s / 0.88 s | 1.54 s | 4.06 s | 1,032 MiB |
| distance field 1024², 256 points | 6.2 ms | 0.09 s / 0.48 s | 0.42 s | 0.66 s | 648 MiB |
| mandelbrot 2048×1536, 256 iterations | 6.3 ms | 0.15 s / 0.63 s | 7.47 s | 13.97 s | 739 MiB |
| blur 2048², radius 8 | 6.3 ms | 1.04 s / 1.49 s | | | |
| matmul 1024³ | 34 ms | 0.21 s / 0.49 s | | | |
| particles 1M × 200 steps | 15 ms | 0.08 s / 0.38 s | | | |

- The three kernels measured on all three devices produced identical results (same SHA-256 on the iPad GPU, the iPad CPU with NumPy 2.3.1 and the PC CPU with NumPy 1.26).
- PC memory load was 67% at the start. The PC CPU runs are single runs on a laptop whose timings varied up to 2× in earlier tests.
- The blur time includes generating its input on the iPad CPU.
- Offloading avoids the PC peaks in the last column; the PC side of an iPad call is the persistent server, which adds almost nothing per call.

**Transfer is the limit.** Bringing the 2049² float32 heightmap (16.8 MB) to the PC took 13.2 s, because noise does not compress. The same terrain as Unity's 16-bit RAW (8.4 MB) went from request to file in the project in 8.2–8.5 s. Return statistics, 16-bit data or tiles rather than full float32 arrays. An unchanged or refused asset is settled in 0.5 s with no transfer, because the iPad file's SHA-256 is compared with the asset first.

### Returning assets to a Unity project

`ipad_metal_compute(..., format="raw16", unity_project=..., unity_asset_path="Assets/Generated/terrain.raw")` writes the result into an authorized project. Rules:
- Paths must stay inside `Assets/`; `..`, hidden or `~` folders, unknown file types and `.meta` files are refused.
- An existing asset is never overwritten unless `overwrite=True`. Identical content is left untouched, so Unity has nothing to reimport.
- `.meta` files are never written. A replaced asset keeps its `.meta`, GUID and import settings.
- Files are staged in `<project>/Temp`, checked against the SHA-256 and moved into place in one step.
- An auto-named result file is deleted from the iPad afterwards.

## What the iPad GPU is not

- It is a separate device reached over Wi-Fi. It does not add VRAM to the PC or the RTX 4060.
- It cannot run CUDA.
- It does not replace Unity's WebGL compiler (Emscripten, wasm-opt) or any part of a Unity build.
- The useful role is producing data, such as heightmaps, masks and distance fields, so the PC does not have to hold the intermediate arrays while Unity is building.

## Verification

```powershell
python -m unittest discover -s tests   # 146 tests, no iPad needed
python check_mcp.py --v21              # memory and Unity tools (read-only), all Metal kernels with full validation
```
