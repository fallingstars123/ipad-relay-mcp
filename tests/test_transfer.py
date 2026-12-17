"""File transfer: authorization, integrity, resume, limits and cleanup."""
import os
from pathlib import Path
import tempfile
import unittest

from helpers import FakeTransport
import transfer
from transfer import TransferError


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ipad = root / "ipad"
        self.project = root / "project"
        self.outside = root / "outside"
        for d in (self.ipad, self.project, self.outside):
            d.mkdir()
        self.env = {k: os.environ.get(k) for k in ("IPAD_RELAY_ALLOWED_DIRS", "IPAD_RELAY_MAX_TRANSFER_MB",
                                                    "IPAD_RELAY_IPAD_QUOTA_MB")}
        os.environ["IPAD_RELAY_ALLOWED_DIRS"] = str(self.project)
        self.t = FakeTransport(self.ipad)

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_round_trip_compressed_and_verified(self):
        data = (b"0123456789abcdef" * 40000) + os.urandom(50000)  # 690 KB, mixed
        src = self.project / "input.bin"
        src.write_bytes(data)
        up = transfer.upload(self.t, src, chunk_bytes=128 * 1024)
        self.assertTrue(up["verified"])
        self.assertEqual(up["chunks"], 6)
        self.assertLess(up["compressed_bytes"], len(data))
        stored = self.ipad / "Documents" / ".ipad-relay-work" / "input.bin"
        self.assertEqual(stored.read_bytes(), data)
        out = transfer.download(self.t, "input.bin", self.project / "back.bin", chunk_bytes=100_000)
        self.assertEqual((self.project / "back.bin").read_bytes(), data)
        self.assertEqual(out["sha256"], up["sha256"])
        listing = transfer.list_workspace(self.t)
        self.assertEqual([f["name"] for f in listing["files"]], ["input.bin"])

    def test_upload_resumes_after_interruption(self):
        data = os.urandom(300_000)
        # status call ok, chunk 0 ok, chunk 1 lost on the way: upload stops
        broken = FakeTransport(self.ipad, ["ok", "ok", "down"])
        with self.assertRaises(Exception):
            transfer.upload_bytes(broken, data, "big.bin", chunk_bytes=100_000)
        again = transfer.upload_bytes(self.t, data, "big.bin", chunk_bytes=100_000)
        self.assertEqual((again["resumed"], again["sent"]), (1, 2))
        self.assertTrue(again["verified"])

    def test_download_resumes_and_survives_changed_source(self):
        data = os.urandom(300_000)
        transfer.upload_bytes(self.t, data, "big.bin", chunk_bytes=100_000)
        dest = self.project / "big.bin"
        # info ok, chunk 0 ok, then the iPad drops away mid-download
        broken = FakeTransport(self.ipad, ["ok", "ok", "down"])
        with self.assertRaises(Exception):
            transfer.download(broken, "big.bin", dest, chunk_bytes=100_000)
        self.assertFalse(dest.exists())  # never a half-written destination
        out = transfer.download(self.t, "big.bin", dest, chunk_bytes=100_000)
        self.assertEqual(out["resumed_bytes"], 100_000)
        self.assertEqual(dest.read_bytes(), data)
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), ["big.bin"])  # partial files removed
        # Interrupt again, then change the file on the iPad: the old partial bytes must not be reused.
        dest.unlink()
        with self.assertRaises(Exception):
            transfer.download(FakeTransport(self.ipad, ["ok", "ok", "down"]), "big.bin", dest, chunk_bytes=100_000)
        changed = os.urandom(300_000)
        transfer.upload_bytes(self.t, changed, "big.bin", chunk_bytes=100_000)
        out = transfer.download(self.t, "big.bin", dest, chunk_bytes=100_000)
        self.assertEqual(out["resumed_bytes"], 0)
        self.assertEqual(dest.read_bytes(), changed)

    def test_corrupt_part_never_appears(self):
        data = os.urandom(20_000)
        transfer.upload_bytes(self.t, data, "a.bin", chunk_bytes=8192)
        # Same name, different content, then tamper with a stored part before commit
        import hashlib
        data2 = os.urandom(20_000)
        tid = hashlib.sha256(("a.bin:" + hashlib.sha256(data2).hexdigest()).encode()).hexdigest()[:20]
        parts = self.ipad / "Documents" / ".ipad-relay-work" / ".parts" / tid
        parts.mkdir(parents=True)
        import zlib
        (parts / "part-000000").write_bytes(zlib.compress(b"x" * 8192))
        # the status check sees a wrong digest for part 0 and re-sends it, so the result is right
        out = transfer.upload_bytes(self.t, data2, "a.bin", chunk_bytes=8192)
        self.assertEqual(out["resumed"], 0)
        self.assertEqual((self.ipad / "Documents" / ".ipad-relay-work" / "a.bin").read_bytes(), data2)

    def test_authorization(self):
        (self.outside / "x.txt").write_text("x")
        with self.assertRaises(TransferError):
            transfer.upload(self.t, self.outside / "x.txt")
        with self.assertRaises(TransferError):
            transfer.upload(self.t, self.project / ".." / "outside" / "x.txt")
        for name in ("client.key", "client.pem", ".env", "api_token.txt", "id_ed25519", ".relay.json"):
            (self.project / name).write_text("secret")
            with self.subTest(name=name), self.assertRaises(TransferError):
                transfer.upload(self.t, self.project / name)
        (self.project / ".ssh").mkdir()
        (self.project / ".ssh" / "notes.txt").write_text("x")
        with self.assertRaises(TransferError):
            transfer.upload(self.t, self.project / ".ssh" / "notes.txt")
        for bad in ("../x", "a/b", "", ".hidden", "x" * 200, "server.key"):
            with self.subTest(remote=bad), self.assertRaises(TransferError):
                transfer.upload_bytes(self.t, b"x", bad)
        os.environ["IPAD_RELAY_ALLOWED_DIRS"] = ""
        (self.project / "ok.txt").write_text("x")
        with self.assertRaisesRegex(TransferError, "disabled"):
            transfer.upload(self.t, self.project / "ok.txt")

    def test_limits(self):
        os.environ["IPAD_RELAY_MAX_TRANSFER_MB"] = "1"
        with self.assertRaisesRegex(TransferError, "limit"):
            transfer.upload_bytes(self.t, b"x" * (2 * 2**20), "big.bin")
        os.environ["IPAD_RELAY_MAX_TRANSFER_MB"] = "64"
        os.environ["IPAD_RELAY_IPAD_QUOTA_MB"] = "1"
        transfer.upload_bytes(self.t, os.urandom(700_000), "one.bin")
        with self.assertRaisesRegex(TransferError, "quota"):
            transfer.upload_bytes(self.t, os.urandom(700_000), "two.bin")
        with self.assertRaises(TransferError):
            transfer.upload_bytes(self.t, b"x", "c.bin", chunk_bytes=10)

    def test_download_refuses_overwrite_and_cleanup(self):
        transfer.upload_bytes(self.t, b"hello", "h.txt")
        (self.project / "h.txt").write_text("keep")
        with self.assertRaises(TransferError):
            transfer.download(self.t, "h.txt", self.project / "h.txt")
        self.assertEqual((self.project / "h.txt").read_text(), "keep")
        out = transfer.cleanup(self.t, names=["h.txt"])
        self.assertEqual(out["removed"], ["h.txt"])
        transfer.upload_bytes(self.t, b"a", "a.txt")
        self.assertEqual(transfer.cleanup(self.t)["removed"], [])  # nothing old enough
        self.assertEqual(transfer.cleanup(self.t, everything=True)["removed"], ["a.txt"])

    def test_large_chunks_skip_zlib_for_noise_and_reuse_unchanged_blocks(self):
        noise = os.urandom(600_000)
        text = b"terrain row " * 60_000
        transfer.upload_bytes(self.t, noise, "noise.bin")
        transfer.upload_bytes(self.t, text, "text.bin")
        data, info = transfer.download_bytes(self.t, "noise.bin")
        self.assertEqual(data, noise)
        self.assertEqual((info["calls"], info["codecs"]), (2, {"none": 1}))  # one info call + one read
        data, info = transfer.download_bytes(self.t, "text.bin")
        self.assertEqual(data, text)
        self.assertEqual(info["codecs"], {"zlib": 1})
        self.assertLess(info["wire_bytes"], len(text) // 10)
        # change one 256 KiB block on the iPad: only that block is fetched again
        changed = bytearray(noise)
        changed[300_000:300_010] = b"0123456789"
        transfer.upload_bytes(self.t, bytes(changed), "noise.bin")
        data, info = transfer.download_bytes(self.t, "noise.bin", base=noise)
        self.assertEqual(data, bytes(changed))
        self.assertEqual(info["fetched_bytes"], transfer.BLOCK_BYTES)
        self.assertEqual(info["reused_bytes"], len(noise) - transfer.BLOCK_BYTES)
        same, info = transfer.download_bytes(self.t, "noise.bin", base=bytes(changed))
        self.assertEqual((same, info["fetched_bytes"], info["calls"]), (bytes(changed), 0, 1))
        # a shorter or longer base still yields exactly the iPad file
        for base in (noise[:100_000], noise + b"tail"):
            out, _ = transfer.download_bytes(self.t, "noise.bin", base=base)
            self.assertEqual(out, bytes(changed))

    def test_answer_too_large_halves_the_read(self):
        class Rejected(Exception):
            status = 413

        class Capped:
            def __init__(self, inner, limit):
                self.inner, self.limit, self.rejected = inner, limit, 0

            def run(self, command, timeout=50):
                out = self.inner.run(command, timeout)
                if len(out["stdout"]) > self.limit:
                    self.rejected += 1
                    raise Rejected()
                return out

            def redact(self, text):
                return text

        data = os.urandom(900_000)
        transfer.upload_bytes(self.t, data, "big.bin")
        capped = Capped(self.t, 400_000)
        out, info = transfer.download_bytes(capped, "big.bin")
        self.assertEqual(out, data)
        self.assertGreater(capped.rejected, 0)
        self.assertLessEqual(info["chunk_bytes"], 300_000)

    def test_silent_failures_are_retried_only_for_reads(self):
        class Flaky:
            def __init__(self, inner):
                self.inner, self.n, self.failed = inner, 0, 0

            def run(self, command, timeout=50):
                self.n += 1
                if self.n % 3 == 0:  # every third Python start dies without output
                    self.failed += 1
                    return {"stdout": "", "stderr": "", "status": 1}
                return self.inner.run(command, timeout)

            def redact(self, text):
                return text

        data = os.urandom(200_000)
        transfer.upload_bytes(self.t, data, "r.bin")
        flaky = Flaky(self.t)
        out, _ = transfer.download_bytes(flaky, "r.bin", chunk_bytes=65_536)
        self.assertEqual(out, data)
        self.assertGreater(flaky.failed, 0)
        import base64
        import re

        class FailOnce(Flaky):
            """Fails the first start of the script containing `marker`, without output."""
            def __init__(self, inner, marker):
                super().__init__(inner)
                self.marker = marker

            def run(self, command, timeout=50):
                m = re.search(r"b64decode\('([^']+)'\)", command)
                if m and self.marker in base64.b64decode(m.group(1)).decode() and not self.failed:
                    self.failed += 1
                    return {"stdout": "", "stderr": "", "status": 1}
                return self.inner.run(command, timeout)
        put = FailOnce(self.t, 'p = os.path.join(d, "part-%06d" % INDEX)')
        self.assertTrue(transfer.upload_bytes(put, os.urandom(65_536), "w.bin")["verified"])  # chunk store: idempotent
        self.assertEqual(put.failed, 1)
        with self.assertRaises(TransferError):  # committing changes state: never repeated
            transfer.upload_bytes(FailOnce(self.t, "file checksum mismatch; parts kept"), os.urandom(1000), "c.bin")

    def test_numpy_round_trip(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy not installed")
        a = np.arange(12, dtype=np.float64).reshape(3, 4) / 7
        transfer.upload_bytes(self.t, transfer.array_bytes(a), "a.npy")
        data, _ = transfer.download_bytes(self.t, "a.npy")
        self.assertTrue((transfer.bytes_array(data) == a).all())


if __name__ == "__main__":
    unittest.main()
