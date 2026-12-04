"""复现 UI 失败场景：长历史 + role:tool 消息 + 工具调用历史"""
import json

import httpx

BASE = "http://127.0.0.1:8787/v1"

msgs = [
    {"role": "system", "content": [{"type": "text", "text": "你是一个助手。"}]},
]
# 造 50 轮「assistant 调工具 -> tool 返回」，接近出事时的 ~214 条
for i in range(50):
    msgs.append({"role": "user", "content": [{"type": "text", "text": f"第{i}个问题：列一下目录"}]})
    msgs.append({"role": "assistant", "content": "", "tool_calls": [{
        "id": f"call_{i}", "type": "function",
        "function": {"name": "shell", "arguments": json.dumps({"command": "dir"})}}]})
    msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "name": "shell",
                 "content": "proxy.py\ntest.py\ntoken.txt"})
    msgs.append({"role": "assistant", "content": "目录里有 3 个文件。"})

msgs.append({"role": "user", "content": [{"type": "text", "text": "最后：一句话说你是什么模型"}]})

body = {
    "model": "gpt-6.2-astra",
    "stream": True,
    "tools": [{"type": "function", "function": {
        "name": "shell", "description": "执行命令",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}],
    "messages": msgs,
}

print(f"历史消息数: {len(msgs)} (含 {sum(1 for m in msgs if m['role']=='tool')} 条 role:tool)")
text = ""
n = 0
with httpx.stream("POST", f"{BASE}/chat/completions", json=body, timeout=180) as r:
    print("HTTP", r.status_code, r.headers.get("content-type"))
    for line in r.iter_lines():
        if not line.startswith("data:"):
            continue
        d = line[5:].strip()
        n += 1
        if d == "[DONE]":
            break
        try:
            o = json.loads(d)
            if "error" in o:
                print("  ERROR:", o["error"])
                break
            delta = o["choices"][0].get("delta", {})
            if delta.get("content"):
                text += delta["content"]
            if delta.get("tool_calls"):
                print("  tool_calls:", json.dumps(delta["tool_calls"], ensure_ascii=False)[:180])
            fr = o["choices"][0].get("finish_reason")
            if fr:
                print("  finish_reason:", fr)
        except Exception:
            pass
print(f"帧数={n}  正文={text[:200]!r}")
