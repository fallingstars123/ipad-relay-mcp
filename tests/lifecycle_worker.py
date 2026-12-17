"""Worker process for the lifecycle tests. Each process opens its own TaskStore (its own
SQLite connection and owner id) on the shared database.

  claim  DB TARGET            claim queued tasks until none are left; print their ids as JSON
  hold   DB TARGET MODE LEASE  hold one task (MODE inline: create it; queue: claim one), print
                              its id, then keep renewing the lease until killed
  churn  DB                   create, claim and finish tasks in a loop until killed
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from task_store import TaskStore  # noqa: E402


def main():
    mode, db = sys.argv[1], sys.argv[2]
    if mode == "claim":
        store = TaskStore(db, heartbeat=False)
        print("ready", flush=True)
        sys.stdin.readline()  # start together
        got = []
        while True:
            task = store.claim_next(sys.argv[3])
            if task is None:
                break
            got.append(task["id"])
            time.sleep(0.002)  # let the other workers interleave; claims still overlap in time
        store.close()
        print(json.dumps(got), flush=True)
    elif mode == "hold":
        target, how, lease = sys.argv[3], sys.argv[4], float(sys.argv[5])
        store = TaskStore(db, lease_s=lease)
        if how == "inline":
            task, _ = store.submit("print(1)", target=target, kind="held", state="sent")
        else:
            task = store.claim_next(target)
        print(task["id"], flush=True)
        while True:
            time.sleep(0.2)
    elif mode == "churn":
        store = TaskStore(db, heartbeat=False)
        print("ready", flush=True)
        while True:
            task, _ = store.submit("print(2)", target="local", kind="churn")
            claimed = store.claim_next("local")
            if claimed:
                store.finish(claimed["id"], "done", status=0, stdout="2\n")


if __name__ == "__main__":
    main()
