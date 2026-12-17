# iPad Relay MCP

[简体中文](README.md) · **English**

[Watch on YouTube · Can an iPad Save PC Memory? I Ran 9 Python Benchmarks](https://youtu.be/Hvn4JanyeNA)

Run Python on an iPad from a Windows PC using [a-Shell Relay](https://github.com/holzschu/a-shell#run-commands-remotely-with-relay). Send a script directly or use the local stdio Model Context Protocol (MCP) server with Codex or another MCP client.

- `ipad_pwd()` returns the working directory on the iPad.
- `ipad_python(code, task_id=None)` runs Python 3 on the iPad and returns `stdout`, `stderr`, the exit `status` and a `task_id`. Each run is journaled on the iPad, and a reused `task_id` is refused, so a task never runs twice by accident.
- `ipad_result(task_id)` reads a journaled task: `running`, `done` or `missing`, with its output. After a timeout, call this instead of running the task again.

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
- A persistent MCP server holds about 59 MiB for as long as the client keeps it running. That is more than the chunked task’s whole peak. For memory-sensitive batch runs, use `direct.py`.
- NumPy 2.3.1 was not consistently faster than 1.26.0 on the PC, so the version difference does not explain the iPad’s faster compute time.
- Elapsed times varied by up to about 2× between repeated batches on this laptop, so treat them as rough. Chunked runs were faster in every batch.
- On the iPad (NumPy 2.3.1, one run each through MCP), the whole grid took 0.83 s with a `tracemalloc` peak of 76.0 MiB. 16-row chunks took 0.81 s with a peak of 1.4 MiB.

```powershell
python benchmark.py        # whole grid
python benchmark.py 16     # 16 rows per chunk
```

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

### 3. Verify the server and test both clients

Run the commands below one at a time. At the import prompt, enter the **server certificate** SHA-256 fingerprint shown directly on the iPad by `relay status`. This fingerprint differs from the client CA fingerprint.

Run `relay tokens` on the iPad and enter the token only at the hidden local prompt shown by `ipad_access.py`. After a successful Python check, the script saves the token in Windows Credential Manager for the current login session. Run it again after signing back in. Previously paired devices can skip certificate generation and import.

```powershell
& $py import_server.py "$env:USERPROFILE\Downloads\ipad-server.pem"
& $py ipad_access.py
'print(sum(range(101)))' | & $py direct.py
& $py check_mcp.py
```

The direct test should print 5050 in `stdout`. The MCP test checks the working directory, computes 20 factorial, reads the task back with `ipad_result` and confirms that a reused `task_id` is refused.

## Codex and command-line usage

The first command registers the server with Codex. The second sends a calculation through the standalone MCP client. The third runs the benchmark through the direct client.

```powershell
codex mcp add ipad_relay --env "IPAD_IP=$env:IPAD_IP" --env "LOCALAPPDATA=$env:LOCALAPPDATA" -- "$py" -B (Resolve-Path .\ipad_mcp.py).Path
'print(6*7)' | & $py call_ipad.py
Get-Content -Raw benchmark.py | & $py direct.py
```

The benchmark requires NumPy on the iPad. To compare against local execution, run `python benchmark.py` in a Windows Python environment with NumPy installed.

Use `print()` for results. Check `status` even when the request succeeds. The Python tools accept up to 32 KiB of source, and MCP limits each output stream to 32,000 characters. A 50-second network timeout does not cancel a running task. Instead of retrying, call `ipad_result` with the `task_id` from the timeout message. Relay runs one command at a time, so `ipad_result` waits until a running task finishes and then returns its output. If `ipad_result` also times out, the task is still running; check again later. If it returns `running`, the task stopped without finishing, probably because iPadOS suspended a-Shell. Run it again with a new `task_id`.

In testing, a 65-second task timed out at 50 seconds, and `ipad_result` returned its output once it finished.

Journals are kept in `~/Documents/.ipad-relay-jobs` on the iPad and deleted after 7 days. They store the first 32,000 characters of each output stream. Output written straight to `sys.stdout.buffer` or by child processes reaches the client but not the journal. `direct.py` bypasses MCP and writes no journal.

To test the command builders and journal locally without an iPad:

```powershell
python -m unittest discover -s tests
```

## Security and cleanup

- Keep mutual TLS enabled. The client verifies the imported server certificate and the hostname `relay.local` while connecting to the configured IP. Relay also requires a client certificate and token.
- Never expose the Relay port to the public internet. Run `relay off` on the iPad when finished.
- Only connect trusted clients. Output redaction cannot guarantee that secrets stay hidden. Keep keys, tokens, configuration files and logs out of Git and public issues.
- Run `codex mcp remove ipad_relay` to unregister the server. Delete the corresponding aShellRelay entry in Windows Credential Manager to remove the saved credential.

This independent client uses the Relay service provided by a-Shell. Released under the [MIT License](LICENSE).
