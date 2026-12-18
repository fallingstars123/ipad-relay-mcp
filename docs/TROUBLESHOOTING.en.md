# Troubleshooting

[简体中文](TROUBLESHOOTING.md) · **English**

Start with `ipad_health`: it checks Relay, Python start, NumPy, the journal folder, the iPad's free space
and the client certificate's expiry, and returns advice.

| Symptom | Likely cause | What to do |
|---|---|---|
| `Cannot reach Relay …` / outcome `unavailable` | a-Shell is in the background, the screen is locked, Relay is off, or the IP changed | Bring a-Shell to the foreground, run `relay status`, check `IPAD_IP`. The task was not delivered, so sending it again is safe. |
| Certificate verification failed | the iPad's server certificate changed (Relay re-created it) | Copy the new public `.relay-cert.pem` and run `import_server.py` after comparing fingerprints. |
| HTTP 401 / 403 | wrong or missing token, or the client certificate is not trusted | Run `python ipad_access.py` locally (hidden prompt). Check the client CA on the iPad. Do not generate new certificates unless they are really invalid. |
| outcome `unknown` | the response was lost after the task started, or the journal read timed out because Relay is still busy | Wait, then `ipad_result(task_id)`. Do not re-run. |
| outcome `interrupted` | a-Shell was suspended or restarted mid-task | Side effects are unknown. Check the task's own outputs or checkpoints, then decide whether to submit it again with a new id. |
| `task id … was already used` | the same `task_id` was sent twice | Intended: the original result is returned (`recovered: true`). Use a new id for a new run. |
| SciPy, scikit-learn or pandas import fails on the iPad with `'numpy.ufunc' object has no attribute '__name__'` | something ran before the import that a-Shell's NumPy build cannot tolerate: a background thread, JSON decoding, or tracemalloc tracing | Import modules at the top of the task, before `checkpoint_load`, and do not start threads. The runner already avoids all three. |
| pandas fails on the iPad with an `ImportError: dlopen …` | a native library in a-Shell's pandas build does not load (found by the capability test) | Use NumPy or the standard library on the iPad. Run pandas work on the PC. |
| GeoPandas hangs Relay | an earlier probe ended in a TLS timeout | It is not tested by default (`include_geopandas=True` opts in). Keep GeoPandas work on the PC. |
| `ipad_progress` shows `sent` with no progress for an iPad task | Relay serves one command at a time, so a running task cannot be inspected | Wait for it to finish. Local tasks do report live progress. |
| `ipad_cancel` refuses | the iPad task was already sent | Relay has no cancel. Only queued, undelivered (`unavailable`) and local tasks can be cancelled. |
| A task shows `superseded` | the PC produced its result after the iPad could not run it | Intended. `superseded_by` names the task with the result; the original will never run. |
| A task stays `sent` after its server crashed | its lease has not expired yet | Another running server recovers it within about a minute (a 2.0-era row: an hour). |
| `generate.ps1`: `Get-FileHash` … cannot load the module | Windows PowerShell 5.1 inherited PowerShell 7's `PSModulePath` (version 2.0 only) | Update: the script no longer uses `Get-FileHash`. Nothing in PowerShell's configuration needs changing. |
| Roll back to version 2.0 | the task database was migrated (`user_version` 2) | 2.0 can still open it. For an exact rollback, stop all servers and copy `tasks.sqlite3.bak-v1` over `tasks.sqlite3` in `%LOCALAPPDATA%\aShellRelay`. |
| Transfer says it is disabled | `IPAD_RELAY_ALLOWED_DIRS` is not set | Set it to the project folders that transfer may use (separated by `;`). |
| Upload refuses a file | the name looks like a credential or the path is outside the allowed folders | Intended. Rename only if the file truly holds no secrets. |
| A local tool hangs inside the MCP server, but works from a terminal | a child process inherited the server's stdin pipe (fixed in 2.0) | Update. Child processes now get their own empty stdin. |
| `compute_*` on the PC fails with `ModuleNotFoundError` | the server's Python has no NumPy | Set `IPAD_RELAY_LOCAL_PYTHON` to a Python that has the libraries. |
| The iPad runs out of space | Documents is nearly full (the test iPad had about 2.5 GB free) | `ipad_cleanup(everything=True)` clears the workspace. Journals expire after 7 days. |

## Logs

`%LOCALAPPDATA%\aShellRelay\logs\ipad-relay.log` records task ids, outcomes and recovery decisions (no code,
no tokens). Raise detail with `IPAD_RELAY_LOG_LEVEL=DEBUG`, or turn the file off with `OFF`.

## Memory, Unity and Metal (2.1)

| Symptom | Cause | What to do |
|---|---|---|
| Local queue tasks stay `queued` | Memory pressure HIGH (optional tasks wait) or CRITICAL (tasks with `peak_mib` above 256 wait) | `system_memory_status` shows the level and why. They start when pressure drops; nothing is dropped. |
| Pressure stays HIGH after memory was freed | Hysteresis: 5 points below the threshold for 30 s, one level at a time | Wait, or tune `IPAD_RELAY_PRESSURE` (for example `{"hysteresis": 3, "min_dwell_s": 15}`). |
| `unity_build_queue` says builds are disabled | `IPAD_RELAY_UNITY_PROJECTS` is not set | Add the project folder (separate entries with `;`) to the server's environment. |
| A queued build stays `waiting for memory` | Another batch build, pressure HIGH/CRITICAL, or commit headroom below the estimate | Finish or close the other work yourself; the orchestrator never stops processes. |
| `unity_build_memory_profile` asks for a pid | Several or no batch builds are running | Take the pid from `unity_build_status`. |
| Metal tool says `module missing` | The iPad workspace was cleaned | It is uploaded again automatically on the next call. |
| `ipad_metal_compute` refuses float64 | The iPad GPU has no float64 | Run float64 work on a CPU (`compute_local` / `compute_remote`). |
| An asset was not written | It exists with different content | Pass `overwrite=True` (the `.meta` and GUID are kept). |

## Build workspaces and transfers (2.2)

| Symptom | Cause | What to do |
|---|---|---|
| `unity_workspaces` lists problems | The local workspace file has a wrong path, editor version or output | Fix `%LOCALAPPDATA%\aShellRelay\unity_workspaces.json`; each problem names the field. |
| A plan says the output is blocked | The build method writes to a fixed folder that already has files | Pass `existing_output="keep_copy"` (old files are moved aside) or `"replace"`; or let the method take its folder from a variable (`output_env`). |
| A build waits on `physical memory after the build's expected peak` | Available memory minus the estimate is below the reserve | Close work you do not need yourself, or lower `reserve_mib` knowingly. Commit headroom alone is not enough. |
| A build waits on `not paging heavily` | The PC reads many pages from disk while little memory is available | Wait; paging is checked only while under 3 GiB is available. |
| Every third iPad Python call fails with no output (`iPad step failed:` and nothing after it) | One of a-Shell's interpreter slots is broken. It can follow a `Fatal Python error: _PyImport_Init` in a-Shell, seen after very large answers | Restart a-Shell on the iPad. Reads and chunk stores are retried once; other steps report the failure and are never retried. |

## Automatic routing (2.3)

| Symptom | Cause | What to do |
|---|---|---|
| `state: deferred` | memory pressure, a Unity build or an offline iPad held the job; nothing was sent | wait and run again, or pass `--wait SECONDS` / `--queue` (MCP queues by default) |
| `state: blocked` | no path can ever run it (for example `float64` on Metal only, or PC-only code with `device="ipad"`) | read `reasons` and `excluded`; change the job or its declarations |
| always local | short or `interactive` work, or the static check found something that needs the PC | see `excluded.ipad_python`; declare `portable=True` only if it is really portable |
| `package ... not tested on ipad` | no capability test or probe yet, or the iPad was unreachable when it was needed | run `ipad_capabilities`, or keep the iPad reachable for the first run (a probe is cached a week) |
| `state: unknown` | the reply was lost and the iPad journal does not show the result yet | do not re-run it; check `ipad_result(task_id)` later |
| hybrid ran on one device | chunks the iPad could not run were recomputed on the PC (pure jobs only) | `actual.device` and `result.fallback_to_pc` show this |
| CLI says the iPad is unreachable while MCP works | `IPAD_IP` is not set in that terminal | set it, or put `"ipad_ip"` in `route_settings.json` in the runtime home |

## Reverting

- Certificates: `.\generate.ps1 -Rollback` restores the previous client certificate and key.
- Codex MCP registration: the installer keeps `config.toml.bak-*` next to `%USERPROFILE%\.codex\config.toml`.
  Copy it back to undo.
