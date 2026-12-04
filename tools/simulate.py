"""模拟 OpenCode(AI SDK) 的真实请求形状，验证代理输出是否合规"""
import json

import httpx

BASE = "http://127.0.0.1:8787/v1"

TOOLS = [
    {"type": "function", "function": {
        "name": "read",
        "description": "读取文件内容",
        "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}}, "required": ["filePath"]}}},
    {"type": "function", "function": {
        "name": "bash",
        "description": "执行 shell 命令",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
]

# 关键：OpenCode 的 user content 是数组
BODY = {
    "model": "gpt-6.2-astra",
    "stream": True,
    "tools": TOOLS,
    "messages": [
        {"role": "system", "content": [{"type": "text", "text": "你是一个编程助手。优先用工具完成任务。"}]},
        {"role": "user", "content": [{"type": "text", "text": "读一下 E:\\agents\\opencode\\反代genAI\\token.txt 的第一行是什么，用 read 工具。"}]},
    ],
}

print("=== 发出的请求 ===")
print(json.dumps({k: v for k, v in BODY.items() if k != "tools"}, ensure_ascii=False)[:300])
print("tools:", [t["function"]["name"] for t in TOOLS])
print("\n=== 收到的 SSE ===")

n = 0
with httpx.stream("POST", f"{BASE}/chat/completions", json=BODY, timeout=180) as r:
    print("HTTP", r.status_code, r.headers.get("content-type"))
    for line in r.iter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        print(f"  <- {data[:220]}")
        n += 1
        if data == "[DONE]":
            break
print(f"\n共 {n} 帧")
