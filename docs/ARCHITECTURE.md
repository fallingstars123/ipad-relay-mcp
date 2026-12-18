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
| `winmon.py`（2.1） | Windows 内存、提交量、CPU、进程树（私有字节、工作集、命令行），以及 GPU、磁盘、换页和压缩存储的 PDH 计数器。 | 标准库（ctypes） |
| `pressure.py`（2.1） | 带迟滞和趋势的压力等级、放行判断、队列的派发闸门、后台采样器。 | 标准库 |
| `unity_build.py`（2.1） | Unity 进程分类、阶段推断、日志分析、按阶段的内存剖析、建议，以及串行化的构建编排。 | 标准库 |
| `unity_workspaces.py`（2.2） | 本地构建工作区：校验，并从可执行文件的版本资源检查 Editor 版本。 | 标准库（ctypes） |
| `unity_assets.py`（2.1） | 把结果安全写入 Unity 项目的 `Assets/`（未经允许不覆盖、不动 `.meta`、原子写入）。 | 标准库 |
| `metal_backend.py` + `metal/ipad_metal.py`（2.1） | 电脑端：请求校验，按 SHA-256 上传模块。iPad 端：通过 ctypes 调用预定义 Metal 内核，附带 NumPy float32 参考实现。 | 标准库；iPad 上需要 NumPy |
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

### 本地任务存储

| 状态 | 含义 | 谁可以推进 |
|---|---|---|
| `queued` | 等待调度器；只有 `ipad_submit` 的任务会排队 | 任一调度器，通过原子认领 |
| `sent` | 由一个服务器（所有者）持有，所有者每隔几秒续租 | 只有所有者；租约过期后才允许其他服务器接管 |
| `done` / `failed` | 已结束，保存退出状态和输出 | 终态 |
| `interrupted` | 未完成就停止，副作用未知 | 终态，绝不自动重跑 |
| `unknown` | 已发送，结果尚未读到 | 之后与 iPad 日志核对，绝不重跑 |
| `unavailable` | 从未送达（iPad 不可达） | 显式重跑时可以安全重发；调度器绝不认领 |
| `superseded` | 结果已由另一个任务产生（`superseded_by`），例如回退后由电脑完成 | 终态 |
| `cancelled` | 送达前已取消 | 终态 |

- 任务有分派方式。`queue` 任务来自 `ipad_submit`，由调度器认领。`inline` 任务由创建它的代码自己运行（`compute_*`、混合任务），调度器绝不认领。这样混合任务的分块不会在背后被再跑一次。
- **认领在数据库中原子完成。** SELECT 和带条件的 UPDATE 在同一个 `BEGIN IMMEDIATE` 事务中执行，两个连接或进程不可能认领同一个任务。此前的进程内锁无法保护多个进程。
- **所有权。** 每个服务器有一个所有者 ID。只有当前所有者能记录结果（`UPDATE … WHERE state = 'sent' AND owner = ?`）。失去租约的服务器迟到的结果只作为历史备注保留，不会生效。
- **恢复只处理孤儿任务。** 多个 MCP 服务器可以共享数据库（多个客户端，或旧进程尚未退出时重启）。只有当任务的所有者停止续租（默认 60 秒）后，服务器才会恢复该任务，绝不触碰仍在运行的服务器的任务。每个租期检查一次。2.0 版写入的任务没有所有者，一小时后才视为孤儿。
- **回退即取代。** 电脑重新计算了 iPad 未能运行的分块后，iPad 任务变为 `superseded` 并指向电脑任务，之后永远不会被认领或发送。再次运行同一任务会复用电脑的结果。
- **历史。** 每次状态变化都在同一事务中写入 `task_events`。`ipad_progress` 显示最近 20 条。
- **迁移。** 打开 2.0 版数据库时会增加列和表，并设置 `user_version = 2`，之前先保存副本 `tasks.sqlite3.bak-v1`。改动只做增加，2.0 版服务器仍能打开该文件；若要完全回滚，先停止服务器，再用备份覆盖 `tasks.sqlite3`。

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

## 路由（2.3）

`router.py` 位于调度器和执行器之上；`compute_route`（MCP）和 `route.py`（命令行）只是同一个 `LiveContext` 的两个轻量入口。

```
任务描述 ──► plan：资格（静态检查、所需包、精度、输出上限）
                 ├─ 候选 ──► scheduler.decide（策略、历史、本机与 iPad 的实时状态）
                 └─ 规则：短任务/交互任务留在本机，Unity 构建期间暂停重型本机任务，
                          混合拆分只用于 pure 模板
         ──► preflight：派发前一刻再次检查内存、提交量、构建状态，并探测 iPad
                 ├─ 等待 / 排队 / 延后
                 └─ 派发 ──► executor.run_local | executor.run_ipad | Metal | JobRunner
         ──► unavailable：重新通过 preflight 后回退，原 iPad 任务标记为已取代
         ──► unknown/interrupted：查询一次，绝不重发
         ──► 报告 + route_history.jsonl（只记录数字）
```

MCP 服务的上下文共享其传输、任务存储、压力采样器、Metal 模块状态和构建编排器。命令行会自建上下文；它通过进程列表中的构建工具识别正在运行的构建。
