"""Persistent queue: idempotency, ordering, cancellation, history and purge."""
from pathlib import Path
import tempfile
import time
import unittest

import helpers  # noqa: F401  (sets up the import path)
from task_store import TaskStore


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TaskStore(Path(self.tmp.name) / "t.sqlite3")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_idempotent_submission(self):
        a, created = self.store.submit("print(1)", idempotency_key="k1", kind="demo")
        b, again = self.store.submit("print(1)", idempotency_key="k1", kind="demo")
        self.assertTrue(created)
        self.assertFalse(again)
        self.assertEqual(a["id"], b["id"])
        with self.assertRaises(ValueError):
            self.store.submit("print(2)", idempotency_key="k1")

    def test_fifo_claim_and_position(self):
        first, _ = self.store.submit("print(1)")
        time.sleep(0.01)
        second, _ = self.store.submit("print(2)")
        self.assertEqual(self.store.queue_position(second["id"]), 1)
        claimed = self.store.claim_next("ipad")
        self.assertEqual((claimed["id"], claimed["state"], claimed["attempts"]), (first["id"], "sent", 1))
        self.assertIsNone(self.store.claim_next("local"))

    def test_cancel_only_queued(self):
        task, _ = self.store.submit("print(1)")
        self.assertEqual(self.store.cancel(task["id"])["state"], "cancelled")
        other, _ = self.store.submit("print(2)")
        self.store.claim_next()
        with self.assertRaises(ValueError):
            self.store.cancel(other["id"])

    def test_history_and_purge(self):
        for elapsed in (1.0, 3.0, 2.0):
            task, _ = self.store.submit("print(1)", kind="mc")
            self.store.update(task["id"], state="done", status=0, finished=time.time(),
                              metrics={"elapsed_s": elapsed, "peak_bytes": 10})
        h = self.store.history("mc", "ipad")
        self.assertEqual((h["runs"], h["median_elapsed_s"], h["median_peak_bytes"]), (3, 2.0, 10))
        self.assertEqual(self.store.purge(days=-1), 3)

    def test_validation(self):
        with self.assertRaises(ValueError):
            self.store.submit("print(1)", target="cloud")
        with self.assertRaises(ValueError):
            self.store.update("x", state="weird")


if __name__ == "__main__":
    unittest.main()
