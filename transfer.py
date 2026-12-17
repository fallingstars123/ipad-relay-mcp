"""Secure, resumable file transfer between authorized PC folders and the iPad workspace.

Safety rules:
  - Transfer is off until IPAD_RELAY_ALLOWED_DIRS lists the PC folders it may use. Paths are
    resolved (links followed) and must stay inside one of them.
  - Credential-like names are always refused: keys, certificates, tokens, .env files, SSH and
    Git folders, the Relay state folder, password stores and similar.
  - On the iPad, files live only in ~/Documents/.ipad-relay-work, addressed by a plain file
    name (no folders, no '..').
  - Size limits: IPAD_RELAY_MAX_TRANSFER_MB per file (default 64), IPAD_RELAY_IPAD_QUOTA_MB for
    the whole workspace (default 256), and the iPad must keep 200 MiB free after an upload.

Integrity: each chunk is zlib-compressed and carries a SHA-256; the iPad (or the PC, when
downloading) checks it before storing. The finished file must match the SHA-256 of the whole
original before it is moved into place, so a partial or corrupt file never appears.
Resuming: chunks already stored are skipped, so a broken transfer continues where it stopped.

Download speed (measured on the paired iPad, 2026-12-16): every Relay call costs about 110 ms
(TLS handshake about 54 ms, the Relay answers `Connection: close`, so connections cannot be
kept), and responses move at about 3.8 MB/s. Relay refused an 8 MiB answer (HTTP 413); 4 MiB
answers worked repeatedly. Downloads therefore read 3 MiB per call (4 MiB of base64) and halve
the size after a 413 or a lost answer; steps that only read, and storing one upload chunk (the
same bytes to the same part file), are run once more when the iPad's Python exits without any
output. Those have no side effects beyond their own result, so the retry is safe; committing
an upload or anything else that changes state is never retried.
They skip zlib when a sample shows the data does not compress, and can reuse an older local
copy: only blocks whose SHA-256 differs are fetched.
"""
import base64
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import time
import zlib

from ipad_commands import WORK_DIR, _wrap
import relay_config

CHUNK_BYTES = 256 * 1024          # raw bytes per chunk. The chunk is base64-encoded twice (data, then
MAX_CHUNK_BYTES = 320 * 1024      # the command), so 320 KiB of incompressible data is about 570 KB
                                  # on the wire, under the Relay body size tested to work (700 KB)
DOWNLOAD_CHUNK_BYTES = 3 * 2**20  # raw bytes per read: base64 is 4 MiB, an answer size that worked repeatedly
MIN_DOWNLOAD_CHUNK = 64 * 1024
BLOCK_BYTES = 256 * 1024          # granularity of differential downloads
IPAD_FREE_RESERVE = 200 * 2**20
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DENY_NAMES = ("*.key", "*.pem", "*.p12", "*.pfx", "*.der", "*.crt", "*.csr", "*.jks", "*.keystore",
              "id_rsa*", "id_ecdsa*", "id_ed25519*", "*.ppk", ".env", ".env.*", "*.kdbx", ".netrc",
              ".npmrc", ".pypirc", "*token*", "*secret*", "*credential*", "*password*", ".relay*",
              "*.sqlite3", "cookies*", "*.cookies", "login data*", "*.ovpn")
DENY_DIRS = (".ssh", ".git", ".gnupg", ".aws", ".azure", ".config", "aShellRelay", ".codex")


class TransferError(Exception):
    pass


def limits():
    return {"max_file_bytes": int(relay_config.number("IPAD_RELAY_MAX_TRANSFER_MB", 64, 1, 4096) * 2**20),
            "quota_bytes": int(relay_config.number("IPAD_RELAY_IPAD_QUOTA_MB", 256, 1, 65536) * 2**20)}


def check_remote_name(name):
    if not isinstance(name, str) or not _NAME.fullmatch(name) or ".." in name:
        raise TransferError("iPad file names are 1-128 letters, digits, '.', '-' or '_', starting with a "
                            "letter or digit, with no folders")
    if _denied(name):
        raise TransferError(f"'{name}' looks like a credential or private file and is never transferred")
    return name


def _denied(name):
    low = name.lower()
    return any(fnmatch.fnmatch(low, pattern) for pattern in DENY_NAMES)


def authorize_local(path, *, must_exist):
    """Resolve a PC path and check it is inside an allowed folder and not credential-like."""
    allowed = relay_config.allowed_dirs()
    if not allowed:
        raise TransferError("File transfer is disabled. Set IPAD_RELAY_ALLOWED_DIRS to the project "
                            "folders it may use.")
    resolved = Path(path).expanduser().resolve()
    if not any(resolved == root or root in resolved.parents for root in allowed):
        raise TransferError(f"{resolved} is outside the allowed folders")
    for part in resolved.parts:
        if part.lower() in {d.lower() for d in DENY_DIRS}:
            raise TransferError(f"{resolved} is inside a protected folder ({part})")
    if _denied(resolved.name):
        raise TransferError(f"'{resolved.name}' looks like a credential or private file and is never transferred")
    if must_exist and not resolved.is_file():
        raise TransferError(f"{resolved} is not a file")
    return resolved


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _header(**values):
    return "".join(f"{k} = {v!r}\n" for k, v in values.items())


_READ_ONLY = set()  # scripts that only read; filled in below
SILENT_RETRIES = [0]  # how many steps were run again after a silent exit (reported in transfer results)


def _remote(transport, header, body, timeout=50):
    result = transport.run(_wrap(header + body), timeout)
    if result["status"] != 0 and body in _READ_ONLY and not result["stdout"].strip() and not result["stderr"].strip():
        # Python on the iPad exited without any output before running (seen when one of a-Shell's
        # interpreter slots is broken). The step only reads, so running it once more is safe.
        SILENT_RETRIES[0] += 1
        result = transport.run(_wrap(header + body), timeout)
    if result["status"] != 0:
        raise TransferError("iPad step failed: " + transport.redact(result["stderr"]).strip()[-400:])
    lines = result["stdout"].strip().splitlines()
    return json.loads(lines[-1]) if lines else {}


_COMMON = r'''
import base64, hashlib, json, os, shutil, time, zlib
work = os.path.expanduser(WORK_DIR)
parts_root = os.path.join(work, ".parts")
os.makedirs(parts_root, exist_ok=True)

def usage():
    total = 0
    for root, dirs, files in os.walk(work):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total
'''

_STATUS = _COMMON + r'''
d = os.path.join(parts_root, TID)
have = {}
if os.path.isdir(d):
    for f in os.listdir(d):
        if f.startswith("part-") and not f.endswith(".tmp"):
            with open(os.path.join(d, f), "rb") as fh:
                have[f[5:]] = hashlib.sha256(fh.read()).hexdigest()
print(json.dumps({"have": have, "usage": usage(), "free": shutil.disk_usage(work).free}))
'''

_PUT = _COMMON + r'''
data = base64.b64decode(DATA)
if hashlib.sha256(data).hexdigest() != SHA:
    raise SystemExit("chunk checksum mismatch")
d = os.path.join(parts_root, TID)
os.makedirs(d, exist_ok=True)
p = os.path.join(d, "part-%06d" % INDEX)
with open(p + ".tmp", "wb") as fh:
    fh.write(data)
os.replace(p + ".tmp", p)
print(json.dumps({"ok": INDEX}))
'''

_COMMIT = _COMMON + r'''
d = os.path.join(parts_root, TID)
target = os.path.join(work, NAME)
tmp = target + ".incoming"
h = hashlib.sha256()
with open(tmp, "wb") as out:
    for i in range(COUNT):
        with open(os.path.join(d, "part-%06d" % i), "rb") as fh:
            raw = zlib.decompress(fh.read())
        h.update(raw)
        out.write(raw)
if h.hexdigest() != SHA:
    os.remove(tmp)
    raise SystemExit("file checksum mismatch; parts kept for inspection")
os.replace(tmp, target)
shutil.rmtree(d, ignore_errors=True)
print(json.dumps({"name": NAME, "bytes": os.path.getsize(target), "sha256": SHA}))
'''

_INFO = _COMMON + r'''
p = os.path.join(work, NAME)
if not os.path.isfile(p):
    raise SystemExit("no such file in the iPad workspace: " + NAME)
h = hashlib.sha256()
with open(p, "rb") as fh:
    for block in iter(lambda: fh.read(1 << 20), b""):
        h.update(block)
print(json.dumps({"bytes": os.path.getsize(p), "sha256": h.hexdigest()}))
'''

_GET = _COMMON + r'''
with open(os.path.join(work, NAME), "rb") as fh:
    fh.seek(OFFSET)
    raw = fh.read(LENGTH)
codec = globals().get("CODEC", "zlib")
if codec == "auto":  # compress only when a sample shows it pays: noisy 16-bit data saves < 1 %
    sample = raw[:65536]
    codec = "zlib" if sample and len(zlib.compress(sample, 1)) < 0.9 * len(sample) else "none"
packed = zlib.compress(raw, 1) if codec == "zlib" else raw
print(json.dumps({"data": base64.b64encode(packed).decode(), "sha256": hashlib.sha256(raw).hexdigest(),
                  "bytes": len(raw), "codec": codec}))
'''

_BLOCKS = _COMMON + r'''
p = os.path.join(work, NAME)
if not os.path.isfile(p):
    raise SystemExit("no such file in the iPad workspace: " + NAME)
h, blocks = hashlib.sha256(), []
with open(p, "rb") as fh:
    for block in iter(lambda: fh.read(BLOCK), b""):
        h.update(block)
        blocks.append(hashlib.sha256(block).hexdigest()[:32])
print(json.dumps({"bytes": os.path.getsize(p), "sha256": h.hexdigest(), "blocks": blocks}))
'''

_LIST = _COMMON + r'''
files = []
for f in sorted(os.listdir(work)):
    p = os.path.join(work, f)
    if os.path.isfile(p):
        files.append({"name": f, "bytes": os.path.getsize(p), "modified": os.path.getmtime(p)})
print(json.dumps({"files": files, "usage": usage(), "free": shutil.disk_usage(work).free}))
'''

_CLEAN = _COMMON + r'''
removed, now = [], time.time()
for f in os.listdir(work):
    p = os.path.join(work, f)
    if f == ".parts":
        for t in os.listdir(p):
            tp = os.path.join(p, t)
            if ALL or now - os.path.getmtime(tp) > MAX_AGE:
                shutil.rmtree(tp, ignore_errors=True)
                removed.append(".parts/" + t)
        continue
    if os.path.isfile(p) and (ALL or f in NAMES or now - os.path.getmtime(p) > MAX_AGE):
        os.remove(p)
        removed.append(f)
print(json.dumps({"removed": sorted(removed), "usage": usage()}))
'''


_READ_ONLY.update({_STATUS, _INFO, _GET, _BLOCKS, _LIST,
                   _PUT})  # _PUT is idempotent: the same bytes to the same part file, checked by SHA-256


def upload_bytes(transport, data, remote_name, *, chunk_bytes=CHUNK_BYTES, progress=None):
    """Upload bytes to the iPad workspace. Resumes from stored chunks. Returns a summary."""
    check_remote_name(remote_name)
    retries0 = SILENT_RETRIES[0]
    lim = limits()
    if len(data) > lim["max_file_bytes"]:
        raise TransferError(f"{len(data)} bytes exceeds the {lim['max_file_bytes']} byte transfer limit")
    if not 4096 <= chunk_bytes <= MAX_CHUNK_BYTES:
        raise TransferError("chunk_bytes must be between 4 KiB and 320 KiB")
    sha = hashlib.sha256(data).hexdigest()
    tid = hashlib.sha256((remote_name + ":" + sha).encode()).hexdigest()[:20]
    pieces = [zlib.compress(data[i:i + chunk_bytes], 6) for i in range(0, max(len(data), 1), chunk_bytes)]
    status = _remote(transport, _header(WORK_DIR=WORK_DIR, TID=tid), _STATUS)
    if status["usage"] + len(data) > lim["quota_bytes"]:
        raise TransferError(f"the iPad workspace would exceed its {lim['quota_bytes']} byte quota; run cleanup")
    if status["free"] - 2 * len(data) < IPAD_FREE_RESERVE:
        raise TransferError(f"the iPad has {status['free']} bytes free; the upload would leave less than "
                            f"{IPAD_FREE_RESERVE} bytes")
    sent = skipped = wire = 0
    started = time.perf_counter()
    for i, piece in enumerate(pieces):
        digest = hashlib.sha256(piece).hexdigest()
        if status["have"].get(f"{i:06d}") == digest:
            skipped += 1
            continue
        b64 = base64.b64encode(piece).decode()
        _remote(transport, _header(WORK_DIR=WORK_DIR, TID=tid, INDEX=i, SHA=digest, DATA=b64), _PUT)
        sent += 1
        wire += len(b64)
        if progress:
            progress(i + 1, len(pieces))
    done = _remote(transport, _header(WORK_DIR=WORK_DIR, TID=tid, NAME=remote_name, COUNT=len(pieces), SHA=sha),
                   _COMMIT)
    return {"name": remote_name, "bytes": len(data), "sha256": sha, "chunks": len(pieces), "sent": sent,
            "resumed": skipped, "compressed_bytes": sum(len(p) for p in pieces), "wire_bytes": wire,
            "seconds": round(time.perf_counter() - started, 3), "verified": done.get("sha256") == sha,
            "silent_retries": SILENT_RETRIES[0] - retries0}


def upload(transport, local_path, remote_name=None, **kw):
    path = authorize_local(local_path, must_exist=True)
    return upload_bytes(transport, path.read_bytes(), remote_name or path.name, **kw)


def _read_range(transport, name, offset, length, codec, stats):
    """One read of [offset, offset+length). A 413 (answer too large) or a lost answer is retried
    with half the size: reading has no side effects on the iPad."""
    while True:
        try:
            t = time.perf_counter()
            part = _remote(transport, _header(WORK_DIR=WORK_DIR, NAME=name, OFFSET=offset, LENGTH=length,
                                              CODEC=codec), _GET, timeout=120)
            stats["calls"] += 1
            stats["call_seconds"].append(round(time.perf_counter() - t, 3))
            break
        except Exception as exc:  # noqa: BLE001 - only these read failures are retried
            status = getattr(exc, "status", None)
            retry = status == 413 or type(exc).__name__ == "RelayOutcomeUnknown"
            if not retry or length <= MIN_DOWNLOAD_CHUNK:
                raise
            length = max(MIN_DOWNLOAD_CHUNK, length // 2)
            stats["shrunk_to"] = length
    payload = base64.b64decode(part["data"])
    raw = zlib.decompress(payload) if part.get("codec", "zlib") == "zlib" else payload
    if hashlib.sha256(raw).hexdigest() != part["sha256"]:
        raise TransferError("chunk checksum mismatch while downloading")
    stats["wire_bytes"] += len(part["data"])
    stats["codecs"][part.get("codec", "zlib")] = stats["codecs"].get(part.get("codec", "zlib"), 0) + 1
    return raw


def _block_hashes(data, block=BLOCK_BYTES):
    return [hashlib.sha256(data[i:i + block]).hexdigest()[:32] for i in range(0, len(data), block)]


def download_bytes(transport, remote_name, *, chunk_bytes=DOWNLOAD_CHUNK_BYTES, partial=None, base=None,
                   codec="auto"):
    """Download a workspace file. `partial` (a Path) keeps progress for resuming. `base` (bytes
    of an older copy, e.g. the asset being replaced) is reused block by block: only blocks whose
    SHA-256 differs are fetched. codec: 'auto' (zlib only if a sample compresses), 'zlib' or 'none'.
    The result always matches the iPad file's SHA-256 or an error is raised."""
    check_remote_name(remote_name)
    if codec not in ("auto", "zlib", "none"):
        raise TransferError("codec must be auto, zlib or none")
    chunk_bytes = max(MIN_DOWNLOAD_CHUNK, min(int(chunk_bytes), DOWNLOAD_CHUNK_BYTES))
    started = time.perf_counter()
    retries0 = SILENT_RETRIES[0]
    stats = {"calls": 0, "call_seconds": [], "wire_bytes": 0, "codecs": {}}
    if base is not None:
        info = _remote(transport, _header(WORK_DIR=WORK_DIR, NAME=remote_name, BLOCK=BLOCK_BYTES), _BLOCKS)
    else:
        info = _remote(transport, _header(WORK_DIR=WORK_DIR, NAME=remote_name), _INFO)
    stats["calls"] += 1
    if info["bytes"] > limits()["max_file_bytes"]:
        raise TransferError("the iPad file exceeds the transfer limit")
    size, reused = info["bytes"], 0
    if base is not None:
        buf = bytearray(base[:size]) + bytearray(max(0, size - len(base)))
        local = _block_hashes(bytes(base[:size]))
        ranges = []
        for i, digest in enumerate(info["blocks"]):
            lo, hi = i * BLOCK_BYTES, min(size, (i + 1) * BLOCK_BYTES)
            if i < len(local) and local[i] == digest and hi <= len(base):
                reused += hi - lo
                continue
            if ranges and ranges[-1][1] == lo and hi - ranges[-1][0] <= chunk_bytes:
                ranges[-1][1] = hi
            else:
                ranges.append([lo, hi])
        for lo, hi in ranges:
            pos = lo
            while pos < hi:
                raw = _read_range(transport, remote_name, pos, min(chunk_bytes, hi - pos), codec, stats)
                buf[pos:pos + len(raw)] = raw
                pos += len(raw)
        resumed = 0
    else:
        buf = bytearray()
        if partial:
            source = partial.with_name(partial.name + ".source")  # which iPad file the partial bytes belong to
            if partial.exists() and source.exists() and source.read_text(encoding="ascii").strip() == info["sha256"]:
                buf = bytearray(partial.read_bytes())
            if len(buf) > size or not buf:
                buf = bytearray()
                partial.write_bytes(b"")  # a different or changed iPad file: start over
                source.write_text(info["sha256"], encoding="ascii")
        resumed = len(buf)
        while len(buf) < size:
            raw = _read_range(transport, remote_name, len(buf), min(chunk_bytes, size - len(buf)), codec, stats)
            buf.extend(raw)
            if partial:
                with open(partial, "ab") as fh:
                    fh.write(raw)
    data = bytes(buf)
    if hashlib.sha256(data).hexdigest() != info["sha256"]:
        if partial:
            for f in (partial, partial.with_name(partial.name + ".source")):
                if f.exists():
                    f.unlink()
        raise TransferError("downloaded file does not match the iPad checksum")
    return data, {"name": remote_name, "bytes": len(data), "sha256": info["sha256"], "resumed_bytes": resumed,
                  "reused_bytes": reused, "fetched_bytes": len(data) - resumed - reused,
                  "wire_bytes": stats["wire_bytes"], "calls": stats["calls"], "codecs": stats["codecs"],
                  "call_seconds": stats["call_seconds"], "chunk_bytes": stats.get("shrunk_to", chunk_bytes),
                  "seconds": round(time.perf_counter() - started, 3), "verified": True,
                  "silent_retries": SILENT_RETRIES[0] - retries0}


def download(transport, remote_name, local_path, *, overwrite=False, **kw):
    path = authorize_local(local_path, must_exist=False)
    if path.exists() and not overwrite:
        raise TransferError(f"{path} exists; pass overwrite=True to replace it")
    partial = path.with_name(path.name + ".partial")
    if path.exists() and "base" not in kw:  # replacing a file: reuse its unchanged blocks
        kw["base"] = path.read_bytes()
    data, summary = download_bytes(transport, remote_name, partial=None if "base" in kw else partial, **kw)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    for f in (partial, partial.with_name(partial.name + ".source")):
        if f.exists():
            f.unlink()
    summary["path"] = str(path)
    return summary


def list_workspace(transport):
    return _remote(transport, _header(WORK_DIR=WORK_DIR), _LIST)


def cleanup(transport, *, names=(), older_than_days=None, everything=False):
    for n in names:
        check_remote_name(n)
    max_age = 10**12 if older_than_days is None else max(0.0, float(older_than_days)) * 86400
    return _remote(transport, _header(WORK_DIR=WORK_DIR, NAMES=list(names), MAX_AGE=max_age,
                                      ALL=bool(everything)), _CLEAN)


def array_bytes(array):
    """Serialize a NumPy array to .npy bytes (needs NumPy on the PC)."""
    import io
    import numpy as np
    out = io.BytesIO()
    np.save(out, np.ascontiguousarray(array), allow_pickle=False)
    return out.getvalue()


def bytes_array(data):
    import io
    import numpy as np
    return np.load(io.BytesIO(data), allow_pickle=False)
