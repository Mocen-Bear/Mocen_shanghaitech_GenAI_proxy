# -*- coding: utf-8 -*-
"""Quick availability probe for gateway and AMD routes."""
import httpx

import bench_all as old

ROUTES = [
    ("gateway", old.SG[0], old.SG[1], "deepseek-v4.1-flash"),
    ("gateway", old.SG[0], old.SG[1], "deepseek-v4.1-flash:1017"),
    ("gateway", old.SG[0], old.SG[1], "glm-5.3"),
    ("gateway", old.SG[0], old.SG[1], "glm-5.3-flash"),
    ("amd", old.AMD[0], old.AMD[1], "DeepSeek-V4.1-Flash"),
    ("amd", old.AMD[0], old.AMD[1], "GLM-5.3-Flash"),
    ("amd", old.AMD[0], old.AMD[1], "DeepSeek-V4-Flash"),
]

with httpx.Client(timeout=60) as c:
    for name, base, key, model in ROUTES:
        try:
            r = c.post(base + "/chat/completions", json={
                "model": model, "max_tokens": 8,
                "messages": [{"role": "user", "content": "只回复 OK"}]},
                headers={"Authorization": "Bearer " + key})
            print(name, model, r.status_code, r.text[:100].replace("\n", " "))
        except Exception as exc:
            print(name, model, "EXC", type(exc).__name__, str(exc)[:80])
