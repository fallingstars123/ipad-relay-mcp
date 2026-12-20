# 安全

**简体中文** · [English](SECURITY.en.md)

## 一段话说明威胁模型

Relay 以 a-Shell 应用的全部权限运行 shell 命令，包括它的文件、网络，以及保存 Relay 令牌的 `~/Documents/.relay.json`。任何持有有效客户端证书和令牌、能调用 Relay 的人都能做同样的事。因此本项目把 Relay 视为一个强大的本地服务：用双向 TLS、令牌和可信局域网保护它，并且只通过它运行可信代码。

## 固定不变的规则

- **绝不关闭双向 TLS 和证书校验。** 客户端固定 iPad 的服务器证书（`.relay-cert.pem`）和主机名 `relay.local`，Relay 要求客户端证书和令牌。
- **Relay 只留在局域网内。** 绝不转发或向互联网开放 8765 端口。优先绑定指定局域网地址。漫游时使用 `0.0.0.0` 会监听所有 IPv4 接口，仅适用于可信隔离网络，离开前执行 `relay off`。
- **令牌只保存在 Windows 凭据管理器中。** `ipad_access.credential()` 在调用时读取。本项目不会打印、记录、导出或提交它。
- **只在需要时续期证书。** `generate.ps1 -Renew` 用同一个 CA 签发新的客户端证书，替换前确认新密钥匹配，保留 `.bak` 副本，替换失败时自动恢复。`-Rollback` 恢复上一对证书。

## 脱敏

iPad 日志运行器在写入或返回任何内容之前会去掉：
- ANSI 颜色代码
- PEM 私钥块
- `.relay.json` 中键名包含 `token`、`secret` 或 `password` 的所有 8 个字符以上的字符串值

电脑端还会在所有输出中替换令牌原文。脱敏只是安全网，不是保证：对秘密做变换（例如编码）的代码仍可能泄露它。只运行可信代码。

## 文件与传输

- 在 `IPAD_RELAY_ALLOWED_DIRS` 列出电脑文件夹之前，传输**关闭**。路径会被解析（包括链接），且必须位于这些文件夹之内。
- 两端始终拒绝看起来像凭据的文件名，例如：
  - 密钥和证书：`*.key`、`*.pem`、`*.p12`、`id_*`
  - 秘密：`*token*`、`*secret*`、`*credential*`、`*password*`、`.env*`、`.netrc`、`*.kdbx`
  - Relay 文件和数据库：`.relay*`、`*.sqlite3`
  - 文件夹：`.ssh`、`.git`、`.gnupg`、`.aws`、`.codex`、`aShellRelay`
- iPad 上的文件只存放在 `~/Documents/.ipad-relay-work`，只能用普通文件名访问。
- 每个分块和整个文件都做 SHA-256 校验。不完整或损坏的文件绝不会以最终文件名出现。
- 有大小限制：`IPAD_RELAY_MAX_TRANSFER_MB`（默认 64）、`IPAD_RELAY_IPAD_QUOTA_MB`（默认 256），并且 iPad 至少保留 200 MiB 可用空间。

## 本地状态

`%LOCALAPPDATA%\aShellRelay` 中保存证书、任务数据库（`tasks.sqlite3`，包含任务代码和输出）、`capabilities.json` 和日志（`logs\ipad-relay.log`）。日志记录任务 ID、状态和耗时，绝不记录源代码或令牌。设置 `IPAD_RELAY_LOG_LEVEL=OFF` 可关闭日志。`.gitignore` 排除了证书备份、临时密钥文件、数据库、日志和原始基准数据。

## Unity 项目与 iPad GPU（2.1）

- 在 `IPAD_RELAY_UNITY_PROJECTS` 列出项目文件夹之前，构建和资源写入保持关闭。日志只从这些项目、Unity 编辑器日志文件夹、服务器自己的文件夹或 `IPAD_RELAY_ALLOWED_DIRS` 中读取，分析结果中的绝对路径会替换为 `<path>`。
- 资源只写入已授权项目的 `Assets/` 目录。规则：
  - 不允许 `..`、隐藏或以 `~` 结尾的文件夹、`.meta` 文件或未知文件类型
  - 不传 `overwrite=True` 时不覆盖内容不同的文件
  - 先放在 `Temp/`，核对 SHA-256 后一步移动到位
- 构建剖析结果只保存在服务器的本地文件夹，绝不提交。公开的数据只是不含项目名称的汇总值。
- Metal 请求只携带参数，这些工具没有任何途径把 Metal 源代码或 Python 发送给 GPU 模块。模块以 SHA-256 标识。
- 内存和 Unity 工具只读取系统信息，不修改任何 Windows 或 Unity 设置，也绝不终止进程。

## 构建工作区（2.2）

- 工作区保存在仓库之外的本地文件中（`%LOCALAPPDATA%\aShellRelay\unity_workspaces.json`）。项目路径、Editor 路径和实测证据都留在电脑上；仓库中只有通用示例。
- 工作区只授权它自己的项目文件夹。输出目录必须是相对路径且位于该文件夹内，参考日志必须是 `.log` 或 `.txt` 文件。
- 工作区不能设置保留的环境变量（`PATH`、`EMCC_CORES`、`BEE_BUILD_THREADS`、`BINARYEN_CORES` 等）。构建线程设置只能来自工具显式的实验参数或 16 GB 配置，并显示在每份计划中。
- Editor 必须存在，且其版本资源必须与项目的 Unity 版本一致。
- 默认绝不覆盖已有输出。不会终止任何进程，也绝不清理 `Library/`。

## 自动路由（2.3）

- 路由器只有在静态检查通过后才把任务代码发往 iPad：检查会拒绝读取 Windows 路径或文件、启动进程、读取环境变量、使用网络或线程、执行动态代码的代码。这能防止无意中把本机数据的访问带到 iPad 上，但它不是沙箱。发往任一设备的代码仍以该设备的权限运行。只发送你自己愿意运行的代码。
- 包探测每次只隔离导入一个指定的包；包名在使用前会按普通标识符格式校验。
- 路由历史（`route_history.jsonl`）只记录类型、路径、规模分档、耗时和结果，从不保存代码、输入、输出、令牌或设备地址。
- `ipad-route install` 只写入指定的项目文件夹（`.ipad-route.json`、`AGENTS.md` 和 `CLAUDE.md` 中带标记的段落、`.ipad-route/` 中的备份），不修改全局说明、PATH 或其他设置。`.ipad-route.json` 不含地址或凭据，可以提交到仓库。

## Codex 委派

`ipad_codex_task` 默认关闭，而且在当前 iPadOS 上根本无法运行：
- Codex CLI 0.160.0 在那里拒绝 `read-only` 和 `workspace-write`，因为 iOS 无法执行它的沙箱。
- Codex 只接受 `danger-full-access`，而那会让智能体读取 Relay 令牌，本项目绝不请求它。
- 工具在每个任务前检查隔离，沙箱被拒绝时返回 `blocked`，绝不尝试更弱的模式。
- 它从不传入 `--dangerously-*` 或 `--approve-for-me`。

详见 [RESEARCH.md](RESEARCH.md#ipad-上的-codex为何委派保持关闭)。

## 报告问题

不要在 issue 中贴出密钥、令牌、`.relay.json`、日志或任务数据库。请描述问题和错误类型。
