# -*- coding: utf-8 -*-
"""Dump logic/trace attempts to audit the grader."""
import json
import re

data = json.load(open("bench_full_results.json", encoding="utf-8"))
for r in data["results"]:
    print("=" * 25, r["provider"], r["model"])
    for task in ("logic", "trace"):
        t = r["tasks"][task]
        print(" ", task, "majority=", t["correct"])
        for a in t["attempts"]:
            text = a.get("text") or ""
            print("   correct=%s usable=%s tail=%r" % (
                a.get("correct"), a.get("usable"), text[-180:]))
