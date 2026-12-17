# iPad GPU and Apple frameworks: research notes

[简体中文](RESEARCH.md) · **English**

Measured on an iPad Pro with an A12Z (iPadOS, a-Shell, Python 3.13, NumPy 2.3.1). The raw
outputs are in [`bench/results/metal_poc.json`](../bench/results/metal_poc.json) and
[`bench/results/accelerate_probe.json`](../bench/results/accelerate_probe.json). They are
evidence from one device. They do not guarantee results on other hardware or workloads.

## What Python in a-Shell can reach

| Framework | Loads through ctypes | Key class found | Used in practice |
|---|---|---|---|
| Metal | yes | `MTLCompileOptions` | yes: kernel compiled and run (below) |
| MetalPerformanceShaders | yes | `MPSMatrixMultiplication` | not tried: needs more Objective-C plumbing |
| Core ML | yes | `MLModel` | not tried: needs a compiled model, see below |
| Accelerate | yes | (C API) | yes: `cblas_sgemm`, `cblas_dgemm` timed |

No PyObjC, no Xcode and no app signing are involved. The proof of concept calls
`objc_msgSend` through ctypes with an exact signature for each call, which arm64 requires.

## Metal compute: working proof of concept

[`research/metal_poc.py`](../research/metal_poc.py) compiles a Metal kernel from source at
run time, runs a float32 Mandelbrot escape-count grid on the GPU, and compares every pixel
with NumPy on the iPad's CPU.

| Grid, iterations | GPU kernel | GPU dispatch (wall) | NumPy float32 (CPU) | Differing pixels vs NumPy float32 |
|---|---|---|---|---|
| 1024×768, 256 | 5.3 ms | 5.9 ms | 1.86 s | 0 |
| 2048×1536, 512 | 10.8 ms | 11.4 ms | 14.9 s | 0 |

Times are the median of 3 dispatches. Compiling the shader takes 0.22 s the first time;
iOS caches it after that (0.7 ms). Buffers use shared storage. On this unified-memory chip
the CPU reads results without a copy.

**Precision findings.** These matter because the project must never reduce accuracy silently.

- Apple GPUs have no float64 in Metal. Any task that needs float64 must stay on the CPU.
- By default the Metal compiler fuses multiply and add (FMA). Even with fast math off,
  0.28% of pixels then differed from NumPy float32, by up to 247 iterations near the set's boundary.
- With `#pragma METAL fp contract(off)` and fast math off, the GPU counts matched NumPy
  float32 **exactly**. The proof of concept uses this setting.
- float32 still differs from float64 near the boundary (0.25–0.35% of pixels), on the CPU and the GPU alike.
  That is a property of float32, not of Metal.

**What this does not mean.** The iPad GPU does not extend Windows VRAM, and it cannot run
CUDA. It is a separate device that runs Metal kernels written for it, on data sent over
the Relay. The 300–1400× speedup is measured against NumPy on the iPad's CPU, for one
embarrassingly parallel float32 kernel. It is not a comparison with the PC's RTX GPU.

## Accelerate BLAS

`cblas_sgemm` and `cblas_dgemm` from Accelerate against `a @ b` in NumPy, which bundles
OpenBLAS 0.2.20. Median of 3 runs on random square matrices:

| | n=512 | n=1024 |
|---|---|---|
| sgemm (float32) | Accelerate 2.4× faster | Accelerate 0.92× (slower) |
| dgemm (float64) | Accelerate 0.57× (slower) | Accelerate 1.29× faster |

Errors against a float64 reference were normal for each precision (float32 about 1e-6,
float64 about 3e-15). Accelerate gives no consistent gain, so the project does not use it.
Re-measure before changing that decision: three runs on a passively cooled tablet are noisy.

## Core ML and MPS

- **Core ML** loads, but it needs a compiled model (`.mlmodelc`, or an `.mlmodel` compiled on the
  device with `MLModel compileModelAtURL:`). coremltools, which converts models, does not
  run in a-Shell. This project has no inference workload that needs Core ML, so it is
  documented as feasible and left unbuilt.
- **MPS** (for example `MPSMatrixMultiplication`) is reachable the same way as Metal. It would add
  float32/float16 matrix and image kernels without hand-written shaders. That is a good next
  step if GPU matrix work is ever needed. It inherits Metal's no-float64 limit.

## Is a native Swift app needed?

Not for the current goals:

- Metal, Accelerate and the other frameworks are reachable from a-Shell's Python, as shown above.
- A native app cannot be built from this Windows PC: it needs Xcode on a Mac, an Apple
  developer signing identity, and installation on the device. This is a hard blocker for this project.
- A native app would solve real a-Shell limits:
  - background execution (iPadOS suspends a-Shell when it leaves the foreground)
  - a persistent worker with long-lived Python state
  - a proper sandbox for agent tools, see the Codex section below

  None of these is required for the measured workloads.

## Codex on the iPad: why delegation stays off

Codex CLI 0.160.0 runs in a-Shell, but it cannot isolate a task:

- `codex sandbox` reports that it is not supported on this operating system.
- Any `read-only` or `workspace-write` run is refused: Codex says iOS cannot enforce its
  filesystem or network restrictions, and suggests `danger-full-access`.

`danger-full-access` would let the agent read the whole a-Shell container, including
`~/Documents/.relay.json`, which holds the Relay token. The `ipad_codex_task` tool therefore:

- stays disabled unless `IPAD_RELAY_ENABLE_CODEX=1`
- checks isolation before every task, without any model call
- reports `blocked` when the sandbox is refused, and never falls back to a weaker mode

With a current Codex build on iPadOS it reports `blocked`. If a future Codex can enforce a
sandbox on iOS, the same check lets the tool run without code changes. Model inference
always happens in OpenAI's cloud, so delegation never makes the iPad do the model's
computation.
