"""联调测试：非流式 / 流式 / 工具调用模拟"""
import json
import httpx

BASE = "http://127.0.0.1:8787/v1"


def non_stream():
    r = httpx.post(f"{BASE}/chat/completions", json={
        "model": "gpt-6.2-sol",
        "messages": [{"role": "user", "content": "用一句话介绍你自己"}],
        "stream": False,
    }, timeout=120)
    j = r.json()
    print("[1] 非流式 status=", r.status_code)
    print("    content:", (j.get("choices", [{}])[0].get("message", {}).get("content") or "")[:200])
    print("    usage:", j.get("usage"))


def stream():
    print("[2] 流式:")
    chunks = 0
    text = ""
    with httpx.stream("POST", f"{BASE}/chat/completions", json={
        "model": "gpt-6.2-astra",
        "messages": [{"role": "user", "content": "数到五"}],
        "stream": True,
    }, timeout=120) as r:
        print("    status=", r.status_code)
        for line in r.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                print("    got [DONE]")
                break
            try:
                o = json.loads(data)
                d = o["choices"][0].get("delta", {})
                if d.get("content"):
                    text += d["content"]
                    chunks += 1
            except Exception:
                pass
    print(f"    chunks={chunks} text={text[:120]!r}")


def tools():
    r = httpx.post(f"{BASE}/chat/completions", json={
        "model": "gpt-6.2-astra",
        "messages": [{"role": "user", "content": "上海现在天气怎么样？"}],
        "stream": False,
        "tools": [{
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "查询指定城市的实时天气",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string", "description": "城市名"}},
                    "required": ["city"],
                },
            },
        }],
    }, timeout=180)
    j = r.json()
    msg = j.get("choices", [{}])[0].get("message", {})
    print("[3] 工具调用 status=", r.status_code)
    print("    finish_reason:", j.get("choices", [{}])[0].get("finish_reason"))
    print("    tool_calls:", json.dumps(msg.get("tool_calls"), ensure_ascii=False)[:300])
    print("    content:", (msg.get("content") or "")[:160])


if __name__ == "__main__":
    for fn in (non_stream, stream, tools):
        try:
            fn()
        except Exception as e:
            print(f"!! {fn.__name__} 失败:", type(e).__name__, e)
        print("-" * 60)
