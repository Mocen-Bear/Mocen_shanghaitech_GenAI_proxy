# -*- coding: utf-8 -*-
"""用更稳的判分器重新判分（不重新请求模型），输出 bench_full_final.json。

修正点：
- 推演题看最后一次输出的数字序列是否为 20 → 13，不再限制两数之间字数；
- 可用次数少于 2 的任务记 N/A，不拿单次结果下结论。
"""
import json
import re

SRC = "bench_full_results.json"
OUT = "bench_full_final.json"


def norm(s):
    return re.sub(r"\s+", "", s or "")


def trace_ok(text):
    tail = (text or "")[-500:]
    pieces = []
    blocks = re.findall(r"```[a-zA-Z]*\s*(.*?)```", tail, re.S)
    if blocks:
        pieces.append(blocks[-1])
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    if lines:
        pieces.append(lines[-1])
    pieces.append(tail)
    for p in pieces:
        nums = [int(x) for x in re.findall(r"(?<!\d)\d+(?!\d)", p)]
        if 20 in nums and 13 in nums and nums.index(20) < nums.index(13):
            return True
    return False


def grade(task, a):
    if not a.get("usable"):
        return None, None
    text = a.get("text") or ""
    if task == "logic":
        hits = re.findall(r"[真假]{3}", text)
        ok = bool(hits) and hits[-1] == "假真假"
        return ok, norm(text) == "假真假"
    if task == "trace":
        return trace_ok(text), norm(text) == "2013"
    if task == "extract":
        clean = text.replace(",", "").replace("，", "")
        return "45380" in clean, norm(text) == "45380"
    if task == "json":
        m = re.search(r"\{.*\}", text, re.S)
        ok = False
        if m:
            try:
                obj = json.loads(m.group(0))
                ok = obj.get("件数") == 4 and obj.get("金额") == 32
            except Exception:
                ok = False
        return ok, norm(text) in ('{"件数":4,"金额":32}',)
    if task == "format":
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        ok = len(lines) == 3 and all(
            re.fullmatch(rf"- 项目{i}：{n}", ln)
            for i, (ln, n) in enumerate(zip(lines, ("3", "7", "11")), 1))
        return ok, ok
    if task == "tool":
        calls = a.get("calls") or []
        ok = False
        if len(calls) == 1:
            fn = calls[0].get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            ok = fn.get("name") == "lookup" and args == {"ticket": "BX-17"}
        return ok, ok
    if task == "loop":
        calls = a.get("calls") or []
        ok = not calls and bool(re.search(r"(?<!\d)55(?!\d)", text))
        return ok, norm(text) == "55"
    raise ValueError(task)


def main():
    data = json.load(open(SRC, encoding="utf-8"))
    for r in data["results"]:
        for task, t in r["tasks"].items():
            for a in t["attempts"]:
                a["correct"], a["bare"] = grade(task, a)
            usable = [a for a in t["attempts"] if a.get("usable")
                      and a.get("correct") is not None]
            if len(usable) < 2:
                t["correct"] = None
                t["score"] = None
                t["graded"] = len(usable)
                t["bare"] = None
            else:
                t["graded"] = len(usable)
                t["score"] = sum(1 for a in usable if a["correct"]) / len(usable)
                t["correct"] = t["score"] > 0.5
                t["bare"] = sum(1 for a in usable if a["bare"]) / len(usable)
    json.dump(data, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
