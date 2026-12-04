"""验证校内模型的「限流」到底是不是真限制：每隔 15 秒发一次，看成功率"""
import time

import httpx

B = "http://127.0.0.1:8787/v1"

for model in ("GLM-5.3-Flash", "Qwen-3.8"):
    print(f"\n=== {model}：6 次请求，间隔 15 秒 ===", flush=True)
    ok = 0
    for i in range(6):
        t0 = time.time()
        try:
            r = httpx.post(B + "/chat/completions",
                           json={"model": model, "stream": False, "max_tokens": 200,
                                 "messages": [{"role": "user", "content": f"第{i+1}次：只回复 OK"}]},
                           timeout=180)
            dt = time.time() - t0
            if r.status_code == 200:
                c = (r.json()["choices"][0]["message"].get("content") or "")[:20]
                print(f"  第{i+1}次: 200 {dt:5.1f}s {c!r}", flush=True)
                ok += 1
            else:
                print(f"  第{i+1}次: HTTP {r.status_code} {r.text[:80]}", flush=True)
        except Exception as e:
            print(f"  第{i+1}次: EXC {type(e).__name__}", flush=True)
        if i < 5:
            time.sleep(15)
    print(f"  成功 {ok}/6", flush=True)
