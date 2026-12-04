"""重测首字延迟（TTFT）并回写 bench_all.json。

之前 TTFT 全是 None 是脚本 bug：payload 里写了 stream=True，但没给
post() 传 stream=True，结果把 SSE 流当 JSON 解析，报 JSONDecodeError。
"""
import json
import time

from bench_all import MODELS, post

rows = []
for name, base, key, model, provider in MODELS:
    r = post(base, key, {"model": model, "max_tokens": 64, "stream": True,
                         "messages": [{"role": "user", "content": "用一句话说明什么是二分查找。"}]},
             stream=True, tries=4, wait=10)
    ttft = r.get("ttft")
    err = "" if r.get("ok") else str(r.get("err"))[:50]
    print(f"{name:22s} TTFT={ttft}  {err}", flush=True)
    rows.append({"name": name, "ttft": ttft})
    time.sleep(1)

try:
    old = json.load(open("bench_all.json", encoding="utf-8"))
    by_name = {r["name"]: r for r in old}
    for r in rows:
        if r["name"] in by_name and r["ttft"]:
            by_name[r["name"]]["ttft"] = r["ttft"]
            by_name[r["name"]].pop("ttft_err", None)
    json.dump(old, open("bench_all.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print("\n已回写 bench_all.json")
except FileNotFoundError:
    print("\nbench_all.json 不存在，跳过回写")
