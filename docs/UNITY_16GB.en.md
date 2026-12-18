# Unity WebGL builds on a 16 GB workstation (version 2.2)

[简体中文](UNITY_16GB.md) · **English**

The goal: let a 16 GB Windows PC build Unity WebGL reliably without running out of memory,
and use the iPad only where it measurably helps. Everything below was checked against the
installed toolchain or measured on 2026-12-16. Anything not measured says so.

## Build workspaces

A project can be built from more than one folder. For example, a source project plus
dedicated copies used only for WebGL and Windows builds, each with its own Unity Editor.
Version 2.2 describes these folders in a **local** file that never goes into the repository:
`%LOCALAPPDATA%\aShellRelay\unity_workspaces.json`, or the path in `IPAD_RELAY_UNITY_WORKSPACES`.

```json
{"workspaces": {
  "game-web": {"project": "D:\\Builds\\Game\\Web", "target": "webgl",
               "editor": "D:\\Builds\\Game\\Editor\\Unity.exe",
               "execute_method": "Game.Build.WebBuild.Run",
               "output": "Build/Web", "output_env": "GAME_WEB_BUILD_OUTPUT", "job_worker_count": 4,
               "reference_logs": ["D:\\Builds\\Game\\web.log"],
               "evidence": {"peak_tree_private_mib": 7911, "coverage": "partial",
                            "note": "profiled from wasm-opt to exit; C++ compilation not observed"}},
  "game-win": {"project": "D:\\Builds\\Game\\Win", "target": "win64",
               "editor": "D:\\Builds\\Game\\Editor\\Unity.exe",
               "execute_method": "Game.Build.WindowsBuild.Run", "output": "Build/Windows"}}}
```

- **Authorization.** A workspace's project folder may be built and receive generated assets,
  like an entry in `IPAD_RELAY_UNITY_PROJECTS`. Existing entries there are unchanged.
- **Editor per project.** `editor` pins the workspace to its own `Unity.exe`. Its version (read
  from the executable's version resource) must match `ProjectSettings/ProjectVersion.txt`.
  Projects without a workspace still use `IPAD_RELAY_UNITY_EDITOR` or Unity Hub's editor.
- **Output protection.**
  - If the build method reads its output folder from an environment variable (`output_env`),
    every build gets a new folder (`Build/Web-<time>`). Nothing is overwritten.
  - If the method writes to a fixed folder (`output` only) that already has files, the build
    does not start, unless you choose `existing_output="keep_copy"` (the old files are moved to
    `<folder>.prev-<time>` just before the build) or `"replace"`.
  - A project without a workspace has no known output, and the plan says so.
- **Evidence.** A measured peak used as the first estimate. Leave it out when nothing was
  measured.
- **Reference logs.** Earlier build logs that `unity_build_analyze` may read, even if they sit
  outside the project folder.
- `unity_workspaces` checks every workspace read-only and reports:
  - whether the folder is a Unity project
  - whether the editor exists and has the right version
  - where the build method is declared under `Assets/`
  - whether the output folder already has files
  - which reference logs exist
  - the estimate the queue would use

## What the installed toolchain does (verified)

Unity 6000.3.23f1 (`6000.3.23f1_09d2ecc7fb28`; the dedicated editor and Unity Hub's are the
same build), Emscripten 3.1.39, clang 17, Binaryen `wasm-opt` version 112.

| Fact | How it was verified |
|---|---|
| WebGL Code Optimization values: RuntimeSpeed=0, RuntimeSpeedLTO=1, DiskSize=2, DiskSizeLTO=3, BuildTimes=4 | read from the metadata of `UnityEditor.WebGL.Extensions.dll` |
| The build program receives three switches: `optimizeForSpeed`, `optimizeForSize`, `useLinkTimeOptimization` | fields of `WebGLPlayerBuildProgram.Data.dll` |
| The measured project's WebGL build profile uses **BuildTimes** ("Shorter Build Time") | `m_CodeOptimization: 4` in its build profile |
| That mode links with `-O2 -g0` and **no** `-flto`; IL2CPP C++ compiles with `-O3` | the link response file and the Bee build graph |
| Debug symbols off, Emscripten extra arguments empty, threads off, Gzip with decompression fallback | ProjectSettings and the link command |
| Engine module stripping on; no WebGL managed stripping level set in ProjectSettings (only Standalone: Minimal) | ProjectSettings and the UnityLinker command |
| `bee_backend.exe` reads `BEE_BUILD_THREADS` (number of build threads; a value below its minimum is rejected with a message) | strings in the binary |
| `wasm-opt.exe` reads `BINARYEN_CORES`; Emscripten reads `EMCC_CORES` (`tools/shared.py`) | strings in the binary and the source |

## Where time and memory go (measured)

Bee's own trace files (`Library/Bee/backend*.traceevents`) give exact phase times. Two real
WebGL builds of the measured project:

| Phase | Build at 20:24 | Build at 20:48 |
|---|---|---|
| IL2CPP code generation | 15.3 s | 17.6 s |
| C++ compilation (clang) | 70.2 s, 114 files, **20 at once** | 44.1 s, 83 files, **20 at once** |
| WebAssembly link + wasm-opt | **297.8 s** | **223.0 s** |
| Whole Bee run | 371.7 s | — |

- The link and wasm-opt step is a single process and takes 60–80 % of the build time. It is
  never incremental: any change to the C++ reruns it in full.
- Memory, measured from wasm-opt to exit: build tree peak 7,911 MiB (wasm-opt 4,011 MiB,
  Editor 3,342 MiB), 1,002 MiB minimum available, load 93.8 %, commit 94.9 %.
- Loading the shipped 72.7 MB module into wasm-opt alone peaks at 1,782 MiB of commit,
  measured in a Windows job object. wasm-opt holds the whole module in memory, so module size
  drives its peak.
- C++ compilation runs one clang per logical processor (20 here). Its memory has not been
  measured yet; the first orchestrated build records it.

## Options for the wasm-opt peak, evaluated

| Option | In this toolchain | Memory | Runtime and correctness | Verdict |
|---|---|---|---|---|
| Code Optimization BuildTimes | current setting; `-O2`, no LTO | the lightest of the five modes | larger, slower code than RuntimeSpeed | keep for development |
| RuntimeSpeed (no LTO) | available | not measured; expected heavier than `-O2` | faster runtime | release candidate, measure first |
| RuntimeSpeedLTO / DiskSizeLTO | available | adds whole-program LTO in the link step; not measured | best speed or size | avoid on 16 GB until measured |
| Debug symbols | Off (current) | External or Embedded would add symbol work | none at runtime | keep Off; use External only when debugging |
| `EMCC_CORES` | read by Emscripten's Python steps | does not reach wasm-opt | none | no expected effect |
| `BINARYEN_CORES` | read by `wasm-opt.exe` | fewer threads may lower the peak a little; the module itself dominates | output should not change (the probe compares hashes) | measure with `bench/wasm_opt_memory.py` (it could not run today: it needs about 4.2 GiB free) |
| `BEE_BUILD_THREADS` | read by `bee_backend.exe` | caps the 20 parallel clang processes; no effect on wasm-opt | none; only scheduling | 8 in the 16 GB profile, experimental, measured by the profile |
| Incremental builds | Bee caches work (the second build recompiled 10 C# assemblies instead of 175) | keeps re-import and recompile memory away | none | keep `Library/`; the orchestrator never cleans it |
| Managed code stripping | WebGL level not set (Unity's default) | a higher level means less C++ and a smaller module, so a lower wasm-opt peak | can remove code reached only by reflection; needs `link.xml` and tests | a project decision; measure |
| Unused assemblies | see below | less C++ in the module | removing a package that is used breaks the game | check each candidate |

C++ generated per assembly in the measured project's WebGL build (264.5 MB in total):

- UI Toolkit 37.4 MB, the game's runtime assembly 27.5 MB, System.Xml 21.2 MB, Input System
  19.5 MB, XR Interaction Toolkit 18.5 MB, URP Core 16.2 MB, URP 13.4 MB, Newtonsoft.Json 13.1 MB,
  System.Data 11.7 MB, and so on.
- **Candidates to check, not changed:**
  - The XR packages produce about 27 MB of C++ together (XR Interaction Toolkit, OpenXR, XR
    Hands, XR Core Utils), and OpenXR does not run in a browser. Whether the WebGL build uses
    XR code paths is a project question.
  - System.Xml and System.Data produce 33 MB together; Newtonsoft.Json's converters often pull
    them in.
- No test or automation assemblies reach the player build.

## Development and release profiles

These are Unity settings in the project, so nothing applies them automatically. Change them
in the build profile (or create two Build Profile assets, which writes project files: your
call), then let the orchestrator profile both.

| Setting | Development (iteration) | Release on 16 GB |
|---|---|---|
| Code Optimization | Shorter Build Time (current) | Runtime Speed, without LTO, after a profiled build shows it fits |
| Debug symbols | Off (External only when debugging) | Off |
| Compression | Gzip (current; the host needs it) | Gzip with decompression fallback |
| Managed stripping | unchanged | try Medium once, run the game's tests and compare |
| Orchestrator | `machine_profile="16gb"`, `bee_build_threads` 8 | `machine_profile="16gb"`; threads from the first profile's advice |
| Caches | keep `Library/` | keep `Library/` |

## Memory admission

Estimates, in this order:
1. This server's own profiles of the project: the largest, plus 10 %.
2. The workspace's measured evidence: plus 10 %, or plus 15 % when it did not cover every stage.
3. Defaults: WebGL 8 GiB (raised from 6 GiB after the measurement above), Windows 4 GiB.

A build starts only when every check passes. Each check is reported with its value:

- no other Unity batch build is running (one at a time, system-wide lock)
- the project is not open in a Unity Editor (Unity allows one instance per project)
- memory pressure is below HIGH
- **physical memory:** available memory minus the expected peak still leaves the reserve. Commit
  headroom alone is not enough, because Windows can commit far more than fits in RAM and the
  rest becomes paging.
- commit headroom is at least the expected peak plus the reserve
- 16 GB profile only:
  - memory load is not rising faster than 2 points a minute
  - the PC is not reading over 1,000 pages/s from disk while under 3 GiB is available.
    Pages Input/sec also counts memory-mapped file reads, so a high rate alone is not treated
    as thrashing.

The reserve is configurable (`reserve_mib`, or `IPAD_RELAY_BUILD_RESERVE_MIB`; at least 512 MiB).
While checks fail, the build waits and is re-checked every 10 s. If it does not start within
`max_wait_minutes`, it is given up without starting. Nothing is closed or killed.

## The optional 16 GB profile

`machine_profile="16gb"` (or `IPAD_RELAY_BUILD_MACHINE_PROFILE=16gb`):

- **Builds one at a time.** Windows and WebGL builds never overlap (system-wide lock), with
  60 s between builds so released memory settles.
- **Reserves.** 2 GiB of physical memory and 2 GiB of commit must remain at the expected peak.
- **Stages that never overlap.** While a build compiles C++, links or runs wasm-opt, this
  server's own heavy local tasks wait. Within the build, `BEE_BUILD_THREADS=8` caps parallel
  compilers (experimental).
- **Caches.** `Library/` and Bee caches are always kept.
- **Monitoring.** Every second: the process tree, available memory and commit; paging every
  5 s. The Bee trace adds exact phase times. Saved per build:
  - each phase's peak memory and lowest available memory
  - the most processes per tool at once
  - the largest single compiler process
- **Worker counts.** After a build, `unity_build_recommend` suggests a `bee_build_threads`
  value: memory left after the Editor, 1 GiB for Bee and the system, and the reserve, divided
  by the largest compiler process measured. `-job-worker-count` stays 4.
- **Paging.** Heavy paging during a build is reported in the profile and the advice.
- **Background processes.** The plan lists the Unity processes running. The advice names
  Editors open alongside a build. Closing anything is your choice: nothing is terminated
  automatically.

## iPad GPU transfers (measured)

What one Relay call costs on this network:

| Measure | Value |
|---|---|
| Fixed cost of a call | about 110 ms (TLS handshake 54 ms plus Relay work) |
| Keep-alive | not possible: Relay answers `Connection: close` |
| Response throughput | about 3.8 MB/s |
| Largest answer | 7 MiB worked; 8 MiB was refused (HTTP 413) |
| zlib on a 2049×2049 fbm RAW16 | saves 0.5 % (the low bits of 8-octave noise are noisy); delta plus byte shuffle saves no more |

Changes in 2.2:

- Downloads read 3 MiB per call (4 MiB of base64) instead of 256 KiB. A 413 or a lost answer
  halves the read.
- zlib runs only when a 64 KiB sample compresses by at least 10 %.
- When replacing a file, only the 256 KiB blocks whose SHA-256 differs are fetched.
- `region=[x0, y0, x1, y1]` saves and sends only a tile. Its 16-bit scaling uses the whole
  result's range, so tiles line up.
- Validated results are cached on the PC: an identical request needs no GPU run and no
  transfer. The cache holds 256 MiB by default and checks each entry's SHA-256.
- Reads, and storing one upload chunk, run once more when the iPad's Python exits without
  output. They have no side effects beyond their own result. Nothing else is retried.

End to end through the MCP server, for a 2049×2049 RAW16 heightmap (8.4 MB) going into a
stand-in Unity project ([v22_transfer.json](../bench/results/v22_transfer.json)):

| Request | 2.1 | 2.2 |
|---|---|---|
| Download only | 7.86 s, 34 calls | 2.44 s, 4 calls |
| Create the asset (GPU, validation, transfer, place) | 8.45 s | 3.26 s |
| Replace with a new seed | 8.16 s | 2.59 s |
| The identical request again | — | 0.03 s (PC cache) |
| One 1025×1025 tile | — | 1.34 s |

- The GPU kernel itself takes 10 ms; the whole iPad task 0.13 s. The transfer is still about
  80 % of a request, so a kernel time is never a measure of whole-request speed.
- During these runs one of a-Shell's Python interpreter slots was broken: every third Python
  start failed without output (see Troubleshooting). Retried reads in both columns include that
  extra cost.

## Dry run of the two workspaces (2026-12-16)

Both workspaces checked clean:
- the editor is version 6000.3.23f1
- each build method was found in its `Assets/.../Editor/*.cs` file
- the reference logs exist and end in "Success"

| | WebGL workspace | Windows workspace |
|---|---|---|
| Command | dedicated `Unity.exe -batchmode -quit -projectPath <Web> -buildTarget webgl -logFile <log> -executeMethod <web build method> -job-worker-count 4 -timestamps` | same editor, `-buildTarget win64 … -executeMethod <Windows build method> …` |
| Environment | output variable set to a new `<output>-<time>` folder; `BEE_BUILD_THREADS=8` | `BEE_BUILD_THREADS=8` |
| Output | new folder, nothing overwritten | fixed `Build/Windows` has files: **blocked** unless `keep_copy` or `replace` |
| Estimate | 9,098 MiB (7,911 measured + 15 %) | 4,096 MiB (default; not measured) |
| Available then | about 4.0 GiB of 15.7 GiB | about 4.0 GiB |
| Decision | wait: available minus the estimate would be −5.0 GiB | wait: −0.05 GiB; plus the output block |

So a WebGL build on this PC needs about 11 GiB available (9.1 GiB expected plus the 2 GiB
reserve) before the 16 GB profile starts it. The earlier unmanaged build ran with less and
dropped to 1 GiB available at 94 % load.

## C++ compile stage (measured outside Unity, 2.3)

`bench/clang_compile_memory.py` takes the compile commands Bee recorded for the WebGL player (555
`emcc -O3` actions), copies the generated C++ to a temporary folder and replays a sample at several
parallelism levels inside one job object capped at 2.5 GiB. It stands in for `BEE_BUILD_THREADS`.
The editor's own memory is not included. Single runs; raw data in
[bench/results/v23_clang_compile.json](../bench/results/v23_clang_compile.json).

| Sample | Parallel | Wall time | Peak commit of all compilers | Largest single compiler |
|---|---|---|---|---|
| 24 typical files (up to 3.5 MiB of C++) | 1 | 106.7 s | 161 MiB | 141 MiB |
| | 4 | 32.0 s | 396 MiB | 141 MiB |
| | 8 | 19.8 s | 629 MiB | 141 MiB |
| | 16 | 20.0 s | 1,156 MiB | 140 MiB |
| 12 files evenly by size, with the 25 MiB `Il2CppInvokerTable.cpp` | 1 / 4 / 8 | 88.0 / 49.4 / 43.9 s | 1.72 GiB | 1.70 GiB (that file, 38 s) |

What this shows:
- A typical compiler process needs about 140 MiB, so 8 parallel compiles need about 0.6 GiB and
  16 about 1.2 GiB. Going from 8 to 16 gave no speed-up on this 14-core (20-thread) laptop CPU.
- One generated file, the invoker table, needs about 1.7 GiB alone and sets the wall time of the
  stage. With 7 typical compiles beside it, the stage peaks around 2.7 GiB (an estimate from these
  numbers).
- That is far below the 7.9 GiB wasm-opt peak measured in the real build. The compile stage is not
  what decides whether a build fits on 16 GB, and `BEE_BUILD_THREADS=8` is a reasonable setting.
  Lowering it would save little memory and cost time. These are proxies; the first approved build
  should confirm them.

## wasm-opt and `BINARYEN_CORES` (measured outside Unity, 2.3)

`bench/wasm_opt_memory.py` ran wasm-opt 112 (`-O2`, the editor's own copy) on a copy of the 69 MiB
`build.wasm` from the archived Bee artifacts, in a job object capped at 3 GiB. Single runs; raw data
in [bench/results/v23_wasm_opt_cores.json](../bench/results/v23_wasm_opt_cores.json).

| `BINARYEN_CORES` | Time | Peak commit |
|---|---|---|
| default (20) | 79.0 s | 2,825 MiB |
| 8 | 78.0 s | 2,817 MiB |
| 4 | 118.8 s | 2,805 MiB |
| 2 | 190.9 s | 2,802 MiB |

All four outputs are byte-identical. Fewer threads save at most 23 MiB (under 1 %) and take up to
2.4 times as long. `BINARYEN_CORES` is therefore not a memory lever; 8 is as fast as the default.
The input was most likely already optimized (`-O2` shrank it by 0.02 %), so the absolute peak is
below the 7.9 GiB measured during the real link. The comparison between core counts is what this
shows.

## Build results and recovery (2.3)

- **Artifacts.** A build counts as successful only if Unity exits 0, the log reports no failed
  result, and the output holds the player: for Windows the game's `.exe` (not the crash handler),
  its `_Data` folder and `UnityPlayer.dll`; for WebGL `index.html` and non-empty loader, wasm, data
  and framework files under `Build/`. Both existing outputs of the workspaces pass this check.
- **Restore.** With `existing_output="keep_copy"`, the previous output is moved back when Unity
  cannot start, exits with an error, exits 0 with a logged failure, or leaves an empty or
  incomplete output. What the failed build wrote is kept beside it as `<folder>.failed-<time>`.
- **Interrupted builds.** Each running build is recorded with its Unity process id. If the server or
  the PC stopped during a build, the next start finds the record. If that process is gone, the build
  is marked interrupted; an incomplete output is moved to `<folder>.interrupted-<time>` and the kept
  copy is put back. A Unity process that is still running is left alone. Nothing is deleted.

## Archived Library caches (verified, not restored)

The two workspaces' `Library` folders (5.45 GiB and 2.78 GiB) were zipped to another drive on
16 December. Before anything is restored, both archives were checked read-only:

| | WebGL | Windows |
|---|---|---|
| Entries, total bytes | 51,118 files, 5,855,784,486 bytes | 49,845 files, 2,989,511,605 bytes |
| Matches the archive's own index | yes | yes |
| CRC check of every entry | 0 failures | 0 failures |
| Unsafe paths (absolute, `..`, drive letters) | none | none |
| Root | one: `work/Release1216/<workspace>/Library/` | same |
| Packages in `PackageCache` vs `packages-lock.json` | 24 of 24 registry packages | 24 of 24 |
| Newest entry | 16 December 20:53 | 16 December 20:54 |

Restoring needs about 8.2 GiB on C: and the root prefix stripped. Without the caches the first
build re-imports every asset, which takes longer; its memory use has not been measured.
Restoring is left to the owner.

## Limitations

- Compile-stage memory was measured outside Unity only (above). `BINARYEN_CORES` was measured
  outside Unity (above). The RuntimeSpeed and LTO modes are not measured yet. The first approved builds measure them.
- The memory estimate is for the build's process tree. Other applications that grow during the
  build are only caught by the pressure levels, which can delay a build that has not started
  but never stop a running one.
- Output protection needs a workspace that names the output folder.
- Relay cannot keep connections open, and fbm heightmaps do not compress, so about 2 s of
  transfer per 8 MB stays.
