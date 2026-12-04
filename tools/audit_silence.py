# -*- coding: utf-8 -*-
"""List requests that went silent for a long time, and what happened next."""
import json

data = json.load(open("bench_full_final.json", encoding="utf-8"))
rows = []
for r in data["results"]:
    for task, t in r["tasks"].items():
        for a in t["attempts"]:
            gap = a.get("max_gap") or 0
            if gap >= 25:
                rows.append((gap, r["provider"], r["model"], task, a))
rows.sort(reverse=True, key=lambda x: x[0])
for gap, prov, model, task, a in rows:
    print("%5.1fs %-14s %-27s %-8s usable=%s correct=%s finish=%s secs=%s hb=%s err=%s" % (
        gap, prov, model, task, a.get("usable"), a.get("correct"),
        a.get("finish"), a.get("seconds"), a.get("heartbeats"),
        (a.get("error") or "")[:60]))
