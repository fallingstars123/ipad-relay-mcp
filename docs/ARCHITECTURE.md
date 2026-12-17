# 架构

**简体中文** · [English](ARCHITECTURE.en.md)

```
 Codex / MCP 客户端
        │ stdio (MCP)
        ▼
 ipad_mcp.py ── 常驻服务器，20 个工具 ─────────────────────────────────────┐
   │  scheduler.py    按策略选择设备和算法                                   │
   │  jobs.py         JobRunner（拆分任务）· Dispatcher（队列工作线程）       │
   │  task_store.py   SQLite 队列与历史（%LOCALAPPDATA%\aShellRelay）        │
   │  capabilities.py 经测试的能力登记（capabilities.json）                  │
   │  resources.py    电脑与 iPad 资源快照                                   │
   │  transfer.py     分块、带校验的文件传输                                  │
   │  codex_delegate  实验功能，在 iPadOS 上被阻止                            │
   ▼                                                                         ▼
 executor.py                                                   executor.run_local
   run_ipad：带日志的命令与恢复                                 本地子进程 Python
   │ relay_client.py：HTTPS POST /run，双向 TLS，X-Token        （IPAD_RELAY_LOCAL_PYTHON）
   ▼
 iPad 上的 a-Shell Relay（一次只运行一条命令，Connection: close）
   python3 -c <ipad_commands 日志运行器>  → ~/Documents/.ipad-relay-jobs/<task>.json
```

## 模块

| 模块 | 作用 | 依赖 |
|---|---|---|
| `relay_client.py` | 通过双向 TLS 发送一次 Relay 请求。区分*未送达*（`RelayUnavailable`）、*结果未知*（`RelayOutcomeUnknown`）和*被拒绝*（`RelayRejected`）。 | 标准库 |
| `ipad_commands.py` | 生成在 iPad 上运行的命令：普通 Python，以及带脱敏、阶段、进度、检查点和可选 tracemalloc 的日志运行器。 | 标准库 |
| `executor.py` | 带日志恢复的 `run_ipad`；在子进程中运行的 `run_local`，提供相同的辅助函数和 Windows 峰值内存计数。 | 标准库 |
| `task_store.py` | SQLite（WAL）任务表：队列、幂等键、结果、指标、历史。 | 标准库 |
| `scheduler.py` | 根据实测成本默认值、历史、能力和实时资源，在七种策略下选择设备和算法。 | 标准库 |
| `partition.py` | 分块规划、设备分配、归约、摘要、容差比较、临界值检测。 | 标准库 |
| `jobs.py` | `JobRunner`（电脑和 iPad 同时计算，iPad 串行，可续跑）和 `Dispatcher`（带启动恢复的队列工作线程）。 | 标准库 |
| `capabilities.py` | 对每个库运行小型可校验计算，按环境指纹保存结果。 | 标准库 |
| `resources.py` | 电脑：Windows API 和 nvidia-smi。iPad：探测脚本。每个数值都标明实测、估计或不可用。 | 标准库 |
| `transfer.py` | 在允许的电脑文件夹与 iPad 工作区之间上传下载。 | 标准库 |
| `codex_delegate.py` | 受保护的 Codex 委派；没有强制沙箱就拒绝运行。 | 标准库 |
| `ipad_mcp.py` | MCP 服务器。 | `mcp`、`pydantic`、`pywin32`（经 `ipad_access.py`） |

除 MCP 服务器外全部只用标准库，所以 Relay 的虚拟环境很小。电脑上的任务代码在另一个装有 NumPy 等库的解释器（`IPAD_RELAY_LOCAL_PYTHON`）中运行。

## 任务生命周期与恢复

每个 iPad 任务有一个 `task_id`，每次投递尝试有自己的 `request_id`。iPad 日志在开始时记录 `running`（含进程号、阶段和心跳），结束时原子写入 `done`。iPad 会拒绝已经见过的任务 ID。

| 发生了什么 | 如何判断 | 服务器怎么做 |
|---|---|---|
| 发送前无法连接 Relay | TLS/连接错误 | 结果 `unavailable`：可以安全重发或在本地运行 |
| 发送后响应丢失 | 读取错误或超时 | 读取日志 |
| … 日志 `missing` | 命令从未开始 | 用同一 ID 重发一次（ID 保护防止重复运行） |
| … 日志 `done` | 已完成 | 返回记录的结果 |
| … 日志 `running`，a-Shell 进程号相同 | 仍在运行 | 结果 `unknown`，请稍后再查 |
| … 日志 `running`，进程号不同 | a-Shell 在任务中途重启 | 结果 `interrupted`：副作用未知，绝不自动重跑 |
| … 读取日志本身超时 | Relay 忙，说明任务还在运行 | 结果 `unknown` |

网络超时绝不会被当作失败，副作用未知的任务也绝不会被自动重试。

本地存储中的状态有 `queued`、`sent`、`done`、`failed`、`interrupted`、`unknown`、`cancelled`。工作线程启动时会把 `sent` 和 `unknown` 的 iPad 任务与其日志核对，只有 `missing` 的任务会重新排队。

## 开发中发现的两个 a-Shell 限制

都已在 iPad 上验证（Python 3.13、NumPy 2.3.1），并决定了运行器的设计：

1. **不能有后台线程。** 只要有活动的 Python 线程，之后导入 NumPy 就会失败，所以日志没有心跳线程，心跳改由 `stage()` 和 `progress()` 写入。
2. **SciPy 导入之前不能运行某些代码：**
   - 先解码 JSON 再导入 SciPy 会失败，所以运行器用一个小的字符串扫描器读取 Relay 配置，而不是 `json.load`。
   - `tracemalloc` 追踪期间导入 SciPy 也会失败，所以需要测量内存时，先导入任务的顶层模块，再开始追踪。

   任务代码应在调用 `checkpoint_load` 之前完成导入。

## 调度

`scheduler.decide` 为每个算法在每台设备上生成一个候选。每个候选包含：
- 估计的端到端时间
- 电脑内存开销
- 电脑 CPU 时间

然后先执行硬性规则：
- 受保护的任务留在电脑上
- iPad 必须已测试通过所需能力，并且可以连接
- 估计峰值必须放得下可用内存

最后按策略选择：

| 策略 | 选择依据 |
|---|---|
| `performance_first` | 端到端时间最短 |
| `memory_first` | 电脑内存最少，其次看时间 |
| `cpu_relief` | 电脑 CPU 时间最少，其次看时间 |
| `balanced` | 时间加上内存和 CPU 权重，电脑压力越大权重越高 |
| `local_only` / `ipad_only` | 限定设备；`ipad_only` 绝不退回电脑 |
| `hybrid` | 按速度拆分可分块的任务，让两台设备同时完成 |

调用 iPad 的成本取决于客户端的运行方式。常驻 MCP 服务器每次调用约增加 1 MiB 电脑内存（估计值；实测增量为 0–0.2 MiB）。新启动的直连客户端约 27 MiB，新启动的 MCP 客户端加服务器约 120 MiB。调度器会计入这些，所以除非会话已常驻，小任务会留在本地。

## 数据流

尽量传参数、种子和代码，而不是数据。基准任务发送约 2–10 KB 的命令，接收不到 1 KB 的 JSON。必须传数据时，`transfer.py` 会压缩并校验。Relay 接受约 700 KB 的请求体，因此文件按 256 KiB 分块传输。
