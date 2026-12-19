# 自动计算路由（2.3）

**简体中文** · [English](ROUTING.en.md)

只需描述一次计算，路由器就会决定它在哪里运行：本机的独立 Python 进程、iPad 上的 Python、iPad GPU 上已验证的 Metal 内核、该内核在本机的 NumPy 参考实现，或者拆分到两台设备上。无需指定设备，无需在每个对话里粘贴说明，也无需自己管理队列。

手动启动的脚本或 Unity 构建在经由路由器提交之前，不受路由器管理。

## 三种入口

| 来源 | 方法 |
|---|---|
| MCP 客户端（Codex、Claude） | `compute_route(code=..., kind=...)`；`plan_only=True` 只做决定不运行 |
| PowerShell | `ipad-route.cmd run --kind <kind> script.py`；把 `run` 换成 `plan` 只做决定 |
| 已加入的项目 | 代理读取 `AGENTS.md` / `CLAUDE.md` 中的路由段落，再使用上面两种方式之一 |

```powershell
.\ipad-route.cmd plan --kind wear-sim .\simulate_wear.py --peak-mib 400 --output-bytes 64
.\ipad-route.cmd run  --kind wear-sim .\simulate_wear.py --peak-mib 400 --output-bytes 64
.\ipad-route.cmd run  --metal fbm --param width=2048 --param height=2048
.\ipad-route.cmd run  --template .\chunk.py --items 2000000 --pure --reducer sum --validate-rel-tol 0
.\ipad-route.cmd status <task_id>
.\ipad-route.cmd history --kind wear-sim
```

命令行工具与其他入口一样读取 `IPAD_IP`；未设置时全部在本机运行。

## 需要提供的信息

所有字段都是可选的；未知的值保持未知，并在报告中作为假设列出。

| 字段 | 作用 |
|---|---|
| `kind` | 归类历史记录；估算来自同类、同规模的历史运行 |
| `output_bytes` | 传输时间，以及 Relay 响应上限（保留 6 MiB；实测 8 MiB 会失败） |
| `input_bytes` | 传输时间 |
| `peak_mib` | 本机内存准入；这是卸载到 iPad 的主要理由 |
| `pc_seconds`、`ipad_seconds` | 在有历史记录之前用于估算 |
| `packages` | 代码自身导入之外还需要的包 |
| `precision` | `float64` 不会交给 Metal；`exact` 会排除只按容差验证的内核 |
| `side_effects` | 这类任务留在本机（除非 `device="ipad"`），且从不回退到另一台设备 |
| `pure` | 混合拆分的前提；路由器从不假定代码可以拆分 |
| `portable` | `True` 跳过静态检查；`False` 让任务留在本机 |
| `interactive` | 简短的交互式工作留在本机 |
| `device` | `auto`（默认），或强制 `pc` / `ipad`，后者总会被遵守 |
| `policy` | `balanced`、`memory_first`、`cpu_relief`、`performance_first`、`local_only`、`ipad_only`、`hybrid`；`ipad_only` 和 `local_only` 与 `device` 具有同等约束力 |

## 决策过程

1. **资格。** 只有当保守的静态检查没有发现任何依赖本机的内容时，代码才会发往 iPad：Windows 路径、文件访问、`subprocess`、环境变量、网络、线程、`exec`/`eval`、相对导入。并且每个第三方包都必须在 iPad 上测试通过。已知的包使用能力测试（执行一次真实操作）；其他包做一次隔离的导入探测，结果缓存一周。超过一周的能力测试结果不被采信。该检查能排除看得见的问题，但不能证明代码可移植。
2. **成本。** 沿用现有调度器，按策略比较候选：计算秒数（优先用历史，其次用调用方估算）、Relay 往返、iPad Python 启动、双向传输、本机内存和 CPU。Metal 任务只计算返回的摘要。
3. **规则。** 在 `balanced` 和 `performance_first` 下，短任务（本机估算少于 0.3 秒）和 `interactive` 任务留在本机。正在运行的 Unity 构建（由编排器或进程列表中的构建工具识别）会暂停重型本机任务，并把 `balanced` 改为 `memory_first`。只有当计时预测至少能快 25% 时才会自动选择混合拆分；`policy="hybrid"` 表示明确要求拆分。
4. **复查。** 派发前一刻，路由器会重新读取内存、提交量和构建状态，并探测 iPad。在 CRITICAL 压力下，或任务会使可用内存过低时，重型本机任务会等待；在 HIGH 压力下，路由器优先选择 iPad，但仍可能在本机运行。如果 iPad 不可用，只有在本机通过同样的检查、且任务没有副作用时，才会改在本机运行。
5. **派发与校验。** 本机和 iPad 运行都是有日志记录的任务。Metal 结果必须通过 float32 校验。混合拆分可以在本机重算一个 iPad 分块并比对。
6. **失败处理。** 在 `ipad_only` 或 `device="ipad"` 下，任务绝不会转到本机：它会被延后、为 iPad 排队（仅限 Python），或报告为 `unavailable`。其他情况下，未送达的 iPad 任务（从未开始）改在本机运行，并被标记为已取代（superseded），之后永远不会再运行。结果为 `unknown` 或 `interrupted` 的任务只会在 iPad 上查询一次，绝不重发。需要等待的任务会进入队列（MCP 默认），或报告为 `deferred` 且不发送任何内容（命令行默认；可用 `--wait` 和 `--queue` 改变）。

每份报告都包含 `route`（计划）、`actual`（实际运行位置及耗时）、`reasons`、`estimate`（标注为估算）、被排除的路径及原因、`fallback_used`、任务编号和校验结果。运行时目录中的 `route_history.jsonl` 只记录数字（类型、路径、规模分档、耗时、结果）。使用模拟观测的运行会被标记，且从不用于估算。

## 让项目加入

```powershell
.\ipad-route.cmd install   --project C:\path\to\project --dry-run   # 显示将写入的段落和文件
.\ipad-route.cmd install   --project C:\path\to\project
.\ipad-route.cmd uninstall --project C:\path\to\project
```

`install` 会写入 `.ipad-route.json`（若不存在），并在 `AGENTS.md` 和 `CLAUDE.md` 中加入带标记的段落。已有文件会先备份到 `.ipad-route/backup`；再次安装会替换该段落，而不会重复添加。`uninstall` 会把每个文件恢复为安装前的原文，只删除安装时新建的文件。不会改动全局说明、PATH 或其他设置。

`.ipad-route.json`：

```json
{"version": 1, "enabled": true, "policy": "balanced", "max_wait_s": 900,
 "kinds": {"wear-sim": {"peak_mib": 400, "packages": ["numpy"]}}}
```

退出方式：设置 `"enabled": false` 或 `"never_ipad": true`，或在单个终端中设置 `IPAD_ROUTE_DISABLE=1`。之后所有任务都在本机运行。

## 验收运行

2026 年 12 月 17 日，用 `bench/route_acceptance.py` 在 iPad Pro（A12Z）和本机（i7-13700H，16 GB）上测得；原始数据见 [bench/results/v23_routing.json](../bench/results/v23_routing.json)。“模拟”表示有一项观测（压力等级、正在运行的构建，或 iPad 离线）是模拟的；其余内容，包括实际运行，都是真实的。

| 场景 | 计划 | 实际运行 | 结果 |
|---|---|---|---|
| 微小计算 | 本机 | 本机 | 端到端 0.62 秒 |
| 内存密集的 NumPy 任务（128 MiB 数组） | iPad Python | iPad | 0.89 秒；同一任务强制在本机运行需 1.70 秒，峰值工作集 164 MiB（私有内存 790 MiB） |
| Metal fBm 地形 2048² | iPad Metal | iPad GPU | 0.85 秒，逐位一致；本机参考实现需 5.36 秒，工作集 430 MiB（私有内存 1,029 MiB） |
| 混合模板，200 万项 | 混合 | iPad + 本机 | 1.70 秒，8 块，总和精确，iPad 分块在本机重算后摘要一致 |
| 仅限 iPad 的任务，iPad 离线（模拟） | — | 排队 | iPad 可用时在真实 iPad 上运行一次：`42`，1 次尝试 |
| 重型任务，iPad 离线（模拟） | 本机 | 本机 | 本机通过准入后在本机运行 |
| CRITICAL 下的重型本机任务（模拟） | 本机 | — | 延后，未启动任何内容 |
| CRITICAL 下的轻型本机任务（模拟） | 本机 | 本机 | 已运行 |
| 构建期间的可移植重型任务（模拟） | iPad Python | iPad | 在 iPad 上运行 |
| 构建期间的仅限本机重型任务（模拟） | — | — | 延后到构建结束 |
| Metal 上的 `float64` | — | — | 拒绝并说明原因 |
| 已加入的项目，命令行未指定设备 | iPad Python | iPad | 采用 `.ipad-route.json` 的策略，2.05 秒 |

以上均为单次运行，用于展示任务放置和规则是否生效，并非速度基准。

## 限制

- 构建检测依据的是 Unity 的工具进程。`Unity.ILPP.Runner` 在编辑器打开期间一直运行，因此打开的编辑器也会被视为构建，重型本机任务会等待。其他引擎不会被识别，只受内存检查保护。
- 静态检查较保守，但不是证明。通过少见 API 读取数据的脚本仍可能被发出；这类代码请声明 `portable=False`。
- 命令行进程与 MCP 服务不共享状态，因此每次运行都会重新检查 iPad。它排入队列的任务会在某个 MCP 服务的调度器运行时执行。
- 每种类型和规模需要几次运行积累历史，估算才会比默认值更准。
- `compute_auto` 和 `compute_recommend` 对现有调用方保持不变。
