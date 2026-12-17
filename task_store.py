"""Persistent task queue and history on the PC, in one SQLite file. Standard library only.

States: queued -> sent -> done | failed | interrupted | unknown, or queued -> cancelled.
  sent         delivered (or being delivered) to its target, no result yet
  unknown      the connection broke after sending and the iPad journal could not be read
  interrupted  the iPad journal shows the task stopped without finishing
An idempotency key maps a repeated submission to the existing task instead of a new one.
"""
import hashlib
import json
import sqlite3
import statistics
import threading
import time
from pathlib import Path

from ipad_commands import check_task_id, new_task_id
import relay_config

STATES = ("queued", "sent", "done", "failed", "interrupted", "unknown", "cancelled")
FINAL = ("done", "failed", "interrupted", "cancelled")
TARGETS = ("ipad", "local")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    kind TEXT NOT NULL DEFAULT 'adhoc',
    target TEXT NOT NULL,
    state TEXT NOT NULL,
    code TEXT,
    code_sha256 TEXT NOT NULL,
    measure INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL,
    started REAL,
    finished REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    status INTEGER,
    stdout TEXT,
    stderr TEXT,
    metrics TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state, target, created);
CREATE INDEX IF NOT EXISTS tasks_kind ON tasks(kind, target, state);
"""


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TaskStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else relay_config.home() / "tasks.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.executescript(_SCHEMA)

    def close(self):
        with self._lock:
            self._db.close()

    @staticmethod
    def _row(row):
        if row is None:
            return None
        task = dict(row)
        task["meta"] = json.loads(task["meta"] or "{}")
        task["metrics"] = json.loads(task["metrics"]) if task["metrics"] else None
        return task

    def submit(self, code: str, *, target: str = "ipad", kind: str = "adhoc", task_id=None,
               idempotency_key=None, measure=False, meta=None, state="queued"):
        """Queue a task. Return (task, created). A known idempotency key returns the existing
        task; reusing a key for different code is an error. state="sent" records a task the
        caller runs itself, so no queue worker picks it up."""
        if state not in ("queued", "sent"):
            raise ValueError("a new task starts queued or sent")
        if target not in TARGETS:
            raise ValueError(f"target must be one of {TARGETS}")
        if not isinstance(kind, str) or not 1 <= len(kind) <= 64:
            raise ValueError("kind must be 1 to 64 characters")
        if idempotency_key is not None and (not isinstance(idempotency_key, str)
                                            or not 1 <= len(idempotency_key) <= 128):
            raise ValueError("idempotency_key must be 1 to 128 characters")
        digest = sha256(code)
        with self._lock:
            if idempotency_key:
                existing = self.by_key(idempotency_key)
                if existing:
                    if existing["code_sha256"] != digest or existing["target"] != target:
                        raise ValueError("idempotency_key was already used for a different task")
                    return existing, False
            tid = check_task_id(task_id) if task_id else new_task_id()
            if self.get(tid):
                raise ValueError(f"task id {tid} already exists")
            self._db.execute(
                "INSERT INTO tasks (id, idempotency_key, kind, target, state, code, code_sha256, measure,"
                " meta, created, started) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, idempotency_key, kind, target, state, code, digest, int(bool(measure)),
                 json.dumps(meta or {}), time.time(), time.time() if state == "sent" else None))
            return self.get(tid), True

    def get(self, task_id):
        with self._lock:
            return self._row(self._db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def by_key(self, key):
        with self._lock:
            return self._row(self._db.execute("SELECT * FROM tasks WHERE idempotency_key = ?",
                                              (key,)).fetchone())

    def update(self, task_id, **fields):
        allowed = {"state", "started", "finished", "attempts", "status", "stdout", "stderr",
                   "metrics", "error", "code", "meta"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"cannot update {sorted(set(fields) - allowed)}")
        if "state" in fields and fields["state"] not in STATES:
            raise ValueError(f"unknown state {fields['state']}")
        for key in ("metrics", "meta"):
            if key in fields and not isinstance(fields[key], (str, type(None))):
                fields[key] = json.dumps(fields[key])
        names = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE tasks SET {names} WHERE id = ?", (*fields.values(), task_id))
            return self.get(task_id)

    def claim_next(self, target="ipad"):
        """Mark the oldest queued task for target as sent and return it, or None."""
        with self._lock:
            row = self._db.execute("SELECT id FROM tasks WHERE state = 'queued' AND target = ? "
                                   "ORDER BY created LIMIT 1", (target,)).fetchone()
            if row is None:
                return None
            task = self.get(row["id"])
            return self.update(task["id"], state="sent", started=time.time(),
                               attempts=task["attempts"] + 1)

    def requeue(self, task_id):
        return self.update(task_id, state="queued")

    def cancel(self, task_id):
        """Cancel a task that has not been sent. Return the task, or raise if it cannot be."""
        with self._lock:
            task = self.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task["state"] != "queued":
                raise ValueError(f"task {task_id} is {task['state']}; only queued tasks can be cancelled")
            return self.update(task_id, state="cancelled", finished=time.time(), code=None)

    def queue_position(self, task_id):
        with self._lock:
            task = self.get(task_id)
            if not task or task["state"] != "queued":
                return None
            return self._db.execute("SELECT COUNT(*) FROM tasks WHERE state = 'queued' AND target = ? "
                                    "AND created < ?", (task["target"], task["created"])).fetchone()[0]

    def pending(self, target=None):
        with self._lock:
            query = "SELECT * FROM tasks WHERE state IN ('queued', 'sent', 'unknown')"
            args = ()
            if target:
                query += " AND target = ?"
                args = (target,)
            return [self._row(r) for r in self._db.execute(query + " ORDER BY created", args)]

    def recent(self, limit=20):
        with self._lock:
            return [self._row(r) for r in self._db.execute(
                "SELECT * FROM tasks ORDER BY created DESC LIMIT ?", (int(limit),))]

    def history(self, kind, target, limit=20):
        """Median elapsed seconds and peak memory of recent successful runs of `kind`."""
        with self._lock:
            rows = self._db.execute(
                "SELECT metrics FROM tasks WHERE kind = ? AND target = ? AND state = 'done' AND status = 0 "
                "AND metrics IS NOT NULL ORDER BY finished DESC LIMIT ?", (kind, target, int(limit))).fetchall()
        metrics = [json.loads(r["metrics"]) for r in rows]
        elapsed = [m["elapsed_s"] for m in metrics if isinstance(m.get("elapsed_s"), (int, float))]
        peak = [m["peak_bytes"] for m in metrics if isinstance(m.get("peak_bytes"), (int, float))]
        return {"runs": len(elapsed),
                "median_elapsed_s": statistics.median(elapsed) if elapsed else None,
                "median_peak_bytes": statistics.median(peak) if peak else None}

    def purge(self, days=7):
        """Delete finished tasks older than `days`. Return how many were removed."""
        cutoff = time.time() - days * 86400
        with self._lock:
            cur = self._db.execute(
                f"DELETE FROM tasks WHERE state IN ({','.join('?' * len(FINAL))}) AND created < ?",
                (*FINAL, cutoff))
            return cur.rowcount
