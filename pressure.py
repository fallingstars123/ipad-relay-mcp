"""Memory pressure levels for the PC, with hysteresis. Pure Python; samples come from winmon.

Levels: NORMAL < MODERATE < HIGH < CRITICAL. The defaults are starting heuristics for a 16 GB
Windows workstation, not universal rules; override them with IPAD_RELAY_PRESSURE (JSON) or
<home>/pressure.json.

A level is the highest of:
  - physical memory load:    moderate / high / critical percent
  - available physical RAM:  below avail_high_mib -> HIGH, below avail_critical_mib -> CRITICAL
  - commit headroom:         commit above commit_high_percent / commit_critical_percent of the limit
  - trend:                   load projected trend_horizon_s ahead (least squares over the last
                             trend_window_s) may raise the level by one step, never more
Going up is immediate. Going down needs every signal to be below its threshold by the
hysteresis margin, and at least min_dwell_s at the current level; it steps down one level at
a time. So a load hovering around a threshold does not make the level flap.

Nothing here changes Windows settings; it only informs scheduling and recommendations.
"""
from collections import deque
import json
import os
import threading
import time

import relay_config

LEVELS = ("NORMAL", "MODERATE", "HIGH", "CRITICAL")
MiB = 1024 * 1024

DEFAULTS = {
    "moderate": 70.0, "high": 80.0, "critical": 90.0,      # physical memory load, percent
    "avail_high_mib": 2048.0, "avail_critical_mib": 1024.0,  # available physical memory floors
    "commit_high_percent": 90.0, "commit_critical_percent": 95.0,
    "hysteresis": 5.0,                                     # points (percent) or 25% of a MiB floor
    "min_dwell_s": 30.0,
    "trend_window_s": 120.0, "trend_horizon_s": 60.0, "trend_min_samples": 4,
    "trend_min_span_s": 30.0,  # samples must cover at least this long before a trend counts
    "heavy_task_mib": 256.0,   # a local task above this is "memory-intensive" for admission
}

EFFECTS = {
    "NORMAL": {"local_workers_factor": 1.0, "prefer_ipad": False, "defer_optional": False,
               "start_heavy_local": True, "advice": "Normal scheduling."},
    "MODERATE": {"local_workers_factor": 1.0, "prefer_ipad": False, "defer_optional": False,
                 "start_heavy_local": True,
                 "advice": "Prefer memory-efficient (chunked, vectorized) local algorithms; avoid extra processes."},
    "HIGH": {"local_workers_factor": 0.5, "prefer_ipad": True, "defer_optional": True, "start_heavy_local": True,
             "advice": "Prefer suitable iPad work, halve managed local concurrency, defer optional tasks."},
    "CRITICAL": {"local_workers_factor": 0.25, "prefer_ipad": True, "defer_optional": True,
                 "start_heavy_local": False,
                 "advice": "Do not start memory-intensive local work; let finished work release memory; "
                           "run Unity builds one at a time."},
}


def load_config():
    cfg = dict(DEFAULTS)
    sources = []
    path = relay_config.home() / "pressure.json"
    for label, text in (("file", path.read_text(encoding="utf-8") if path.exists() else None),
                        ("IPAD_RELAY_PRESSURE", os.environ.get("IPAD_RELAY_PRESSURE"))):
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            relay_config.logger().warning("ignoring invalid pressure settings from %s", label)
            continue
        for key, value in data.items():
            if key in DEFAULTS and isinstance(value, (int, float)):
                cfg[key] = float(value)
        sources.append(label)
    if not cfg["moderate"] < cfg["high"] < cfg["critical"]:
        raise ValueError("pressure thresholds must satisfy moderate < high < critical")
    cfg["sources"] = sources or ["defaults"]
    return cfg


def _load_level(load, cfg, margin=0.0):
    if load is None:
        return 0
    for idx, key in ((3, "critical"), (2, "high"), (1, "moderate")):
        if load >= cfg[key] - margin:
            return idx
    return 0


def signals(sample, cfg, margin=0.0):
    """Level implied by each signal. margin > 0 makes the thresholds easier to meet, which is
    how stepping down is checked (a value must be below threshold - margin to count as low)."""
    out = {}
    load = sample.get("load_percent")
    out["load"] = (_load_level(load, cfg, margin), f"memory load {load:.1f}%" if load is not None else None)
    avail = sample.get("physical_available")
    if avail is not None:
        mib = avail / MiB
        factor = 1.0 + (0.25 if margin else 0.0)
        level = 3 if mib < cfg["avail_critical_mib"] * factor else 2 if mib < cfg["avail_high_mib"] * factor else 0
        out["available"] = (level, f"{mib:.0f} MiB physical memory available")
    commit = sample.get("commit_percent")
    if commit is not None:
        level = 3 if commit >= cfg["commit_critical_percent"] - margin else \
            2 if commit >= cfg["commit_high_percent"] - margin else 0
        out["commit"] = (level, f"commit charge {commit:.1f}% of the limit")
    return out


def trend(history, cfg, now=None):
    """Least-squares slope of load (points per second) over the trend window, or None."""
    now = now if now is not None else (history[-1][0] if history else time.time())
    pts = [(t, load) for t, load in history if load is not None and now - t <= cfg["trend_window_s"]]
    if len(pts) < cfg["trend_min_samples"] or pts[-1][0] - pts[0][0] < cfg["trend_min_span_s"]:
        return None
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    ml = sum(v for _, v in pts) / n
    var = sum((t - mt) ** 2 for t, _ in pts)
    if var <= 0:
        return None
    return sum((t - mt) * (v - ml) for t, v in pts) / var


class Tracker:
    """Keeps recent samples and the current level. Thread-safe; feed it with update()."""

    def __init__(self, cfg=None, history=240):
        self.cfg = cfg or load_config()
        self.samples = deque(maxlen=history)
        self.level = None
        self.since = None
        self.changes = []
        self.last = None
        self._lock = threading.Lock()

    def update(self, sample):
        """Add one winmon.memory_status() sample and return the state."""
        with self._lock:
            now = sample["time"] if sample.get("time") is not None else time.time()
            self.samples.append((now, sample.get("load_percent")))
            cfg = self.cfg
            sig = signals(sample, cfg)
            raw = max(level for level, _ in sig.values())
            reasons = [text for level, text in sig.values() if level == raw and raw > 0 and text]
            slope = trend(list(self.samples), cfg, now)
            projected = None
            if slope is not None and sample.get("load_percent") is not None:
                projected = sample["load_percent"] + slope * cfg["trend_horizon_s"]
                ahead = _load_level(projected, cfg)
                if slope > 0 and ahead > raw:
                    raw = min(raw + 1, ahead)
                    reasons.append(f"load rising {slope * 60:.1f} points/min, about {projected:.0f}% "
                                   f"in {cfg['trend_horizon_s']:.0f} s")
            if self.level is None:
                self._set(raw, now, reasons or ["first sample"])
            elif raw > self.level:
                self._set(raw, now, reasons)
            elif raw < self.level:
                relaxed = signals(sample, cfg, margin=cfg["hysteresis"])
                clear = max(level for level, _ in relaxed.values()) < self.level
                if clear and now - self.since >= cfg["min_dwell_s"]:
                    self._set(self.level - 1, now, [f"below {LEVELS[self.level]} thresholds by the hysteresis "
                                                    f"margin for {now - self.since:.0f} s"])
            self.last = {"sample": sample, "raw_level": LEVELS[raw], "reasons": reasons, "slope": slope,
                         "projected_load": projected}
            return self.state()

    def _set(self, level, now, reasons):
        if self.level is not None:
            self.changes.append({"at": now, "from": LEVELS[self.level], "to": LEVELS[level], "why": reasons})
            del self.changes[:-20]
            log = relay_config.logger()
            (log.warning if level >= 2 else log.info)("memory pressure %s -> %s: %s", LEVELS[self.level],
                                                      LEVELS[level], "; ".join(reasons))
        self.level, self.since = level, now

    def state(self):
        if self.level is None:
            return {"level": None, "note": "no sample yet"}
        last = self.last or {}
        s = last.get("sample") or {}
        return {
            "level": LEVELS[self.level],
            "raw_level": last.get("raw_level"),
            "since": self.since,
            "reasons": last.get("reasons", []),
            "trend_points_per_min": None if last.get("slope") is None else round(last["slope"] * 60, 2),
            "projected_load_percent": None if last.get("projected_load") is None else round(last["projected_load"], 1),
            "load_percent": s.get("load_percent"),
            "available_mib": None if s.get("physical_available") is None else round(s["physical_available"] / MiB),
            "commit_percent": s.get("commit_percent"),
            "effects": EFFECTS[LEVELS[self.level]],
            "recent_changes": self.changes[-5:],
            "thresholds": {k: self.cfg[k] for k in ("moderate", "high", "critical", "avail_high_mib",
                                                    "avail_critical_mib", "commit_high_percent",
                                                    "commit_critical_percent", "hysteresis", "min_dwell_s",
                                                    "heavy_task_mib")},
            "threshold_source": self.cfg["sources"],
        }


def admission(state, sample, task_peak_mib=None, optional=False, cfg=None):
    """Should a new managed local task start now? Returns {decision, reasons}.
    decision: run, prefer_ipad (run locally only if the iPad cannot), or defer."""
    cfg = cfg or DEFAULTS
    level = state.get("level") or "NORMAL"
    effects = EFFECTS[level]
    reasons = [f"memory pressure {level}"]
    heavy = task_peak_mib is not None and task_peak_mib >= cfg["heavy_task_mib"]
    avail_mib = None if sample.get("physical_available") is None else sample["physical_available"] / MiB
    if task_peak_mib is not None and avail_mib is not None and avail_mib - task_peak_mib < cfg["avail_critical_mib"]:
        reasons.append(f"estimated peak {task_peak_mib:.0f} MiB would leave less than "
                       f"{cfg['avail_critical_mib']:.0f} MiB available")
        return {"decision": "defer", "reasons": reasons}
    if optional and effects["defer_optional"]:
        reasons.append("optional task deferred while pressure is high")
        return {"decision": "defer", "reasons": reasons}
    if heavy and not effects["start_heavy_local"]:
        reasons.append(f"memory-intensive (about {task_peak_mib:.0f} MiB)")
        return {"decision": "defer", "reasons": reasons}
    if effects["prefer_ipad"]:
        return {"decision": "prefer_ipad", "reasons": reasons + ["prefer a suitable iPad workload"]}
    return {"decision": "run", "reasons": reasons}


def dispatch_gate(state, configured, cfg=None, build_stage=None):
    """Limits for the queue's local workers under the current level:
      NORMAL / MODERATE  all configured workers
      HIGH               half the workers (at least one); optional tasks wait
      CRITICAL           one worker; optional tasks and tasks declared above heavy_task_mib wait.
    Tasks submitted without a peak estimate are treated as light. `build_stage` (from the Unity
    orchestrator, 16 GB profile) applies the CRITICAL limits while a build is in a memory-heavy
    stage, so this server's own heavy work does not overlap the compiler's peak."""
    cfg = cfg or DEFAULTS
    level = (state or {}).get("level") or "NORMAL"
    if build_stage and build_stage.get("pause_heavy_local_tasks"):
        return {"local_workers": 1, "max_peak_mib": cfg["heavy_task_mib"], "include_optional": False,
                "level": level, "held_for_build_stage": build_stage["stage"]}
    if level in ("NORMAL", "MODERATE"):
        return {"local_workers": configured, "max_peak_mib": None, "include_optional": True, "level": level}
    if level == "HIGH":
        return {"local_workers": max(1, configured // 2), "max_peak_mib": None, "include_optional": False,
                "level": level}
    return {"local_workers": 1, "max_peak_mib": cfg["heavy_task_mib"], "include_optional": False, "level": level}


class Sampler:
    """Background sampler: one cheap GlobalMemoryStatusEx/GetPerformanceInfo read every
    `every` seconds into a Tracker. Daemon thread; Windows only."""

    def __init__(self, tracker, read, every=5.0):
        self.tracker, self.read, self.every = tracker, read, every
        self.stop = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, daemon=True, name="memory-pressure")
            self.thread.start()

    def _loop(self):
        while True:
            try:
                self.tracker.update(self.read())
            except Exception:
                relay_config.logger().warning("memory sample failed", exc_info=True)
            if self.stop.wait(self.every):
                return
