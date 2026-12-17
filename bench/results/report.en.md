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
