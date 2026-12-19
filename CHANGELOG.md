# 更新日志

**简体中文** · [English](CHANGELOG.en.md)

## 2.3.1 — `ipad_only` 绝不在本机运行（未发布）

### 修复
- 使用 `policy="ipad_only"` 和默认的 `device="auto"` 时，如果 iPad 在规划之后消失，`compute_route` / `ipad-route` 仍可能在本机运行任务；iPad 离线时，Python 任务还会为本机排队。现在回退和排队目标都遵循实际应用的策略；`device="ipad"` 原本就正确。
- 永远无法在 iPad 上运行的 `ipad_only` 任务现在报告为 `blocked`，不再等待本机空闲。
- 本机无法运行的任务（例如缺少某个包）会为 iPad 排队，而不是为本机排队。
- 恢复中断的 Windows 构建时，如果文件夹被短暂占用，现在最多重试 10 秒。杀毒软件可能会短暂占用新的 `.exe`（实测约 0.4 秒）；此前恢复会立即放弃，把之前的输出留在保留文件夹中，但不会丢失任何内容。

### 文档
- 说明 HIGH 和 CRITICAL 压力对重型本机任务的影响，以及打开的 Unity 编辑器会被视为构建。

## 2.3.0 — 自动路由

基于 2.2.0。详情：[docs/ROUTING.md](docs/ROUTING.md)。

### 路由
- 新工具 `compute_route`（共 32 个工具）和 `ipad-route` 命令（`route.py`、`ipad-route.cmd`）共用同一个路由器（`router.py`）：
  - 只需描述一次任务（类型、数据量、峰值内存、所需包、精度、副作用、能否拆分）；`plan_only` / `plan` 只做决定不运行
  - 在现有策略下比较本机 Python、iPad Python、已验证的 Metal 内核、其在本机的 NumPy 参考实现，以及明确的混合模板；强制指定的设备总会被遵守
  - 只有通过保守的静态检查（没有 Windows 路径、文件、进程、环境变量、网络、线程或动态代码），且所需包已在 iPad 上测试通过，代码才会发往 iPad；过期的能力测试结果不被采信
  - 计入输出大小（`compute_auto` 中按 0 计），超过 Relay 响应上限的输出不走 Relay
  - 派发前一刻以及任何本机回退之前，都会重新检查内存、提交量和 Unity 构建（由编排器或进程列表识别）；需要等待的任务会排队或延后，绝不直接启动
  - 只有从未开始的 iPad 任务才会改到本机运行并被标记为已取代；有副作用的任务从不迁移；`unknown` 和 `interrupted` 结果只查询、绝不重发
  - 报告给出计划设备与实际设备、耗时、校验和回退情况，估算值会标注；`route_history.jsonl` 只记录数字
- 可撤销的项目加入：`ipad-route install --project <文件夹>` 写入 `.ipad-route.json`，并在 `AGENTS.md` 和 `CLAUDE.md` 中加入带标记的段落；支持试运行、备份和精确的 `uninstall`。
- `compute_auto` 和 `compute_recommend` 保持不变。

### 修复
- `compute_hybrid` 未指定 `chunk_size` 时只规划一个分块，因此从未真正拆分；现在默认 8 块。

### Unity 构建
- 退出码为 0 的构建，若日志报告失败，或输出缺少播放器文件（Windows：`.exe`、`_Data`、`UnityPlayer.dll`；WebGL：`index.html` 以及 loader、wasm、data 和 framework 文件），现在会判定为失败；`keep_copy` 随后恢复之前的输出。
- 因服务或电脑停止而中断的构建会在下次启动时恢复：不完整的输出被移到一旁，之前的输出被放回原处。仍在运行的 Unity 进程不受影响。不会删除任何内容。
- `bench/clang_compile_memory.py` 在 Unity 之外，用 Bee 自己的命令、在限制内存的作业对象中测量 IL2CPP 编译阶段。

### 检查
- `check_mcp.py --route`；`bench/route_acceptance.py`，结果见 `bench/results/v23_routing.json`。

## 2.2.0 — 构建工作区、16 GB 构建与更快的 GPU 传输（未发布，审阅中）

基于 2.1.0。详情：[docs/UNITY_16GB.md](docs/UNITY_16GB.md)。

### Unity 构建
- 本地构建工作区（仓库之外的 `unity_workspaces.json`，或 `IPAD_RELAY_UNITY_WORKSPACES`）：
  - 每个工作区写明项目文件夹、目标平台、构建方法、Editor、输出目录、参考日志，以及可选的实测证据
  - 工作区会授权其项目文件夹；`IPAD_RELAY_UNITY_PROJECTS` 继续有效
  - Editor 的版本资源必须与项目的 Unity 版本一致
- 新增只读工具 `unity_workspaces`；服务器现有 31 个工具。
- 输出保护：
  - 构建方法从环境变量读取输出目录时，每次构建使用新文件夹
  - 固定输出目录已有文件时构建被阻止，除非 `existing_output` 为 `keep_copy`（移到 `.prev-<时间>`）或 `replace`
- 准入同时检查物理内存和提交量；16 GB 配置还检查内存趋势和换页（仅在可用内存低于 3 GiB 时）。保留量可配置（`reserve_mib`、`IPAD_RELAY_BUILD_RESERVE_MIB`）。每项检查都附带实际数值。
- 估算：本服务器自己剖析记录中的最大值（+10 %），其次是工作区证据（+10 %，不完整时 +15 %），最后是默认值。WebGL 默认值改为 8 GiB（原为 6 GiB）。
- 可选的 `machine_profile="16gb"`：
  - 2 GiB 保留量，两次构建间隔 60 秒
  - 构建编译 C++、链接或运行 wasm-opt 时，暂停本服务器的重型本地任务
  - `BEE_BUILD_THREADS=8`（实验性）
  - 换页监控
  - 根据实测最大的单个编译器进程给出工作线程数建议
- 剖析结果新增来自 Bee 跟踪的精确阶段时间、各阶段内存、每种工具的最多同时进程数和换页情况。失败或未完成的构建不再用于估算。
- 队列计划显示命令、环境变量、输出目录、估算、当前资源、每项准入检查，以及将会发生什么。

### iPad GPU 传输
- 每次调用下载 3 MiB（原为 256 KiB），遇到 413 或响应丢失时减半；只有样本可压缩时才用 zlib。
- 替换文件时按块复用；`region` 图块；经校验的电脑端结果缓存。
- iPad 上的 Python 无输出退出时，读取步骤和分块存储会再执行一次；改变状态的步骤绝不重试。
- 端到端实测：创建 8.4 MB 高度图资源 8.45 s → 3.26 s，替换 8.16 s → 2.59 s，相同请求再次发送 0.03 s。

### 已核实、未改动
- 已安装 WebGL 工具链的链接模式、线程与环境变量；各程序集生成的 C++ 及 XR 包等候选。项目设置由你决定。

## 2.1.0 — 电脑内存、Unity 构建与 iPad GPU（未发布，审阅中）

基于 2.0.0 及审阅修复。详见 [docs/UNITY_MEMORY.md](docs/UNITY_MEMORY.md)。

### Windows 内存
- `winmon.py`（只用 ctypes）读取以下数据：
  - 物理内存和提交量（分开报告），以及缓存和内核池
  - CPU
  - 进程树，含私有字节、工作集、峰值和命令行
  - GPU 引擎占用和专用/共享显存（PDH）
  - 磁盘活动、换页速率、页面文件占用、压缩存储和固定磁盘的剩余空间

  进程树按私有字节求和，共享页不会重复计算；用创建时间检查防止进程号复用。
- `pressure.py` 设定的等级为 NORMAL <70%、MODERATE 70–80%、HIGH 80–90%、CRITICAL >90%。
  - 可用内存过低、提交量接近上限或负载持续上升时，也会提高等级。
  - 等级上升立即生效，下降时每次一级，需留出 5 个百分点余量并保持 30 秒。
  - 阈值可通过 `IPAD_RELAY_PRESSURE` 或 `pressure.json` 设置。
  - 后台采样器每 5 秒读一次内存。
- 压力会影响整个系统：
  - 调度器在 HIGH 时把 `balanced` 按 `memory_first` 处理；在 CRITICAL 时阻止耗内存的本地方案（尊重 `local_only`，但给出警告）。
  - 队列在 HIGH 时只用一半本地工作进程，CRITICAL 时只用一个。
  - `ipad_submit` 新增 `peak_mib` 和 `optional`：HIGH 时可选任务等待，CRITICAL 时声明为耗内存的任务也等待。等待的任务留在队列中。
- 任务数据库升级到第 3 版（`peak_mib`、`optional`），迁移前备份为 `.bak-v2`。2.0 代码仍能打开新数据库。

### Unity 构建
- `unity_build_status` 按工具识别 Unity 进程树（bee、il2cpp、clang、wasm-ld、wasm-opt、着色器编译器、dotnet、Emscripten 的 node/python），并根据占用 CPU 的工具推断阶段。
- `unity_build_memory_profile` 以只读方式观测正在运行的构建，记录每个阶段的时长和内存峰值。
- `unity_build_analyze` 分析 Bee 动作、慢动作、导入、构建结果和工具退出码；路径会脱敏。
- `unity_build_recommend` 只给建议。
- `unity_build_queue` 默认只给计划，传入 `start=True` 才运行。
  - 只构建 `IPAD_RELAY_UNITY_PROJECTS` 中的项目，只使用 6000.3 文档中的参数。
  - 系统级锁保证同一时间只运行一个编排构建。
  - 放行前检查内存、剩余提交量和其他批处理构建。
  - 只等待、绝不终止进程；每次构建都会被剖析，历史数据用于下一次预估。
- 实测：一次 WebGL 构建在 wasm-opt 阶段私有内存峰值 7.9 GiB（仅 wasm-opt 就有 4.0 GiB），可用内存只剩 1.0 GiB。

### iPad Metal GPU
- 六个预定义的 float32 内核：fbm 地形噪声、距离场、可分离模糊、matmul、mandelbrot、粒子。
  - 每个都与 NumPy float32 参考实现比对：除 matmul（严格的 float32 误差界）和距离场（≤ 3 ulp，实测为 0）外都逐位一致。
  - 不接受 Metal 源代码。拒绝 float64，绝不转换。
  - 模块每个版本只上传一次；缓冲区有上限；可选选择器会先检查。
  - CPU 回退需要显式开启。
- `ipad_metal_compute` 可以把结果（RAW16、PNG、R32、NPY）写入 Unity 项目的 `Assets/`。
  - 不传 `overwrite=True` 时绝不覆盖不同的内容，也从不改动 `.meta` 和 GUID。
  - 内容相同的文件会被跳过。
  - 传输前先比较 iPad 上文件的 SHA-256。
- A12Z 实测（iPad GPU 内核 / iPad CPU NumPy / PC CPU NumPy，三者 SHA-256 相同）：
  - fbm 2049²×8 个八度：4.9 毫秒 / 1.54 秒 / 4.06 秒，PC 运行时私有内存峰值 1,032 MiB。
  - 把 float32 结果传回 PC 用了 13.2 秒；改用 16 位 RAW 时，整个流程只需 8.2–8.5 秒。

### 其他
- 30 个工具。新增 `check_mcp.py --v21`。测试：146 个。

## 2.0.0 — 分布式计算（未发布，审阅中）

### 独立审阅后的修复
- **回退后重复执行。** 混合任务中无法送达 iPad 的分块在电脑完成后仍处于排队状态，调度器之后可能再运行一次。现在分块是调度器绝不认领的 inline 任务。回退成功后，iPad 任务标记为 `superseded` 并指向电脑任务；再次运行同一任务会复用电脑的结果。新增状态：`unavailable`、`superseded`。
- **两个工作进程可能认领同一任务。** 认领原先由 SELECT 和 UPDATE 两步完成，只有进程内锁保护。在 2.0 上复现：两个连接在 200 次试验中 200 次认领了同一任务。现在改为一个 `BEGIN IMMEDIATE` 事务加带条件的 UPDATE（200 次中 0 次；4 个工作进程处理 300 个任务，每个恰好认领一次）。
- **恢复可能影响另一个仍在运行的服务器的任务。** 任务现在带有所有者和租约，由心跳续租。恢复只接管租约已过期的任务，并定期检查；只有当前所有者能记录结果。
- `task_events` 保存完整的状态变化历史，`ipad_progress` 会显示。
- 数据库迁移前保存 `.bak-v1` 备份，2.0 版仍能读取新结构。
- 中断的下载与源文件校验和绑定，iPad 上的文件变化后不会用旧字节拼接。
- **其他 PowerShell 环境下生成证书。** Windows PowerShell 5.1 继承 PowerShell 7 的 `PSModulePath` 时无法加载 `Get-FileHash`。现在用 .NET 计算指纹。测试在默认路径、模拟的 PowerShell 7 模块路径、无模块路径以及（已安装时）`pwsh` 下运行脚本。
- `check_mcp.py --multi`：两个真实的服务器进程共享一个队列。

### 可靠性（修复）
- 日志在写入前脱敏：ANSI 代码、PEM 私钥，以及 `.relay.json` 中的令牌、秘密和密码值。
- 明确的结果：
  - `completed`、`failed`、`running`、`interrupted`、`missing`、`unknown`、`unavailable`、`cancelled`
  - 通过日志中的进程号识别 a-Shell 在任务中途重启，报告为 `interrupted`
- 网络中断后不会重复执行：
  - 每次投递都有请求 ID
  - 从未开始的任务用同一任务 ID 重发一次；已经开始的任务绝不重发
  - 重复使用任务 ID 会返回第一次运行的结果
- Relay 错误分为未送达、结果未知和被拒绝（401/403 附提示）。
- `generate.ps1 -Renew` 改为原子操作：确认新密钥匹配，替换时保留 `.bak` 副本，失败时自动恢复。`-Rollback` 恢复上一对证书。
- `benchmark.py` 拒绝 1–912 以外的行数。
- `.gitignore` 覆盖证书备份、临时密钥、数据库、日志和原始基准数据。
- iPad 运行器避开了在设备上发现的三种 a-Shell 故障：
  - 后台线程会破坏 NumPy 导入
  - JSON 解码会破坏 SciPy 导入
  - tracemalloc 追踪会破坏 SciPy 导入

### 监控
- `resources.py`：
  - 电脑：内存、提交量、CPU、最大的进程、NVIDIA 利用率和显存
  - iPad：内存、CPU、电量、可用空间、Metal 设备、往返延迟
  - 每个数值都标明实测、估计或不可用
- `capabilities.py`：基于可校验计算的能力登记，带时间戳和环境指纹。

### 调度与分布式任务
- `scheduler.py`：
  - 策略 `performance_first`、`memory_first`、`cpu_relief`、`balanced`、`local_only`、`ipad_only`、`hybrid`
  - 同时选择算法和设备
  - 受保护的任务留在本地
- `task_store.py`：持久化的 SQLite 队列，带幂等键和耗时历史。
- `jobs.py`：
  - `JobRunner`：电脑和 iPad 同时计算（iPad 串行），按分块续跑，iPad 不可达时退回电脑，跨设备校验
  - `Dispatcher`：带启动恢复的队列工作线程
- `partition.py`：
  - 按内存规划分块
  - 归约，包括精确的统计量合并
  - SHA-256 摘要、容差、临界值检测

### 文件
- `transfer.py`：
  - 分块、压缩、SHA-256 校验、可续传
  - 限定在 `IPAD_RELAY_ALLOWED_DIRS` 内
  - 拒绝看起来像凭据的文件
  - 配额和可用空间保留
  - `.npy` 辅助函数

### MCP 服务器
- 新增 17 个工具（共 20 个），见 README。阻塞工具在工作线程中运行。
- 子进程有自己的 stdin。否则在 Windows 上，MCP 服务器内的本地任务会一直卡到客户端发来下一条消息。

### 研究
- 通过 ctypes 从 a-Shell 的 Python 调用 Metal 计算可行（A12Z GPU）。关闭乘加融合后，结果与 NumPy float32 完全一致。没有 float64。
- Accelerate 的 BLAS 没有稳定收益。MPS 和 Core ML 可以加载。
- Codex 委派已实现，但在 iPadOS 上被阻止，因为 Codex 无法在那里执行沙箱。

### 兼容性
- `ipad_pwd`、`ipad_python`、`ipad_result` 保持名称和输出字段不变，新字段均为可选。
- 所有设置都是带默认值的环境变量，现有配置继续可用。

## 1.1.0
- 任务日志与 `ipad_result`、`generate.ps1 -Renew`、分块基准、测试。

## 1.0.0
- 直连 Relay 客户端，带 `ipad_pwd` 和 `ipad_python` 的 MCP 服务器，配对脚本。
