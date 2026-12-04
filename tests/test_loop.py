"""真机验证：连续两轮工具调用（走代理 + DeepSeek-V4.1-Flash）"""
import json

import httpx

BASE = "http://127.0.0.1:8787/v1"
MODEL = "DeepSeek-V4.1-Flash"
TOOLS = [{"type": "function", "function": {
    "name": "shell", "description": "执行 PowerShell 命令",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                   "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "read", "description": "读取文件",
        "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}},
                       "required": ["filePath"]}}}]


def ask(msgs, tools=None):
    body = {"model": MODEL, "stream": False, "messages": msgs}
    if tools:
        body["tools"] = tools
    r = httpx.post(f"{BASE}/chat/completions", json=body, timeout=300)
    if r.status_code != 200:
        print("  HTTP", r.status_code, r.text[:200])
        return None
    return r.json()["choices"][0]


msgs = [{"role": "user", "content": "当前目录下有哪些 .py 文件？请先调用 shell 工具查看，别猜。"}]
print("轮 1 …")
ch = ask(msgs, TOOLS)
if not ch:
    raise SystemExit(1)
tc = ch["message"].get("tool_calls")
print("  finish:", ch["finish_reason"], "| tool_calls:", json.dumps(tc, ensure_ascii=False)[:160] if tc else None)
if not tc:
    print("  正文:", (ch["message"].get("content") or "")[:200])
    raise SystemExit(1)

fake = "bench.py\nbench2.py\nproxy.py\ntest.py\ntest_history.py\ntest_models.py"
msgs += [
    {"role": "assistant", "content": None, "tool_calls": tc},
    {"role": "tool", "tool_call_id": tc[0]["id"], "name": tc[0]["function"]["name"], "content": fake},
    {"role": "user", "content": "基于上面的工具输出，列出这些文件名并说明一共几个。"},
]
print("轮 2（带工具结果）…")
ch2 = ask(msgs, TOOLS)
if not ch2:
    raise SystemExit(1)
print("  finish:", ch2["finish_reason"])
print("  正文:", (ch2["message"].get("content") or "")[:200].replace("\n", " "))
