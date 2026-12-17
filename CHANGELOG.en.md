# Changelog

[简体中文](CHANGELOG.md) · **English**

## 2.0.0 — distributed computing (unreleased, in review)

### Fixes from the independent review
- **Duplicate run after fallback.** A hybrid chunk that could not reach the iPad stayed queued after
  the PC finished it, and a dispatcher could later run it again. Job chunks are now inline tasks that
  dispatchers never claim. A successful fallback marks the iPad task `superseded`, pointing at the PC
  task, and re-running the job reuses the PC result. New states: `unavailable`, `superseded`.
- **Two workers could claim the same task.** Claiming used a SELECT and an UPDATE guarded only by a
  process-local lock. Reproduced on 2.0: two connections claimed the same task in 200 of 200 trials. It
  is now one `BEGIN IMMEDIATE` transaction with a conditional UPDATE (0 of 200, and 4 worker processes
  over 300 tasks claim each exactly once).
- **Recovery could touch another live server's task.** Tasks now carry an owner and a lease, renewed
  by a heartbeat. Recovery only takes over tasks whose lease expired, re-checks periodically, and
  results are recorded only by the current owner.
- Complete transition history in `task_events`, shown by `ipad_progress`.
- Schema migration with a `.bak-v1` backup; the 2.0 schema stays readable.
- Interrupted downloads are tied to the source file's checksum, so a changed iPad file is never
  completed with stale bytes.
- **Certificate generation under other PowerShell setups.** `Get-FileHash` fails to load when
  Windows PowerShell 5.1 inherits PowerShell 7's `PSModulePath`. The fingerprint is now computed
  through .NET. The test runs the script under the default path, a simulated PowerShell 7 module path,
  no module path, and `pwsh` when installed.
- `check_mcp.py --multi`: two real server processes share one queue.

### Reliability (fixes)
- Journals redact secrets before writing: ANSI codes, PEM private keys, and token, secret and password
  values from `.relay.json`.
- Clear outcomes:
  - `completed`, `failed`, `running`, `interrupted`, `missing`, `unknown`, `unavailable`, `cancelled`
  - an a-Shell restart mid-task is detected through the journal's process id and reported as `interrupted`
- No duplicate execution after network interruptions:
  - every delivery has a request id
  - a task that never started is resent once with the same task id; one that started is never re-sent
  - reusing a task id returns the first run's result
- Relay errors are split into not delivered, outcome unknown, and rejected (with hints for 401/403).
- `generate.ps1 -Renew` is atomic: it checks that the new key matches, swaps with `.bak` copies and
  restores them on failure. `-Rollback` restores the previous pair.
- `benchmark.py` rejects row counts outside 1–912.
- `.gitignore` covers certificate backups, temporary keys, databases, logs and raw benchmark data.
- The iPad runner avoids three a-Shell failure modes found on the device:
  - a background thread breaks the NumPy import
  - JSON decoding breaks the SciPy import
  - tracemalloc tracing breaks the SciPy import

### Monitoring
- `resources.py`:
  - PC: memory, commit, CPU, largest processes, NVIDIA utilization and VRAM
  - iPad: memory, CPU, battery, free space, Metal device, round-trip latency
  - every value is labelled measured, estimated or unavailable
- `capabilities.py`: a capability registry built from checked computations, with timestamps and an
  environment fingerprint.

### Scheduling and distributed work
- `scheduler.py`:
  - policies `performance_first`, `memory_first`, `cpu_relief`, `balanced`, `local_only`, `ipad_only`, `hybrid`
  - chooses the algorithm as well as the device
  - protected workloads stay local
- `task_store.py`: persistent SQLite queue with idempotency keys and timing history.
- `jobs.py`:
  - `JobRunner`: PC and iPad at once (iPad serial), resumable by chunk, falls back to the PC when the iPad
    is unreachable, cross-device validation
  - `Dispatcher`: queue worker with startup recovery
- `partition.py`:
  - memory-aware chunk plans
  - reducers, including exact statistics merges
  - SHA-256 digests, tolerances, borderline detection

### Files
- `transfer.py`:
  - chunked, compressed, SHA-256-verified, resumable
  - limited to `IPAD_RELAY_ALLOWED_DIRS`
  - refuses credential-like files
  - quota and free-space reserve
  - `.npy` helpers

### MCP server
- 17 new tools (20 in total), listed in the README. Blocking tools run in worker threads.
- Child processes get their own stdin. Without it, a local task inside the MCP server on Windows hung
  until the next client message.

### Research
- Metal compute from a-Shell Python through ctypes works (A12Z GPU). With multiply-add fusion off, the
  counts match NumPy float32 exactly. There is no float64.
- Accelerate showed no consistent BLAS gain. MPS and Core ML load.
- Codex delegation is implemented but blocked on iPadOS, where Codex cannot enforce a sandbox.

### Compatibility
- `ipad_pwd`, `ipad_python` and `ipad_result` keep their names and output fields. New fields are optional.
- Settings are all environment variables with defaults, so existing setups keep working.

## 1.1.0
- Task journal and `ipad_result`, `generate.ps1 -Renew`, chunked benchmark, tests.

## 1.0.0
- Direct Relay client, MCP server with `ipad_pwd` and `ipad_python`, pairing scripts.
