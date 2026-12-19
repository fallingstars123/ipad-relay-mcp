# Changelog

[简体中文](CHANGELOG.md) · **English**

## 2.3.1 — `ipad_only` never runs on the PC (unreleased)

### Fixes
- `compute_route` / `ipad-route` with `policy="ipad_only"` and the default `device="auto"` could still run on the PC when the iPad disappeared after planning, and queued Python jobs for the PC when it was offline. Fallback and queue targets now follow the applied policy; `device="ipad"` was already correct.
- An `ipad_only` job that can never run on the iPad is now `blocked` instead of waiting for the PC to become free.
- A job the PC cannot run (for example a missing package) is queued for the iPad, not the PC.
- Recovery of an interrupted Windows build now retries for up to 10 s when a folder is briefly locked. A virus scanner can hold a new `.exe` for a moment (about 0.4 s measured); recovery gave up at once and left the previous output in its kept folder. Nothing was lost.

### Documentation
- What HIGH and CRITICAL pressure do to heavy local work, and that an open Unity editor counts as a build.

## 2.3.0 — Automatic routing

Based on 2.2.0. Details: [docs/ROUTING.en.md](docs/ROUTING.en.md).

### Routing
- New tool `compute_route` (32 tools) and the `ipad-route` command (`route.py`, `ipad-route.cmd`) share one router (`router.py`):
  - describe the job once (kind, sizes, peak memory, packages, precision, side effects, splittability); `plan_only` / `plan` decides without running
  - compares local Python, iPad Python, the validated Metal kernels, their NumPy reference on the PC and explicit hybrid templates, under the existing policies; hard device choices are respected
  - code goes to the iPad only after a conservative static check (no Windows paths, files, processes, environment, network, threads or dynamic code) and package tests on the iPad; stale capability results are not trusted
  - output size counts (it was 0 in `compute_auto`), and outputs above the Relay response limit are kept off the Relay
  - memory, commit and Unity builds (seen by the orchestrator or in the process list) are rechecked right before dispatch and before any local fallback; work that must wait is queued or deferred, never started
  - only never-started iPad tasks move to the PC and are superseded; side-effect jobs never move; `unknown` and `interrupted` outcomes are queried, never re-sent
  - reports give the planned and actual device, timings, validation and fallback, with estimates labelled; `route_history.jsonl` keeps numbers only
- Reversible project opt-in: `ipad-route install --project <folder>` writes `.ipad-route.json` and a marked block in `AGENTS.md` and `CLAUDE.md`, with a dry run, backups and an exact `uninstall`.
- `compute_auto` and `compute_recommend` are unchanged.

### Fixes
- `compute_hybrid` without `chunk_size` planned a single chunk, so work was never split; it now uses 8 chunks.

### Unity builds
- A build that exits 0 now fails when its log reports a failure or its output lacks the player artifacts (Windows: `.exe`, `_Data`, `UnityPlayer.dll`; WebGL: `index.html` and the loader, wasm, data and framework files); `keep_copy` then restores the previous output.
- A build interrupted by a server or PC stop is recovered on the next start: an incomplete output is moved aside and the previous output put back. A Unity process still running is left alone. Nothing is deleted.
- `bench/clang_compile_memory.py` measures the IL2CPP compile stage outside Unity with Bee's own commands, in a memory-capped job object.

### Checks
- `check_mcp.py --route`; `bench/route_acceptance.py` with results in `bench/results/v23_routing.json`.

## 2.2.0 — Build workspaces, 16 GB builds and faster GPU transfers (unreleased, in review)

Based on 2.1.0. Details: [docs/UNITY_16GB.en.md](docs/UNITY_16GB.en.md).

### Unity builds
- Local build workspaces (`unity_workspaces.json` outside the repository, or `IPAD_RELAY_UNITY_WORKSPACES`):
  - each names its project folder, target, build method, editor, output folder, reference logs and optional measured evidence
  - a workspace authorizes its project folder; `IPAD_RELAY_UNITY_PROJECTS` keeps working
  - the editor's version resource must match the project's Unity version
- New read-only tool `unity_workspaces`; the server now has 31 tools.
- Output protection:
  - builds whose method reads the output folder from a variable get a new folder each time
  - a fixed output folder with files blocks the build unless `existing_output` is `keep_copy` (moved to `.prev-<time>`) or `replace`
- Admission checks physical memory as well as commit, and in the 16 GB profile also the memory trend and paging (only while under 3 GiB is available). The reserve is configurable (`reserve_mib`, `IPAD_RELAY_BUILD_RESERVE_MIB`). Every check is reported with its value.
- Estimates: the largest of this server's own profiles (+10 %), then a workspace's evidence (+10 %, +15 % when partial), then defaults. The WebGL default is now 8 GiB (was 6 GiB).
- Optional `machine_profile="16gb"`:
  - 2 GiB reserves and 60 s between builds
  - holds this server's heavy local tasks while a build compiles C++, links or runs wasm-opt
  - `BEE_BUILD_THREADS=8` (experimental)
  - paging monitoring
  - worker-count advice from the largest compiler process measured
- Profiles add exact Bee phase times from the trace, per-phase memory, the most processes per tool and paging. Failed or incomplete builds no longer feed estimates.
- The queue's plan shows the command, environment, output, estimate, current resources, every admission check and what would happen.

### iPad GPU transfers
- 3 MiB downloads per call (was 256 KiB), halved after a 413 or a lost answer; zlib only when a sample compresses.
- Block-level reuse when replacing a file; `region` tiles; a verified PC result cache.
- Read steps and chunk stores run once more when the iPad's Python exits without output; nothing that changes state is retried.
- Measured end to end: creating an 8.4 MB heightmap asset 8.45 s → 3.26 s, replacing it 8.16 s → 2.59 s, the same request again 0.03 s.

### Verified, not changed
- The installed WebGL toolchain's link modes, threads and environment variables; C++ per assembly with candidates such as the XR packages. Project settings are left to you.

## 2.1.0 — PC memory, Unity builds and the iPad GPU (unreleased, in review)

Based on 2.0.0 with the review fixes. Details: [docs/UNITY_MEMORY.en.md](docs/UNITY_MEMORY.en.md).

### Windows memory
- `winmon.py` (ctypes only) reads the following:
  - physical memory and commit separately, plus cache and kernel pools
  - CPU
  - process trees with private bytes, working sets, peaks and command lines
  - GPU engine use and dedicated/shared GPU memory (PDH)
  - disk activity, paging rate, page file use, the compression store, and free space on fixed drives

  Trees sum private bytes, so shared pages are not counted twice, and a creation-time check guards against reused pids.
- `pressure.py` sets the levels NORMAL <70%, MODERATE 70–80%, HIGH 80–90% and CRITICAL >90%.
  - Low available memory, commit near its limit, or a rising trend also raise the level.
  - The level rises at once and falls one step at a time, with a 5-point margin and a 30 s dwell.
  - Thresholds can be set with `IPAD_RELAY_PRESSURE` or `pressure.json`.
  - A background sampler reads memory every 5 s.
- Pressure steers the system:
  - The scheduler applies `balanced` as `memory_first` under HIGH, and blocks heavy local candidates under CRITICAL (`local_only` is respected, with a warning).
  - The queue runs half the local workers under HIGH and one under CRITICAL.
  - `ipad_submit` takes `peak_mib` and `optional`: optional tasks wait under HIGH, and declared-heavy tasks wait under CRITICAL. Waiting tasks stay queued.
- Task database schema 3 (`peak_mib`, `optional`), with a `.bak-v2` backup. 2.0 code still opens it.

### Unity builds
- `unity_build_status` classifies Unity process trees (bee, il2cpp, clang, wasm-ld, wasm-opt, shader compiler, dotnet, Emscripten node/python). It infers the stage from the tools using CPU.
- `unity_build_memory_profile` observes a running build read-only and records duration and peak memory per stage.
- `unity_build_analyze` covers Bee actions, slow actions, imports, results and tool exit codes; paths are redacted.
- `unity_build_recommend` gives advice only.
- `unity_build_queue` plans by default and runs only with `start=True`.
  - Only projects in `IPAD_RELAY_UNITY_PROJECTS`; only documented 6000.3 flags.
  - A system-wide lock lets one orchestrated build run at a time.
  - Admission checks memory, commit headroom and other batch builds.
  - It waits and never kills; each build is profiled, and the history sets the next estimate.
- Measured: a WebGL build peaked at 7.9 GiB private memory in wasm-opt (wasm-opt alone 4.0 GiB) and left 1.0 GiB available.

### iPad Metal GPU
- Six predefined float32 kernels: fbm terrain noise, distance field, separable blur, matmul, mandelbrot, particles.
  - Each is checked against a NumPy float32 reference: bit-exact, except matmul (rigorous float32 error bound) and distance field (≤ 3 ulp, measured 0).
  - No Metal source is accepted. float64 is refused, never converted.
  - The module is uploaded once per version; buffers are capped; optional selectors are checked first.
  - CPU fallback is opt-in.
- `ipad_metal_compute` can write the result (RAW16, PNG, R32, NPY) into a Unity project's `Assets/`.
  - It never overwrites different content without `overwrite=True` and never touches `.meta`/GUIDs.
  - Identical files are skipped.
  - The iPad file's SHA-256 is compared before any transfer.
- Measured on the A12Z (iPad GPU kernel / iPad CPU NumPy / PC CPU NumPy, same SHA-256 on all three):
  - fbm 2049² ×8 octaves: 4.9 ms / 1.54 s / 4.06 s, and the PC run peaked at 1,032 MiB private.
  - Bringing the float32 result back took 13.2 s; as 16-bit RAW, the whole trip took 8.2–8.5 s.

### Other
- 30 tools. `check_mcp.py --v21`. Tests: 146.

## 2.0.0 — distributed computing (unreleased, in review)

### Fixes from the independent review
- **Duplicate run after fallback.** A hybrid chunk that could not reach the iPad stayed queued after
  the PC finished it, and a dispatcher could later run it again. Job chunks are now inline tasks that
  dispatchers never claim. A successful fallback marks the iPad task `superseded`, pointing at the PC
  task, and re-running the job reuses the PC result. New states: `unavailable`, `superseded`.
- **Two workers could claim the same task.** Claiming used a SELECT and an UPDATE guarded only by a
  process-local lock. Reproduced on 2.0: two connections claimed the same task in 200 of 200 trials. It
  is now one `BEGIN IMMEDIATE` transaction with a conditional UPDATE (0 of 200, and 4 worker processes
  over 300 tasks claim each exactly once).
- **Recovery could touch another live server's task.** Tasks now carry an owner and a lease, renewed
  by a heartbeat. Recovery only takes over tasks whose lease expired, re-checks periodically, and
  results are recorded only by the current owner.
- Complete transition history in `task_events`, shown by `ipad_progress`.
- Schema migration with a `.bak-v1` backup; the 2.0 schema stays readable.
- Interrupted downloads are tied to the source file's checksum, so a changed iPad file is never
  completed with stale bytes.
- **Certificate generation under other PowerShell setups.** `Get-FileHash` fails to load when
  Windows PowerShell 5.1 inherits PowerShell 7's `PSModulePath`. The fingerprint is now computed
  through .NET. The test runs the script under the default path, a simulated PowerShell 7 module path,
  no module path, and `pwsh` when installed.
- `check_mcp.py --multi`: two real server processes share one queue.

### Reliability (fixes)
- Journals redact secrets before writing: ANSI codes, PEM private keys, and token, secret and password
  values from `.relay.json`.
- Clear outcomes:
  - `completed`, `failed`, `running`, `interrupted`, `missing`, `unknown`, `unavailable`, `cancelled`
  - an a-Shell restart mid-task is detected through the journal's process id and reported as `interrupted`
- No duplicate execution after network interruptions:
  - every delivery has a request id
  - a task that never started is resent once with the same task id; one that started is never re-sent
  - reusing a task id returns the first run's result
- Relay errors are split into not delivered, outcome unknown, and rejected (with hints for 401/403).
- `generate.ps1 -Renew` is atomic: it checks that the new key matches, swaps with `.bak` copies and
  restores them on failure. `-Rollback` restores the previous pair.
- `benchmark.py` rejects row counts outside 1–912.
- `.gitignore` covers certificate backups, temporary keys, databases, logs and raw benchmark data.
- The iPad runner avoids three a-Shell failure modes found on the device:
  - a background thread breaks the NumPy import
  - JSON decoding breaks the SciPy import
  - tracemalloc tracing breaks the SciPy import

### Monitoring
- `resources.py`:
  - PC: memory, commit, CPU, largest processes, NVIDIA utilization and VRAM
  - iPad: memory, CPU, battery, free space, Metal device, round-trip latency
  - every value is labelled measured, estimated or unavailable
- `capabilities.py`: a capability registry built from checked computations, with timestamps and an
  environment fingerprint.

### Scheduling and distributed work
- `scheduler.py`:
  - policies `performance_first`, `memory_first`, `cpu_relief`, `balanced`, `local_only`, `ipad_only`, `hybrid`
  - chooses the algorithm as well as the device
  - protected workloads stay local
- `task_store.py`: persistent SQLite queue with idempotency keys and timing history.
- `jobs.py`:
  - `JobRunner`: PC and iPad at once (iPad serial), resumable by chunk, falls back to the PC when the iPad
    is unreachable, cross-device validation
  - `Dispatcher`: queue worker with startup recovery
- `partition.py`:
  - memory-aware chunk plans
  - reducers, including exact statistics merges
  - SHA-256 digests, tolerances, borderline detection

### Files
- `transfer.py`:
  - chunked, compressed, SHA-256-verified, resumable
  - limited to `IPAD_RELAY_ALLOWED_DIRS`
  - refuses credential-like files
  - quota and free-space reserve
  - `.npy` helpers

### MCP server
- 17 new tools (20 in total), listed in the README. Blocking tools run in worker threads.
- Child processes get their own stdin. Without it, a local task inside the MCP server on Windows hung
  until the next client message.

### Research
- Metal compute from a-Shell Python through ctypes works (A12Z GPU). With multiply-add fusion off, the
  counts match NumPy float32 exactly. There is no float64.
- Accelerate showed no consistent BLAS gain. MPS and Core ML load.
- Codex delegation is implemented but blocked on iPadOS, where Codex cannot enforce a sandbox.

### Compatibility
- `ipad_pwd`, `ipad_python` and `ipad_result` keep their names and output fields. New fields are optional.
- Settings are all environment variables with defaults, so existing setups keep working.

## 1.1.0
- Task journal and `ipad_result`, `generate.ps1 -Renew`, chunked benchmark, tests.

## 1.0.0
- Direct Relay client, MCP server with `ipad_pwd` and `ipad_python`, pairing scripts.
