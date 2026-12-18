# Architecture

[简体中文](ARCHITECTURE.md) · **English**

```
 Codex / MCP client
        │ stdio (MCP)
        ▼
 ipad_mcp.py ── persistent server, 20 tools ────────────────────────────────┐
   │  scheduler.py    decide device + algorithm under a policy              │
   │  jobs.py         JobRunner (split jobs) · Dispatcher (queue worker)    │
   │  task_store.py   SQLite queue + history (%LOCALAPPDATA%\aShellRelay)   │
   │  capabilities.py tested capability registry (capabilities.json)        │
   │  resources.py    PC + iPad resource snapshots                          │
   │  transfer.py     chunked, verified file transfer                       │
   │  codex_delegate  experimental, blocked on iPadOS                       │
   ▼                                                                         ▼
 executor.py                                                   executor.run_local
   run_ipad: journaled command, recovery                       child Python process
   │ relay_client.py: HTTPS POST /run, mutual TLS, X-Token     (IPAD_RELAY_LOCAL_PYTHON)
   ▼
 a-Shell Relay on the iPad (one command at a time, Connection: close)
   python3 -c <ipad_commands journal runner>  → ~/Documents/.ipad-relay-jobs/<task>.json
```

## Modules

| Module | Role | Dependencies |
|---|---|---|
| `relay_client.py` | One Relay request over mutual TLS. Separates *not delivered* (`RelayUnavailable`), *outcome unknown* (`RelayOutcomeUnknown`) and *rejected* (`RelayRejected`). | standard library |
| `ipad_commands.py` | Builds the commands that run on the iPad: plain Python, and the journal runner with redaction, stages, progress, checkpoints and optional tracemalloc. | standard library |
| `executor.py` | `run_ipad` with journal-based recovery; `run_local` in a child process with the same helpers and Windows peak-memory counters. | standard library |
| `task_store.py` | SQLite (WAL) task table: atomic claims, owner leases, idempotency keys, results, metrics, transition history, schema migration. | standard library |
| `scheduler.py` | Device and algorithm choice under seven policies, from measured cost defaults, history, capabilities and live resources. | standard library |
| `partition.py` | Chunk planning, device assignment, reducers, digests, tolerance comparison, borderline detection. | standard library |
| `jobs.py` | `JobRunner` (PC and iPad at once, iPad serial, resumable, fallback supersedes) and `Dispatcher` (queue worker with lease-based recovery). | standard library |
| `capabilities.py` | Runs small checked computations per library and stores results with an environment fingerprint. | standard library |
| `resources.py` | PC: Windows APIs and nvidia-smi. iPad: a probe script. Every value is labelled measured, estimated or unavailable. | standard library |
| `transfer.py` | Upload and download between allowed PC folders and the iPad workspace. | standard library |
| `codex_delegate.py` | Guarded Codex hand-off; refuses to run without an enforced sandbox. | standard library |
| `winmon.py` (2.1) | Windows memory, commit, CPU, process trees (private bytes, working sets, command lines), PDH counters for GPU, disk, paging and the compression store. | standard library (ctypes) |
| `pressure.py` (2.1) | Pressure levels with hysteresis and trend, admission, the queue's dispatch gate, the background sampler. | standard library |
| `unity_build.py` (2.1) | Unity process classification, stage inference, log analysis, per-stage memory profiles, recommendations, the serialized build orchestrator. | standard library |
| `unity_workspaces.py` (2.2) | Local build workspaces: validation, editor version check from the executable's version resource. | standard library (ctypes) |
| `unity_assets.py` (2.1) | Safe placement of results under a Unity project's `Assets/` (no overwrite without approval, `.meta` untouched, atomic). | standard library |
| `metal_backend.py` + `metal/ipad_metal.py` (2.1) | PC: request validation and module upload by SHA-256. iPad: predefined Metal kernels through ctypes, with NumPy float32 references. | standard library; NumPy on the iPad |
| `ipad_mcp.py` | The MCP server. | `mcp`, `pydantic`, `pywin32` (via `ipad_access.py`) |

Everything except the MCP server runs on the standard library, so the Relay venv stays small. Task code
on the PC runs in a separate interpreter (`IPAD_RELAY_LOCAL_PYTHON`) that has NumPy and friends.

## Task lifecycle and recovery

Every iPad task has a `task_id`. Each delivery attempt has its own `request_id`. The iPad journal records
`running` at start (with pid, stage and heartbeat) and `done` at the end, written atomically. The iPad
refuses a task id it has already seen.

| What happened | How it is detected | What the server does |
|---|---|---|
| Relay not reachable before sending | TLS/connect error | outcome `unavailable`: safe to send again or run locally |
| Response lost after sending | read error or timeout | read the journal |
| … journal `missing` | the command never started | resend once with the same id (the id guard prevents a double run) |
| … journal `done` | finished | return the recorded result |
| … journal `running`, same a-Shell pid | still running | outcome `unknown`, ask to check later |
| … journal `running`, different pid | a-Shell restarted mid-task | outcome `interrupted`: side effects unknown, never re-run automatically |
| … journal read itself times out | Relay busy, so the task is running | outcome `unknown` |

A network timeout is never treated as failure, and a task with unknown side effects is never retried
automatically.

### The local task store

| State | Meaning | Who may move it on |
|---|---|---|
| `queued` | waiting for a dispatcher; only `ipad_submit` tasks are ever queued | any dispatcher, by an atomic claim |
| `sent` | held by one server (its owner) under a lease that the owner renews every few seconds | only the owner; another server only after the lease expires |
| `done` / `failed` | finished; the exit status and output are stored | final |
| `interrupted` | stopped without finishing; side effects unknown | final, never re-run automatically |
| `unknown` | sent, outcome not yet read | reconciled with the iPad journal later, never re-run |
| `unavailable` | never delivered (iPad unreachable) | safe to send again on an explicit re-run; never claimed by a dispatcher |
| `superseded` | another task produced its result (`superseded_by`), for example the PC after a fallback | final |
| `cancelled` | cancelled before delivery | final |

- Tasks have a dispatch mode. `queue` tasks come from `ipad_submit` and are claimed by dispatchers.
  `inline` tasks are run by the code that created them (`compute_*`, hybrid jobs) and are never
  claimed by a dispatcher. This is what stops a job's chunk from running a second time behind the job.
- **Claiming is atomic in the database.** The SELECT and a conditional UPDATE run inside one
  `BEGIN IMMEDIATE` transaction, so two connections or processes can never claim the same task.
  The earlier process-local lock did not protect separate processes.
- **Ownership.** Every server has an owner id. Results are recorded only by the current owner
  (`UPDATE … WHERE state = 'sent' AND owner = ?`). A late result from a server that lost its lease
  is kept as a history note, not applied.
- **Recovery only touches orphans.** Several MCP servers can share the database (several clients,
  or a restart while the old process lingers). A server recovers a task only after its owner has
  stopped renewing the lease (60 s by default), never a live server's work. It re-checks every lease
  period. A task row written by version 2.0 has no owner; it is treated as orphaned only after an hour.
- **Fallback supersedes.** When the PC recomputes a chunk the iPad could not run, the iPad task
  becomes `superseded`, pointing at the PC task. It can never be claimed or sent later. Running the
  job again reuses the PC result.
- **History.** Every transition is written to `task_events` in the same transaction as the state
  change. `ipad_progress` shows the last 20.
- **Migration.** Opening a version 2.0 database adds columns and tables and sets `user_version = 2`.
  A copy is saved first as `tasks.sqlite3.bak-v1`. The change only adds things, so a 2.0 server can
  still open the file; to roll back fully, stop the servers and copy the backup over `tasks.sqlite3`.

## Two a-Shell limits found while building this

Both were verified on the iPad (Python 3.13, NumPy 2.3.1). Both shape the runner:

1. **No background threads.** Any live Python thread makes a later NumPy import fail, so the journal has no
   heartbeat thread. Heartbeats are written by `stage()` and `progress()` calls instead.
2. **Nothing may run before SciPy's import:**
   - Decoding JSON before importing SciPy makes the import fail, so the runner reads the Relay config with a
     small string scanner instead of `json.load`.
   - Tracing with `tracemalloc` during the import also breaks it, so measured runs import the task's
     top-level modules first and start tracing afterwards.

   Task code should do its imports before calling `checkpoint_load`.

## Scheduling

`scheduler.decide` builds a candidate for every algorithm on every device. Each candidate has:
- estimated end-to-end time
- PC memory spent
- PC CPU time

It then applies hard rules:
- protected workloads stay on the PC
- the iPad must have the required capability tested OK, and must be reachable
- the estimated peak must fit the available memory

Finally it picks by policy:

| Policy | Picks |
|---|---|
| `performance_first` | lowest end-to-end time |
| `memory_first` | lowest PC memory, then time |
| `cpu_relief` | lowest PC CPU time, then time |
| `balanced` | time plus memory and CPU weights that grow when the PC is under pressure |
| `local_only` / `ipad_only` | restricts the device; `ipad_only` never falls back |
| `hybrid` | splits a chunkable task by speed so both devices finish together |

The cost of calling the iPad depends on how the client runs. A persistent MCP server adds about 1 MiB of
PC memory per call (an estimate; measured deltas were 0–0.2 MiB). A fresh direct client costs about
27 MiB, and a fresh MCP client plus server about 120 MiB. The scheduler includes this, which is why small
tasks stay local unless the session is warm.

## Data flow

Prefer sending parameters, seeds and code over data. The benchmark workloads send about 2–10 KB of
command and receive under 1 KB of JSON. When data must move, `transfer.py` compresses and verifies it.
The Relay accepts request bodies of about 700 KB, so files move in 256 KiB chunks.

## Routing (2.3)

`router.py` sits on top of the scheduler and the executors; `compute_route` (MCP) and `route.py`
(CLI) are thin front ends over one `LiveContext`.

```
job description ──► plan: eligibility (static check, packages, precision, output limit)
                         ├─ candidates ──► scheduler.decide (policy, history, live PC/iPad state)
                         └─ rules: short/interactive stays local, Unity build holds heavy local work,
                                   hybrid only for pure templates
                ──► preflight: memory, commit, build state, iPad ping (again, right before dispatch)
                         ├─ wait / queue / defer
                         └─ dispatch ──► executor.run_local | executor.run_ipad | Metal | JobRunner
                ──► unavailable: fallback after a fresh preflight, iPad task superseded
                ──► unknown/interrupted: reconcile once, never re-send
                ──► report + route_history.jsonl (numbers only)
```

The MCP server's context shares its transport, task store, pressure sampler, Metal module state and
build orchestrator. The CLI builds its own; it sees a running build through the build tools in the
process list.
