# Benchmarks

[简体中文](BENCHMARKS.md) · **English**

Real runs from `bench/suite.py` on 2026-12-16, 3 runs per case, medians with min–max. Raw samples:
[`bench/results/suite.json`](../bench/results/suite.json). These are measurements from one PC and one iPad
under the conditions below. They are evidence for decisions, not guarantees for other hardware or workloads.

## Setup and method

| | PC | iPad |
|---|---|---|
| Hardware | Intel Core i7-13700H (20 logical CPUs), 16 GB RAM, RTX 4060 Laptop (8 GB) | iPad Pro, A12Z (iPad8,9), 6 GB RAM |
| Software | Windows 11, Python 3.10.6, NumPy 1.26.0, SciPy 1.11.3, networkx 3.1 | a-Shell, Python 3.13.1, NumPy 2.3.1, SciPy 1.16.1, networkx 3.5 |
| State at start | 84% memory in use (about 2.5 GB free; Unity was open), CPU 8% | 61% memory in use, Relay round trip 73 ms |

- **PC process**: each run starts a fresh Python process (as `compute_local` does). `wall` includes process
  start; `compute` is the task alone. Peak memory is the process's peak working set from Windows.
- **iPad persistent**: the task goes through the journaled runner from an already running client, as the
  persistent MCP server does. `wall` is measured on the PC from send to reply. iOS gives no per-process
  memory, so the iPad peak is `tracemalloc` after top-level imports. It is a different measure from the
  PC's working set, so do not compare the two columns directly.
- **PC client Δ** is how much the calling process's working set changed for one iPad task: the real PC
  memory cost of offloading from a warm session.
- **Transport**: `direct_relay_cold` starts a fresh client process per call. `mcp_cold_first_call` starts a
  fresh MCP client and server, then makes one call. `mcp_persistent_call` is a later call in the same session.
  Peak memory sums the client's and the server's peak working sets (the venv launcher process is excluded).
- **Correctness**: every workload is seeded. Keys that must be exact (counts, indices, SHA-256 of integer
  arrays) were compared bit for bit, and floating-point keys with a relative tolerance of 1e-9 (1e-12 for
  the distance field and kNN).
- GPU and VRAM: every workload here is CPU-only, so the RTX GPU was not used. Its memory is not part of
  these numbers.
- Power use and thermals were not measured.

## Findings

1. **Correctness held everywhere.**
   - All 13 workloads gave matching results on both devices, despite different NumPy, SciPy and networkx versions.
   - Every repeated run gave the same result.
   - The geometry keeps its segment counts (1,441 poses × 1,500 edges), its 0.30 m clearance margin and
     its 0.05 m borderline band. 114 poses fall below the margin and 98 are borderline, identical on both devices.
2. **A warm session makes offloading almost free for PC memory.**
   - From a persistent client, an iPad task changed the PC's working set by 0.00–0.07 MiB (median).
   - The same task run locally peaked at 29–166 MiB.
   - A cold MCP start cost 120 MiB and 4.7–6.7 s more than a persistent call. A cold direct client cost
     27 MiB and about 0.35 s more.
   - This confirms the City Core Lite notes: cold MCP invocation was the overhead, not the iPad.
3. **Neither device wins everything.**
   - The iPad's compute time was lower on 12 of 13 workloads, but this PC was under heavy memory load.
   - End to end, the iPad was faster on 4, within 0.03 s on 4 and slower on 5, because of the Relay round
     trip and Python start (about 0.2–0.3 s).
   - For sub-second tasks, keeping the work local is as good.
4. **Algorithm choice matters more than device choice.**
   - The turning-clearance check with pure-Python loops took 2.10 s on the PC and 11.0 s on the iPad.
     That is the opposite of the City Core Lite observation, so do not generalize from one workload.
   - Vectorized, it took 0.47 s on the PC and 0.33 s on the iPad.
   - Chunked vectorization kept the speed and cut the PC peak from 82 to 33 MiB, and the iPad traced peak
     from 54 to 4 MiB.
5. **Chunking beats offloading for PC memory alone.**
   - Mandelbrot in 16-row chunks peaked at 30 MiB on the PC (whole grid: 123 MiB) and was also faster
     (0.61 s against 1.26 s compute).
6. **Hybrid helps when both devices are comparable.**
   - The 40-chunk Monte Carlo job took 1.35 s split 50/50, against 1.59 s on the PC alone and 2.64 s on
     the iPad alone, a 15% gain. The two ran at the same time; iPad chunks ran one after another.
7. **The iPad GPU is a separate, specialized option.**
   - See [RESEARCH.en.md](RESEARCH.en.md): a Metal float32 kernel ran 350–1400× faster than NumPy on the
     iPad's CPU, with exact float32 agreement.
   - There is no float64, and it does not extend Windows VRAM or run CUDA.

## Recommendations used by the scheduler

- Keep sub-second work local unless the PC is under memory or CPU pressure and the session is warm.
- Use a persistent MCP session (or batch work) for offloading. Never pay the cold MCP start per task.
- Optimize the algorithm first (vectorize, then chunk). Then decide the device.
- Offload work that generates its own inputs (seeds, parameters) and returns small summaries.
- Split chunkable work only when both devices have comparable speed for it.

## Reproduce

```powershell
$env:IPAD_IP = '<iPad LAN IPv4>'
$env:IPAD_RELAY_LOCAL_PYTHON = '<Python with NumPy, SciPy, networkx>'
& "$env:LOCALAPPDATA\aShellRelay\venv\Scripts\python.exe" -B bench\suite.py --runs 3
python bench\report.py
```

## Benchmark tables
3 runs per case; median, with min–max where runs differ.

### Workloads: PC process vs persistent iPad session
| Workload | Category | PC wall (s) | PC compute (s) | PC peak WS (MiB) | iPad wall (s) | iPad compute (s) | iPad traced peak (MiB) | PC client Δ (MiB) | Sent / received (KB) | Results agree |
|---|---|---|---|---|---|---|---|---|---|---|
| matrix | matrix | 0.55 (0.53–0.56) | 0.42 (0.41–0.43) | 44.4 (44.3–44.4) | 0.35 (0.33–0.36) | 0.12 (0.11–0.13) | 11.8 (11.8–11.8) | 0.04 (0.02–0.07) | 11.2 / 0.09 | yes |
| monte_carlo | Monte Carlo | 0.43 (0.42–0.45) | 0.30 (0.29–0.32) | 58.8 (58.7–58.9) | 0.48 (0.45–0.52) | 0.24 (0.24–0.24) | 31.4 (31.4–31.4) | 0.00 (0.00–0.07) | 11.3 / 0.05 | yes |
| integration | numerical integration | 0.39 (0.38–0.41) | 0.28 (0.27–0.29) | 150.3 (150.3–150.4) | 0.39 (0.38–0.41) | 0.13 (0.13–0.14) | 122.1 | 0.01 (0.00–0.12) | 11.2 / 0.05 | yes |
| turning_clearance | computational geometry | 3.12 (3.09–3.13) | 2.99 (2.97–3.01) | 64.2 (64.2–64.3) | 2.51 (2.47–2.55) | 2.26 (2.26–2.27) | 36.2 (36.2–36.2) | 0.06 (0.00–0.09) | 14.9 / 0.13 | yes |
| distance_field | static distance field | 0.71 (0.70–0.80) | 0.59 (0.57–0.67) | 63.4 (63.3–63.5) | 0.73 (0.72–0.78) | 0.48 (0.48–0.49) | 28.1 (28.1–28.1) | 0.01 (0.00–0.02) | 11.6 / 0.10 | yes |
| raster_overlap | raster generation / polygon overlap | 2.66 (2.57–2.68) | 2.54 (2.45–2.55) | 42.6 (42.5–42.6) | 2.05 (2.05–2.09) | 1.82 (1.82–1.82) | 14.2 (14.2–14.2) | 0.01 (0.00–0.07) | 12.5 / 0.14 | yes |
| knn | spatial index / nearest neighbour | 0.65 (0.65–0.68) | 0.53 (0.52–0.54) | 58.6 (58.6–58.7) | 0.79 (0.73–0.82) | 0.47 (0.47–0.47) | 16.0 (16.0–16.0) | 0.00 (-0.36–0.07) | 11.3 / 0.15 | yes |
| bootstrap | statistical resampling / bootstrap CI | 0.52 (0.51–0.53) | 0.39 (0.39–0.41) | 59.1 (59.0–59.1) | 0.60 (0.51–0.63) | 0.33 (0.33–0.33) | 31.5 (31.5–31.5) | 0.07 (-0.48–0.08) | 11.6 / 0.11 | yes |
| integer_allocation | integer allocation | 0.33 (0.33–0.34) | 0.21 (0.21–0.22) | 28.7 (28.7–28.8) | 0.41 (0.40–0.42) | 0.13 (0.13–0.14) | 0.9 (0.9–0.9) | 0.01 (0.00–0.03) | 11.8 / 0.12 | yes |
| routing | network routing | 0.77 (0.75–0.78) | 0.63 (0.61–0.64) | 59.5 (59.1–59.5) | 0.91 (0.89–1.28) | 0.65 (0.65–0.93) | 17.2 (17.2–17.2) | 0.00 (-0.06–0.12) | 11.5 / 0.09 | yes |
| image | image processing | 0.43 (0.41–0.45) | 0.29 (0.28–0.32) | 92.9 (92.8–92.9) | 0.40 (0.39–0.46) | 0.17 (0.16–0.17) | 65.0 (65.0–65.0) | 0.03 (0.01–0.08) | 11.6 / 0.10 | yes |
| aggregation | large aggregation | 0.38 (0.36–0.39) | 0.25 (0.24–0.27) | 165.7 (165.6–165.8) | 0.39 (0.38–0.41) | 0.16 (0.16–0.17) | 138.2 (138.2–138.2) | 0.01 (0.00–0.02) | 11.5 / 0.14 | yes |
| mandelbrot | original benchmark (Mandelbrot) | 1.32 (1.31–1.33) | 1.19 (1.19–1.21) | 123.3 (123.3–123.4) | 1.16 (1.16–1.24) | 0.88 (0.88–0.89) | 76.0 | 0.02 (-0.52–0.08) | 11.5 / 0.04 | yes |

- PC wall includes starting a fresh Python process; compute is the task alone.
- PC peak WS is the task process's peak working set. iPad traced peak is tracemalloc after top-level imports (iOS exposes no per-process memory).
- PC client Δ is the change in the calling process's working set for one iPad task.

### Transport: how the iPad is called
| Workload | Strategy | Wall (s) | Call (s) | PC peak memory (MiB) |
|---|---|---|---|---|
| monte_carlo | direct_relay_cold | 0.81 (0.79–0.83) | 0.48 (0.46–0.51) | 27.2 (27.2–27.4) |
| monte_carlo | mcp_cold_first_call | 5.21 (5.04–5.29) | 0.52 (0.47–0.52) | 120.6 (120.0–121.5) |
| monte_carlo | mcp_persistent_call | 0.46 (0.44–0.53) | 0.46 (0.44–0.53) | +0.00 (0.00–0.09) |
| mandelbrot | direct_relay_cold | 1.47 (1.46–1.51) | 1.14 (1.14–1.19) | 27.2 (27.1–27.4) |
| mandelbrot | mcp_cold_first_call | 7.79 (7.76–7.83) | 1.18 (1.17–1.19) | 119.8 (119.2–120.4) |
| mandelbrot | mcp_persistent_call | 1.11 (1.09–1.16) | 1.11 (1.09–1.16) | +0.00 (0.00–0.08) |

### Algorithm and memory variants
| Workload | Strategy | Device | Wall (s) | compute (s) | Peak (MiB) | Stable result |
|---|---|---|---|---|---|---|
| turning_clearance_small | original_loops | pc | 2.23 (2.20–2.23) | 2.10 (2.08–2.11) | 29.3 (29.2–29.3) | yes |
| turning_clearance_small | original_loops | ipad | 11.22 (11.13–11.27) | 11.00 (10.90–11.01) | 1.3 (1.3–1.3) | yes |
| turning_clearance_small | optimized_vector | pc | 0.60 (0.59–0.60) | 0.47 (0.46–0.48) | 81.8 (81.8–81.8) | yes |
| turning_clearance_small | optimized_vector | ipad | 0.61 (0.60–0.69) | 0.33 (0.33–0.33) | 53.8 (53.8–53.8) | yes |
| turning_clearance_small | chunked_vector | pc | 0.61 (0.61–0.61) | 0.49 (0.48–0.49) | 32.7 (32.6–32.7) | yes |
| turning_clearance_small | chunked_vector | ipad | 0.57 (0.48–0.60) | 0.31 (0.31–0.31) | 4.4 (4.4–4.4) | yes |
| mandelbrot | whole_grid | pc | 1.38 (1.36–1.38) | 1.26 (1.24–1.26) | 123.4 (123.2–123.5) | yes |
| mandelbrot | whole_grid | ipad | 1.16 (1.14–1.19) | 0.88 (0.88–0.89) | 76.0 | yes |
| mandelbrot | chunked_16_rows | pc | 0.73 (0.70–0.75) | 0.61 (0.57–0.63) | 30.3 (30.3–30.5) | yes |
| mandelbrot | chunked_16_rows | ipad | 1.08 (1.05–1.10) | 0.87 (0.87–0.87) | 1.4 | yes |

### Hybrid: PC and iPad at the same time
| Strategy | Wall (s) | Busy s (PC / iPad) | Stable result |
|---|---|---|---|
| pc_only | 1.59 (1.55–1.62) | 3.13 / 0.00 | yes |
| ipad_only | 2.64 (2.61–2.71) | 0.00 / 2.61 | yes |
| hybrid_50_50 | 1.35 (1.28–1.46) | 1.58 / 1.32 | yes |

### iPad Metal GPU kernels (2.1)

2026-12-16, through `ipad_metal_benchmark`. Raw: [v21_metal.json](../bench/results/v21_metal.json). Outputs were identical (SHA-256) on the iPad GPU, the iPad CPU and the PC CPU. More context in [UNITY_MEMORY.en.md](UNITY_MEMORY.en.md#ipad-metal-backend).

| Workload | iPad GPU kernel | PC waits | iPad CPU NumPy | PC CPU NumPy | PC peak private (PC run) |
|---|---:|---:|---:|---:|---:|
| fbm 2049², 8 octaves | 4.9 ms | 0.88 s | 1.54 s | 4.06 s | 1,032 MiB |
| distance field 1024², 256 points | 6.2 ms | 0.48 s | 0.42 s | 0.66 s | 648 MiB |
| mandelbrot 2048×1536, 256 iterations | 6.3 ms | 0.63 s | 7.47 s | 13.97 s | 739 MiB |
| matmul 1024³ | 34 ms | 0.49 s | | | |

Returning a 16.8 MB float32 array took 13.2 s, which outweighs the compute. Return 16-bit data, tiles or statistics.

### iPad GPU transfers end to end (2.2)

2026-12-16, through the MCP server into a stand-in Unity project, 2049×2049 RAW16 heightmap (8,396,802 bytes). Raw: [v22_transfer.json](../bench/results/v22_transfer.json); script: `bench/transfer_e2e.py`. Times are what the MCP client waited for the whole request.

| Request | 2.1 | 2.2 |
|---|---:|---:|
| Download only | 7.86 s (34 calls) | 2.44 s (4 calls) |
| Create the asset | 8.45 s | 3.26 s |
| Replace with a new seed | 8.16 s | 2.59 s |
| Identical request again | — | 0.03 s (PC cache) |
| 1025×1025 tile | — | 1.34 s |

The GPU kernel took 10 ms of each request. One a-Shell interpreter slot was broken during these runs, so retried reads are included.

### Automatic routing (2.3)

`bench/route_acceptance.py`, 17 December 2026, single runs, raw data in
[bench/results/v23_routing.json](../bench/results/v23_routing.json). Each placement is what the router
chose with no device given; "forced onto the PC" is a second run of the same job measured for comparison.

| Job | Router's choice | End to end | Forced onto the PC |
|---|---|---|---|
| `sum(range(1000))` | PC | 0.62 s | — |
| NumPy, 4096×4096 random matrix × 64 columns | iPad Python | 0.89 s | 1.70 s, peak working set 164 MiB, private 790 MiB |
| Metal fBm 2048², 6 octaves | iPad GPU | 0.85 s (validated bit-exact) | 5.36 s, 430 MiB working set, 1,029 MiB private |
| Sum of squares, 2 million items, 8 chunks | both | 1.70 s, exact, cross-check digests equal | — |

The private figures are much larger than the working sets: memory is committed but mostly never
touched (likely per-thread BLAS buffers; not verified), the same pattern as the Unity editor's private bytes. Commit headroom and
physical memory are separate limits on a 16 GB PC; offloading these jobs relieves both.
