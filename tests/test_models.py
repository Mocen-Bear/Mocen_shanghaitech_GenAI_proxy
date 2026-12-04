"""改完模型名后的验收：列表、别名兼容、未知模型报错、真实调用"""
import json

import httpx

B = "http://127.0.0.1:8787"


def post(payload):
    return httpx.post(B + "/v1/chat/completions", json=payload, timeout=180)


print("=== /v1/models ===")
for m in httpx.get(B + "/v1/models", timeout=30).json()["data"]:
    print(" ", m["id"])

print("\n=== 新名字调用（DeepSeek-V4.1-Flash）===")
r = post({"model": "DeepSeek-V4.1-Flash", "stream": False,
          "messages": [{"role": "user", "content": "只回复 OK"}]})
print("HTTP", r.status_code, (r.json()["choices"][0]["message"]["content"] or "")[:40] if r.status_code == 200 else r.text[:120])

print("\n=== 旧别名仍然可用（deepseek-pro）===")
r = post({"model": "deepseek-pro", "stream": False,
          "messages": [{"role": "user", "content": "只回复 OK"}]})
print("HTTP", r.status_code, (r.json()["choices"][0]["message"]["content"] or "")[:40] if r.status_code == 200 else r.text[:120])

print("\n=== 未知模型 ===")
r = post({"model": "gpt-9-turbo", "stream": False,
          "messages": [{"role": "user", "content": "hi"}]})
print("HTTP", r.status_code, r.json()["error"]["message"][:120])

print("\n=== 付费模型：要么成功，要么明确报额度不足（不能是未知错误）===")
r = post({"model": "GPT-6.2-Astra", "stream": False,
          "messages": [{"role": "user", "content": "只回复 OK"}]})
body = r.json()
if r.status_code == 200 and "choices" in body:
    print("HTTP", r.status_code, "可用 ->", (body["choices"][0]["message"].get("content") or "")[:40])
elif "error" in body:
    print("HTTP", r.status_code, body["error"]["message"][:100], "...")
else:
    raise SystemExit("付费模型返回了既不是成功也不是标准错误的响应：" + r.text[:200])
