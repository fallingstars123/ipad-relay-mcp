# Windows 内存、Unity 构建与 iPad GPU（2.1 版）

**简体中文** · [English](UNITY_MEMORY.en.md)

2.1 版针对一个问题：Unity 批处理构建让 16 GB 的 Windows 工作站内存占用超过 90%。新增四部分：
- 内存监控
- 调度器和队列都会遵守的内存压力等级
- 只等待、只给建议的构建编排与分析
- 在 iPad 上运行、经过验证的 Metal 后端，用来承接可以离开 PC 的工作

这些功能都不会修改 Windows 设置、Unity 项目设置、画质、贴图或构建目标，也不会终止任何进程。

## 一次真实 WebGL 构建的内存情况

数据来自在 i7-13700H / 16 GB 笔记本上对一次 Unity 6000.3.23f1 WebGL 批处理构建的只读观测（2026-12-16，每秒采样一次，从 wasm-opt 阶段到退出）。原始数据：[v21_unity_webgl_profile.json](../bench/results/v21_unity_webgl_profile.json)。

| 测量项 | 数值 |
|---|---:|
| 构建进程树私有内存峰值 | 7,911 MiB，出现在 wasm-opt 阶段 |
| 仅 wasm-opt | 私有 4,011 MiB |
| 同一构建中的 Unity.exe | 私有 3,342 MiB（大部分已换出或被压缩，工作集只有 17 MiB） |
| 可用物理内存最低值 | 1,002 MiB |
| 最高内存负载 / 提交量 | 93.8% / 提交上限的 94.9% |
| wasm-opt 用时 | 观测的 116 秒中占 92 秒 |

同时还有另一个 Unity 批处理进程在运行，私有内存 4 GiB。在这种状态下再启动其他耗内存的工作，有提交量耗尽的风险。

## 监控

`winmon.py` 只用 ctypes，不增加依赖：

| 来源 | 内容 | 开销 |
|---|---|---|
| `GlobalMemoryStatusEx`、`GetPerformanceInfo` | 物理内存总量/可用量、负载、提交量/上限/峰值、缓存、内核池 | 不到 1 毫秒；压力采样器每 5 秒读一次 |
| `GetSystemTimes` | CPU 占用率 | 读两次 |
| Toolhelp 快照 + `GetProcessMemoryInfo` | 进程树、私有字节（提交）、工作集、峰值、创建时间、命令行 | Unity 视图约 0.5 秒 |
| PDH（英文计数器名） | GPU 引擎占用、专用/共享显存、磁盘吞吐和繁忙度、每秒换入页数、页面文件占用 | 约 0.5 秒 |
| PDH `Process(*)` | 每个进程的私有工作集、压缩存储 | 约 3.6 秒，只在 `system_resource_report` 中使用 |

物理内存和提交量分开报告：
- 物理内存（正在使用的 RAM）可以靠换页和压缩缓解。
- 提交量是系统已承诺给进程的内存。提交量达到上限时，不管还有多少空闲 RAM，分配都会失败。

进程树按私有字节求和，共享页不会被重复计算。工作集只显示、不求和。子进程只有在创建时间晚于父进程时才会被计入，所以被复用的进程号不会算到错误的进程树里。

Unity 构建进程树按工具识别：

| 工具 | 角色 |
|---|---|
| UnityShaderCompiler | 着色器编译 |
| bee_backend | 构建调度 |
| dotnet / netcorerun / csc / ILPP runner | 托管构建工具 |
| il2cpp | IL2CPP 转换 |
| clang / clang++ | C++ 编译 |
| wasm-ld / lld | 链接 |
| wasm-opt | WebAssembly 优化 |
| Emscripten 的 node 和 python | Emscripten 工具 |

node 和 python 只有在路径位于 Unity 或 Emscripten 目录下时才计入。当前阶段取自仍在运行并占用 CPU 的最后阶段工具。着色器编译器、Bee 这类长期存在的辅助进程只在忙碌时计入。

## 压力等级

| 等级 | 物理内存负载 | 其他触发条件 | 效果 |
|---|---|---|---|
| NORMAL | 低于 70% | | 正常调度 |
| MODERATE | 70–80% | | 优先选择省内存的算法 |
| HIGH | 80–90% | 可用内存低于 2 GiB，或提交量 ≥ 90% | `balanced` 调度改按 `memory_first`；队列只用一半本地工作进程；可选任务等待 |
| CRITICAL | 高于 90% | 可用内存低于 1 GiB，或提交量 ≥ 95% | 只用一个本地工作进程；声明超过 256 MiB 的任务和可选任务等待；除非指定 `local_only`，否则阻止耗内存的本地方案；不放行任何 Unity 构建 |

等级的变化方式：
- 上升：立即生效。
- 趋势：负载持续上升时（对最近 2 分钟做最小二乘拟合，样本至少覆盖 30 秒），等级最多提前上调一级。
- 下降：每次只降一级，并且要求所有信号都比阈值低 5 个百分点（MiB 下限为 25%），当前等级也已保持 30 秒。负载在阈值附近徘徊不会导致等级来回跳；测试中在 89.5% 和 90.5% 之间交替 200 次，等级没有变化一次。

这些阈值是针对这台笔记本的起点，不是通用规则。可以用 `IPAD_RELAY_PRESSURE`（JSON，例如 `{"high": 85}`）或 `<home>/pressure.json` 覆盖。

等待中的任务留在队列里，不会被丢弃。没有声明峰值的任务按轻量任务处理，所以耗内存的工作请在 `ipad_submit` 中填写 `peak_mib`。

## 构建：状态、内存剖析、分析、建议

- `unity_build_status`：列出当前所有 Unity.exe 进程树，包括在服务器外启动的构建。每个进程树都显示类型（构建、其他批处理进程或交互式编辑器）、阶段、忙碌的工具、私有内存和最大的几个进程。
- `unity_build_memory_profile`：以只读方式观测一个正在运行的构建，最长 30 分钟。
  - 按间隔采样进程树和系统内存。
  - 记录每个阶段的时长、进程树私有内存峰值、系统占用峰值、最低可用内存和占用最多的角色。
  - 用监控时间戳读取构建 `-logFile` 中的新行。
  - 剖析结果保存在服务器的 `unity-builds` 文件夹。
- `unity_build_analyze`：分析日志或已保存的剖析结果。
  - 日志：按类别统计 Bee 动作，包括 Bee 自己记录的每个动作秒数；列出最慢的动作，以及导入、着色器编译、构建结果和出错工具的退出码。
  - 绝对路径会替换为 `<path>`。
  - 只读取已授权项目、Unity 编辑器日志文件夹、服务器文件夹或 `IPAD_RELAY_ALLOWED_DIRS` 中的日志。
- `unity_build_recommend`：根据当前构建、内存和最近的剖析结果给出建议。例如：
  - 让构建依次进行
  - 构建期间关闭闲置的编辑器
  - 提交量快要用完
  - 峰值出现在 wasm-opt 阶段，可以先剖析一次 Development 构建或“Build Time”优化级别的构建作比较，再做决定

  设置由你决定。

## 低内存构建编排

`unity_build_queue` 默认只给出计划，只有传入 `start=True` 才会运行。完整构建开销很大，请先确认。保护措施：

- **授权：** 只能构建 `IPAD_RELAY_UNITY_PROJECTS` 中列出的项目（多个条目用 `;` 分隔）。编辑器版本从 `ProjectSettings/ProjectVersion.txt` 读取，在 Unity Hub 目录中查找，也可以用 `IPAD_RELAY_UNITY_EDITOR` 指定。
- **参数：** 使用 `-batchmode -quit -projectPath -buildTarget -logFile -timestamps`，再加上 `-executeMethod`，或者 `-activeBuildProfile` 加 `-build`。这些参数都在 Unity 6000.3 文档中有说明，也都出现在已安装的 6000.3.23f1 `Unity.dll` 中。Unity 6 没有 WebGL 播放器参数，所以 WebGL 构建需要构建方法或构建配置文件。
- **串行化：** 系统级命名互斥锁保证同一时间只运行一个编排构建，跨所有服务器进程都有效。
- **放行条件：** 出现以下任一情况时，构建会等待，不会终止任何进程：
  - 有其他 Unity 批处理构建在运行
  - 压力为 HIGH 或 CRITICAL
  - 可用内存不足 1 GiB
  - 剩余提交量低于预估峰值加 1 GiB

  预估峰值取同一项目、同一目标以前剖析过的构建的峰值中位数。在有剖析数据之前使用假设值（WebGL 6 GiB，Win64 4 GiB）。如果在 `max_wait_minutes` 内内存始终不够，就不会启动构建。
- **剖析：** 每个编排构建都会被剖析并保存，所以下一次的预估是实测值。
- **缓存：** 不动 `Library/` 和 Bee 缓存。
- `job_worker_count` 会传入 `-job-worker-count`。它只限制 Unity 的作业工作线程，不限制 Bee、IL2CPP、clang 或 Emscripten。
- `emcc_cores_experimental` 会设置 `EMCC_CORES`。Unity 自带的 Emscripten 会读取它来控制自身的并行步骤（`tools/shared.py`）。它能否降低由 Bee 驱动的 WebGL 构建的内存尚未验证，因此标为实验性。

## iPad Metal 后端

`metal/ipad_metal.py` 在 iPad 上运行。每个版本只上传一次到传输工作区（按 SHA-256 命名），旧版本会被删除。请求只携带参数，不接受 Metal 源代码。

| 内核 | 用途 | 与 NumPy float32 参考实现的比对方式 |
|---|---|---|
| `fbm` | 地形高度图噪声（值噪声 fBm） | 逐位一致 |
| `distance_field` | 到点集的距离（类似 SDF 的遮罩） | ≤ 3 ulp（实测为 0） |
| `blur` | 可分离高斯模糊 | 逐位一致 |
| `matmul` | float32 矩阵乘法 | 严格的 float32 误差界 γₖ·\|A\|\|B\| |
| `mandelbrot` | 逃逸次数 | 逐位一致 |
| `particles` | 带阻尼的弹簧积分 | 逐位一致 |

- 精度：
  - 关闭乘加融合（`fp contract(off)`）和快速数学，参考实现按相同顺序执行相同运算。
  - 校验失败时返回错误，不返回数据。
  - 默认校验抽样行，`validate="full"` 校验全部数值。
  - `precision="float64"` 会被拒绝，PC 端和 iPad 端各检查一次，绝不转换。
- 内存：缓冲区受设备的 `maxBufferLength` 和 `max_mib`（默认 768 MiB）限制。可选的 Metal 选择器会先用 `respondsToSelector:` 检查，因为未知选择器会让 Python 直接崩溃。
- 编译缓存：进程内缓存管线。iPadOS 还会在进程之间缓存编译好的着色器；实测编译时间从首次的 0.28 秒降到 0.2 毫秒。
- CPU 回退：设置 `cpu_fallback=True` 后，如果 iPad 无法连接，就在 PC 上运行同一个 NumPy 参考实现（fbm、mandelbrot、distance_field）。压力为 CRITICAL 时不回退。iPad 结果为 `unknown` 的任务永远不会重试。

### 实测（2026-12-16，[v21_metal.json](../bench/results/v21_metal.json)）

| 工作负载 | iPad GPU 内核 | iPad 任务 / PC 等待 | iPad CPU NumPy | PC CPU NumPy | PC 运行时的私有内存峰值 |
|---|---:|---:|---:|---:|---:|
| fbm 2049²，8 个八度 | 4.9 毫秒 | 0.17 秒 / 0.88 秒 | 1.54 秒 | 4.06 秒 | 1,032 MiB |
| 距离场 1024²，256 个点 | 6.2 毫秒 | 0.09 秒 / 0.48 秒 | 0.42 秒 | 0.66 秒 | 648 MiB |
| mandelbrot 2048×1536，256 次迭代 | 6.3 毫秒 | 0.15 秒 / 0.63 秒 | 7.47 秒 | 13.97 秒 | 739 MiB |
| 模糊 2048²，半径 8 | 6.3 毫秒 | 1.04 秒 / 1.49 秒 | | | |
| matmul 1024³ | 34 毫秒 | 0.21 秒 / 0.49 秒 | | | |
| 粒子 100 万 × 200 步 | 15 毫秒 | 0.08 秒 / 0.38 秒 | | | |

- 在三种设备上都测过的三个内核，结果完全一致（iPad GPU、iPad CPU 上的 NumPy 2.3.1、PC CPU 上的 NumPy 1.26 得到相同的 SHA-256）。
- 开始时 PC 内存负载为 67%。PC CPU 结果是单次运行，而这台笔记本此前的计时波动可达 2 倍。
- 模糊的时间包括在 iPad CPU 上生成输入数据。
- 卸载到 iPad 可以避免最后一列所示的 PC 内存峰值；iPad 调用在 PC 端只由常驻服务器处理，每次调用几乎不增加内存。

**瓶颈在传输。** 把 2049² 的 float32 高度图（16.8 MB）传回 PC 用了 13.2 秒，因为噪声数据几乎无法压缩。同样的地形以 Unity 16 位 RAW（8.4 MB）格式，从请求到写入项目共用 8.2–8.5 秒。应尽量返回统计量、16 位数据或分块，而不是完整的 float32 数组。资源未变化或被拒绝写入时，会先比较 iPad 上文件的 SHA-256 与现有资源，0.5 秒内得出结论，不发生传输。

### 把资源写回 Unity 项目

`ipad_metal_compute(..., format="raw16", unity_project=..., unity_asset_path="Assets/Generated/terrain.raw")` 会把结果写入已授权的项目。规则：
- 路径必须在 `Assets/` 内；`..`、隐藏或以 `~` 结尾的文件夹、未知文件类型和 `.meta` 文件都会被拒绝。
- 不传 `overwrite=True` 时，绝不覆盖已有资源。内容相同时不做任何改动，Unity 无需重新导入。
- 从不写 `.meta` 文件。被替换的资源保留原来的 `.meta`、GUID 和导入设置。
- 文件先放在 `<project>/Temp`，核对 SHA-256 后一步移动到位。
- 自动命名的结果文件用完后会从 iPad 上删除。

## iPad GPU 不能做什么

- 它是通过 Wi-Fi 连接的另一台设备，不会给 PC 或 RTX 4060 增加显存。
- 它不能运行 CUDA。
- 它不能取代 Unity 的 WebGL 编译器（Emscripten、wasm-opt），也不能取代 Unity 构建的任何环节。
- 它的作用是生成数据，例如高度图、遮罩和距离场，这样 Unity 构建期间 PC 不必持有这些中间数组。

## 验证

```powershell
python -m unittest discover -s tests   # 146 个测试，不需要 iPad
python check_mcp.py --v21              # 内存和 Unity 工具（只读），以及所有 Metal 内核的完整校验
```
