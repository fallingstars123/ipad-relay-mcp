# Security

[简体中文](SECURITY.md) · **English**

## Threat model in one paragraph

Relay runs shell commands inside a-Shell with the app's full access. That includes its files, its
network and `~/Documents/.relay.json`, which holds the Relay token. Anyone who can call Relay with a valid
client certificate and token can do the same. This project therefore treats Relay as a powerful local
service. It is protected by mutual TLS, a token and a trusted LAN, and only trusted code runs through it.

## What stays fixed

- **Mutual TLS and certificate checks are never disabled.** The client pins the iPad's server certificate
  (`.relay-cert.pem`) and the hostname `relay.local`. Relay requires the client certificate and the token.
- **Relay stays on the LAN.** Never forward port 8765 or expose it to the internet. Prefer a fixed LAN bind.
  Roaming with `0.0.0.0` exposes every IPv4 interface. Use only on isolated trusted LANs and run `relay off` before leaving.
- **The token stays in Windows Credential Manager.** `ipad_access.credential()` reads it at call time.
  Nothing in this project prints, logs, exports or commits it.
- **Certificates are renewed only when needed.** `generate.ps1 -Renew` issues a new client certificate
  from the same CA and checks that the new key matches before swapping. It keeps `.bak` copies and restores
  them if the swap fails. `-Rollback` restores the previous pair.

## Redaction

The iPad journal runner removes, before anything is written or returned:
- ANSI colour codes
- PEM private-key blocks
- every string value of 8 or more characters stored under a key containing `token`, `secret` or `password`
  in `.relay.json`

The PC also replaces the exact token text in all output. Redaction is a safety net, not a guarantee: code
that transforms a secret (for example, encodes it) can still leak it. Run trusted code only.

## Files and transfer

- Transfer is **off** until `IPAD_RELAY_ALLOWED_DIRS` lists PC folders. Paths are resolved, links included,
  and must stay inside them.
- Credential-like names are always refused on both sides, for example:
  - keys and certificates: `*.key`, `*.pem`, `*.p12`, `id_*`
  - secrets: `*token*`, `*secret*`, `*credential*`, `*password*`, `.env*`, `.netrc`, `*.kdbx`
  - Relay files and databases: `.relay*`, `*.sqlite3`
  - folders: `.ssh`, `.git`, `.gnupg`, `.aws`, `.codex`, `aShellRelay`
- On the iPad, files live only in `~/Documents/.ipad-relay-work` and are addressed by plain names.
- Every chunk and every whole file is SHA-256 checked. A partial or corrupt file never appears under its final name.
- Limits apply: `IPAD_RELAY_MAX_TRANSFER_MB` (default 64), `IPAD_RELAY_IPAD_QUOTA_MB` (default 256), and
  200 MiB must stay free on the iPad.

## Local state

`%LOCALAPPDATA%\aShellRelay` holds the certificates, the task database (`tasks.sqlite3`, which includes
task code and output), `capabilities.json` and the log (`logs\ipad-relay.log`). The log records task ids,
states and timings, never source code or tokens. Set `IPAD_RELAY_LOG_LEVEL=OFF` to disable it.
`.gitignore` excludes certificate backups, temporary key files, databases, logs and raw benchmark data.

## Unity projects and the iPad GPU (2.1)

- Building and writing assets are off until `IPAD_RELAY_UNITY_PROJECTS` lists the project folders. Logs are read only from those projects, the Unity Editor log folder, the server's own folder or `IPAD_RELAY_ALLOWED_DIRS`, and absolute paths in analysis output are replaced with `<path>`.
- Assets are written only under `Assets/` of an authorized project. Rules:
  - no `..`, hidden or `~` folders, `.meta` files or unknown file types
  - no overwrite of different content without `overwrite=True`
  - staged in `Temp/`, checked against the SHA-256, moved in one step
- Build profiles stay in the server's local folder and are never committed. Published numbers are aggregates without project names.
- Metal requests carry parameters only. There is no way to send Metal source or Python to the GPU module through these tools. The module is identified by its SHA-256.
- The memory and Unity tools read system information; they change no Windows or Unity setting and never stop a process.

## Build workspaces (2.2)

- Workspaces live in a local file outside the repository (`%LOCALAPPDATA%\aShellRelay\unity_workspaces.json`). Project paths, editor paths and evidence stay on the PC; the repository has only generic examples.
- A workspace authorizes exactly its project folder. Its output folder must be relative and stay inside that folder, and its reference logs must be `.log` or `.txt` files.
- A workspace may not set reserved environment variables (`PATH`, `EMCC_CORES`, `BEE_BUILD_THREADS`, `BINARYEN_CORES` and others). Build thread settings come only from the tool's explicit, experimental parameters or the 16 GB profile, and are shown in every plan.
- The editor must exist and its version resource must match the project's Unity version.
- Existing output is never overwritten by default. Nothing is killed, and `Library/` is never cleaned.

## Automatic routing (2.3)

- The router sends a job's code to the iPad only after a static check rejects code that reads Windows
  paths or files, starts processes, reads environment variables, uses the network or threads, or
  runs dynamic code. This keeps accidental access to PC data off the iPad; it is not a sandbox. Code
  sent to either device still runs with that device's access. Send only code you would run yourself.
- Package probes import one named package in isolation; package names are checked against a
  plain identifier pattern before they are used.
- Routing history (`route_history.jsonl`) keeps kind, path, size bucket, timings and outcome. It
  never stores code, inputs, outputs, tokens or device addresses.
- `ipad-route install` writes only inside the named project folder (`.ipad-route.json`, a marked
  block in `AGENTS.md` and `CLAUDE.md`, backups in `.ipad-route/`). It does not edit global
  instructions, PATH or settings. `.ipad-route.json` holds no address or credential and is safe to
  commit.

## Codex delegation

`ipad_codex_task` is disabled by default, and on current iPadOS it cannot run at all:
- Codex CLI 0.160.0 refuses `read-only` and `workspace-write` there, because iOS cannot enforce its sandbox.
- Codex accepts only `danger-full-access`. That would let the agent read the Relay token, and this project
  never requests it.
- The tool checks isolation before every task. When the sandbox is refused it returns `blocked`, and it
  never tries a weaker mode.
- It never passes `--dangerously-*` or `--approve-for-me`.

See [RESEARCH.en.md](RESEARCH.en.md#codex-on-the-ipad-why-delegation-stays-off).

## Reporting

Do not post keys, tokens, `.relay.json`, logs or task databases in issues. Describe the problem and the
error type instead.
