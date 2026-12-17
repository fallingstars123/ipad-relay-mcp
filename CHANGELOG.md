# 更新日志

**简体中文** · [English](CHANGELOG.en.md)

## 2.0.0 — 分布式计算（未发布，审阅中）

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
