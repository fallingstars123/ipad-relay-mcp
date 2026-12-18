"""Opt a project in to automatic routing, reversibly.

install   writes .ipad-route.json (if missing) and a marked block in AGENTS.md (Codex) and
          CLAUDE.md (Claude) telling agents to send calculations through the router. Existing
          files are backed up to .ipad-route/backup first; an existing block is replaced, never
          duplicated. dry_run=True only reports what would change.
uninstall removes the block, restores a file to its exact previous text, deletes files the
          install created, and keeps the backups.
Nothing outside the project folder is touched: no global instructions, no PATH, no settings.
"""
import json
import shutil
import time
from pathlib import Path

import router

BEGIN = "<!-- ipad-route:begin -->"
END = "<!-- ipad-route:end -->"
AGENT_FILES = ("AGENTS.md", "CLAUDE.md")
STATE = ".ipad-route"


def block(cli):
    return f"""{BEGIN}
## Compute routing (iPad Relay)

This project is opted in to automatic compute routing. For calculations, simulations,
numerical tests and batch processing, do not choose a device yourself.

- If the `compute_route` MCP tool is available, call it with the code (or a template with
  START/STOP, or a Metal kernel) and what you know: kind, expected output bytes, peak memory,
  packages, precision, side effects. Leave `device` as "auto".
- Otherwise, in PowerShell: `{cli} run --kind <kind> <script.py>`. Add `--plan` to see the
  decision without running anything.
- Say `--side-effects` when a job writes files or changes anything; such jobs stay on this PC.
- Never re-run a job whose outcome is "unknown" or "interrupted"; check it with
  `{cli} status <task_id>`.
- Unity builds, the editor, rendering and interactive work stay on this PC.

Opt out: set `"enabled": false` in `.ipad-route.json`, or run `{cli} uninstall --project .`
{END}
"""


def default_config(policy="balanced"):
    return {"version": 1, "enabled": True, "policy": policy, "max_wait_s": 900,
            "kinds": {}, "note": "Routing defaults for this project. Per-kind entries may set policy, "
                                 "peak_mib, packages, precision, pc_seconds, ipad_seconds, side_effects."}


def _manifest_path(project):
    return Path(project) / STATE / "install.json"


def install(project, *, dry_run=False, cli=None, policy="balanced", files=AGENT_FILES):
    project = Path(project).resolve()
    if not project.is_dir():
        raise ValueError(f"not a folder: {project}")
    cli = cli or default_cli()
    text_block = block(cli)
    actions, manifest = [], _load_manifest(project)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    cfg = project / router.CONFIG_NAME
    if not cfg.exists():
        actions.append({"create": cfg.name})
        if not dry_run:
            cfg.write_text(json.dumps(default_config(policy), indent=2) + "\n", encoding="utf-8")
            manifest["created"] = sorted(set(manifest.get("created", [])) | {cfg.name})
    else:
        actions.append({"keep": cfg.name, "why": "already exists"})
    for name in files:
        path = project / name
        old = path.read_text(encoding="utf-8") if path.exists() else None
        if old is None:
            new, added_newline = text_block, False
            actions.append({"create": name})
        elif BEGIN in old and END in old:
            start, end = old.index(BEGIN), old.index(END) + len(END) + (1 if old[old.index(END) + len(END):][:1] == "\n" else 0)
            new = old[:start] + text_block + old[end:]
            added_newline = manifest.get("files", {}).get(name, {}).get("added_newline", False)
            actions.append({"update_block": name} if new != old else {"unchanged": name})
        else:
            added_newline = bool(old) and not old.endswith("\n")
            new = old + ("\n" if added_newline else "") + "\n" + text_block
            actions.append({"append_block": name})
        if dry_run or new == old:
            continue
        if old is not None:
            backup = project / STATE / "backup" / f"{name}.{stamp}"
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
            actions[-1]["backup"] = str(backup.relative_to(project))
        else:
            manifest["created"] = sorted(set(manifest.get("created", [])) | {name})
        path.write_text(new, encoding="utf-8", newline="\n")
        manifest.setdefault("files", {})[name] = {"added_newline": added_newline}
    if not dry_run:
        manifest.update(installed=time.time(), cli=cli)
        _save_manifest(project, manifest)
    return {"project": str(project), "dry_run": dry_run, "actions": actions,
            "block": text_block if dry_run else None}


def uninstall(project, *, dry_run=False):
    project = Path(project).resolve()
    manifest = _load_manifest(project)
    created = set(manifest.get("created", []))
    actions = []
    for name in AGENT_FILES:
        path = project / name
        if not path.exists():
            continue
        old = path.read_text(encoding="utf-8")
        if BEGIN not in old or END not in old:
            continue
        start, end = old.index(BEGIN), old.index(END) + len(END)
        if old[end:end + 1] == "\n":
            end += 1
        if start >= 1 and old[start - 1] == "\n" and (start == 1 or old[start - 2] == "\n"):
            start -= 1  # the blank line the install added before the block
        new = old[:start] + old[end:]
        if manifest.get("files", {}).get(name, {}).get("added_newline") and new.endswith("\n"):
            new = new[:-1]
        if name in created and not new.strip():
            actions.append({"delete": name})
            if not dry_run:
                path.unlink()
        else:
            actions.append({"remove_block": name})
            if not dry_run:
                path.write_text(new, encoding="utf-8", newline="\n")
    cfg = project / router.CONFIG_NAME
    if cfg.exists():
        if router.CONFIG_NAME in created:
            actions.append({"delete": cfg.name})
            if not dry_run:
                cfg.unlink()
        else:
            actions.append({"keep": cfg.name, "why": "it existed before the install"})
    if not dry_run and _manifest_path(project).exists():
        _manifest_path(project).unlink()
        backups = project / STATE / "backup"
        if not (backups.exists() and any(backups.iterdir())):
            shutil.rmtree(project / STATE, ignore_errors=True)
        else:
            actions.append({"keep": f"{STATE}/backup", "why": "backups of the files before install"})
    return {"project": str(project), "dry_run": dry_run, "actions": actions}


def default_cli():
    return str(Path(__file__).resolve().parent / "ipad-route.cmd")


def _load_manifest(project):
    try:
        return json.loads(_manifest_path(project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_manifest(project, data):
    p = _manifest_path(project)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1), encoding="utf-8")
