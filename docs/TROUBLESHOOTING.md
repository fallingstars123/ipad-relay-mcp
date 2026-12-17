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

## 回退

- 证书：`.\generate.ps1 -Rollback` 恢复上一个客户端证书和密钥。
- Codex MCP 注册：安装时会在 `%USERPROFILE%\.codex\config.toml` 旁保留 `config.toml.bak-*`，复制回去即可撤销。
