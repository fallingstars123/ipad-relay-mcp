# iPad Relay MCP

**简体中文** · [English](README.en.md)

[在 YouTube 观看英文演示｜iPad 能帮电脑省内存吗？9 次 Python 实测](https://youtu.be/Hvn4JanyeNA)

Run trusted Python calculations on an iPad from Windows via a-Shell Relay, directly or through a local stdio MCP server. MIT licensed.

把适合独立运行的 Python 计算交给 iPad。电脑端支持直接发送脚本，也可以用 Codex 等 MCP 客户端调用以下工具：

**2.0 版**把 MCP 服务器变成了一个小型的电脑与 iPad 调度器。**2.1 版**新增 Windows 内存监控、内存压力等级、Unity 构建分析与编排，以及经过验证的 iPad Metal GPU 后端（[详情](docs/UNITY_MEMORY.md)）。**2.2 版**新增带专用 Editor 的本地构建工作区、基于物理内存的准入、可选的 16 GB 构建配置、经核实的 WebGL 链接内存研究，以及更快的 iPad GPU 传输（[详情](docs/UNITY_16GB.md)）。**2.3 版**新增自动路由：只需描述一次计算，`compute_route`（或 `ipad-route` 命令）就会在本机 Python、iPad Python、Metal 内核或两台设备拆分之间选择，在派发前一刻重新检查内存和 Unity 构建，并报告实际运行位置（[详情](docs/ROUTING.md)）。共 32 个工具：

| 类别 | 工具 |
|---|---|
| 运行（原有） | `ipad_pwd`、`ipad_python(code, task_id=None, measure_memory=False)`、`ipad_result(task_id)` |
| 状态 | `ipad_status`、`ipad_health`、`ipad_resources`、`ipad_capabilities` |
| 队列 | `ipad_submit`、`ipad_progress`、`ipad_cancel`（可取消排队中和本地的任务；Relay 无法取消正在运行的 iPad 任务） |
| 文件 | `ipad_upload`、`ipad_download`、`ipad_cleanup`（设置 `IPAD_RELAY_ALLOWED_DIRS` 之前关闭） |
| 计算 | `compute_route`（2.3，自动）、`compute_local`、`compute_remote`、`compute_recommend`、`compute_auto`、`compute_hybrid`、`compute_benchmark` |
| 电脑内存（2.1） | `system_memory_status`（内存、提交量和压力等级）、`system_resource_report` |
| Unity 构建（2.1） | `unity_build_status`、`unity_build_memory_profile`、`unity_build_analyze`、`unity_build_recommend`、`unity_build_queue`（默认只给计划；传入 `start=True` 才运行）、`unity_workspaces`（2.2，只读） |
| iPad GPU（2.1） | `ipad_gpu_capabilities`、`ipad_metal_compute`、`ipad_metal_benchmark`（预定义的 float32 内核，每次都与 NumPy 比对） |
| 实验 | `ipad_codex_task`（默认关闭；在 iPadOS 上被阻止，见[研究笔记](docs/RESEARCH.md)） |

- 每次 iPad 运行都有日志。连接中断时，服务器读取日志：
  - 从未开始的任务用同一 ID 重发一次
  - 已经开始的任务绝不重发
  - 重复使用的 `task_id` 返回第一次运行的结果
- 结果状态明确：`completed`、`failed`、`unknown`、`interrupted`、`unavailable`、`cancelled`。
- `compute_recommend` 和 `compute_auto` 按策略选择设备和算法：
  - `performance_first`、`memory_first`、`cpu_relief`、`balanced`、`local_only`、`ipad_only` 或 `hybrid`
  - 依据电脑实时内存和 CPU、iPad 经测试的能力以及耗时历史
  - 受保护的任务（训练、渲染、交互或引擎工作）始终留在电脑上
- 电脑内存压力（NORMAL、MODERATE、HIGH、CRITICAL，带迟滞）会影响调度和队列：HIGH 和 CRITICAL 时启动的本地任务更少，耗内存的任务会等待。不会修改 Windows 或 Unity 设置，也绝不终止进程。
- Unity 构建：实测一次 WebGL 构建在 wasm-opt 阶段私有内存峰值达 7.9 GiB，可用内存只剩 1 GiB。`unity_build_queue` 让请求的构建依次进行，只在物理内存、提交量和换页都允许时启动，绝不覆盖之前的输出，并剖析每个阶段。

文档：[自动路由（2.3）](docs/ROUTING.md) · [内存、Unity 与 iPad GPU（2.1）](docs/UNITY_MEMORY.md) · [16 GB 上的 Unity WebGL（2.2）](docs/UNITY_16GB.md) · [架构](docs/ARCHITECTURE.md) · [安全](docs/SECURITY.md) · [基准测试](docs/BENCHMARKS.md) · [研究：iPad GPU 与 Codex](docs/RESEARCH.md) · [故障排查](docs/TROUBLESHOOTING.md) · [更新日志](CHANGELOG.md)

**先分块。** 如果目标只是降低电脑峰值内存，在电脑上分块处理通常比交给 iPad 更好。[后续实测](#后续实测分块与真实峰值内存)中，分块把电脑工作集峰值从 123 MiB 降到 30 MiB，与直接调用 Relay 的客户端本身相当，端到端也更快。电脑 CPU 正忙于其他工作，且任务能就地生成样本、只返回少量结果（分块统计、参数模拟等）时，再交给 iPad。不能扩展显存、合并内存或直接读取电脑路径。

## 实测

同一份 [NumPy 分形程序](benchmark.py)，1344 × 912 个点，100 轮，三次中位数。各次均有 296,460 个点未逃逸。[9 次原始数据](measurements.csv) 来自发布前的本机版本，Windows NumPy 1.26.0，iPad Python 3.13.1+ / NumPy 2.3.1。

|方式|端到端秒数|计算秒数|电脑端工作集峰值 MiB|电脑 CPU 秒数|
|---|---:|---:|---:|---:|
|电脑本地|1.70|1.30|88.5|1.58|
|每次启动 MCP 客户端和服务端|4.91|0.81|138.0|3.50|
|直接调用 Relay|1.52|0.80|29.3|0.30|

约每 40 毫秒采样一次 Windows 进程树，工作集求和可能重复计算共享页，也可能漏掉瞬时峰值。CPU 时间为采样估计。tracemalloc 只追踪可见分配。未测全机内存、显存或功耗。常驻 MCP 的表现可能不同，单一任务不能代表普遍加速。

### 后续实测：分块与真实峰值内存

`benchmark.py` 现在可以指定每块的行数，并报告 Windows 自身记录的进程工作集峰值，不会在采样间隔中漏掉峰值。以下在同一台电脑（Intel Core i7-13700H，Windows 11）上于 2026-12-16 测得，每行三次取中位数，每次都得到 296,460。原始数据见 [measurements-local.csv](measurements-local.csv)。

|仅电脑，每块行数|工作集峰值 MiB，NumPy 1.26.0 / 2.3.1|tracemalloc 峰值 MiB|耗时秒数，NumPy 1.26.0 / 2.3.1|
|---|---:|---:|---:|
|912（整张网格，即原程序）|123.0 / 121.5|94.7|2.60 / 1.48|
|64|36.2 / 34.5|6.7|1.27 / 1.21|
|16|30.3 / 28.6|1.7|0.54 / 0.86|

|常驻 MCP 服务，握手后空闲|工作集 MiB|私有内存 MiB|
|---|---:|---:|
|`ipad_mcp.py`（venv 启动器 + 解释器）|约 59|约 44|

- 整张网格的真实峰值为 123 MiB，上表采样得到的 88.5 MiB 漏掉了峰值。
- 分块得到相同计数，峰值约 30 MiB，基本就是 Python 加 NumPy 本身，与直接调用 Relay 客户端的 29.3 MiB 接近。
- 常驻 MCP 服务在客户端运行期间一直占用约 59 MiB，超过分块任务的整个峰值。但它运行起来之后，每多一个 iPad 任务几乎不再增加内存：[2.0 基准测试](docs/BENCHMARKS.md)中为 0.00–0.07 MiB，而新启动的直连客户端需要 27 MiB，新启动的 MCP 客户端加服务器需要 120 MiB。单次对内存敏感的运行用 `direct.py`；反复卸载任务时保持一个 MCP 会话。
- 电脑上 NumPy 2.3.1 并不稳定地快于 1.26.0，因此 iPad 计算更快不能归因于版本差异。
- 这台笔记本上重复批次的耗时相差可达约 2 倍，耗时仅供粗略参考。每一批中分块都更快。
- iPad 上（NumPy 2.3.1，经 MCP 各运行一次），整张网格耗时 0.83 秒，tracemalloc 峰值 76.0 MiB；每块 16 行耗时 0.81 秒，峰值 1.4 MiB。

```powershell
python benchmark.py        # 整张网格
python benchmark.py 16     # 每块 16 行
```

## 项目实测

### City Core Lite · 两项任务并行

电脑复核三个城市方案的同时，另一项任务检查面积分配、货车转弯和净距。把检查交给 iPad 后，六轮中电脑端最高的新增工作集从 70.02 降到 35.85 MiB（**下降 48.8%**），平均总用时从 3.111 增至 3.916 秒。内存紧张时可以这样分流，追求最短用时则优先使用电脑上优化过的几何算法。

### Brass & Timber · Unity WebGL 构建期间的辅助计算

构建前做了五组交替顺序的配对测试。每次用 NumPy 对同一张 4096 × 4096 浮点网格计算四邻域均值，只返回四个校验值。五组校验值均一致。

| 五次运行的平均值 | 电脑本地 | 自动选择 iPad |
|---|---:|---:|
| 辅助任务在电脑端的工作集峰值 | 240.66 MiB | 43.66 MiB |
| 端到端耗时 | 2.650 秒 | 2.477 秒 |

辅助任务的电脑端峰值平均减少 **197.0 MiB（81.9%）**。iPad 在五组中有三组更快。随后，在一次完整 WebGL 构建期间，脚本又异步提交了五次任务。`memory_first` 全部选中 iPad，无排队或回退，与构建累计重叠 13.85 秒。

Unity 编译和链接全程留在电脑上。只测了一次完整构建，无法据此判断构建提速或整机内存降幅。

[中文交互报告](bench/results/brass-timber.html)（下载后用浏览器打开） · [15 次任务记录](bench/results/brass-timber.csv)

## Windows 配对

准备 Python 3.10+、OpenSSL 3（或带 OpenSSL 3 的 Git for Windows）和支持 [Relay 的完整版 a-Shell](https://github.com/holzschu/a-shell#run-commands-remotely-with-relay)。在仓库根目录打开 PowerShell。把示例地址改为 iPad 实际 IPv4 地址，每次新开终端重新设置。

```powershell
python -m venv .venv
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -m pip install -r requirements.txt
$env:IPAD_IP = '192.0.2.10'
.\generate.ps1
```

1. 仅首次配对需要生成密钥。脚本拒绝覆盖已有目录。私钥无口令，受当前用户文件权限保护。客户端 CA 有效期 10 年，客户端证书 365 天。客户端证书到期前运行 `.\generate.ps1 -Renew`，用同一 CA 签发新证书，iPad 端无需改动，旧文件保留为 `.bak`。旧版本生成的 CA 只有一年，临近到期时 `-Renew` 会拒绝执行，需要把目录移走后重新配对。只把 `%LOCALAPPDATA%\aShellRelay\.relay-client-ca.der` 通过可信渠道复制到 a-Shell Documents。已有 CA 时先确认替换影响。
2. 在 iPad 执行 `relay status` 和 `relay off`。编辑 `~/Documents/.relay.json`，保留原 Token，将 bind 设为 iPad 的局域网 IPv4 地址、port 设为 8765、mutualTLS 设为 true。执行 `relay on` 和 `relay status`，核对 client CA 指纹与生成脚本输出。
3. 只把 Documents 的 `.relay-cert.pem` 拷回电脑，存为仓库外的 ipad-server.pem。下面的导入程序会要求输入 iPad 屏幕显示的 server certificate SHA-256。务必从设备独立核对。
4. iPad 执行 `relay tokens`，只在本地隐藏提示符输入 Token。配对程序验证 Python 后写入 Windows 凭据管理器，本次登录有效。重新登录后再运行 ipad_access.py。

```powershell
& $py import_server.py "$env:USERPROFILE\Downloads\ipad-server.pem"
& $py ipad_access.py
'print(sum(range(101)))' | & $py direct.py
& $py check_mcp.py
```

期望直连输出 5050。`check_mcp.py` 会启动服务器，并对 iPad 调用所有可以安全调用的工具：
- 原有工具，以及重复 `task_id` 的日志恢复
- 状态、健康检查和资源
- 本地与远程计算，以及推荐和自动调度
- 带幂等的队列
- 带跨设备校验的混合任务
- 基准测试、清理，以及 `ipad_codex_task` 的预期拒绝

先把 `IPAD_RELAY_LOCAL_PYTHON` 设为装有 NumPy 的 Python。`check_mcp.py --list` 无需 iPad 即可列出工具；`check_mcp.py --multi` 检查共享同一队列的两个服务器是否每个任务只运行一次；`check_mcp.py --v21` 检查内存和 Unity 工具（只读）以及 iPad 上的全部 Metal 内核；`check_mcp.py --route` 演练自动路由（本机、iPad、Metal 和混合拆分）。脚本使用 UTF-8 输入，推荐 PowerShell 7。已配对设备可以跳过密钥生成和导入。

## Codex 和命令行

`register_codex.py` 把 Codex `config.toml` 中的 `ipad_relay` 项指向本仓库：
- 先备份为 `config.toml.bak-<时间>`
- 只修改 `[mcp_servers.ipad_relay]` 一节
- 传入 `IPAD_IP`、`LOCALAPPDATA`，以及可选的 `IPAD_RELAY_LOCAL_PYTHON`（本地任务使用的、装有 NumPy 的 Python）

`--unity-projects "C:\path\to\Project"` 会写入 `IPAD_RELAY_UNITY_PROJECTS`（服务器可以构建并写入生成资源的 Unity 项目，多个项目用 `;` 分隔）。脚本会检查它是否为 Unity 项目；之后再次运行时保留该值，用 `--unity-projects ""` 清除。

完成后重启 Codex。`--rollback` 恢复最近的备份。

```powershell
$env:IPAD_RELAY_LOCAL_PYTHON = (Get-Command python).Source   # 装有 NumPy 的 Python
& $py register_codex.py --dry-run
& $py register_codex.py
'print(6*7)' | & $py call_ipad.py
Get-Content -Raw benchmark.py | & $py direct.py
```

`codex mcp add ipad_relay --env "IPAD_IP=$env:IPAD_IP" --env "LOCALAPPDATA=$env:LOCALAPPDATA" -- "$py" -B (Resolve-Path .\ipad_mcp.py).Path` 仍然可用，但不会保留备份。

### Wi-Fi 或 DHCP 换址后自动重连

升级时执行一次 `& $py -m pip install -r requirements.txt` 并重启 MCP 服务。保留最初配对时的 `IPAD_IP`，它仍是 Windows 凭据查找标识和初始地址提示。换网无需修改它。重新登录 Windows 后仍需在本地输入 Token。

每次调用都会重新识别默认路由所在的私有 IPv4 网络。先试该证书上次认证成功的地址和初始地址，再通过 mDNS 查询 `relay.local.`。若无法连接，仅在当前子网查找 TCP 8765，最多覆盖本机所在的 /22，每批最多 48 个 TCP 探测，完整搜索失败后每个进程冷却 10 秒。无需 iPad 发布 mDNS。仅在允许设备发现的可信网络使用。无线客户端隔离、VPN 默认路由或过大的子网可能导致发现失败。

每次连接都校验证书和主机名。只有认证成功并收到有效响应后，才将单个 IPv4 地址写入 `%LOCALAPPDATA%\aShellRelay\address-<证书 SHA256>.txt`。Token 被拒绝时停止请求。提交后丢失响应时，沿用原有任务日志恢复规则。按需重连，不启动后台轮询服务。

iPad 如果固定监听旧 IP，换址后无法接收新连接。要在**可信且隔离的网络**间漫游，可按 [a-Shell 文档](https://github.com/holzschu/a-shell#run-commands-remotely-with-relay) 一次性在 iPad 执行 `relay off`，将 `~/Documents/.relay.json` 的 `bind` 改为 `0.0.0.0`，保留原 Token、CA、端口 8765 和 `mutualTLS: true`，再执行 `relay on`。这会监听**所有 IPv4 接口**。禁止端口转发，接入不可信网络前关闭 Relay。电脑客户端不会修改监听范围或配对。

基准程序需要 iPad 上可用的 NumPy。本地对照可在安装 NumPy 的环境运行 python benchmark.py。代码用 print 输出，检查返回的 status、stdout、stderr。源码限 32 KiB，MCP 每个输出流最多返回 32,000 字符。`ipad_python` 等待回复 50 秒；`compute_remote` 和 `compute_route` 接受 `timeout_s`（在 iPad 上最多 600 秒）；Metal 调用最多等待 300 秒。超时不代表远程执行已终止，不要自动重试，改用超时信息中的 `task_id` 调用 `ipad_result`。Relay 一次只运行一条命令，所以 `ipad_result` 会等正在运行的任务结束后再返回输出。若 `ipad_result` 也超时，说明任务仍在运行，稍后再查。若返回 `interrupted`，说明任务未完成就停止了，多半是 iPadOS 挂起了 a-Shell。它的副作用未知：先检查输出或检查点，再决定是否用新的 `task_id` 重新运行。

实测中，一个 65 秒的任务在 50 秒时超时，任务结束后 `ipad_result` 返回了它的输出。

任务日志保存在 iPad 的 `~/Documents/.ipad-relay-jobs`，7 天后删除，每个输出流只保存前 32,000 字符。直接写入 `sys.stdout.buffer` 或由子进程输出的内容会返回给客户端，但不会进入日志。`direct.py` 不经过 MCP，也不写日志。

无需 iPad 即可在本地测试命令生成和任务日志：

```powershell
python -m unittest discover -s tests
```

## 安全边界

- 仅在可信局域网使用，保持 a-Shell 在前台。系统可能在锁屏后挂起应用。用完执行 `relay off`。不要将端口暴露到公网。
- TLS 验证 relay.local 和已导入的服务端证书，另需客户端证书与 Token。不要关闭验证。客户端证书有效期一年，到期前用 `.\generate.ps1 -Renew` 更新。
- **授权 Python 等于允许以 a-Shell 权限运行代码**，包含访问应用文件、凭据和网络，也包括 `.relay.json` 中的 Relay Token。只连接可信客户端，审核模型生成的代码。若由 AI 代理调用 `ipad_python`，请保留客户端的工具批准提示，或明确接受模型生成的代码以这些权限运行。输出替换不能保证拦截敏感数据。不要将密钥、Token、配置文件或日志发到 Issues。
- 在 `IPAD_RELAY_ALLOWED_DIRS` 指定允许的文件夹之前，文件传输保持关闭，而且始终拒绝看起来像凭据的文件。详见[安全](docs/SECURITY.md)。
- 在 `IPAD_RELAY_UNITY_PROJECTS` 列出项目之前，Unity 构建和资源写入保持关闭。资源只写入 `Assets/`；不传 `overwrite=True` 时绝不覆盖不同的内容；从不改动 `.meta` 文件。
- 用 `codex mcp remove ipad_relay` 移除注册。可从 Windows 凭据管理器删除对应的 aShellRelay 凭据。

独立客户端项目，依赖 a-Shell 提供的 Relay。许可见 [MIT](LICENSE)。
