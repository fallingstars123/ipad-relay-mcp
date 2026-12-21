# iPad Relay MCP

[简体中文](README.md) · **English**

[Watch on YouTube · Can an iPad Save PC Memory? I Ran 9 Python Benchmarks](https://youtu.be/Hvn4JanyeNA)

Run Python on an iPad from a Windows PC using [a-Shell Relay](https://github.com/holzschu/a-shell#run-commands-remotely-with-relay). Send a script directly or use the local stdio Model Context Protocol (MCP) server with Codex or another MCP client.

**Version 2.0** turns the MCP server into a small scheduler for the PC and the iPad. **Version 2.1** adds Windows memory monitoring, memory pressure levels, Unity build analysis and orchestration, and a validated iPad Metal GPU backend ([details](docs/UNITY_MEMORY.en.md)). **Version 2.2** adds local build workspaces with their own editors, physical-memory admission, an optional 16 GB build profile, a verified study of WebGL link memory, and faster iPad GPU transfers ([details](docs/UNITY_16GB.en.md)). **Version 2.3** adds automatic routing: describe a calculation once and `compute_route` (or the `ipad-route` command) chooses local Python, iPad Python, a Metal kernel or a split across both, rechecks memory and Unity builds right before dispatch, and reports where it actually ran ([details](docs/ROUTING.en.md)). It has 32 tools:

| Group | Tools |
|---|---|
| Run (existing) | `ipad_pwd`, `ipad_python(code, task_id=None, measure_memory=False)`, `ipad_result(task_id)` |
| Status | `ipad_status`, `ipad_health`, `ipad_resources`, `ipad_capabilities` |
| Queue | `ipad_submit`, `ipad_progress`, `ipad_cancel` (queued and local tasks; Relay cannot cancel a running iPad task) |
| Files | `ipad_upload`, `ipad_download`, `ipad_cleanup` (off until `IPAD_RELAY_ALLOWED_DIRS` is set) |
| Compute | `compute_route` (2.3, automatic), `compute_local`, `compute_remote`, `compute_recommend`, `compute_auto`, `compute_hybrid`, `compute_benchmark` |
| PC memory (2.1) | `system_memory_status` (memory, commit and the pressure level), `system_resource_report` |
| Unity builds (2.1) | `unity_build_status`, `unity_build_memory_profile`, `unity_build_analyze`, `unity_build_recommend`, `unity_build_queue` (plans by default; runs only with `start=True`), `unity_workspaces` (2.2, read-only) |
| iPad GPU (2.1) | `ipad_gpu_capabilities`, `ipad_metal_compute`, `ipad_metal_benchmark` (predefined float32 kernels, each checked against NumPy) |
| Experimental | `ipad_codex_task` (off by default; blocked on iPadOS, see [Research](docs/RESEARCH.en.md)) |

- Every iPad run is journaled. If the connection breaks, the server reads the journal:
  - a task that never started is sent once more with the same id
  - a task that did start is never re-sent
  - a reused `task_id` returns the first run's result
- Outcomes are explicit: `completed`, `failed`, `unknown`, `interrupted`, `unavailable`, `cancelled`.
- `compute_recommend` and `compute_auto` pick the device and algorithm under a policy:
  - `performance_first`, `memory_first`, `cpu_relief`, `balanced`, `local_only`, `ipad_only` or `hybrid`
  - the decision uses live PC memory and CPU, tested iPad capabilities and timing history
  - protected work (training, rendering, interactive or engine work) always stays on the PC
- PC memory pressure (NORMAL, MODERATE, HIGH, CRITICAL, with hysteresis) steers scheduling and the queue: under HIGH and CRITICAL fewer local tasks start and memory-heavy ones wait. Nothing changes Windows or Unity settings, and no process is ever stopped.
- Unity builds: a measured WebGL build peaked at 7.9 GiB private memory in wasm-opt and left 1 GiB available. `unity_build_queue` runs requested builds one at a time, only when physical memory, commit and paging allow, never overwrites earlier output, and profiles each stage.

Documentation: [Automatic routing (2.3)](docs/ROUTING.en.md) · [Memory, Unity and iPad GPU (2.1)](docs/UNITY_MEMORY.en.md) · [Unity WebGL on 16 GB (2.2)](docs/UNITY_16GB.en.md) · [Architecture](docs/ARCHITECTURE.en.md) · [Security](docs/SECURITY.en.md) ·
[Benchmarks](docs/BENCHMARKS.en.md) · [Research: iPad GPU and Codex](docs/RESEARCH.en.md) ·
[Troubleshooting](docs/TROUBLESHOOTING.en.md) · [Changelog](CHANGELOG.en.md)

**Chunk first.** If the goal is only to lower the PC’s peak memory, processing the data in blocks on the PC usually beats offloading. In the [follow-up measurements](#follow-up-chunking-and-true-peak-memory), chunking cut the PC’s peak working set from 123 MiB to 30 MiB, about what the direct Relay client itself uses, and was faster end to end. Use the iPad when the PC’s CPU is busy with other work and the task can generate its own inputs and return a small result. Examples include Monte Carlo simulations, parameter sweeps and blockwise statistics. The two machines have separate filesystems and memory. The iPad cannot read Windows paths directly or expand your PC’s RAM or GPU memory.

**Only run trusted code.** The Python tool has access to a-Shell’s files, credentials and network, including the Relay token in `.relay.json`. Output redaction removes only the token’s exact text. Review generated code before allowing it to run. If an AI agent calls `ipad_python`, keep the client’s tool approval prompt on, or accept that model-written code runs with these permissions.

## Benchmark

The [NumPy Mandelbrot benchmark](benchmark.py) evaluates a 1,344 × 912 grid over 100 iterations. All nine runs returned the same count of 296,460 points that had not escaped. Each row shows the median of three runs.

| Execution mode | End to end (s) | Computation (s) | Peak PC working set (MiB) | PC CPU time (s) |
|---|---:|---:|---:|---:|
| Windows only | 1.70 | 1.30 | 88.5 | 1.58 |
| iPad via MCP, starting both client and server each run | 4.91 | 0.81 | 138.0 | 3.50 |
| iPad via direct Relay | 1.52 | 0.80 | 29.3 | 0.30 |

The [raw measurements](measurements.csv) came from a pre-release build using NumPy 1.26.0 on Windows and Python 3.13.1+ with NumPy 2.3.1 on the iPad. Starting both MCP processes took a substantial share of the total time. A persistent MCP server may perform differently.

We sampled the Windows process tree about every 40 ms. Summing working sets can count shared pages twice and miss brief peaks. CPU time is also a sample-based estimate. Python’s `tracemalloc` tracks only allocations visible to it. These measurements exclude system-wide memory, GPU memory and power consumption. Results depend on the workload.

### Follow-up: chunking and true peak memory

`benchmark.py` now takes an optional number of rows per chunk and also reports the peak working set that Windows itself tracks for the process, so no peak is missed between samples. These runs used the same PC (Intel Core i7-13700H, Windows 11) on 2026-12-16, three runs per row, medians shown. Every run returned 296,460. Raw data: [measurements-local.csv](measurements-local.csv).

| PC only, rows per chunk | Peak working set (MiB), NumPy 1.26.0 / 2.3.1 | `tracemalloc` peak (MiB) | Elapsed (s), NumPy 1.26.0 / 2.3.1 |
|---|---:|---:|---:|
| 912 (whole grid, original) | 123.0 / 121.5 | 94.7 | 2.60 / 1.48 |
| 64 | 36.2 / 34.5 | 6.7 | 1.27 / 1.21 |
| 16 | 30.3 / 28.6 | 1.7 | 0.54 / 0.86 |

| Persistent MCP server, idle after handshake | Working set (MiB) | Private memory (MiB) |
|---|---:|---:|
| `ipad_mcp.py` (venv launcher + interpreter) | about 59 | about 44 |

- The true peak for the whole grid is 123 MiB. The sampled 88.5 MiB in the first table missed the peak.
- Chunking gives the same count with a peak of about 30 MiB. That is roughly Python plus NumPy alone, and close to the 29.3 MiB of the direct Relay client.
- A persistent MCP server holds about 59 MiB for as long as the client keeps it running. That is more than the chunked task’s whole peak. Once it is running, though, each further iPad task adds almost nothing: 0.00–0.07 MiB in the [2.0 benchmarks](docs/BENCHMARKS.en.md), against 27 MiB for a fresh direct client and 120 MiB for a fresh MCP client and server. For a single memory-sensitive run, use `direct.py`. For repeated offloading, keep one MCP session.
- NumPy 2.3.1 was not consistently faster than 1.26.0 on the PC, so the version difference does not explain the iPad’s faster compute time.
- Elapsed times varied by up to about 2× between repeated batches on this laptop, so treat them as rough. Chunked runs were faster in every batch.
- On the iPad (NumPy 2.3.1, one run each through MCP), the whole grid took 0.83 s with a `tracemalloc` peak of 76.0 MiB. 16-row chunks took 0.81 s with a peak of 1.4 MiB.

```powershell
python benchmark.py        # whole grid
python benchmark.py 16     # 16 rows per chunk
```

## Project case studies

### City Core Lite · Two concurrent jobs

While the PC reviewed three city layouts, a second job checked area allocations, truck turns and clearances. Moving those checks to the iPad reduced the highest incremental Windows working set across six rounds from 70.02 to 35.85 MiB (**48.8% lower**). Mean elapsed time rose from 3.111 to 3.916 seconds. Offload these checks when memory is tight. For the shortest turnaround, use the optimized PC geometry code.

### Brass & Timber · Auxiliary work during a Unity WebGL build

Before the build, we ran five pairs of NumPy jobs, alternating which device went first. Each job averaged the four neighbors of each interior point in the same 4096 × 4096 float grid. Only four check values came back, and all four matched in every pair.

| Mean across five runs | Local PC | Router selected iPad |
|---|---:|---:|
| Peak Windows working set for the auxiliary job | 240.66 MiB | 43.66 MiB |
| End-to-end time | 2.650 s | 2.477 s |

The auxiliary job used **197.0 MiB less peak PC memory on average (81.9%)**. The iPad finished sooner in three of five pairs. During one full WebGL build, a script submitted five more jobs asynchronously. The `memory_first` policy routed all five to the iPad with no queue delay or fallback. They overlapped the build by 13.85 seconds in total.

Unity compilation and linking stayed on Windows. A single build cannot establish a build speedup or a reduction in system-wide peak memory.

[Interactive report in Chinese](bench/results/brass-timber.html) (download and open in a browser) · [All 15 job measurements](bench/results/brass-timber.csv)

## Pair an iPad with Windows

You need Python 3.10 or later, OpenSSL 3 (also available with Git for Windows), and the full version of a-Shell with Relay support. Use a trusted local network. Keep a-Shell in the foreground because iPadOS may suspend it when the screen locks.

### 1. Prepare the PC

Open PowerShell in the repository root. PowerShell 7 is recommended for UTF-8 input. Replace the example IP with the iPad’s current LAN IPv4 address. Set `$py` and `$env:IPAD_IP` again in each new terminal.

```powershell
python -m venv .venv
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -m pip install -r requirements.txt
$env:IPAD_IP = '192.0.2.10'
.\generate.ps1
```

Run `generate.ps1` only for initial setup. It refuses to overwrite an existing credentials directory. The private keys have no passphrase and rely on Windows file permissions. Keep them on the PC. The client CA lasts 10 years and the client certificate 365 days. Before the client certificate expires, run `.\generate.ps1 -Renew`. It issues a new client certificate from the same CA, so nothing changes on the iPad, and keeps the old files with a `.bak` suffix. Setups made with an earlier version have a one-year CA. When that CA nears expiry, `-Renew` refuses, and you need to move the folder aside and pair again.

### 2. Configure a-Shell

1. Transfer only `%LOCALAPPDATA%\aShellRelay\.relay-client-ca.der` to a-Shell’s Documents folder over a trusted channel. Replacing an existing CA may disconnect previously paired clients.
2. On the iPad, run `relay status` followed by `relay off`. Edit `~/Documents/.relay.json`. Preserve the existing token, set `bind` to the iPad’s LAN IPv4 address, set `port` to `8765`, and keep `mutualTLS` set to `true`.
3. Run `relay on` and then `relay status`. Compare the **client CA** SHA-256 fingerprint with the hash printed by the generation script.
4. Copy only the public `.relay-cert.pem` from Documents back to the PC. Save it outside the repository as `ipad-server.pem` in Downloads.

### Reconnecting after a Wi-Fi or DHCP change

Upgrade with `& $py -m pip install -r requirements.txt` and restart the MCP server once. Keep the original `IPAD_IP` as the Windows credential lookup key and initial address hint. Changing it selects a different credential. A new Windows login still requires local token entry.

Each request checks the current private IPv4 LAN. It tries the last authenticated address for this certificate, the original hint, then mDNS for `relay.local.`. If there is no usable answer, it looks for TCP 8765 on that subnet (at most the local /22, 48 simultaneous TCP probes, 10-second cooldown per process after an unsuccessful search). Hosts need not advertise mDNS. Use only on trusted networks where device discovery is permitted. Client isolation, a VPN default route or a larger network can prevent discovery.

Only a successful authenticated Relay response updates `%LOCALAPPDATA%\aShellRelay\address-<certificate SHA256>.txt`. It contains one IPv4 address. The client checks the pinned leaf and hostname on every connection. A rejected token stops the request. A lost response after submission uses the existing task journal rules. Reconnection happens on demand, without a background polling service.

An iPad bound to a specific old IP cannot accept connections at a new IP. For roaming **only on trusted isolated networks**, [a-Shell](https://github.com/holzschu/a-shell#run-commands-remotely-with-relay) supports a one-time `bind` of `0.0.0.0` in `~/Documents/.relay.json`. This listens on **all IPv4 interfaces**. Keep `mutualTLS` true, port 8765 and the existing token and CA. Stop Relay before editing and restart it afterwards. Never forward the port. Turn Relay off before joining an untrusted network. The PC client never changes the listener or pairing.

### 3. Verify the server and test both clients

Run the commands below one at a time. At the import prompt, enter the **server certificate** SHA-256 fingerprint shown directly on the iPad by `relay status`. This fingerprint differs from the client CA fingerprint.

Run `relay tokens` on the iPad and enter the token only at the hidden local prompt shown by `ipad_access.py`. After a successful Python check, the script saves the token in Windows Credential Manager for the current login session. Run it again after signing back in. Previously paired devices can skip certificate generation and import.

```powershell
& $py import_server.py "$env:USERPROFILE\Downloads\ipad-server.pem"
& $py ipad_access.py
'print(sum(range(101)))' | & $py direct.py
& $py check_mcp.py
```

The direct test should print 5050 in `stdout`. `check_mcp.py` starts the server and calls every tool that is safe against the iPad:
- the original tools, and journal recovery for a reused `task_id`
- status, health and resources
- local and remote compute, with recommend and auto
- the queue, with idempotency
- a hybrid job with a cross-device check
- a benchmark, cleanup, and the expected refusal of `ipad_codex_task`

Set `IPAD_RELAY_LOCAL_PYTHON` to a Python with NumPy first. Use `check_mcp.py --list` to list the tools without an iPad, `check_mcp.py --multi` to check that two servers sharing one queue run each task exactly once, `check_mcp.py --v21` to check the memory and Unity tools (read-only) and every Metal kernel on the iPad, and `check_mcp.py --route` to exercise automatic routing (local, iPad, Metal and hybrid).

## Codex and command-line usage

`register_codex.py` points the `ipad_relay` entry in Codex's `config.toml` at this repository:
- it backs the file up to `config.toml.bak-<time>` first
- it changes only the `[mcp_servers.ipad_relay]` section
- it passes `IPAD_IP`, `LOCALAPPDATA` and, optionally, `IPAD_RELAY_LOCAL_PYTHON` (a Python with NumPy for local tasks)

`--unity-projects "C:\path\to\Project"` adds `IPAD_RELAY_UNITY_PROJECTS` (Unity projects the server may build and write generated assets into; separate several with `;`). It is checked to be a Unity project, kept on later runs, and cleared with `--unity-projects ""`.

Restart Codex afterwards. `--rollback` restores the newest backup.

```powershell
$env:IPAD_RELAY_LOCAL_PYTHON = (Get-Command python).Source   # a Python that has NumPy
& $py register_codex.py --dry-run
& $py register_codex.py
'print(6*7)' | & $py call_ipad.py
Get-Content -Raw benchmark.py | & $py direct.py
```

`codex mcp add ipad_relay --env "IPAD_IP=$env:IPAD_IP" --env "LOCALAPPDATA=$env:LOCALAPPDATA" -- "$py" -B (Resolve-Path .\ipad_mcp.py).Path` still works, but it does not keep a backup.

The benchmark requires NumPy on the iPad. To compare against local execution, run `python benchmark.py` in a Windows Python environment with NumPy installed.

Use `print()` for results. Check `status` even when the request succeeds. The Python tools accept up to 32 KiB of source, and MCP limits each output stream to 32,000 characters. `ipad_python` waits 50 seconds for a reply; `compute_remote` and `compute_route` take `timeout_s` (up to 600 seconds on the iPad), and Metal calls wait up to 300 seconds. A timeout does not cancel a running task. Instead of retrying, call `ipad_result` with the `task_id` from the timeout message. Relay runs one command at a time, so `ipad_result` waits until a running task finishes and then returns its output. If `ipad_result` also times out, the task is still running; check again later. If it returns `interrupted`, the task stopped without finishing, probably because iPadOS suspended a-Shell. Its side effects are unknown: check its outputs or checkpoints before running it again with a new `task_id`.

In testing, a 65-second task timed out at 50 seconds, and `ipad_result` returned its output once it finished.

Journals are kept in `~/Documents/.ipad-relay-jobs` on the iPad and deleted after 7 days. They store the first 32,000 characters of each output stream. Output written straight to `sys.stdout.buffer` or by child processes reaches the client but not the journal. `direct.py` bypasses MCP and writes no journal.

To test the command builders and journal locally without an iPad:

```powershell
python -m unittest discover -s tests
```

## Security and cleanup

- Keep mutual TLS enabled. The client verifies the imported server certificate and the hostname `relay.local` at every candidate address. Relay also requires a client certificate and token.
- Never expose the Relay port to the public internet. Run `relay off` on the iPad when finished.
- Only connect trusted clients. Output redaction cannot guarantee that secrets stay hidden. Keep keys, tokens, configuration files and logs out of Git and public issues.
- File transfer is off until `IPAD_RELAY_ALLOWED_DIRS` names the folders it may use, and it always refuses credential-like files. See [Security](docs/SECURITY.en.md).
- Unity builds and writing assets are off until `IPAD_RELAY_UNITY_PROJECTS` names the projects. Assets are written only under `Assets/`, never over different content without `overwrite=True`, and `.meta` files are never touched.
- Run `codex mcp remove ipad_relay` to unregister the server. Delete the corresponding aShellRelay entry in Windows Credential Manager to remove the saved credential.

This independent client uses the Relay service provided by a-Shell. Released under the [MIT License](LICENSE).
