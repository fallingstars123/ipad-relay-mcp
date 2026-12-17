# iPad Relay MCP

**简体中文** · [English](README.en.md)

[在 YouTube 观看英文演示｜iPad 能帮电脑省内存吗？9 次 Python 实测](https://youtu.be/Hvn4JanyeNA)

Run trusted Python calculations on an iPad from Windows via a-Shell Relay, directly or through a local stdio MCP server. MIT licensed.

把适合独立运行的 Python 计算交给 iPad。电脑端支持直接发送脚本，也可以用 Codex 等 MCP 客户端调用 `ipad_pwd()` 和 `ipad_python(code)`。适合就地生成样本、分块统计、参数模拟等只返回少量结果的任务。不能扩展显存、合并内存或直接读取电脑路径。

## 实测

同一份 [NumPy 分形程序](benchmark.py)，1344 × 912 个点，100 轮，三次中位数。各次均有 296,460 个点未逃逸。[9 次原始数据](measurements.csv) 来自发布前的本机版本，Windows NumPy 1.26.0，iPad Python 3.13.1+ / NumPy 2.3.1。

|方式|端到端秒数|计算秒数|电脑端工作集峰值 MiB|电脑 CPU 秒数|
|---|---:|---:|---:|---:|
|电脑本地|1.70|1.30|88.5|1.58|
|每次启动 MCP 客户端和服务端|4.91|0.81|138.0|3.50|
|直接调用 Relay|1.52|0.80|29.3|0.30|

约每 40 毫秒采样一次 Windows 进程树，工作集求和可能重复计算共享页，也可能漏掉瞬时峰值。CPU 时间为采样估计。tracemalloc 只追踪可见分配。未测全机内存、显存或功耗。常驻 MCP 的表现可能不同，单一任务不能代表普遍加速。

## Windows 配对

准备 Python 3.10+、OpenSSL 3（或带 OpenSSL 3 的 Git for Windows）和支持 [Relay 的完整版 a-Shell](https://github.com/holzschu/a-shell#run-commands-remotely-with-relay)。在仓库根目录打开 PowerShell。把示例地址改为 iPad 实际 IPv4 地址，每次新开终端重新设置。

```powershell
python -m venv .venv
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -m pip install -r requirements.txt
$env:IPAD_IP = '192.0.2.10'
.\generate.ps1
```

1. 仅首次配对需要生成密钥。脚本拒绝覆盖已有目录。私钥无口令，受当前用户文件权限保护。只把 `%LOCALAPPDATA%\aShellRelay\.relay-client-ca.der` 通过可信渠道复制到 a-Shell Documents。已有 CA 时先确认替换影响。
2. 在 iPad 执行 `relay status` 和 `relay off`。编辑 `~/Documents/.relay.json`，保留原 Token，将 bind 设为 iPad 的局域网 IPv4 地址、port 设为 8765、mutualTLS 设为 true。执行 `relay on` 和 `relay status`，核对 client CA 指纹与生成脚本输出。
3. 只把 Documents 的 `.relay-cert.pem` 拷回电脑，存为仓库外的 ipad-server.pem。下面的导入程序会要求输入 iPad 屏幕显示的 server certificate SHA-256。务必从设备独立核对。
4. iPad 执行 `relay tokens`，只在本地隐藏提示符输入 Token。配对程序验证 Python 后写入 Windows 凭据管理器，本次登录有效。重新登录后再运行 ipad_access.py。

```powershell
& $py import_server.py "$env:USERPROFILE\Downloads\ipad-server.pem"
& $py ipad_access.py
'print(sum(range(101)))' | & $py direct.py
& $py check_mcp.py
```

期望直连输出 5050。MCP 自测会检查工作目录和 20 的阶乘。脚本使用 UTF-8 输入，推荐 PowerShell 7。已配对设备可以跳过密钥生成和导入。

## Codex 和命令行

```powershell
codex mcp add ipad_relay --env "IPAD_IP=$env:IPAD_IP" --env "LOCALAPPDATA=$env:LOCALAPPDATA" -- "$py" -B (Resolve-Path .\ipad_mcp.py).Path
'print(6*7)' | & $py call_ipad.py
Get-Content -Raw benchmark.py | & $py direct.py
```

基准程序需要 iPad 上可用的 NumPy。本地对照可在安装 NumPy 的环境运行 python benchmark.py。代码用 print 输出，检查返回的 status、stdout、stderr。源码限 32 KiB，MCP 每个输出流最多返回 32,000 字符。超时 50 秒不代表远程执行已终止，避免自动重试。

## 安全边界

- 仅在可信局域网使用，保持 a-Shell 在前台。系统可能在锁屏后挂起应用。用完执行 `relay off`。不要将端口暴露到公网。
- TLS 验证 relay.local 和已导入的服务端证书，另需客户端证书与 Token。不要关闭验证。证书有效期一年指生成的客户端证书及 CA，到期前安排更新。
- **授权 Python 等于允许以 a-Shell 权限运行代码**，包含访问应用文件、凭据和网络。只连接可信客户端，审核模型生成的代码。输出替换不能保证拦截敏感数据。不要将密钥、Token、配置文件或日志发到 Issues。
- 用 `codex mcp remove ipad_relay` 移除注册。可从 Windows 凭据管理器删除对应的 aShellRelay 凭据。

独立客户端项目，依赖 a-Shell 提供的 Relay。许可见 [MIT](LICENSE)。
