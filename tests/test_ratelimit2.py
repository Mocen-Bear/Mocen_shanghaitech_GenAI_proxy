"""干净环境下的限流探测（不要和评测同时跑）。

分四段，分别回答四个问题：
A. 连发（0 秒间隔）会不会被限？—— 突发上限
B. 间隔 10 秒连发 6 次 —— 稳态可用性
C. 间隔 5 秒连发 4 次（GLM-5.3-Flash）—— 较脆弱的模型
D. 3 个并发同时打 —— 并发上限
"""
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

B = "http://127.0.0.1:8787/v1"


def one(model, tag, n=1):
    t0 = time.time()
    try:
        r = httpx.post(B + "/chat/completions",
                       json={"model": model, "stream": False, "max_tokens": 16,
                             "messages": [{"role": "user", "content": "只回复 OK"}]},
                       timeout=180)
        dt = time.time() - t0
        if r.status_code == 200:
            txt = (r.json()["choices"][0]["message"].get("content") or "")[:10]
            return True, f"{tag} 200 {dt:4.1f}s {txt!r}"
        msg = r.text[:60].replace("\n", " ")
        return False, f"{tag} {r.status_code} {dt:4.1f}s {msg}"
    except Exception as e:
        return False, f"{tag} EXC {type(e).__name__} {time.time() - t0:.1f}s"


def phase(title, model, count, gap):
    print(f"\n=== {title}：{model} x{count}，间隔 {gap}s ===", flush=True)
    ok = 0
    for i in range(count):
        good, line = one(model, f"#{i + 1}")
        ok += good
        print("  " + line, flush=True)
        if i < count - 1 and gap:
            time.sleep(gap)
    print(f"  成功 {ok}/{count}", flush=True)
    return ok, count


phase("A 连发", "DeepSeek-V4.1-Flash", 6, 0)
phase("B 间隔10秒", "DeepSeek-V4.1-Flash", 6, 10)
phase("C 间隔5秒", "GLM-5.3-Flash", 4, 5)

print("\n=== D 并发 3 个（DeepSeek-V4.1-Flash） ===", flush=True)
t0 = time.time()
with ThreadPoolExecutor(max_workers=3) as ex:
    res = list(ex.map(lambda i: one("DeepSeek-V4.1-Flash", f"并发#{i + 1}"), range(3)))
for good, line in res:
    print("  " + line, flush=True)
print(f"  成功 {sum(1 for g, _ in res if g)}/3，总耗时 {time.time() - t0:.1f}s", flush=True)
