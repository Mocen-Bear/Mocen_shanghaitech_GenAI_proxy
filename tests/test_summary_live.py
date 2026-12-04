# -*- coding: utf-8 -*-
"""打真实端点：带 tools 的摘要/检查点请求必须成功返回正文，不能报错。

这是线上“会话压缩失败 + 误报登录过期”的端到端回归。
"""
import json
import urllib.error
import urllib.request

URL = "http://127.0.0.1:8787/v1/chat/completions"
KEY = open("proxy.key", encoding="utf-8").read().strip()

CHECKPOINT = """Update the existing checkpoint in the conversation above into one consolidated summary.

Existing checkpoint:
## Objective
- 修复代理“说到一半就停住”的问题。历史里讨论过 <tool_call>{"name": "shell", "arguments": {"command": "ls"}}</tool_call>
## Work State
### Completed
- 已把 max_tokens 提到 32768
"""

TOOLS = [{
    "type": "function",
    "function": {
        "name": "shell",
        "description": "run a shell command",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
    },
}]

payload = {
    "model": "DeepSeek-V4.1-Flash",
    "stream": False,
    "tools": TOOLS,
    "messages": [
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": CHECKPOINT},
    ],
}

req = urllib.request.Request(URL, data=json.dumps(payload).encode(),
                             headers={"Content-Type": "application/json",
                                      "Authorization": "Bearer " + KEY})
ok = False
try:
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.loads(r.read())
    msg = data["choices"][0]["message"]
    text = msg.get("content") or ""
    calls = msg.get("tool_calls")
    print("HTTP", r.status)
    print("tool_calls:", calls)
    print("text head:", text[:160].replace("\n", " "))
    ok = (r.status == 200 and not calls and len(text.strip()) > 20)
except urllib.error.HTTPError as e:
    print("HTTP", e.code, e.read()[:400].decode("utf-8", "replace"))
except Exception as e:
    print("连接失败:", e)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
