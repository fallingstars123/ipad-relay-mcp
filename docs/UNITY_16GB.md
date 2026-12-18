# 16 GB 工作站上的 Unity WebGL 构建（2.2 版）

**简体中文** · [English](UNITY_16GB.en.md)

目标：让 16 GB 内存的 Windows 电脑稳定完成 Unity WebGL 构建、不耗尽内存，并只在确有实测收益时使用 iPad。下文内容均已对照已安装的工具链核实，或于 2026-12-16 实测；未实测的会注明。

## 构建工作区

同一个项目可能从多个文件夹构建，例如一个源项目，加上专门用于 WebGL 和 Windows 构建、各自带 Unity Editor 的副本。2.2 版用一个**本地**文件描述这些文件夹，它绝不进入仓库：`%LOCALAPPDATA%\aShellRelay\unity_workspaces.json`，或 `IPAD_RELAY_UNITY_WORKSPACES` 指定的路径。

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

- **授权。** 工作区的项目文件夹可以被构建、可以接收生成的资源，效果等同于 `IPAD_RELAY_UNITY_PROJECTS` 中的一项。该变量中原有的项目不受影响。
- **每个项目一个 Editor。** `editor` 把工作区固定到它自己的 `Unity.exe`。其版本（从可执行文件的版本资源读取）必须与 `ProjectSettings/ProjectVersion.txt` 一致。没有工作区的项目仍使用 `IPAD_RELAY_UNITY_EDITOR` 或 Unity Hub 的 Editor。
- **输出保护。**
  - 构建方法若从环境变量读取输出目录（`output_env`），每次构建都使用新文件夹（`Build/Web-<时间>`），不会覆盖任何内容。
  - 构建方法若写入固定目录（只有 `output`），而该目录已有文件，则构建不会启动。除非你选择 `existing_output="keep_copy"`（构建开始前把旧文件移到 `<目录>.prev-<时间>`）或 `"replace"`。
  - 没有工作区的项目，输出目录未知，计划中会说明。
- **实测证据。** 作为首次估算使用的实测峰值。没有实测就不要填写。
- **参考日志。** `unity_build_analyze` 可以读取的历史构建日志，即使它们位于项目文件夹之外。
- `unity_workspaces` 只读地检查每个工作区，并报告：
  - 文件夹是否是 Unity 项目
  - Editor 是否存在、版本是否正确
  - 构建方法在 `Assets/` 下的声明位置
  - 输出目录是否已有文件
  - 哪些参考日志存在
  - 队列将使用的估算值

## 已安装工具链的实际行为（已核实）

Unity 6000.3.23f1（`6000.3.23f1_09d2ecc7fb28`；专用 Editor 与 Unity Hub 中的是同一构建）、Emscripten 3.1.39、clang 17、Binaryen `wasm-opt` 112 版。

| 事实 | 核实方式 |
|---|---|
| WebGL Code Optimization 取值：RuntimeSpeed=0、RuntimeSpeedLTO=1、DiskSize=2、DiskSizeLTO=3、BuildTimes=4 | 读取 `UnityEditor.WebGL.Extensions.dll` 的元数据 |
| 构建程序接收三个开关：`optimizeForSpeed`、`optimizeForSize`、`useLinkTimeOptimization` | `WebGLPlayerBuildProgram.Data.dll` 的字段 |
| 所测项目的 WebGL 构建配置使用 **BuildTimes**（“Shorter Build Time”） | 构建配置中的 `m_CodeOptimization: 4` |
| 该模式以 `-O2 -g0` 链接，**没有** `-flto`；IL2CPP 的 C++ 以 `-O3` 编译 | 链接响应文件和 Bee 构建图 |
| 调试符号关闭、Emscripten 附加参数为空、多线程关闭、Gzip 并启用解压回退 | ProjectSettings 和链接命令 |
| 引擎模块裁剪开启；ProjectSettings 未设置 WebGL 托管代码裁剪级别（只有 Standalone：Minimal） | ProjectSettings 和 UnityLinker 命令 |
| `bee_backend.exe` 读取 `BEE_BUILD_THREADS`（构建线程数；低于其最小值会报错拒绝） | 二进制中的字符串 |
| `wasm-opt.exe` 读取 `BINARYEN_CORES`；Emscripten 读取 `EMCC_CORES`（`tools/shared.py`） | 二进制中的字符串和源码 |

## 时间与内存花在哪里（实测）

Bee 自己的跟踪文件（`Library/Bee/backend*.traceevents`）给出精确的阶段时间。所测项目的两次真实 WebGL 构建：

| 阶段 | 20:24 的构建 | 20:48 的构建 |
|---|---|---|
| IL2CPP 代码生成 | 15.3 s | 17.6 s |
| C++ 编译（clang） | 70.2 s，114 个文件，**同时 20 个** | 44.1 s，83 个文件，**同时 20 个** |
| WebAssembly 链接 + wasm-opt | **297.8 s** | **223.0 s** |
| 整个 Bee 运行 | 371.7 s | — |

- 链接与 wasm-opt 是单个进程，占构建时间的 60–80 %。它从不增量执行：C++ 的任何改动都会让它完整重跑。
- 内存（从 wasm-opt 到退出的实测）：构建进程树峰值 7,911 MiB（wasm-opt 4,011 MiB，Editor 3,342 MiB），可用内存最低 1,002 MiB，内存负载 93.8 %，提交量 94.9 %。
- 仅把发布的 72.7 MB 模块载入 wasm-opt，提交量峰值就达 1,782 MiB（在 Windows 作业对象中测得）。wasm-opt 会把整个模块读入内存，因此模块大小决定其峰值。
- C++ 编译时每个逻辑处理器跑一个 clang（这里是 20 个）。其内存尚未实测；第一次编排构建会记录。

## 降低 wasm-opt 峰值的选项评估

| 选项 | 在本工具链中 | 内存 | 运行时与正确性 | 结论 |
|---|---|---|---|---|
| Code Optimization BuildTimes | 当前设置；`-O2`，无 LTO | 五种模式中最轻 | 代码比 RuntimeSpeed 更大、更慢 | 开发时保留 |
| RuntimeSpeed（无 LTO） | 可用 | 未实测；预计比 `-O2` 重 | 运行更快 | 发布候选，先实测 |
| RuntimeSpeedLTO / DiskSizeLTO | 可用 | 链接阶段增加全程序 LTO；未实测 | 速度或体积最佳 | 实测前在 16 GB 上避免 |
| 调试符号 | 关闭（当前） | External 或 Embedded 会增加符号处理 | 不影响运行时 | 保持关闭；只在调试时用 External |
| `EMCC_CORES` | 由 Emscripten 的 Python 步骤读取 | 不影响 wasm-opt | 无 | 预计无效果 |
| `BINARYEN_CORES` | 由 `wasm-opt.exe` 读取 | 线程更少可能略降峰值；模块本身占主导 | 输出应不变（探测脚本会比较哈希） | 用 `bench/wasm_opt_memory.py` 实测（今天无法运行：需要约 4.2 GiB 可用内存） |
| `BEE_BUILD_THREADS` | 由 `bee_backend.exe` 读取 | 限制 20 个并行 clang；不影响 wasm-opt | 无；只影响调度 | 16 GB 配置中为 8，实验性，由剖析结果检验 |
| 增量构建 | Bee 会缓存（第二次构建只重编 10 个 C# 程序集，而不是 175 个） | 避免重新导入和重编的内存 | 无 | 保留 `Library/`；编排器从不清理它 |
| 托管代码裁剪 | 未设置 WebGL 级别（Unity 默认） | 级别越高 C++ 越少、模块越小，wasm-opt 峰值越低 | 可能删除只通过反射使用的代码；需要 `link.xml` 和测试 | 由项目决定；需实测 |
| 未使用的程序集 | 见下 | 模块中的 C++ 更少 | 删除仍在使用的包会破坏游戏 | 逐一核查 |

所测项目 WebGL 构建中各程序集生成的 C++（共 264.5 MB）：

- UI Toolkit 37.4 MB、游戏运行时程序集 27.5 MB、System.Xml 21.2 MB、Input System 19.5 MB、XR Interaction Toolkit 18.5 MB、URP Core 16.2 MB、URP 13.4 MB、Newtonsoft.Json 13.1 MB、System.Data 11.7 MB，等等。
- **待核查的候选，未作改动：**
  - XR 相关包合计生成约 27 MB C++（XR Interaction Toolkit、OpenXR、XR Hands、XR Core Utils），而 OpenXR 不能在浏览器中运行。WebGL 构建是否用到 XR 代码路径由项目决定。
  - System.Xml 和 System.Data 合计 33 MB；它们常常是被 Newtonsoft.Json 的转换器引入的。
- 没有测试或自动化程序集进入玩家构建。

## 开发与发布配置

这些是项目中的 Unity 设置，因此不会被自动修改。请在构建配置中修改（或创建两个 Build Profile 资源，这会写入项目文件：由你决定），然后让编排器分别剖析两者。

| 设置 | 开发（迭代） | 16 GB 上发布 |
|---|---|---|
| Code Optimization | Shorter Build Time（当前） | Runtime Speed，不开 LTO；需先有剖析结果表明内存够用 |
| 调试符号 | 关闭（只在调试时用 External） | 关闭 |
| 压缩 | Gzip（当前；托管方需要） | Gzip 并启用解压回退 |
| 托管代码裁剪 | 不变 | 试一次 Medium，跑游戏测试后对比 |
| 编排器 | `machine_profile="16gb"`，`bee_build_threads` 8 | `machine_profile="16gb"`；线程数按第一次剖析的建议 |
| 缓存 | 保留 `Library/` | 保留 `Library/` |

## 内存准入

估算依次取：
1. 本服务器对该项目的剖析记录：取最大值，加 10 %。
2. 工作区的实测证据：加 10 %；若测量未覆盖所有阶段，加 15 %。
3. 默认值：WebGL 8 GiB（根据上述实测从 6 GiB 上调），Windows 4 GiB。

只有所有检查都通过，构建才会启动。每项检查都附带实际数值报告：

- 没有其他 Unity 批处理构建在运行（一次一个，系统级锁）
- 项目没有在 Unity Editor 中打开（Unity 每个项目只允许一个实例）
- 内存压力低于 HIGH
- **物理内存：** 可用内存减去预计峰值后仍留有保留量。只看提交余量是不够的：Windows 能提交的内存远超物理内存容量，超出部分会变成换页。
- 提交余量至少为预计峰值加保留量
- 仅 16 GB 配置：
  - 内存负载每分钟上升不超过 2 个百分点
  - 可用内存低于 3 GiB 时，磁盘读页不超过 1,000 页/秒。Pages Input/sec 也包括内存映射文件的读取，因此单凭高读页率不视为颠簸。

保留量可配置（`reserve_mib` 或 `IPAD_RELAY_BUILD_RESERVE_MIB`；至少 512 MiB）。检查未通过时，构建会等待，每 10 秒复查一次；若在 `max_wait_minutes` 内仍未启动，则放弃且不启动。不会关闭或终止任何程序。

## 可选的 16 GB 配置

`machine_profile="16gb"`（或 `IPAD_RELAY_BUILD_MACHINE_PROFILE=16gb`）：

- **一次只构建一个。** Windows 与 WebGL 构建绝不重叠（系统级锁），两次构建之间间隔 60 秒，让释放的内存回落。
- **保留量。** 在预计峰值时须保留 2 GiB 物理内存和 2 GiB 提交余量。
- **重阶段不重叠。** 构建在编译 C++、链接或运行 wasm-opt 时，本服务器自己的重型本地任务会等待。构建内部用 `BEE_BUILD_THREADS=8` 限制并行编译器数量（实验性）。
- **缓存。** 始终保留 `Library/` 和 Bee 缓存。
- **监控。** 每秒记录进程树、可用内存和提交量；每 5 秒记录换页。Bee 跟踪补充精确的阶段时间。每次构建保存：
  - 每个阶段的内存峰值和最低可用内存
  - 每种工具同时运行的最多进程数
  - 单个编译器进程的最大内存
- **工作线程数。** 构建结束后，`unity_build_recommend` 会建议一个 `bee_build_threads` 值：扣除 Editor、为 Bee 和系统预留的 1 GiB 以及保留量之后剩余的内存，除以实测最大的单个编译器进程。`-job-worker-count` 保持 4。
- **换页。** 构建期间的大量换页会写入剖析结果和建议。
- **后台进程。** 计划会列出正在运行的 Unity 进程。建议中会指出与构建同时打开的 Editor。是否关闭由你决定：不会自动终止任何程序。

## iPad GPU 传输（实测）

在本网络上一次 Relay 调用的开销：

| 指标 | 数值 |
|---|---|
| 每次调用的固定开销 | 约 110 ms（TLS 握手 54 ms，加上 Relay 处理） |
| 长连接 | 不可用：Relay 返回 `Connection: close` |
| 响应吞吐 | 约 3.8 MB/s |
| 最大响应 | 7 MiB 成功；8 MiB 被拒绝（HTTP 413） |
| 对 2049×2049 fbm RAW16 用 zlib | 只省 0.5 %（8 个倍频程噪声的低位近乎随机）；差分加字节重排也省不了更多 |

2.2 的改动：

- 下载每次读取 3 MiB（base64 后 4 MiB），而不是 256 KiB。遇到 413 或响应丢失时读取量减半。
- 只有 64 KiB 样本能压缩至少 10 % 时才使用 zlib。
- 替换文件时，只取回 SHA-256 不同的 256 KiB 块。
- `region=[x0, y0, x1, y1]` 只保存并传回一个图块。其 16 位缩放使用完整结果的范围，因此图块能互相拼接。
- 验证过的结果缓存在电脑上：完全相同的请求不需要 GPU 运行，也不需要传输。缓存默认 256 MiB，并校验每项的 SHA-256。
- iPad 上的 Python 无输出退出时，读取步骤和存储单个上传分块会再执行一次。它们除了自身结果外没有副作用。其他步骤都不会重试。

通过 MCP 服务器端到端测量：把一张 2049×2049 RAW16 高度图（8.4 MB）写入一个替身 Unity 项目（[v22_transfer.json](../bench/results/v22_transfer.json)）：

| 请求 | 2.1 | 2.2 |
|---|---|---|
| 仅下载 | 7.86 s，34 次调用 | 2.44 s，4 次调用 |
| 创建资源（GPU、验证、传输、放置） | 8.45 s | 3.26 s |
| 换一个种子替换 | 8.16 s | 2.59 s |
| 再次发送完全相同的请求 | — | 0.03 s（电脑缓存） |
| 一个 1025×1025 图块 | — | 1.34 s |

- GPU 内核本身只要 10 ms；整个 iPad 任务 0.13 s。传输仍占一次请求的约 80 %，因此内核时间绝不能代表整个请求的速度。
- 测量期间，a-Shell 的一个 Python 解释器槽位已损坏：每三次 Python 启动就有一次无输出失败（见故障排查）。两列中重试读取的额外开销都已计入。

## 两个工作区的预演（2026-12-16）

两个工作区检查都正常：
- Editor 版本为 6000.3.23f1
- 每个构建方法都在其 `Assets/.../Editor/*.cs` 文件中找到
- 参考日志存在，并以 “Success” 结束

| | WebGL 工作区 | Windows 工作区 |
|---|---|---|
| 命令 | 专用 `Unity.exe -batchmode -quit -projectPath <Web> -buildTarget webgl -logFile <日志> -executeMethod <WebGL 构建方法> -job-worker-count 4 -timestamps` | 同一 Editor，`-buildTarget win64 … -executeMethod <Windows 构建方法> …` |
| 环境变量 | 输出变量指向新的 `<输出目录>-<时间>` 文件夹；`BEE_BUILD_THREADS=8` | `BEE_BUILD_THREADS=8` |
| 输出 | 新文件夹，不覆盖任何内容 | 固定的 `Build/Windows` 已有文件：除非选 `keep_copy` 或 `replace`，否则**被阻止** |
| 估算 | 9,098 MiB（实测 7,911 + 15 %） | 4,096 MiB（默认值；未实测） |
| 当时可用内存 | 约 4.0 GiB / 15.7 GiB | 约 4.0 GiB |
| 决定 | 等待：可用内存减去估算为 −5.0 GiB | 等待：−0.05 GiB；另外输出被阻止 |

因此在这台电脑上，16 GB 配置要等到约 11 GiB 可用（预计 9.1 GiB 加 2 GiB 保留量）才会启动 WebGL 构建。之前无管理的构建在更少的可用内存下运行，可用内存降到 1 GiB、负载达 94 %。

## C++ 编译阶段（在 Unity 之外测量，2.3）

`bench/clang_compile_memory.py` 读取 Bee 为 WebGL 播放器记录的编译命令（555 个 `emcc -O3` 动作），把生成的 C++ 复制到临时文件夹，然后在一个限制为 2.5 GiB 的作业对象中，以不同并行度重放一部分样本。它用于近似评估 `BEE_BUILD_THREADS`，不包含 Editor 自身的内存。均为单次运行；原始数据见 [bench/results/v23_clang_compile.json](../bench/results/v23_clang_compile.json)。

| 样本 | 并行数 | 耗时 | 所有编译器的峰值提交量 | 单个编译器最大值 |
|---|---|---|---|---|
| 24 个典型文件（C++ 最大 3.5 MiB） | 1 | 106.7 秒 | 161 MiB | 141 MiB |
| | 4 | 32.0 秒 | 396 MiB | 141 MiB |
| | 8 | 19.8 秒 | 629 MiB | 141 MiB |
| | 16 | 20.0 秒 | 1,156 MiB | 140 MiB |
| 按大小均匀抽取 12 个文件，含 25 MiB 的 `Il2CppInvokerTable.cpp` | 1 / 4 / 8 | 88.0 / 49.4 / 43.9 秒 | 1.72 GiB | 1.70 GiB（该文件，38 秒） |

结论：
- 典型的编译器进程约需 140 MiB，因此 8 个并行编译约需 0.6 GiB，16 个约需 1.2 GiB。在这台 14 核（20 线程）笔记本 CPU 上，从 8 增加到 16 没有带来任何提速。
- 有一个生成文件（invoker table）单独就需要约 1.7 GiB，并决定了该阶段的总耗时。再加上旁边的 7 个典型编译，该阶段峰值约 2.7 GiB（根据上述数字估算）。
- 这远低于实际构建中测得的 7.9 GiB wasm-opt 峰值。编译阶段并不决定构建能否在 16 GB 上完成，`BEE_BUILD_THREADS=8` 是合理的设置；调低它几乎省不了内存，却会增加耗时。以上均为近似测量，应在第一次获批的构建中确认。

## wasm-opt 与 `BINARYEN_CORES`（在 Unity 之外测量，2.3）

`bench/wasm_opt_memory.py` 在一个限制为 3 GiB 的作业对象中，用 wasm-opt 112（`-O2`，Editor 自带）处理归档 Bee 产物中 69 MiB 的 `build.wasm` 副本。均为单次运行；原始数据见 [bench/results/v23_wasm_opt_cores.json](../bench/results/v23_wasm_opt_cores.json)。

| `BINARYEN_CORES` | 耗时 | 峰值提交量 |
|---|---|---|
| 默认（20） | 79.0 秒 | 2,825 MiB |
| 8 | 78.0 秒 | 2,817 MiB |
| 4 | 118.8 秒 | 2,805 MiB |
| 2 | 190.9 秒 | 2,802 MiB |

四次输出逐字节相同。减少线程最多只省 23 MiB（不到 1%），耗时却最多增加到 2.4 倍。因此 `BINARYEN_CORES` 不是降低内存的手段；8 与默认值一样快。输入很可能已经优化过（`-O2` 只缩小了 0.02%），所以绝对峰值低于真实链接时测得的 7.9 GiB；这里展示的是不同核心数之间的比较。

## 构建结果与恢复（2.3）

- **产物检查。** 只有当 Unity 以 0 退出、日志没有报告失败结果、且输出中包含播放器时，构建才算成功：Windows 需要游戏的 `.exe`（不是崩溃处理程序）、对应的 `_Data` 文件夹和 `UnityPlayer.dll`；WebGL 需要 `index.html`，以及 `Build/` 下非空的 loader、wasm、data 和 framework 文件。两个工作区现有的输出都通过了这项检查。
- **恢复。** 使用 `existing_output="keep_copy"` 时，如果 Unity 无法启动、以错误退出、以 0 退出但日志记录了失败，或留下空的或不完整的输出，之前的输出会被移回原处。失败构建写出的内容保留在旁边的 `<文件夹>.failed-<时间>` 中。
- **中断的构建。** 每个运行中的构建都会记录其 Unity 进程号。如果构建期间服务或电脑停止，下次启动时会找到这条记录。若该进程已不存在，构建被标记为中断；不完整的输出被移到 `<文件夹>.interrupted-<时间>`，保留的副本被放回原处。仍在运行的 Unity 进程不受影响。不会删除任何内容。

## 已归档的 Library 缓存（已核验，未恢复）

两个工作区的 `Library` 文件夹（5.45 GiB 和 2.78 GiB）已于 12 月 16 日压缩到另一块磁盘。在恢复之前，两个压缩包都经过了只读检查：

| | WebGL | Windows |
|---|---|---|
| 条目数、总字节数 | 51,118 个文件，5,855,784,486 字节 | 49,845 个文件，2,989,511,605 字节 |
| 与压缩包自身索引一致 | 是 | 是 |
| 逐条 CRC 校验 | 0 个失败 | 0 个失败 |
| 不安全路径（绝对路径、`..`、盘符） | 无 | 无 |
| 根目录 | 唯一：`work/Release1216/<工作区>/Library/` | 同左 |
| `PackageCache` 中的包与 `packages-lock.json` 对比 | 24 个注册表包全部存在 | 24 个全部存在 |
| 最新条目 | 12 月 16 日 20:53 | 12 月 16 日 20:54 |

恢复需要 C: 盘约 8.2 GiB 空间，并去掉根目录前缀。没有缓存时，第一次构建会重新导入所有资源，耗时更长；其内存占用尚未测量。是否恢复由项目所有者决定。

## 局限

- 编译阶段的内存只在 Unity 之外测量过（见上文）。`BINARYEN_CORES` 已在 Unity 之外测量（见上文）。RuntimeSpeed 和 LTO 模式尚未实测。第一次经批准的构建会测量它们。
- 内存估算针对构建进程树。构建期间其他程序的内存增长只能由压力等级发现：它能推迟尚未启动的构建，但绝不会中止正在运行的构建。
- 输出保护需要在工作区中写明输出目录。
- Relay 无法保持连接，fbm 高度图也压缩不了，因此每 8 MB 约 2 秒的传输时间仍然存在。
