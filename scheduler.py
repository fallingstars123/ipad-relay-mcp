"""Decide where and how a task runs: device and algorithm, under a scheduling policy.

The scheduler compares candidates (an algorithm on a device) by estimated
  time_s      end-to-end seconds, including Relay overhead for the iPad
  pc_mib      memory the PC spends on the task (the task's own process for local work;
              only the client for remote work, which is near zero in a warm session)
  pc_cpu_s    CPU seconds spent on the PC
and picks one according to the policy. Every estimate states its source. Defaults below are
measured values from this project's benchmarks and the City Core Lite notes; pass `costs`
to override them with your own measurements.

Rules that no policy overrides:
  - protected workloads (engine, interactive, training, rendering...) stay on the PC
  - an iPad candidate needs every required capability tested OK on the iPad
  - the iPad must be reachable, and its estimated peak must fit its available memory
  - a candidate whose local peak does not fit the PC's available memory is rejected
"""
from dataclasses import dataclass, field

POLICIES = ("performance_first", "memory_first", "cpu_relief", "balanced", "local_only", "ipad_only",
            "hybrid")
PROTECTED_KINDS = {"unreal", "ue", "interactive", "editing", "training", "ml_training", "full_validation",
                   "source_maps", "gpu_rendering", "rendering", "high_frequency"}

# Measured defaults (see docs/BENCHMARKS.md). Units: seconds, MiB, bytes/second.
DEFAULT_COSTS = {
    "relay_round_trip_s": 0.05,      # echo round trip, measured 0.045-0.049 s
    "ipad_python_start_s": 0.15,     # python3 start + NumPy import on the iPad, measured 0.145 s
    "transfer_bytes_per_s": 6e6,     # Relay stdout throughput, measured about 6 MB/s
    "cold_client_s": 0.8,            # fresh direct client: 1.52 s total - 0.80 s work here; 3.98 - 3.1 in City Core Lite
    "cold_client_mib": 46.0,         # City Core Lite direct client, sampled 46 MiB
    "cold_mcp_s": 4.0,               # fresh MCP client + server, City Core Lite 7.87 s total - 3.07 s work
    "cold_mcp_mib": 144.0,           # City Core Lite cold MCP, sampled 144 MiB
    "warm_call_mib": 1.0,            # extra PC memory per call in a running MCP server (estimate)
    "local_interpreter_mib": 28.0,   # child Python + NumPy baseline, measured 28.6-30.3 MiB
    "ipad_speed_ratio": 1.0,         # iPad seconds / PC seconds when no history (neutral estimate)
}


@dataclass
class Algorithm:
    name: str
    devices: tuple = ("pc", "ipad")
    requires: dict = field(default_factory=dict)   # device -> list of capability names
    seconds: dict = field(default_factory=dict)    # device -> estimated compute seconds
    peak_mib: dict = field(default_factory=dict)   # device -> estimated task peak (MiB)
    source: str = "caller estimate"


@dataclass
class TaskProfile:
    kind: str = "adhoc"
    algorithms: list = field(default_factory=lambda: [Algorithm("default")])
    input_bytes: int = 0
    output_bytes: int = 0
    chunkable: bool = False
    side_effects: bool = False
    protected: bool = False


def _num(snapshot, *path):
    node = snapshot
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    if isinstance(node, dict) and "value" in node:
        node = node["value"]
    return node if isinstance(node, (int, float)) else None


class Env:
    """What the scheduler knows about the devices right now."""

    def __init__(self, pc=None, ipad=None, ipad_reachable=False, capabilities=None, session="warm",
                 history=None, costs=None, pressure=None):
        self.pc = pc or {}
        self.ipad = ipad or {}
        self.ipad_reachable = ipad_reachable
        self.capabilities = capabilities or {}   # device -> {capability: True/False}
        self.session = session                   # warm (persistent MCP), cold_direct or cold_mcp
        self.history = history or {}             # (kind, algorithm, device) -> median seconds
        self.costs = dict(DEFAULT_COSTS, **(costs or {}))
        self.pressure = pressure or {}            # pressure.Tracker.state(): level, thresholds, ...

    @property
    def pressure_level(self):
        return self.pressure.get("level") or "NORMAL"

    @property
    def pc_available_mib(self):
        v = _num(self.pc, "memory", "available_bytes")
        return None if v is None else v / 2**20

    @property
    def pc_memory_load(self):
        return _num(self.pc, "memory", "load_percent")

    @property
    def pc_cpu_percent(self):
        return _num(self.pc, "cpu_percent")

    @property
    def ipad_available_mib(self):
        v = _num(self.ipad, "memory", "available_bytes")
        return None if v is None else v / 2**20


def _candidate(profile, algo, device, env):
    c = env.costs
    reasons, notes = [], []
    # compute seconds: history first, then the caller's estimate, then a ratio estimate
    hist = env.history.get((profile.kind, algo.name, device))
    if hist is not None:
        seconds, s_src = hist, "history median"
    elif device in algo.seconds:
        seconds, s_src = algo.seconds[device], algo.source
    elif device == "ipad" and "pc" in algo.seconds:
        seconds, s_src = algo.seconds["pc"] * c["ipad_speed_ratio"], "PC estimate x ipad_speed_ratio"
    elif device == "pc" and "ipad" in algo.seconds:
        seconds, s_src = algo.seconds["ipad"] / c["ipad_speed_ratio"], "iPad estimate / ipad_speed_ratio"
    else:
        seconds, s_src = None, "unknown"
    peak = algo.peak_mib.get(device, algo.peak_mib.get("pc"))
    if device == "pc":
        overhead = 0.0
        pc_mib = (peak if peak is not None else c["local_interpreter_mib"])
        pc_cpu = seconds
    else:
        transfer = (profile.input_bytes + profile.output_bytes) / c["transfer_bytes_per_s"]
        overhead = c["relay_round_trip_s"] + c["ipad_python_start_s"] + transfer
        if env.session == "cold_mcp":
            overhead += c["cold_mcp_s"]
            pc_mib = c["cold_mcp_mib"]
        elif env.session == "cold_direct":
            overhead += c["cold_client_s"]
            pc_mib = c["cold_client_mib"]
        else:
            pc_mib = c["warm_call_mib"]
        pc_cpu = 0.05 + (c["cold_client_s"] if env.session != "warm" else 0.0)
        if transfer > 1.0:
            notes.append(f"transfer adds about {transfer:.1f} s; send parameters or summaries instead")
    time_s = None if seconds is None else seconds + overhead
    # feasibility
    for cap_name in algo.requires.get(device, []):
        ok = env.capabilities.get(device, {}).get(cap_name)
        if ok is None:
            reasons.append(f"{cap_name} not tested on {device}")
        elif not ok:
            reasons.append(f"{cap_name} failed its test on {device}")
    if device not in algo.devices:
        reasons.append(f"{algo.name} has no {device} implementation")
    if device == "ipad":
        if profile.protected or profile.kind in PROTECTED_KINDS:
            reasons.append(f"'{profile.kind}' is a protected workload and stays on the PC")
        if not env.ipad_reachable:
            reasons.append("iPad not reachable")
        avail = env.ipad_available_mib
        if peak is not None and avail is not None and peak > 0.6 * avail:
            reasons.append(f"estimated peak {peak:.0f} MiB exceeds 60% of iPad available {avail:.0f} MiB")
    else:
        avail = env.pc_available_mib
        if peak is not None and avail is not None and peak > 0.9 * avail:
            reasons.append(f"estimated peak {peak:.0f} MiB exceeds 90% of PC available {avail:.0f} MiB")
        heavy_mib = (env.pressure.get("thresholds") or {}).get("heavy_task_mib", 256.0)
        if env.pressure_level == "CRITICAL" and peak is not None and peak >= heavy_mib:
            reasons.append(f"memory pressure CRITICAL: no new memory-intensive local work "
                           f"(estimated peak {peak:.0f} MiB)")
    return {"algorithm": algo.name, "device": device, "time_s": time_s, "pc_mib": pc_mib,
            "pc_cpu_s": pc_cpu, "compute_s": seconds, "compute_source": s_src,
            "overhead_s": round(overhead, 3), "feasible": not reasons, "blocked_by": reasons, "notes": notes}


def _key(policy, env):
    big = float("inf")
    t = lambda c: c["time_s"] if c["time_s"] is not None else big  # noqa: E731
    cpu = lambda c: c["pc_cpu_s"] if c["pc_cpu_s"] is not None else big  # noqa: E731
    if policy == "memory_first":
        return lambda c: (round(c["pc_mib"], 0), t(c))
    if policy == "cpu_relief":
        return lambda c: (cpu(c), t(c))
    if policy == "balanced":
        mem_w = 2.0 if (env.pc_memory_load or 0) >= 85 else 1.0 if env.pressure_level == "MODERATE" else 0.5
        cpu_w = 2.0 if (env.pc_cpu_percent or 0) >= 80 else 0.5

        def score(c):
            return t(c) + mem_w * c["pc_mib"] / 100.0 + cpu_w * cpu(c) / 2.0
        return score
    return lambda c: (t(c), c["pc_mib"])


def decide(profile: TaskProfile, env: Env, policy: str = "balanced"):
    """Return a decision dict: device, algorithm, mode, reasons, alternatives and savings."""
    if policy not in POLICIES:
        raise ValueError(f"policy must be one of {POLICIES}")
    requested = policy
    if policy == "balanced" and env.pressure_level in ("HIGH", "CRITICAL"):
        policy = "memory_first"  # under pressure, the PC's memory is what matters most
    candidates = [_candidate(profile, a, d, env) for a in profile.algorithms for d in ("pc", "ipad")]
    if requested == "local_only" and env.pressure_level == "CRITICAL":
        for c in candidates:  # the caller insisted on the PC: warn, do not block
            c["blocked_by"] = [r for r in c["blocked_by"] if not r.startswith("memory pressure CRITICAL")]
            c["feasible"] = not c["blocked_by"]
    if policy == "local_only":
        pool = [c for c in candidates if c["device"] == "pc"]
    elif policy == "ipad_only":
        pool = [c for c in candidates if c["device"] == "ipad"]
    else:
        pool = candidates
    feasible = [c for c in pool if c["feasible"]]
    decision = {"policy": policy, "kind": profile.kind, "candidates": candidates, "warnings": []}
    if env.pressure:
        decision["memory_pressure"] = env.pressure_level
    if requested != policy:
        decision["requested_policy"] = requested
        decision["warnings"].append(f"memory pressure {env.pressure_level}: balanced was applied as memory_first")
    if requested == "local_only" and env.pressure_level == "CRITICAL":
        decision["warnings"].append("memory pressure CRITICAL: running locally because local_only was requested")
    if not feasible:
        decision.update(mode="blocked", device=None, algorithm=None,
                        reasons=sorted({r for c in pool for r in c["blocked_by"]}))
        if policy == "ipad_only":
            decision["reasons"].append("ipad_only: no local fallback is allowed")
        return decision
    if policy == "hybrid":
        return _hybrid(profile, env, feasible, decision)
    best = min(feasible, key=_key(policy, env))
    local_best = min((c for c in candidates if c["device"] == "pc" and c["feasible"]),
                     key=_key("performance_first", env), default=None)
    decision.update(mode=best["device"], device=best["device"], algorithm=best["algorithm"],
                    reasons=_explain(best, local_best, policy, env))
    decision["estimate"] = {k: best[k] for k in ("time_s", "pc_mib", "pc_cpu_s", "compute_source")}
    if best["device"] == "ipad" and local_best:
        decision["savings_vs_best_local"] = {
            "pc_mib": round(local_best["pc_mib"] - best["pc_mib"], 1),
            "pc_cpu_s": None if local_best["pc_cpu_s"] is None else round(local_best["pc_cpu_s"] - best["pc_cpu_s"], 3),
            "extra_time_s": None if None in (best["time_s"], local_best["time_s"])
            else round(best["time_s"] - local_best["time_s"], 3)}
        decision["fallback"] = {"device": "pc", "algorithm": local_best["algorithm"]} \
            if policy != "ipad_only" else None
        if profile.side_effects:
            decision["warnings"].append("Task has side effects: an ambiguous iPad timeout will not be retried.")
    if best["compute_s"] is None:
        decision["warnings"].append("No timing estimate or history; record one run to improve the choice.")
    for c in (best,):
        decision["warnings"].extend(c["notes"])
    return decision


def _explain(best, local_best, policy, env):
    why = [f"policy {policy}"]
    if best["device"] == "pc" and local_best and best is local_best:
        why.append("the best local algorithm is at least as good under this policy")
    if best["device"] == "ipad":
        why.append(f"PC memory for the task drops to about {best['pc_mib']:.0f} MiB")
    if env.pc_memory_load is not None:
        why.append(f"PC memory load {env.pc_memory_load:.0f}%")
    if env.pc_cpu_percent is not None:
        why.append(f"PC CPU {env.pc_cpu_percent:.0f}%")
    return why


def _hybrid(profile, env, feasible, decision):
    pcs = [c for c in feasible if c["device"] == "pc" and c["compute_s"]]
    ipads = [c for c in feasible if c["device"] == "ipad" and c["compute_s"]]
    if not profile.chunkable or not pcs or not ipads:
        best = min(feasible, key=_key("balanced", env))
        decision.update(mode=best["device"], device=best["device"], algorithm=best["algorithm"],
                        reasons=["hybrid needs a chunkable task with timings on both devices; "
                                 "fell back to the balanced choice"])
        return decision
    pc = min(pcs, key=lambda c: c["compute_s"])
    ip = min(ipads, key=lambda c: c["compute_s"])
    # Share work in proportion to speed, so both finish together. The iPad runs its share serially.
    rate_pc, rate_ip = 1.0 / pc["compute_s"], 1.0 / ip["compute_s"]
    share = rate_ip / (rate_pc + rate_ip)
    total = max(pc["compute_s"] * (1 - share), ip["compute_s"] * share + ip["overhead_s"])
    decision.update(mode="hybrid", device="pc+ipad", algorithm={"pc": pc["algorithm"], "ipad": ip["algorithm"]},
                    ipad_share=round(share, 3), estimate={"time_s": round(total, 3)},
                    reasons=[f"split by speed: iPad {share:.0%}, PC {1 - share:.0%}",
                             "the devices run at the same time; iPad chunks run one at a time"])
    if total >= min(pc["time_s"], ip["time_s"]):
        decision["warnings"].append("Overhead makes the split no faster than one device.")
    return decision
