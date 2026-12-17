"""Build a-Shell Relay commands. Standard library only, no Windows dependencies.

`python_command` runs source as-is. `journaled_command` also records the task's
state and output in a small JSON file on the iPad, so a client that loses the
connection can later read the result with `result_command` instead of running
the task a second time.

The journal runner gives task code a few helpers:
  TASK_ID, WORKSPACE                      task id and the transfer workspace path
  progress(fraction, message="")          record progress in the journal
  checkpoint_save(name, obj)              store a JSON-serializable checkpoint
  checkpoint_load(name, default=None)     read it back, also from a later task
  stage(name)                             mark a named step in the journal
On a-Shell, decoding JSON (json.load, checkpoint_load) before importing SciPy makes that
import fail, so do imports first. The runner itself decodes no JSON before task code.
Output stored in the journal is redacted: the Relay token from .relay.json,
PEM private key blocks and terminal colour codes are removed before writing.
"""
import base64
import re
import uuid

MAX_SOURCE = 32768
OUTPUT_LIMIT = 32000
JOB_DIR = "~/Documents/.ipad-relay-jobs"
WORK_DIR = "~/Documents/.ipad-relay-work"
RELAY_CONFIG = "~/Documents/.relay.json"
KEEP_DAYS = 7
JOURNAL_VERSION = 2
_TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CHECKPOINT = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _source(code: str) -> bytes:
    if not isinstance(code, str):
        raise ValueError("Python source must be a string")
    src = code.encode("utf-8")
    if not src.strip() or len(src) > MAX_SOURCE:
        raise ValueError(f"Expected 1 to {MAX_SOURCE} bytes of Python source")
    return src


def _wrap(script: str) -> str:
    """Return a shell command that runs `script` with python3 -c."""
    payload = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return f"""python3 -c "import base64;exec(compile(base64.b64decode('{payload}'),'<ipad-relay>','exec'))" """.strip()


def check_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise ValueError("task_id must be 1 to 64 letters, digits, '-' or '_'")
    return task_id


def check_checkpoint_name(name: str) -> str:
    if not isinstance(name, str) or not _CHECKPOINT.fullmatch(name) or name.startswith("."):
        raise ValueError("checkpoint names are 1 to 64 letters, digits, '.', '-' or '_'")
    return name


def new_task_id() -> str:
    return uuid.uuid4().hex[:12]


def python_command(code: str) -> str:
    """Run trusted source with no journal."""
    src = _source(code)
    payload = base64.b64encode(src).decode("ascii")
    return f"""python3 -c "import base64;exec(compile(base64.b64decode('{payload}'),'<ipad>','exec'))" """.strip()


# Shared by the runner and the result reader: secret loading and redaction.
_REDACT = r'''
import json, os, re

_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _strings(text):
    """Yield (literal, index after it) for each JSON string literal, without decoding JSON.
    On a-Shell, decoding any JSON before a SciPy import breaks that import, so the runner
    must not call json.load before task code runs."""
    i, n = 0, len(text)
    while i < n:
        if text[i] == '"':
            j, buf = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j:j + 2])
                    j += 2
                else:
                    buf.append(text[j])
                    j += 1
            yield "".join(buf), j + 1
            i = j + 1
        else:
            i += 1


def _load_secrets():
    found = set()
    try:
        with open(os.path.expanduser(RELAY_CONFIG), encoding="utf-8") as fh:
            text = fh.read()
    except Exception:
        return found
    key = None
    for literal, end in _strings(text):
        rest = text[end:].lstrip()
        if rest.startswith(":"):
            key = literal.lower()
            continue
        if key and ("token" in key or "secret" in key or "password" in key) and len(literal) >= 8:
            found.add(literal)
            if "\\" in literal:
                found.add(literal.replace("\\/", "/"))
    return found


_SECRETS = _load_secrets()


def redact(text):
    text = _ANSI.sub("", text)
    text = _PEM.sub("[redacted private key]", text)
    for secret in _SECRETS:
        text = text.replace(secret, "[redacted]")
    return text
'''

_RUNNER = r'''
import base64, sys, time, traceback

os.environ["NO_COLOR"] = "1"  # plain tracebacks from this runner
directory = os.path.expanduser(JOB_DIR)
path = os.path.join(directory, TID + ".json")
os.makedirs(directory, exist_ok=True)
if os.path.exists(path):
    sys.exit("Task id " + TID + " was already used. Read it with ipad_result or pick a new id.")
now = time.time()
for name in os.listdir(directory):
    old = os.path.join(directory, name)
    try:
        if name.endswith(".json") and now - os.path.getmtime(old) > KEEP_DAYS * 86400:
            os.remove(old)
    except OSError:
        pass


_current = {}


def save(**record):
    """Write the journal atomically. Each write also refreshes the heartbeat."""
    _current.clear()
    _current.update(record)
    _current.update(task_id=TID, request_id=RID, version=VERSION, pid=os.getpid(), heartbeat=time.time())
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(_current, fh)
    os.replace(tmp, path)


class Tee:
    """Pass writes through and keep the first LIMIT characters for the journal."""

    def __init__(self, stream):
        self.stream, self.parts, self.size, self.cut = stream, [], 0, False

    def write(self, text):
        self.stream.write(text)
        room = LIMIT - self.size
        if room > 0:
            self.parts.append(text[:room])
            self.size += min(room, len(text))
        if len(text) > max(room, 0):
            self.cut = True
        return len(text)

    def flush(self):
        self.stream.flush()

    def text(self):
        return redact("".join(self.parts)) + ("\n[truncated in journal]" if self.cut else "")

    def __getattr__(self, name):
        return getattr(self.stream, name)


started = time.time()
state = {"progress": None, "progress_message": "", "stage": "starting", "last": 0.0}


def _running():
    save(state="running", started=started, stage=state["stage"], progress=state["progress"],
         progress_message=state["progress_message"])


def progress(fraction, message=""):
    """Record progress (0 to 1). Saved at most twice a second."""
    state["progress"] = max(0.0, min(1.0, float(fraction)))
    state["progress_message"] = redact(str(message))[:200]
    if time.time() - state["last"] >= 0.5 or state["progress"] >= 1.0:
        state["last"] = time.time()
        _running()


def stage(name):
    """Mark the start of a named step, such as 'import', 'load' or 'compute'. Always saved."""
    state["stage"] = redact(str(name))[:64]
    state["last"] = time.time()
    _running()


def _checkpoint_path(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or name.startswith("."):
        raise ValueError("checkpoint names are 1 to 64 letters, digits, '.', '-' or '_'")
    return os.path.join(directory, "ckpt-" + name + ".json")


def checkpoint_save(name, obj):
    """Store a JSON-serializable checkpoint that a later task can load."""
    target = _checkpoint_path(name)
    with open(target + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(target + ".tmp", target)


def checkpoint_load(name, default=None):
    try:
        with open(_checkpoint_path(name), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


workspace = os.path.expanduser(WORK_DIR)
# No heartbeat thread: in a-Shell, any live Python thread makes a later NumPy import fail
# (verified on iPadOS with NumPy 2.3.1). Heartbeats are written by stage() and progress().
_running()
state["stage"] = "running"
out, err = Tee(sys.stdout), Tee(sys.stderr)
sys.stdout, sys.stderr = out, err
status = 0
cpu0 = time.thread_time()


def _preimport(src):
    """Import the task's top-level modules before tracemalloc starts. In a-Shell, importing
    SciPy while tracemalloc is tracing fails (verified on iPadOS); the peak then covers the
    task's work, not module loading. A failing import is left for the task to raise."""
    import ast
    import importlib
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return 0
    names = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names += [node.module] + [node.module + "." + a.name for a in node.names if a.name != "*"]
    done = 0
    for name in names:
        try:
            importlib.import_module(name)
            done += 1
        except Exception:
            pass
    return done


if MEASURE:
    _preimported = _preimport(base64.b64decode(SRC).decode("utf-8"))
    import tracemalloc
    tracemalloc.start()
try:
    exec(compile(base64.b64decode(SRC), "<ipad>", "exec"),
         {"__name__": "__main__", "TASK_ID": TID, "WORKSPACE": workspace, "progress": progress,
          "stage": stage, "checkpoint_save": checkpoint_save, "checkpoint_load": checkpoint_load})
except SystemExit as exc:
    if exc.code is None:
        status = 0
    elif isinstance(exc.code, int):
        status = exc.code
    else:
        print(exc.code, file=sys.stderr)
        status = 1
except BaseException:
    kind, error, tb = sys.exc_info()
    traceback.print_exception(kind, error, tb.tb_next)  # hide this wrapper's own frame
    status = 1
finally:
    sys.stdout.flush()
    sys.stderr.flush()
    sys.stdout, sys.stderr = out.stream, err.stream
metrics = {"cpu_thread_s": time.thread_time() - cpu0}
if MEASURE:
    metrics["tracemalloc_peak_bytes"] = tracemalloc.get_traced_memory()[1]
    metrics["tracemalloc_scope"] = "after top-level imports"
    tracemalloc.stop()
finished = time.time()
metrics["elapsed_s"] = finished - started
save(state="done", status=status, started=started, finished=finished, stdout=out.text(),
     stderr=err.text(), stage=state["stage"], progress=state["progress"],
     progress_message=state["progress_message"], metrics=metrics)
sys.exit(status)
'''


def _header(**values) -> str:
    return "".join(f"{key} = {value!r}\n" for key, value in values.items())


def journaled_command(code: str, task_id: str, *, measure_memory: bool = False, request_id=None) -> str:
    """Run trusted source and record its state in JOB_DIR/<task_id>.json on the iPad.
    request_id identifies this delivery attempt; it is stored in the journal."""
    payload = base64.b64encode(_source(code)).decode("ascii")
    rid = check_task_id(request_id) if request_id else new_task_id()
    header = _header(TID=check_task_id(task_id), RID=rid, JOB_DIR=JOB_DIR, WORK_DIR=WORK_DIR,
                     RELAY_CONFIG=RELAY_CONFIG, LIMIT=OUTPUT_LIMIT, KEEP_DAYS=KEEP_DAYS,
                     VERSION=JOURNAL_VERSION, MEASURE=bool(measure_memory), SRC=payload)
    return _wrap(header + _REDACT + _RUNNER)


def outcome_of(record: dict) -> str:
    """Map a journal record to completed, failed, running, interrupted or missing."""
    state = record.get("state")
    if state == "done":
        return "completed" if record.get("status") == 0 else "failed"
    if state in ("running", "interrupted", "missing"):
        return state
    return "unknown"


_RESULT = r'''
import time
path = os.path.join(os.path.expanduser(JOB_DIR), TID + ".json")
try:
    with open(path, encoding="utf-8") as fh:
        record = json.load(fh)
except FileNotFoundError:
    record = {"task_id": TID, "state": "missing"}
if record.get("state") == "running":
    # Relay runs one command at a time, so a task this reader can see as running is not
    # making progress. A different process id proves a-Shell restarted since it began.
    same = record.get("pid") == os.getpid()
    record["same_app_process"] = same
    record["state"] = "interrupted" if not same else "running"
    if "heartbeat" in record:
        record["seconds_since_heartbeat"] = time.time() - record["heartbeat"]
for field in ("stdout", "stderr"):
    if field in record:
        record[field] = redact(record[field])
record["now"] = time.time()
print(json.dumps(record))
'''


def result_command(task_id: str) -> str:
    """Print the journal record for task_id as one JSON line."""
    header = _header(TID=check_task_id(task_id), JOB_DIR=JOB_DIR, RELAY_CONFIG=RELAY_CONFIG)
    return _wrap(header + _REDACT + _RESULT)
