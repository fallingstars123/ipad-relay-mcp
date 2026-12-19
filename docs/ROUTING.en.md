# Automatic compute routing (2.3)

[简体中文](ROUTING.md) · **English**

Describe a calculation once and the router decides where it runs: in a separate Python process on
this PC, in Python on the iPad, on one of the validated Metal kernels on the iPad GPU, on that
kernel's NumPy reference on the PC, or split across both devices. You don't name a device, paste a
guide into each chat or manage the queue.

A manually started script or Unity build stays outside the router until it is sent through it.

## Three ways in

| From | How |
|---|---|
| An MCP client (Codex, Claude) | `compute_route(code=..., kind=...)`; `plan_only=True` decides without running |
| PowerShell | `ipad-route.cmd run --kind <kind> script.py`; `plan` instead of `run` decides only |
| An opted-in project | agents read the routing block in `AGENTS.md` / `CLAUDE.md` and use one of the two above |

```powershell
.\ipad-route.cmd plan --kind wear-sim .\simulate_wear.py --peak-mib 400 --output-bytes 64
.\ipad-route.cmd run  --kind wear-sim .\simulate_wear.py --peak-mib 400 --output-bytes 64
.\ipad-route.cmd run  --metal fbm --param width=2048 --param height=2048
.\ipad-route.cmd run  --template .\chunk.py --items 2000000 --pure --reducer sum --validate-rel-tol 0
.\ipad-route.cmd status <task_id>
.\ipad-route.cmd history --kind wear-sim
```

The CLI uses `IPAD_IP` like the other entry points; without it everything runs on this PC.

## What to tell it

Everything is optional; unknown values stay unknown and are reported as assumptions.

| Field | Why it matters |
|---|---|
| `kind` | groups history; estimates come from earlier runs of the same kind and size |
| `output_bytes` | transfer time, and the Relay response limit (6 MiB kept; 8 MiB measured to fail) |
| `input_bytes` | transfer time |
| `peak_mib` | memory admission on the PC; the main reason to offload |
| `pc_seconds`, `ipad_seconds` | estimates until history exists |
| `packages` | extra packages beyond the code's own imports |
| `precision` | `float64` never goes to Metal; `exact` excludes kernels validated to a tolerance |
| `side_effects` | such jobs stay on this PC unless `device="ipad"`, and never fall back |
| `pure` | required for hybrid; the router never assumes code can be split |
| `portable` | `True` skips the static check; `False` keeps the job on this PC |
| `interactive` | short interactive work stays local |
| `device` | `auto` (default), or a hard `pc` / `ipad` that is always respected |
| `policy` | `balanced`, `memory_first`, `cpu_relief`, `performance_first`, `local_only`, `ipad_only`, `hybrid`; `ipad_only` and `local_only` are as binding as `device` |

## How it decides

1. **Eligibility.** Code goes to the iPad only if a conservative static check finds nothing that
   needs this PC: Windows paths, file access, `subprocess`, environment variables, network,
   threads, `exec`/`eval`, relative imports. It also needs every third-party package to have passed
   a test on the iPad. Known packages use the capability tests (a real operation); others get an
   isolated import probe, cached for a week. Capability results older than a week are not trusted.
   The check rejects what it can see; it does not prove portability.
2. **Cost.** The existing scheduler compares candidates with the policy: compute seconds (history
   first, then your estimate), Relay round trip, iPad Python start, transfer both ways, PC memory
   and CPU. Metal jobs count only the summary they return.
3. **Rules.** Short work (estimated under 0.3 s locally) and `interactive` work stays local under
   `balanced` and `performance_first`. A running Unity build (seen by the orchestrator or by its
   tools in the process list) holds heavy local work and turns `balanced` into `memory_first`.
   Hybrid is chosen automatically only when timings predict at least a 25 % gain; `policy="hybrid"`
   asks for it.
4. **Recheck.** Immediately before dispatch the router reads memory, commit and the build state
   again, and pings the iPad. Heavy local work waits at
   CRITICAL pressure, or whenever it would leave too little memory available; at HIGH the router
   prefers the iPad but may still run it here. If the iPad is gone, the job
   moves to the PC only after the PC passes the same check, and only for jobs without side effects.
5. **Dispatch and validation.** Local and iPad runs are journaled tasks. Metal results must pass
   their float32 validation. Hybrid can recompute one iPad chunk on the PC and compare.
6. **Failures.** Under `ipad_only` or `device="ipad"` nothing ever moves to the PC: the job is
   deferred, queued for the iPad (Python only) or reported as `unavailable`. Otherwise an
   undelivered iPad task (never started) runs on the PC and is marked superseded,
   so it can never run later. An `unknown` or `interrupted` outcome is queried once on the iPad and
   never sent again. A job that must wait is queued (MCP default) or reported as `deferred` with
   nothing sent (CLI default; `--wait` and `--queue` change that).

Every report has `route` (planned), `actual` (where it ran, with timings), `reasons`, `estimate`
(labelled `estimate`), `excluded` paths with reasons, `fallback_used`, the task id and validation.
`route_history.jsonl` in the runtime home keeps numbers only (kind, path, size bucket, timings,
outcome). Runs with simulated observations are marked and never used for estimates.

## Opting a project in

```powershell
.\ipad-route.cmd install   --project C:\path\to\project --dry-run   # shows the block and files
.\ipad-route.cmd install   --project C:\path\to\project
.\ipad-route.cmd uninstall --project C:\path\to\project
```

`install` writes `.ipad-route.json` (if missing) and a marked block in `AGENTS.md` and `CLAUDE.md`.
Existing files are backed up to `.ipad-route/backup` first, and a second install replaces the block
instead of adding another one. `uninstall` restores each file's exact previous text and deletes
only the files the install created. Global instructions, PATH and settings are not touched.

`.ipad-route.json`:

```json
{"version": 1, "enabled": true, "policy": "balanced", "max_wait_s": 900,
 "kinds": {"wear-sim": {"peak_mib": 400, "packages": ["numpy"]}}}
```

Opt out with `"enabled": false`, `"never_ipad": true`, or `IPAD_ROUTE_DISABLE=1` for one terminal.
Then everything runs on this PC.

## Acceptance run

Measured with `bench/route_acceptance.py` against the iPad Pro (A12Z) and this PC (i7-13700H,
16 GB) on 17 December 2026; raw data in [bench/results/v23_routing.json](../bench/results/v23_routing.json).
"Simulated" means one observation (pressure level, a running build, or the iPad being offline) was
simulated; everything else, including the runs, is real.

| Case | Planned | Ran on | Result |
|---|---|---|---|
| Tiny calculation | local | PC | 0.62 s end to end |
| Memory-heavy NumPy job (128 MiB array) | iPad Python | iPad | 0.89 s; the same job forced onto the PC took 1.70 s with a 164 MiB peak working set (790 MiB private) |
| Metal fBm terrain 2048² | iPad Metal | iPad GPU | 0.85 s, bit-exact validation; the PC reference took 5.36 s with 430 MiB working set (1,029 MiB private) |
| Hybrid template, 2 million items | hybrid | iPad + PC | 1.70 s, 8 chunks, exact total, iPad chunk recomputed on the PC with an identical digest |
| iPad-only job, iPad offline (simulated) | — | queued | ran once on the real iPad when it was reachable: `42`, 1 attempt |
| Heavy job, iPad offline (simulated) | local | PC | ran locally after the PC passed admission |
| Heavy local job at CRITICAL (simulated) | local | — | deferred, nothing started |
| Light local job at CRITICAL (simulated) | local | PC | ran |
| Heavy portable job during a build (simulated) | iPad Python | iPad | ran on the iPad |
| Heavy PC-only job during a build (simulated) | — | — | deferred until the build ends |
| `float64` on Metal | — | — | refused with the reason |
| Opted-in project, CLI with no device | iPad Python | iPad | policy from `.ipad-route.json`, 2.05 s |

These are single runs. They show placement and that the rules work; they are not a speed benchmark.

## Limits

- Build detection looks for Unity's tools. `Unity.ILPP.Runner` stays alive while the editor is open, so
  an open editor counts as a build and heavy local work waits. Other engines are not detected; only
  the memory checks protect them.
- The static check is conservative but not a proof. A script that reads data through an unusual
  API may still be sent; declare `portable=False` for such code.
- The CLI process is not shared with the MCP server, so its iPad state is checked on each run. Jobs
  it queues run when an MCP server's dispatcher is running.
- History needs a few runs per kind and size before estimates are better than the defaults.
- `compute_auto` and `compute_recommend` are unchanged for existing callers.
