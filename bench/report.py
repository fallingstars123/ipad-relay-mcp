"""Turn bench/results/suite.json into markdown tables (English and Chinese).

  python bench/report.py [suite.json]   writes bench/results/report.en.md and report.md
"""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
MiB = 2**20

L = {
    "en": dict(workload="Workload", category="Category", pc_wall="PC wall (s)", pc_compute="PC compute (s)",
               pc_peak="PC peak WS (MiB)", ip_wall="iPad wall (s)", ip_compute="iPad compute (s)",
               ip_peak="iPad traced peak (MiB)", client="PC client Δ (MiB)", traffic="Sent / received (KB)",
               agree="Results agree", strategy="Strategy", wall="Wall (s)", call="Call (s)",
               pcmem="PC peak memory (MiB)", device="Device", busy="Busy s (PC / iPad)", yes="yes", no="NO",
               title="Benchmark tables", runs="runs per case", median="median, with min–max where runs differ",
               sections=["Workloads: PC process vs persistent iPad session", "Transport: how the iPad is called",
                         "Algorithm and memory variants", "Hybrid: PC and iPad at the same time"],
               notes=["PC wall includes starting a fresh Python process; compute is the task alone.",
                      "PC peak WS is the task process's peak working set. iPad traced peak is tracemalloc "
                      "after top-level imports (iOS exposes no per-process memory).",
                      "PC client Δ is the change in the calling process's working set for one iPad task."]),
    "zh": dict(workload="任务", category="类别", pc_wall="电脑墙钟（秒）", pc_compute="电脑计算（秒）",
               pc_peak="电脑峰值工作集（MiB）", ip_wall="iPad 墙钟（秒）", ip_compute="iPad 计算（秒）",
               ip_peak="iPad 追踪峰值（MiB）", client="电脑客户端增量（MiB）", traffic="发送 / 接收（KB）",
               agree="结果一致", strategy="策略", wall="墙钟（秒）", call="调用（秒）",
               pcmem="电脑峰值内存（MiB）", device="设备", busy="忙碌秒数（电脑 / iPad）", yes="是", no="否",
               title="基准测试表格", runs="每项运行次数", median="中位数；多次结果不同时附最小–最大值",
               sections=["任务：电脑进程 vs 常驻 iPad 会话", "传输：调用 iPad 的方式", "算法与内存变体",
                         "混合：电脑和 iPad 同时计算"],
               notes=["电脑墙钟包含启动新 Python 进程的时间；计算时间只算任务本身。",
                      "电脑峰值工作集是任务进程的峰值。iPad 追踪峰值是导入顶层模块之后的 tracemalloc 峰值（iOS 不提供单进程内存）。",
                      "电脑客户端增量是执行一次 iPad 任务时调用进程工作集的变化。"]),
}


def fmt(stat, scale=1.0, digits=2):
    if not stat:
        return "—"
    m = stat["median"] / scale
    if stat["n"] > 1 and stat["max"] != stat["min"]:
        return f"{m:.{digits}f} ({stat['min'] / scale:.{digits}f}–{stat['max'] / scale:.{digits}f})"
    return f"{m:.{digits}f}"


def table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def render(data, lang):
    t = L[lang]
    rows = data["summary"]
    by = {(r["section"], r["workload"], r["strategy"], r["device"]): r for r in rows}
    sys.path.insert(0, str(HERE))
    import workloads as W
    parts = [f"## {t['title']}", f"{data['runs_per_case']} {t['runs']}; {t['median']}.", ""]
    parts.append(f"### {t['sections'][0]}")
    body = []
    for name, spec in W.WORKLOADS.items():
        pc, ip = by.get(("workloads", name, "pc_process", "pc")), by.get(("workloads", name, "ipad_persistent", "ipad"))
        if not pc and not ip:
            continue
        ok = data["correctness"].get(name, {}).get("ok")
        traffic = "—"
        if ip and ip.get("bytes_sent"):
            traffic = f"{ip['bytes_sent']['median'] / 1000:.1f} / {ip['bytes_received']['median'] / 1000:.2f}"
        body.append([name, spec["category"], fmt(pc and pc.get("wall_s")), fmt(pc and pc.get("compute_s")),
                     fmt(pc and pc.get("pc_peak_ws"), MiB, 1), fmt(ip and ip.get("wall_s")),
                     fmt(ip and ip.get("compute_s")), fmt(ip and ip.get("ipad_tracemalloc_peak"), MiB, 1),
                     fmt(ip and ip.get("client_ws_delta"), MiB, 2), traffic,
                     t["yes"] if ok else (t["no"] if ok is False else "—")])
    parts += [table([t["workload"], t["category"], t["pc_wall"], t["pc_compute"], t["pc_peak"], t["ip_wall"],
                     t["ip_compute"], t["ip_peak"], t["client"], t["traffic"], t["agree"]], body), ""]
    parts += ["- " + n for n in t["notes"]] + [""]
    parts.append(f"### {t['sections'][1]}")
    body = []
    for r in rows:
        if r["section"] != "transport":
            continue
        mem = r.get("pc_peak_ws")
        if r["strategy"] == "mcp_persistent_call":
            mem_txt = f"+{fmt(r.get('server_ws_delta'), MiB, 2)}"
        else:
            mem_txt = fmt(mem, MiB, 1)
        body.append([r["workload"], r["strategy"], fmt(r.get("wall_s")), fmt(r.get("call_s")), mem_txt])
    parts += [table([t["workload"], t["strategy"], t["wall"], t["call"], t["pcmem"]], body), ""]
    parts.append(f"### {t['sections'][2]}")
    body = []
    for r in rows:
        if r["section"] != "algorithms":
            continue
        peak = fmt(r.get("pc_peak_ws"), MiB, 1) if r["device"] == "pc" else fmt(r.get("ipad_tracemalloc_peak"), MiB, 1)
        body.append([r["workload"], r["strategy"], r["device"], fmt(r.get("wall_s")), fmt(r.get("compute_s")), peak,
                     t["yes"] if r.get("stable_result") else t["no"]])
    parts += [table([t["workload"], t["strategy"], t["device"], t["wall"], t["pc_compute"].replace("PC ", "").replace("电脑", ""),
                     "Peak (MiB)" if lang == "en" else "峰值（MiB）", "Stable result" if lang == "en" else "结果稳定"],
                    body), ""]
    parts.append(f"### {t['sections'][3]}")
    body = []
    for r in rows:
        if r["section"] != "hybrid":
            continue
        busy = [s.get("busy_s") for s in data["samples"] if s["section"] == "hybrid" and s["strategy"] == r["strategy"]
                and s["outcome"] == "completed"]
        mid = sorted(busy, key=lambda b: b["pc"] + b["ipad"])[len(busy) // 2] if busy else None
        body.append([r["strategy"], fmt(r.get("wall_s")), f"{mid['pc']:.2f} / {mid['ipad']:.2f}" if mid else "—",
                     t["yes"] if r.get("stable_result") else t["no"]])
    parts += [table([t["strategy"], t["wall"], t["busy"], "Stable result" if lang == "en" else "结果稳定"], body), ""]
    return "\n".join(parts)


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "results" / "suite.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    (HERE / "results" / "report.en.md").write_text(render(data, "en"), encoding="utf-8")
    (HERE / "results" / "report.md").write_text(render(data, "zh"), encoding="utf-8")
    print("wrote report.en.md and report.md")


if __name__ == "__main__":
    main()
