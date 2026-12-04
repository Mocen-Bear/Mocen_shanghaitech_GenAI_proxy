"""看代理在额度不足时的返回长什么样（不打印任何凭证）"""
import json

import httpx

BODY = {"model": "gpt-6.2-astra", "stream": True,
        "messages": [{"role": "user", "content": "只回复 OK"}]}

with httpx.Client(timeout=120) as c:
    r = c.post("http://127.0.0.1:8787/v1/chat/completions", json=BODY)
    print("HTTP", r.status_code, r.headers.get("content-type"))
    body = r.text
    if body.startswith("data:"):
        print("流式 body 前 200 字:", body[:200])
    else:
        try:
            print(json.dumps(json.loads(body), ensure_ascii=False, indent=2))
        except Exception:
            print(body[:500])
