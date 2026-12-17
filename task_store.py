"""Persistent task queue and history on the PC, in one SQLite file. Standard library only.

States
  queued       waiting for a dispatcher (only dispatch="queue" tasks are ever queued)
  sent         claimed by one owner and being run; the owner holds a renewable lease
  done         finished; status is the Python exit status
  failed       finished with an error reported by the runner
  interrupted  stopped without finishing (journal says so, or its owner died mid-run)
  unknown      sent, but the outcome could not be read; reconciled later, never re-run
  unavailable  never delivered (iPad unreachable); safe to send again, never auto-claimed
  superseded   replaced by another task that produced the result (superseded_by)
  cancelled    cancelled before it was sent

Dispatch
  queue   submitted with ipad_submit; dispatchers claim it
  inline  run by the code that created it (jobs, compute_*); dispatchers never claim it

Ownership
  Every server process has an owner id. Claiming is one database transaction
  (BEGIN IMMEDIATE + conditional UPDATE), so two processes can never claim the same task.
  An owner renews the leases of its running tasks from a heartbeat thread. Only tasks whose
  lease has expired are treated as orphans; a task of another live server is never touched.
  Every transition is checked against the expected state and owner and is logged in
  task_events in the same transaction, so the history is complete even after a crash.
"""
from contextlib import contextmanager
import hashlib
import json
import os
import secrets
import sqlite3
import statistics
import threading
import time
from pathlib import Path

from ipad_commands import check_task_id, new_task_id
import relay_config

STATES = ("queued", "sent", "done", "failed", "interrupted", "unknown", "unavailable", "superseded",
          "cancelled")
FINAL = ("done", "failed", "interrupted", "superseded", "cancelled")
TARGETS = ("ipad", "local")
DISPATCH = ("queue", "inline")
SCHEMA_VERSION = 3
LEASE_S = 60.0
LEGACY_GRACE_S = 3600.0  # a v2.0 row has no owner: only treat it as orphaned after an hour

_SCHEMA_V1 = """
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
CREATE INDEX IF NOT EXISTS tasks_kind ON tasks(kind, target, state)
"""

_ADD_COLUMNS = (("dispatch", "TEXT NOT NULL DEFAULT 'queue'"), ("owner", "TEXT"), ("lease_until", "REAL"),
                ("superseded_by", "TEXT"))
_ADD_COLUMNS_V3 = (("peak_mib", "REAL"), ("optional", "INTEGER NOT NULL DEFAULT 0"))

_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS task_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    at REAL NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    owner TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS task_events_task ON task_events(task_id, seq);
CREATE TABLE IF NOT EXISTS owners (
    id TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    started REAL NOT NULL,
    heartbeat REAL NOT NULL
)
"""


class OwnershipError(RuntimeError):
    """A transition was refused: the task is not in the expected state or held by this owner."""


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def new_owner_id():
    return f"srv-{os.getpid()}-{secrets.token_hex(4)}"


def _statements(script):
    return [s.strip() for s in script.split(";") if s.strip()]


class TaskStore:
    def __init__(self, path=None, *, owner=None, lease_s=LEASE_S, heartbeat=True):
        self.path = Path(path) if path else relay_config.home() / "tasks.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.owner = owner or new_owner_id()
        self.lease_s = float(lease_s)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._migrate()
        now = time.time()
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO owners (id, pid, started, heartbeat) VALUES (?, ?, ?, ?)",
                       (self.owner, os.getpid(), now, now))
        self._want_heartbeat = heartbeat
        self._beat = None
        self._stop = threading.Event()

    # ------------------------------------------------------------ setup
    def _migrate(self):
        """Create or upgrade the schema. An older database is copied to <name>.bak-v<old>
        first (bak-v1 for a version 2.0 file). The upgrade only adds columns and tables, so a 2.0 server can
        still read the file (see docs/TROUBLESHOOTING for rolling back)."""
        with self._lock:
            if self._db.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
                return
            has_tasks = self._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
            current = self._db.execute("PRAGMA user_version").fetchone()[0]
            backup = self.path.with_name(self.path.name + f".bak-v{max(1, current)}")
            if has_tasks and not backup.exists():
                dest = sqlite3.connect(str(backup))
                try:
                    self._db.backup(dest)
                finally:
                    dest.close()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                version = self._db.execute("PRAGMA user_version").fetchone()[0]  # another process may have won
                if version < 2:
                    for stmt in _statements(_SCHEMA_V1):
                        self._db.execute(stmt)
                    cols = {r["name"] for r in self._db.execute("PRAGMA table_info(tasks)")}
                    for name, decl in _ADD_COLUMNS:
                        if name not in cols:
                            self._db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")
                    for stmt in _statements(_SCHEMA_V2):
                        self._db.execute(stmt)
                    # A 2.0 server recorded its direct runs as already sent (attempts 0): mark them inline.
                    self._db.execute("UPDATE tasks SET dispatch = 'inline' WHERE state != 'queued' AND attempts = 0")
                if version < 3:
                    cols = {r["name"] for r in self._db.execute("PRAGMA table_info(tasks)")}
                    for name, decl in _ADD_COLUMNS_V3:
                        if name not in cols:
                            self._db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")
                if version < SCHEMA_VERSION:
                    self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def start_heartbeat(self):
        """Renew this owner's leases every lease_s / 4 seconds from a daemon thread."""
        with self._lock:
            if self._beat is not None or self._stop.is_set():
                return
            self._beat = threading.Thread(target=self._heartbeat_loop, daemon=True, name="task-lease")
            self._beat.start()

    def _heartbeat_loop(self):
        while not self._stop.wait(self.lease_s / 4):
            try:
                self.renew()
            except sqlite3.Error:
                relay_config.logger().warning("lease renewal failed", exc_info=True)

    def renew(self):
        """Extend the leases of every task this owner holds. Return how many."""
        now = time.time()
        with self._tx() as db:
            db.execute("UPDATE owners SET heartbeat = ? WHERE id = ?", (now, self.owner))
            cur = db.execute("UPDATE tasks SET lease_until = ? WHERE owner = ? AND state = 'sent'",
                             (now + self.lease_s, self.owner))
            return cur.rowcount

    def close(self):
        self._stop.set()
        if self._beat is not None:
            self._beat.join(timeout=5)
        with self._lock:
            try:
                self._db.execute("DELETE FROM owners WHERE id = ?", (self.owner,))
            except sqlite3.Error:
                pass
            self._db.close()

    @contextmanager
    def _tx(self):
        """One write transaction. BEGIN IMMEDIATE takes SQLite's write lock up front, so a
        read-then-write inside it is atomic across threads and processes."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    @staticmethod
    def _row(row):
        if row is None:
            return None
        task = dict(row)
        task["meta"] = json.loads(task["meta"] or "{}")
        task["metrics"] = json.loads(task["metrics"]) if task["metrics"] else None
        return task

    def _event(self, db, task_id, from_state, to_state, note=None):
        db.execute("INSERT INTO task_events (task_id, at, from_state, to_state, owner, note) "
                   "VALUES (?, ?, ?, ?, ?, ?)", (task_id, time.time(), from_state, to_state, self.owner,
                                                 (note or "")[:500] or None))

    def _get(self, db, task_id):
        return self._row(db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    @staticmethod
    def _encode(fields):
        for key in ("metrics", "meta"):
            if key in fields and not isinstance(fields[key], (str, type(None))):
                fields[key] = json.dumps(fields[key])
        return fields

    def _held(self):
        if self._want_heartbeat:
            self.start_heartbeat()

    # ------------------------------------------------------------ create and read
    def submit(self, code: str, *, target: str = "ipad", kind: str = "adhoc", task_id=None,
               idempotency_key=None, measure=False, meta=None, state="queued", peak_mib=None, optional=False):
        """Create a task. Return (task, created).

        state="queued": a dispatch="queue" task for the dispatchers.
        state="sent":   a dispatch="inline" task, already held by this owner, that the caller
                        runs itself. Dispatchers never claim inline tasks.
        A known idempotency key returns the existing task unchanged; reusing a key for
        different code or another target is an error."""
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
        tid = check_task_id(task_id) if task_id else new_task_id()
        dispatch = "queue" if state == "queued" else "inline"
        owned = state == "sent"
        with self._tx() as db:
            if idempotency_key:
                existing = self._row(db.execute("SELECT * FROM tasks WHERE idempotency_key = ?",
                                                (idempotency_key,)).fetchone())
                if existing:
                    if existing["code_sha256"] != digest or existing["target"] != target:
                        raise ValueError("idempotency_key was already used for a different task")
                    return existing, False
            if db.execute("SELECT 1 FROM tasks WHERE id = ?", (tid,)).fetchone():
                raise ValueError(f"task id {tid} already exists")
            now = time.time()
            db.execute(
                "INSERT INTO tasks (id, idempotency_key, kind, target, state, code, code_sha256, measure, meta,"
                " created, started, attempts, dispatch, owner, lease_until, peak_mib, optional)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, idempotency_key, kind, target, state, code, digest, int(bool(measure)), json.dumps(meta or {}),
                 now, now if owned else None, 1 if owned else 0, dispatch,
                 self.owner if owned else None, now + self.lease_s if owned else None,
                 None if peak_mib is None else float(peak_mib), int(bool(optional))))
            self._event(db, tid, None, state, f"created ({dispatch})")
            task = self._get(db, tid)
        if owned:
            self._held()
        return task, True

    def record(self, code, *, target, kind, task_id, measure=False, state, **fields):
        """Store a finished inline task in one step (a run this server did directly).
        Return (task, created); an existing id keeps its first record."""
        if state not in STATES or state in ("queued", "sent"):
            raise ValueError(f"record needs a finished state, not {state}")
        fields = self._encode(dict(fields))
        tid = check_task_id(task_id)
        with self._tx() as db:
            if db.execute("SELECT 1 FROM tasks WHERE id = ?", (tid,)).fetchone():
                return self._get(db, tid), False
            now = time.time()
            db.execute(
                "INSERT INTO tasks (id, kind, target, state, code, code_sha256, measure, created, started, finished,"
                " attempts, dispatch, status, stdout, stderr, metrics, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'inline', ?, ?, ?, ?, ?)",
                (tid, kind, target, state, code, sha256(code), int(bool(measure)), now, now,
                 None if state == "unavailable" else now, fields.get("status"), fields.get("stdout"),
                 fields.get("stderr"), fields.get("metrics"), fields.get("error")))
            self._event(db, tid, None, state, "recorded after a direct run")
            return self._get(db, tid), True

    def get(self, task_id):
        with self._lock:
            return self._get(self._db, task_id)

    def by_key(self, key):
        with self._lock:
            return self._row(self._db.execute("SELECT * FROM tasks WHERE idempotency_key = ?",
                                              (key,)).fetchone())

    def events(self, task_id):
        """The full transition history of a task, oldest first."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT at, from_state, to_state, owner, note FROM task_events WHERE task_id = ? ORDER BY seq",
                (task_id,))]

    # ------------------------------------------------------------ transitions
    def claim_next(self, target="ipad", max_peak_mib=None, include_optional=True):
        """Atomically claim the oldest queued task for target and return it, or None.
        The SELECT and the conditional UPDATE run in one BEGIN IMMEDIATE transaction.
        max_peak_mib skips tasks declared heavier (tasks without an estimate are taken);
        include_optional=False skips tasks submitted as optional."""
        now = time.time()
        where, args = "", [target]
        if max_peak_mib is not None:
            where += " AND (peak_mib IS NULL OR peak_mib <= ?)"
            args.append(float(max_peak_mib))
        if not include_optional:
            where += " AND optional = 0"
        with self._tx() as db:
            row = db.execute("SELECT id FROM tasks WHERE state = 'queued' AND target = ? AND dispatch = 'queue'"
                             + where + " ORDER BY created, rowid LIMIT 1", args).fetchone()
            if row is None:
                return None
            cur = db.execute("UPDATE tasks SET state = 'sent', owner = ?, lease_until = ?, started = ?, "
                             "attempts = attempts + 1, error = NULL WHERE id = ? AND state = 'queued'",
                             (self.owner, now + self.lease_s, now, row["id"]))
            if cur.rowcount != 1:  # cannot happen under the write lock; checked anyway
                return None
            self._event(db, row["id"], "queued", "sent", "claimed")
            task = self._get(db, row["id"])
        self._held()
        return task

    def acquire(self, task_id, from_states, note="acquired", count_attempt=True):
        """Atomically move a task in one of from_states to sent, held by this owner.
        Return the task, or None if it is not in such a state (for example someone else has it).
        count_attempt=False for holding a task only to reconcile it, not to send it."""
        from_states = tuple(from_states)
        if "sent" in from_states:
            raise ValueError("use take_over for a sent task")
        now = time.time()
        with self._tx() as db:
            before = self._get(db, task_id)
            if before is None or before["state"] not in from_states:
                return None
            db.execute("UPDATE tasks SET state = 'sent', owner = ?, lease_until = ?, started = ?, "
                       "attempts = attempts + ?, finished = NULL WHERE id = ? AND state = ?",
                       (self.owner, now + self.lease_s, now, 1 if count_attempt else 0, task_id, before["state"]))
            self._event(db, task_id, before["state"], "sent", note)
            task = self._get(db, task_id)
        self._held()
        return task

    def finish(self, task_id, state, note=None, **fields):
        """Record the outcome of a task this owner holds and release it. Raises
        OwnershipError if the task is not sent or is held by another owner (for example
        after its lease expired and another server took it over)."""
        if state not in STATES or state == "sent":
            raise ValueError(f"cannot finish a task as {state}")
        allowed = {"status", "stdout", "stderr", "metrics", "error"}
        if set(fields) - allowed:
            raise ValueError(f"cannot set {sorted(set(fields) - allowed)}")
        fields = self._encode(dict(fields))
        values = dict(fields, state=state, owner=None, lease_until=None,
                      finished=None if state in ("queued", "unavailable") else time.time())
        names = ", ".join(f"{k} = ?" for k in values)
        with self._tx() as db:
            current = self._get(db, task_id)
            if state == "queued" and current and current["dispatch"] != "queue":
                raise ValueError("only dispatch=queue tasks can be queued again")
            cur = db.execute(f"UPDATE tasks SET {names} WHERE id = ? AND state = 'sent' AND owner = ?",
                             (*values.values(), task_id, self.owner))
            if cur.rowcount != 1:
                holder = f" held by {current['owner']}" if current and current["owner"] else ""
                raise OwnershipError(f"task {task_id} is {current['state'] if current else 'missing'}{holder}; "
                                     f"this owner cannot record '{state}'")
            self._event(db, task_id, "sent", state, note or fields.get("error"))
            return self._get(db, task_id)

    def supersede(self, task_id, by, note=None):
        """Mark a task whose result is no longer needed because task `by` produced it.
        Only a task that is not running and not done can be superseded. Return it or None."""
        with self._tx() as db:
            before = self._get(db, task_id)
            if before is None or before["state"] not in ("queued", "unavailable", "unknown", "interrupted"):
                return None
            db.execute("UPDATE tasks SET state = 'superseded', superseded_by = ?, owner = NULL, lease_until = NULL,"
                       " finished = ? WHERE id = ? AND state = ?", (by, time.time(), task_id, before["state"]))
            self._event(db, task_id, before["state"], "superseded",
                        note or f"result produced by {by}; was {before['state']}")
            return self._get(db, task_id)

    def cancel(self, task_id):
        """Cancel a task that was never delivered (queued or unavailable). Return the task,
        or raise if it cannot be."""
        with self._tx() as db:
            before = self._get(db, task_id)
            if before is None:
                raise KeyError(task_id)
            if before["state"] not in ("queued", "unavailable"):
                raise ValueError(f"task {task_id} is {before['state']}; only queued or undelivered tasks "
                                 "can be cancelled")
            db.execute("UPDATE tasks SET state = 'cancelled', finished = ?, code = NULL WHERE id = ? AND state = ?",
                       (time.time(), task_id, before["state"]))
            self._event(db, task_id, before["state"], "cancelled", "cancelled by request")
            return self._get(db, task_id)

    def orphans(self, now=None):
        """Sent tasks whose owner stopped renewing its lease, and legacy rows with no owner
        that started over an hour ago. Tasks of live owners are never returned."""
        now = time.time() if now is None else now
        with self._lock:
            return [self._row(r) for r in self._db.execute(
                "SELECT * FROM tasks WHERE state = 'sent' AND ((owner IS NOT NULL AND lease_until < ?) OR "
                "(owner IS NULL AND COALESCE(started, created) < ?)) ORDER BY created",
                (now, now - LEGACY_GRACE_S))]

    def note(self, task_id, text):
        """Add a history entry without changing the task (for example a late outcome)."""
        with self._tx() as db:
            task = self._get(db, task_id)
            if task:
                self._event(db, task_id, task["state"], task["state"], text)

    def take_over(self, task_id, note="lease expired; taken over for recovery"):
        """Atomically take an orphaned sent task. Return it, or None if its owner is still
        alive (lease renewed) or another server took it first."""
        now = time.time()
        with self._tx() as db:
            before = self._get(db, task_id)
            if before is None or before["state"] != "sent" or before["owner"] == self.owner:
                return None
            if before["owner"] is not None:
                expired = (before["lease_until"] or 0) < now
            else:
                expired = (before["started"] or before["created"]) < now - LEGACY_GRACE_S
            if not expired:
                return None
            cur = db.execute("UPDATE tasks SET owner = ?, lease_until = ? WHERE id = ? AND state = 'sent' "
                             "AND owner IS ?", (self.owner, now + self.lease_s, task_id, before["owner"]))
            if cur.rowcount != 1:
                return None
            self._event(db, task_id, "sent", "sent", f"{note} (was {before['owner'] or 'no owner'})")
            task = self._get(db, task_id)
        self._held()
        return task

    def update(self, task_id, **fields):
        """Administrative update without ownership checks; logged. Prefer the transitions."""
        allowed = {"state", "started", "finished", "attempts", "status", "stdout", "stderr",
                   "metrics", "error", "code", "meta"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"cannot update {sorted(set(fields) - allowed)}")
        if "state" in fields and fields["state"] not in STATES:
            raise ValueError(f"unknown state {fields['state']}")
        fields = self._encode(dict(fields))
        names = ", ".join(f"{k} = ?" for k in fields)
        with self._tx() as db:
            before = self._get(db, task_id)
            db.execute(f"UPDATE tasks SET {names} WHERE id = ?", (*fields.values(), task_id))
            if before and "state" in fields:
                self._event(db, task_id, before["state"], fields["state"], "administrative update")
            return self._get(db, task_id)

    # ------------------------------------------------------------ queries
    def queue_position(self, task_id):
        with self._lock:
            task = self.get(task_id)
            if not task or task["state"] != "queued":
                return None
            return self._db.execute("SELECT COUNT(*) FROM tasks WHERE state = 'queued' AND target = ? "
                                    "AND dispatch = 'queue' AND created < ?",
                                    (task["target"], task["created"])).fetchone()[0]

    def pending(self, target=None):
        with self._lock:
            query = "SELECT * FROM tasks WHERE state IN ('queued', 'sent', 'unknown', 'unavailable')"
            args = ()
            if target:
                query += " AND target = ?"
                args = (target,)
            return [self._row(r) for r in self._db.execute(query + " ORDER BY created", args)]

    def recent(self, limit=20):
        with self._lock:
            return [self._row(r) for r in self._db.execute(
                "SELECT * FROM tasks ORDER BY created DESC LIMIT ?", (int(limit),))]

    def live_owners(self):
        """Server processes that renewed their heartbeat within one lease period."""
        cutoff = time.time() - self.lease_s
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM owners WHERE heartbeat >= ?", (cutoff,))]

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

    def integrity(self):
        """PRAGMA integrity_check plus the invariant that each task's state equals the
        to_state of its last event. Return a list of problems (empty when consistent)."""
        with self._lock:
            problems = [r[0] for r in self._db.execute("PRAGMA integrity_check") if r[0] != "ok"]
            for row in self._db.execute(
                    "SELECT t.id, t.state, (SELECT to_state FROM task_events e WHERE e.task_id = t.id "
                    "ORDER BY seq DESC LIMIT 1) AS last FROM tasks t"):
                if row["last"] is not None and row["last"] != row["state"]:
                    problems.append(f"{row['id']}: state {row['state']} but last event {row['last']}")
            return problems

    def purge(self, days=7):
        """Delete finished tasks (and their events) older than `days`. Return how many."""
        cutoff = time.time() - days * 86400
        marks = ",".join("?" * len(FINAL))
        with self._tx() as db:
            db.execute(f"DELETE FROM task_events WHERE task_id IN (SELECT id FROM tasks WHERE state IN ({marks}) "
                       "AND created < ?)", (*FINAL, cutoff))
            cur = db.execute(f"DELETE FROM tasks WHERE state IN ({marks}) AND created < ?", (*FINAL, cutoff))
            db.execute("DELETE FROM owners WHERE heartbeat < ?", (cutoff,))
            return cur.rowcount
