"""单独验证 TTFT 探测为什么返回 None"""
import time

import httpx

CASES = [
    ("proxy", "http://127.0.0.1:8787/v1", "dummy", "DeepSeek-V4.1-Flash"),
    ("gateway", "https://llm.magician.team/v1",
     "sk-d5bc8a9ded914b8a953d0146aa4ec1e3b39d8f1121f94ba5b655293fea3890c8", "deepseek-v4.1-flash"),
]

for name, base, key, model in CASES:
    h = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    body = {"model": model, "max_tokens": 64, "stream": True,
            "messages": [{"role": "user", "content": "一句话解释二分查找。"}]}
    t0 = time.time()
    try:
        with httpx.Client(timeout=120) as c:
            with c.stream("POST", base + "/chat/completions", json=body, headers=h) as r:
                print(f"\n{name}: HTTP {r.status_code}, ctype={r.headers.get('content-type')}")
                n = 0
                for line in r.iter_lines():
                    n += 1
                    if n <= 3:
                        print("   line:", line[:120])
                    if n >= 3:
                        break
                print(f"   首帧 {time.time() - t0:.2f}s, 读到 {n} 行")
    except Exception as e:
        print(name, "EXC", type(e).__name__, str(e)[:100])
