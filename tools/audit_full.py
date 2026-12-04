# -*- coding: utf-8 -*-
"""Print per-attempt detail for auditing."""
import json
import sys

data = json.load(open("bench_full_results.json", encoding="utf-8"))
want = sys.argv[1] if len(sys.argv) > 1 else ""
for r in data["results"]:
    label = r["provider"] + "/" + r["model"]
    if want and want.lower() not in label.lower():
        continue
    print("=" * 30, label)
    for task, t in r["tasks"].items():
        print(" ", task, "majority=", t["correct"], "score=",
              None if t["score"] is None else round(t["score"], 2))
        for i, a in enumerate(t["attempts"], 1):
            print("    #%d correct=%s bare=%s usable=%s finish=%s http=%s sec=%s err=%s" % (
                i, a.get("correct"), a.get("bare"), a.get("usable"),
                a.get("finish"), a.get("http"), a.get("seconds"),
                (a.get("error") or "")[:70]))
            print("       text=%r" % (a.get("text", "")[-220:],))
            if a.get("calls"):
                print("       calls=%r" % (a["calls"],))
