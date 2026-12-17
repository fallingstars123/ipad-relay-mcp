# iPad GPU 与 Apple 框架：研究笔记

**简体中文** · [English](RESEARCH.en.md)

测量环境：A12Z 芯片的 iPad Pro（iPadOS、a-Shell、Python 3.13、NumPy 2.3.1）。原始输出见
[`bench/results/metal_poc.json`](../bench/results/metal_poc.json) 和
[`bench/results/accelerate_probe.json`](../bench/results/accelerate_probe.json)。这些是单台设备上的实测证据，不代表其他硬件或任务也能得到同样结果。

## a-Shell 里的 Python 能用到什么

| 框架 | 能否用 ctypes 加载 | 找到的关键类 | 是否实际使用 |
|---|---|---|---|
| Metal | 能 | `MTLCompileOptions` | 是：编译并运行了内核（见下文） |
| MetalPerformanceShaders | 能 | `MPSMatrixMultiplication` | 未尝试：需要更多 Objective-C 调用代码 |
| Core ML | 能 | `MLModel` | 未尝试：需要已编译的模型，见下文 |
| Accelerate | 能 | （C 接口） | 是：测了 `cblas_sgemm`、`cblas_dgemm` |

不需要 PyObjC、Xcode 或应用签名。概念验证通过 ctypes 调用 `objc_msgSend`，并按 arm64 的要求为每次调用指定精确的函数签名。

## Metal 计算：可运行的概念验证

[`research/metal_poc.py`](../research/metal_poc.py) 在运行时从源码编译 Metal 内核，在 GPU 上计算 float32 的 Mandelbrot 逃逸次数网格，并与 iPad CPU 上 NumPy 的结果逐像素比较。

| 网格、迭代次数 | GPU 内核 | GPU 调度（墙钟） | NumPy float32（CPU） | 与 NumPy float32 不同的像素 |
|---|---|---|---|---|
| 1024×768，256 | 5.3 毫秒 | 5.9 毫秒 | 1.86 秒 | 0 |
| 2048×1536，512 | 10.8 毫秒 | 11.4 毫秒 | 14.9 秒 | 0 |

时间取 3 次调度的中位数。着色器首次编译需 0.22 秒，之后 iOS 会缓存（0.7 毫秒）。缓冲区使用共享存储，在这颗统一内存芯片上 CPU 读取结果无需复制。

**精度结论**（项目不允许悄悄降低精度，所以这些很重要）：

- Apple GPU 的 Metal 没有 float64。需要 float64 的任务必须留在 CPU 上。
- Metal 编译器默认会把乘法和加法融合（FMA）。即使关闭快速数学，仍有 0.28% 的像素与 NumPy float32 不同，在集合边界附近最多相差 247 次迭代。
- 加上 `#pragma METAL fp contract(off)` 并关闭快速数学后，GPU 结果与 NumPy float32 **完全一致**。概念验证采用这一设置。
- float32 与 float64 在边界附近仍有差异（0.25–0.35% 的像素），CPU 和 GPU 都一样。这是 float32 本身的特性，与 Metal 无关。

**这不意味着什么**：iPad GPU 不能扩展 Windows 显存，也不能运行 CUDA。它是一台独立设备，运行专门为它编写的 Metal 内核，数据经 Relay 传输。300–1400 倍的加速是相对 iPad CPU 上的 NumPy、针对一个高度并行的 float32 内核测得的，不是与电脑 RTX 显卡的比较。

## Accelerate BLAS

将 Accelerate 的 `cblas_sgemm`、`cblas_dgemm` 与 NumPy 的 `a @ b`（自带 OpenBLAS 0.2.20）比较，随机方阵，取 3 次的中位数：

| | n=512 | n=1024 |
|---|---|---|
| sgemm（float32） | Accelerate 快 2.4 倍 | Accelerate 0.92 倍（更慢） |
| dgemm（float64） | Accelerate 0.57 倍（更慢） | Accelerate 快 1.29 倍 |

与 float64 参考值相比，误差都在各自精度的正常范围（float32 约 1e-6，float64 约 3e-15）。Accelerate 没有稳定的收益，所以项目不使用它。改变这个决定前请重新测量：被动散热的平板上只跑 3 次，噪声较大。

## Core ML 与 MPS

- **Core ML** 可以加载，但需要已编译的模型：`.mlmodelc`，或在设备上用 `MLModel compileModelAtURL:` 编译 `.mlmodel`。用于转换模型的 coremltools 无法在 a-Shell 中运行。项目目前没有需要 Core ML 的推理任务，因此只记录为可行、暂不实现。
- **MPS**（例如 `MPSMatrixMultiplication`）可以用与 Metal 相同的方式调用，不必手写着色器就能获得 float32/float16 的矩阵和图像内核。如果将来需要 GPU 矩阵计算，这是合适的下一步。它同样没有 float64。

## 需要原生 Swift 应用吗？

就当前目标而言不需要：

- 如上所示，a-Shell 的 Python 已经能调用 Metal、Accelerate 等框架。
- 这台 Windows 电脑无法构建原生应用：需要 Mac 上的 Xcode、Apple 开发者签名，以及安装到设备。这是本项目的硬性障碍。
- 原生应用能解决 a-Shell 的一些真实限制：
  - 后台运行（a-Shell 离开前台后会被 iPadOS 挂起）
  - 能长期保持 Python 状态的常驻进程
  - 为智能体工具提供真正的沙箱（见下文 Codex 部分）

  但实测的任务都不依赖这些。

## iPad 上的 Codex：为何委派保持关闭

Codex CLI 0.160.0 能在 a-Shell 中运行，但无法隔离任务：

- `codex sandbox` 提示该操作系统不支持。
- 任何 `read-only` 或 `workspace-write` 的运行都会被拒绝：Codex 表示 iOS 无法执行其文件系统和网络限制，并建议改用 `danger-full-access`。

`danger-full-access` 会让智能体读取整个 a-Shell 容器，包括保存 Relay 令牌的 `~/Documents/.relay.json`。因此 `ipad_codex_task` 工具：

- 除非设置 `IPAD_RELAY_ENABLE_CODEX=1`，否则保持关闭
- 每个任务开始前检查隔离（不调用模型）
- 沙箱被拒绝时报告 `blocked`，绝不退回到更弱的模式

在当前的 Codex 版本和 iPadOS 上，它会报告 `blocked`。如果将来的 Codex 能在 iOS 上执行沙箱，同样的检查会让工具无需改代码即可运行。模型推理始终在 OpenAI 云端进行，委派并不会让 iPad 承担模型的计算。
