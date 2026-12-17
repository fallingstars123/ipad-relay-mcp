"""Build a-Shell Relay commands. Standard library only, no Windows dependencies.

`python_command` runs source as-is. `journaled_command` also records the task's
state and output in a small JSON file on the iPad, so a client that hits a
network timeout can later read the result with `result_command` instead of
running the task a second time.
"""
import base64
import re
import uuid

MAX_SOURCE = 32768
OUTPUT_LIMIT = 32000
JOB_DIR = "~/Documents/.ipad-relay-jobs"
KEEP_DAYS = 7
_TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _source(code: str) -> bytes:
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


def new_task_id() -> str:
    return uuid.uuid4().hex[:12]


def python_command(code: str) -> str:
    """Run trusted source with no journal."""
    src = _source(code)
    payload = base64.b64encode(src).decode("ascii")
    return f"""python3 -c "import base64;exec(compile(base64.b64decode('{payload}'),'<ipad>','exec'))" """.strip()


_RUNNER = r'''
import base64, json, os, sys, time, traceback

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


def save(**record):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh)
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
        return "".join(self.parts) + ("\n[truncated in journal]" if self.cut else "")

    def __getattr__(self, name):
        return getattr(self.stream, name)


started = time.time()
save(task_id=TID, state="running", started=started)
out, err = Tee(sys.stdout), Tee(sys.stderr)
sys.stdout, sys.stderr = out, err
status = 0
try:
    exec(compile(base64.b64decode(SRC), "<ipad>", "exec"), {"__name__": "__main__"})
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
save(task_id=TID, state="done", status=status, started=started, finished=time.time(),
     stdout=out.text(), stderr=err.text())
sys.exit(status)
'''


def journaled_command(code: str, task_id: str) -> str:
    """Run trusted source and record its state in JOB_DIR/<task_id>.json on the iPad."""
    payload = base64.b64encode(_source(code)).decode("ascii")
    header = (f"TID = {check_task_id(task_id)!r}\nJOB_DIR = {JOB_DIR!r}\n"
              f"LIMIT = {OUTPUT_LIMIT}\nKEEP_DAYS = {KEEP_DAYS}\nSRC = {payload!r}\n")
    return _wrap(header + _RUNNER)


_RESULT = r'''
import json, os, time
path = os.path.join(os.path.expanduser(JOB_DIR), TID + ".json")
try:
    with open(path, encoding="utf-8") as fh:
        record = json.load(fh)
except FileNotFoundError:
    record = {"task_id": TID, "state": "missing"}
record["now"] = time.time()
print(json.dumps(record))
'''


def result_command(task_id: str) -> str:
    """Print the journal record for task_id as one JSON line."""
    header = f"TID = {check_task_id(task_id)!r}\nJOB_DIR = {JOB_DIR!r}\n"
    return _wrap(header + _RESULT)
