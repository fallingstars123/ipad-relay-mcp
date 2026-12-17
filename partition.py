"""Work partitioning, result aggregation and validation. Standard library only.

Chunk templates are Python source that reads START, STOP and CHUNK (injected) and prints
one JSON line as its last output line: the chunk's result. Reducers combine chunk results:
  sum      numbers, or equal-length lists added element-wise
  concat   lists joined in chunk order
  min/max  element-wise for lists
  stats    dicts of {"n", "sum", "sumsq"} (and optional "min", "max") merged exactly
  digest   lists of hex SHA-256 strings combined in chunk order
Validation never loosens precision: tolerances are explicit, and values near a decision
threshold are reported as borderline instead of being rounded either way.
"""
import hashlib
import json
import math

REDUCERS = ("sum", "concat", "min", "max", "stats", "digest", "none")


def plan_chunks(n_items, *, bytes_per_item=None, memory_budget_bytes=None, max_chunks=None,
                chunk_size=None, min_chunk=1):
    """Return a list of (start, stop) ranges covering 0..n_items.

    Give chunk_size directly, or bytes_per_item with memory_budget_bytes for memory-aware
    sizing. max_chunks caps the number of chunks (and so the per-chunk overhead)."""
    if not isinstance(n_items, int) or n_items < 1:
        raise ValueError("n_items must be a positive integer")
    if chunk_size is not None:
        if not isinstance(chunk_size, int) or chunk_size < 1:
            raise ValueError("chunk_size must be a positive integer")
        size = chunk_size
    elif bytes_per_item and memory_budget_bytes:
        if bytes_per_item <= 0 or memory_budget_bytes <= 0:
            raise ValueError("bytes_per_item and memory_budget_bytes must be positive")
        size = max(min_chunk, int(memory_budget_bytes // bytes_per_item))
    else:
        size = n_items
    if max_chunks:
        if max_chunks < 1:
            raise ValueError("max_chunks must be at least 1")
        size = max(size, math.ceil(n_items / max_chunks))
    size = min(size, n_items)
    return [(s, min(s + size, n_items)) for s in range(0, n_items, size)]


def memory_budget(available_bytes, *, fraction=0.25, floor=16 * 2**20, cap=512 * 2**20):
    """A per-chunk working budget: a fraction of available memory, within [floor, cap]."""
    if available_bytes is None:
        return floor
    return int(max(floor, min(cap, available_bytes * fraction)))


def assign(chunks, ipad_share):
    """Assign chunks to devices so about ipad_share of the items go to the iPad.
    Interleaves so both devices start immediately. Returns a list of device names."""
    if not 0 <= ipad_share <= 1:
        raise ValueError("ipad_share must be between 0 and 1")
    total = sum(b - a for a, b in chunks)
    target, given, out = ipad_share * total, 0, []
    for a, b in chunks:
        size = b - a
        # give to the iPad while doing so keeps us closest to the target share
        if abs(given + size - target) < abs(given - target):
            out.append("ipad")
            given += size
        else:
            out.append("pc")
    return out


def chunk_code(template, start, stop, index):
    return f"START, STOP, CHUNK = {int(start)}, {int(stop)}, {int(index)}\n" + template


def parse_result(stdout):
    lines = [ln for ln in (stdout or "").strip().splitlines() if ln.strip()]
    if not lines:
        raise ValueError("chunk printed no result line")
    return json.loads(lines[-1])


def _elementwise(op, a, b):
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            raise ValueError("cannot combine lists of different lengths")
        return [_elementwise(op, x, y) for x, y in zip(a, b)]
    return op(a, b)


def reduce(results, how):
    if how not in REDUCERS:
        raise ValueError(f"reducer must be one of {REDUCERS}")
    if how == "none":
        return results
    if not results:
        raise ValueError("no results to reduce")
    if how == "concat":
        out = []
        for r in results:
            if not isinstance(r, list):
                raise ValueError("concat needs list results")
            out.extend(r)
        return out
    if how == "digest":
        h = hashlib.sha256()
        for r in results:
            h.update(str(r).encode())
        return h.hexdigest()
    if how == "stats":
        merged = {"n": 0, "sum": 0.0, "sumsq": 0.0}
        for r in results:
            merged["n"] += r["n"]
            merged["sum"] = math.fsum([merged["sum"], r["sum"]])
            merged["sumsq"] = math.fsum([merged["sumsq"], r["sumsq"]])
            for k, op in (("min", min), ("max", max)):
                if k in r:
                    merged[k] = r[k] if k not in merged else op(merged[k], r[k])
        n = merged["n"]
        if n:
            merged["mean"] = merged["sum"] / n
            if n > 1:
                merged["variance"] = max(0.0, (merged["sumsq"] - merged["sum"] ** 2 / n) / (n - 1))
        return merged
    op = {"sum": lambda x, y: x + y, "min": min, "max": max}[how]
    acc = results[0]
    for r in results[1:]:
        acc = _elementwise(op, acc, r)
    return acc


def digest(value):
    """SHA-256 of a canonical JSON form. Floats are written with repr precision (17 digits)."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def compare(a, b, *, rel_tol=1e-9, abs_tol=0.0, path="$"):
    """Return a list of differences beyond tolerance between two JSON-like values."""
    diffs = []
    if isinstance(a, bool) or isinstance(b, bool) or isinstance(a, str) or a is None:
        if a != b:
            diffs.append({"path": path, "a": a, "b": b})
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if isinstance(a, int) and isinstance(b, int):
            if a != b:
                diffs.append({"path": path, "a": a, "b": b})
        elif not math.isclose(a, b, rel_tol=rel_tol, abs_tol=abs_tol) and not (math.isnan(a) and math.isnan(b)):
            diffs.append({"path": path, "a": a, "b": b, "abs_diff": abs(a - b)})
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            diffs.append({"path": path, "a_len": len(a), "b_len": len(b)})
        else:
            for i, (x, y) in enumerate(zip(a, b)):
                diffs.extend(compare(x, y, rel_tol=rel_tol, abs_tol=abs_tol, path=f"{path}[{i}]"))
    elif isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                diffs.append({"path": f"{path}.{k}", "missing_in": "a" if k not in a else "b"})
            else:
                diffs.extend(compare(a[k], b[k], rel_tol=rel_tol, abs_tol=abs_tol, path=f"{path}.{k}"))
    elif a != b:
        diffs.append({"path": path, "a": a, "b": b})
    return diffs


def borderline(values, threshold, margin, *, direction="min"):
    """Flag values within `margin` of a decision threshold.

    direction="min": the value must stay >= threshold (e.g. a clearance), so values in
    [threshold, threshold + margin) are borderline and values below are failures.
    direction="max": the value must stay <= threshold."""
    if margin < 0:
        raise ValueError("margin must be non-negative")
    report = {"threshold": threshold, "margin": margin, "fail": [], "borderline": []}
    for i, v in enumerate(values):
        if direction == "min":
            if v < threshold:
                report["fail"].append({"index": i, "value": v})
            elif v < threshold + margin:
                report["borderline"].append({"index": i, "value": v})
        else:
            if v > threshold:
                report["fail"].append({"index": i, "value": v})
            elif v > threshold - margin:
                report["borderline"].append({"index": i, "value": v})
    report["ok"] = not report["fail"]
    return report
