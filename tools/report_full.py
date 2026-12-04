# -*- coding: utf-8 -*-
"""把评测结果汇总成全方位对比表与排名。

N/A 表示该项没有足够可用样本，不是答对；覆盖分按 7 项全部计入。
综合分 = 0.55×覆盖分 + 0.30×稳定率 + 0.15×格式遵守率。
"""
import json
import sys

TASKS = ["logic", "trace", "extract", "json", "format", "tool", "loop"]
TASK_CN = {"logic": "逻辑", "trace": "推演", "extract": "取数",
           "json": "JSON", "format": "格式", "tool": "工具", "loop": "多轮"}
SHORT = {"school-genai": "校内", "school-gateway": "网关", "amd-radeon": "AMD"}


def summarize(r):
    tasks = r["tasks"]
    graded = [t for t in tasks.values() if t["correct"] is not None]
    correct = [t for t in tasks.values() if t["correct"] is True]
    bares = [t["bare"] for t in tasks.values() if t["bare"] is not None]
    m = r["metrics"]
    req = max(m["requests"], 1)
    stability = m["usable"] / req
    bad = m["empty"] + m["timeout"] + m["http_errors"]
    stability = max(0.0, stability - bad / req * 0.5)
    tool_ok = sum(1 for k in ("tool", "loop") if tasks.get(k, {}).get("correct"))
    tool_n = sum(1 for k in ("tool", "loop") if tasks.get(k, {}).get("correct") is not None)
    coverage = len(correct) / len(TASKS)
    fmt = sum(bares) / len(bares) if bares else 0.0
    return {
        "label": SHORT.get(r["provider"], r["provider"]) + "·" + r["model"],
        "ok": len(correct), "n": len(graded), "coverage": coverage,
        "acc": len(correct) / len(graded) if graded else 0.0,
        "bare": fmt, "tool_ok": tool_ok, "tool_n": tool_n,
        "stability": stability,
        "usable": m["usable"], "requests": m["requests"],
        "empty": m["empty"], "timeout": m["timeout"], "http_errors": m["http_errors"],
        "max_gap": m["max_gap"],
        "median_first": m["median_first"] or 0.0,
        "median_seconds": m["median_seconds"] or 0.0,
        "tasks": {k: tasks.get(k, {}).get("correct") for k in TASKS},
    }


def main():
    data = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "bench_full_final.json",
                          encoding="utf-8"))
    rows = [summarize(r) for r in data["results"]]
    for s in rows:
        s["composite"] = 0.55 * s["coverage"] + 0.30 * s["stability"] + 0.15 * s["bare"]
    rows.sort(key=lambda s: (-s["composite"], -s["coverage"], s["median_seconds"]))

    print("## 总分表\n")
    print("| # | 模型 | 对/7 | 实测正确率 | 裸答率 | 工具链 | 稳定率 | 最大静默 | 中位耗时 | 综合 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for i, s in enumerate(rows, 1):
        print("| %d | %s | %d/7 | %.0f%% | %.0f%% | %d/%d | %.0f%% | %.1fs | %.2fs | %.3f |" % (
            i, s["label"], s["ok"], s["acc"] * 100, s["bare"] * 100,
            s["tool_ok"], s["tool_n"], s["stability"] * 100,
            s["max_gap"], s["median_seconds"], s["composite"]))
    if data.get("skipped"):
        print("\n未测：")
        for x in data["skipped"]:
            print("- %s·%s（%s）" % (
                SHORT.get(x["provider"], x["provider"]), x["model"], x["reason"]))

    print("\n## 分项矩阵（✓/✗/—=无足够样本）\n")
    print("| 模型 | " + " | ".join(TASK_CN[t] for t in TASKS) + " |")
    print("|---|" + "---|" * len(TASKS))
    for s in rows:
        cells = []
        for t in TASKS:
            v = s["tasks"][t]
            cells.append("—" if v is None else ("✓" if v else "✗"))
        print("| %s | %s |" % (s["label"], " | ".join(cells)))

    print("\n## 稳定性明细\n")
    print("| 模型 | 可用/请求 | 空流 | 超时 | HTTP错误 | 最大静默 |")
    print("|---|---|---|---|---|---|")
    for s in rows:
        print("| %s | %d/%d | %d | %d | %d | %.1fs |" % (
            s["label"], s["usable"], s["requests"], s["empty"],
            s["timeout"], s["http_errors"], s["max_gap"]))


if __name__ == "__main__":
    if len(sys.argv) > 2:
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main()
        text = buf.getvalue()
        with open(sys.argv[2], "w", encoding="utf-8") as f:
            f.write(text)
        print(text)
    else:
        main()
