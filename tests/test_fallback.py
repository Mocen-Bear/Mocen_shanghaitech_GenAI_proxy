"""额度错误文案 + 校内模型是否还能用 + 校内模型能不能走工具模拟"""
import json

import httpx

BASE = "http://127.0.0.1:8787/v1"

TOOLS = [{"type": "function", "function": {
    "name": "shell", "description": "执行 Windows PowerShell 命令",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]


def call(model, msgs, tools=None, stream=False):
    body = {"model": model, "messages": msgs, "stream": stream}
    if tools:
        body["tools"] = tools
    try:
        with httpx.Client(timeout=180) as c:
            r = c.post(f"{BASE}/chat/completions", json=body)
    except Exception as e:
        return "EXC", str(e)
    return r.status_code, r


print("=== 1) 原厂模型额度不足时的返回 ===")
st, r = call("gpt-6.2-astra", [{"role": "user", "content": "只回复 OK"}])
print("HTTP", st)
if st != 200:
    print(json.loads(r.text)["error"]["message"][:120], "...")

print("\n=== 2) 校内模型普通对话 ===")
for m in ("kimi", "deepseek-pro"):
    st, r = call(m, [{"role": "user", "content": "用一句话自我介绍"}])
    if st == "EXC":
        print(f"{m}: EXC {r[:160]}")
        continue
    if st == 200:
        j = r.json()
        print(f"{m}: 200 -> {j['choices'][0]['message']['content'][:80]!r}")
    else:
        print(f"{m}: HTTP {st} {r.text[:120]}")

print("\n=== 3) 校内模型能否按提示词发起工具调用 ===")
for m in ("kimi", "deepseek-pro"):
    st, r = call(m, [{"role": "user",
                      "content": "当前目录是什么？请用 shell 工具执行 Get-Location 来查，不要凭猜测回答。"}],
                 tools=TOOLS)
    if st == "EXC":
        print(f"{m}: EXC {r[:160]}")
        continue
    if st != 200:
        print(f"{m}: HTTP {st} {r.text[:120]}")
        continue
    msg = r.json()["choices"][0]["message"]
    tc = msg.get("tool_calls")
    if tc:
        print(f"{m}: 解析到工具调用 -> {tc[0]['function']['name']}({tc[0]['function']['arguments'][:60]})")
    else:
        print(f"{m}: 没发起工具调用，正文 { (msg.get('content') or '')[:80]!r}")
