# -*- coding: utf-8 -*-
"""Pre-flight: proxy health, model list, and a tiny quota probe per model."""
import httpx

base = "http://127.0.0.1:8787/v1"
with httpx.Client(timeout=60) as c:
    models = [m["id"] for m in c.get(base + "/models").json()["data"]]
    print("models:", models)
    for m in models:
        r = c.post(base + "/chat/completions", json={
            "model": m, "max_tokens": 12,
            "messages": [{"role": "user", "content": "只回复 OK"}]})
        print(m, r.status_code, r.text[:140].replace("\n", " "))
