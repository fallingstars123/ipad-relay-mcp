# 故障排查

**简体中文** · [English](TROUBLESHOOTING.en.md)

先运行 `ipad_health`：它检查 Relay、Python 启动、NumPy、日志文件夹、iPad 可用空间和客户端证书有效期，并给出建议。

| 现象 | 可能原因 | 怎么办 |
|---|---|---|
| `Cannot reach Relay …` / 结果 `unavailable` | a-Shell 在后台、屏幕锁定、Relay 已关闭或 IP 变了 | 把 a-Shell 切到前台，运行 `relay status`，检查 `IPAD_IP`。任务没有送达，可以安全重发。 |
| 证书校验失败 | iPad 的服务器证书变了（Relay 重新生成了它） | 复制新的公开 `.relay-cert.pem`，核对指纹后运行 `import_server.py`。 |
| HTTP 401 / 403 | 令牌错误或缺失，或客户端证书不受信任 | 在本地运行 `python ipad_access.py`（隐藏输入）。检查 iPad 上的客户端 CA。证书确实失效前不要重新生成。 |
| 结果 `unknown` | 任务开始后响应丢失，或因 Relay 仍忙而读取日志超时 | 稍等后调用 `ipad_result(task_id)`，不要重跑。 |
| 结果 `interrupted` | a-Shell 在任务中途被挂起或重启 | 副作用未知。先检查任务自己的输出或检查点，再决定是否用新 ID 重新提交。 |
| `task id … was already used` | 同一个 `task_id` 发送了两次 | 这是预期行为：会返回原来的结果（`recovered: true`）。新的运行请用新 ID。 |
| iPad 上导入 SciPy、scikit-learn 或 pandas 失败，报 `'numpy.ufunc' object has no attribute '__name__'` | 导入前运行了 a-Shell 的 NumPy 构建无法容忍的东西：后台线程、JSON 解码或 tracemalloc 追踪 | 在任务开头、`checkpoint_load` 之前导入模块，不要启动线程。运行器本身已经避开了这三种情况。 |
| iPad 上 pandas 报 `ImportError: dlopen …` | a-Shell 的 pandas 构建中有原生库无法加载（能力测试发现） | 在 iPad 上用 NumPy 或标准库，pandas 任务在电脑上运行。 |
| GeoPandas 让 Relay 卡住 | 之前的探测以 TLS 超时结束 | 默认不测试它（`include_geopandas=True` 可开启）。GeoPandas 任务留在电脑上。 |
| iPad 任务在 `ipad_progress` 中一直是 `sent`，没有进度 | Relay 一次只处理一条命令，无法查看正在运行的任务 | 等它结束。本地任务会报告实时进度。 |
| `ipad_cancel` 拒绝取消 | iPad 任务已经发送 | Relay 没有取消命令。只能取消排队中、未送达（`unavailable`）和本地的任务。 |
| 任务显示 `superseded` | iPad 无法运行后，电脑产生了它的结果 | 预期行为。`superseded_by` 指向产生结果的任务，原任务永远不会运行。 |
| 服务器崩溃后任务一直是 `sent` | 租约尚未过期 | 另一个运行中的服务器约一分钟内会恢复它（2.0 版写入的记录为一小时）。 |
| `generate.ps1`：`Get-FileHash` …… 无法加载该模块 | Windows PowerShell 5.1 继承了 PowerShell 7 的 `PSModulePath`（仅 2.0 版） | 更新即可：脚本不再使用 `Get-FileHash`，无需修改 PowerShell 配置。 |
| 回滚到 2.0 版 | 任务数据库已迁移（`user_version` 为 2） | 2.0 版仍能打开它。若要完全回滚，停止所有服务器，在 `%LOCALAPPDATA%\aShellRelay` 中用 `tasks.sqlite3.bak-v1` 覆盖 `tasks.sqlite3`。 |
| 传输提示已禁用 | 没有设置 `IPAD_RELAY_ALLOWED_DIRS` | 设为允许传输的项目文件夹（用 `;` 分隔）。 |
| 上传拒绝某个文件 | 文件名像凭据，或路径不在允许的文件夹内 | 这是预期行为。只有确认文件不含秘密时才改名。 |
| 本地工具在 MCP 服务器中卡住，但在终端中正常 | 子进程继承了服务器的 stdin 管道（2.0 已修复） | 更新。子进程现在有自己的空 stdin。 |
| 电脑上的 `compute_*` 报 `ModuleNotFoundError` | 服务器的 Python 没有 NumPy | 把 `IPAD_RELAY_LOCAL_PYTHON` 设为装有所需库的 Python。 |
| iPad 空间不足 | Documents 快满了（测试用 iPad 只剩约 2.5 GB） | `ipad_cleanup(everything=True)` 清空工作区。日志 7 天后过期。 |

## 日志

`%LOCALAPPDATA%\aShellRelay\logs\ipad-relay.log` 记录任务 ID、结果和恢复决定（不含代码和令牌）。用 `IPAD_RELAY_LOG_LEVEL=DEBUG` 提高详细程度，或用 `OFF` 关闭日志文件。

## 内存、Unity 与 Metal（2.1）

| 现象 | 原因 | 处理方法 |
|---|---|---|
| 本地队列任务一直是 `queued` | 内存压力为 HIGH（可选任务等待）或 CRITICAL（`peak_mib` 超过 256 的任务等待） | `system_memory_status` 会显示等级和原因。压力下降后任务会启动，不会被丢弃。 |
| 释放内存后压力仍是 HIGH | 迟滞：需低于阈值 5 个百分点并保持 30 秒，每次降一级 | 稍等，或调整 `IPAD_RELAY_PRESSURE`（例如 `{"hysteresis": 3, "min_dwell_s": 15}`）。 |
| `unity_build_queue` 提示构建已关闭 | 没有设置 `IPAD_RELAY_UNITY_PROJECTS` | 把项目文件夹加入服务器的环境变量（多个条目用 `;` 分隔）。 |
| 排队的构建一直 `waiting for memory` | 有其他批处理构建，或压力为 HIGH/CRITICAL，或剩余提交量低于预估 | 请自行结束或关闭其他工作；编排器绝不终止进程。 |
| `unity_build_memory_profile` 要求提供 pid | 有多个或没有批处理构建在运行 | 从 `unity_build_status` 获取 pid。 |
| Metal 工具提示 `module missing` | iPad 工作区被清理过 | 下次调用时会自动重新上传。 |
| `ipad_metal_compute` 拒绝 float64 | iPad GPU 不支持 float64 | 在 CPU 上运行 float64 任务（`compute_local` / `compute_remote`）。 |
| 资源没有被写入 | 已存在内容不同的同名资源 | 传入 `overwrite=True`（保留 `.meta` 和 GUID）。 |

## 构建工作区与传输（2.2）

| 现象 | 原因 | 处理方法 |
|---|---|---|
| `unity_workspaces` 列出问题 | 本地工作区文件中的路径、Editor 版本或输出目录有误 | 修改 `%LOCALAPPDATA%\aShellRelay\unity_workspaces.json`；每个问题都会指出字段。 |
| 计划显示输出被阻止 | 构建方法写入已有文件的固定目录 | 传入 `existing_output="keep_copy"`（旧文件被移走）或 `"replace"`；或让构建方法从环境变量读取目录（`output_env`）。 |
| 构建在 `physical memory after the build's expected peak` 上等待 | 可用内存减去估算低于保留量 | 自行关闭不需要的工作，或在清楚后果的前提下降低 `reserve_mib`。只看提交余量是不够的。 |
| 构建在 `not paging heavily` 上等待 | 可用内存很少时，电脑从磁盘读取大量页面 | 稍等；只有可用内存低于 3 GiB 时才检查换页。 |
| iPad 上每三次 Python 调用就有一次无输出失败（`iPad step failed:` 后面没有内容） | a-Shell 的一个解释器槽位损坏，可能出现在 a-Shell 的 `Fatal Python error: _PyImport_Init` 之后，曾在极大的响应后出现 | 在 iPad 上重启 a-Shell。读取和分块存储会重试一次；其他步骤会报告失败，绝不重试。 |

## 自动路由（2.3）

| 现象 | 原因 | 处理 |
|---|---|---|
| `state: deferred` | 内存压力、Unity 构建或 iPad 离线使任务暂缓；没有发送任何内容 | 稍后再运行，或使用 `--wait 秒数` / `--queue`（MCP 默认排队） |
| `state: blocked` | 没有任何路径能运行它（例如只能走 Metal 的 `float64`，或在 `device="ipad"` 下的仅限本机代码） | 查看 `reasons` 和 `excluded`；修改任务或其声明 |
| 总在本机运行 | 短任务或 `interactive` 任务，或静态检查发现了依赖本机的内容 | 查看 `excluded.ipad_python`；只有确实可移植时才声明 `portable=True` |
| `package ... not tested on ipad` | 尚无能力测试或探测结果，或需要时 iPad 不可达 | 运行 `ipad_capabilities`，或在首次运行时保持 iPad 可达（探测结果缓存一周） |
| `state: unknown` | 回复丢失，iPad 日志中暂无结果 | 不要重新运行；稍后用 `ipad_result(task_id)` 查询 |
| 混合拆分只在一台设备上运行 | iPad 无法运行的分块在本机重算（仅限 pure 任务） | `actual.device` 和 `result.fallback_to_pc` 会显示 |
| MCP 正常但命令行说 iPad 不可达 | 该终端未设置 `IPAD_IP` | 设置它，或在运行时目录的 `route_settings.json` 中写入 `"ipad_ip"` |

## 回退

- 证书：`.\generate.ps1 -Rollback` 恢复上一个客户端证书和密钥。
- Codex MCP 注册：安装时会在 `%USERPROFILE%\.codex\config.toml` 旁保留 `config.toml.bak-*`，复制回去即可撤销。
