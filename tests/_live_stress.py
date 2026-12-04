"""真实长任务压测：多轮工具调用 + 长上下文，验证不会停住。"""
import json
import time

import httpx

BASE = "http://127.0.0.1:8787/v1/chat/completions"
MODEL = "DeepSeek-V4.1-Flash"

TOOLS = [
    {"type": "function", "function": {
        "name": "read", "description": "读取文件内容",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "shell", "description": "执行 Windows PowerShell 命令",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"}}, "required": ["command"]}}},
]

FAKE_SRC = "\n".join(
    "line %d: def handler_%d(req):  # route %d, returns JSON" % (i, i, i)
    for i in range(120))
FAKE_LOG = "\n".join(
    "[%02d:%02d:%02d] INFO request id=%d status=200 elapsed=%dms" %
    (12, i % 60, i % 60, i, 30 + i % 200)
    for i in range(150))


def post(messages, tools=TOOLS, max_tokens=1024):
    body = {"model": MODEL, "messages": messages, "stream": False,
            "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
    t0 = time.monotonic()
    with httpx.Client(timeout=300) as c:
        r = c.post(BASE, json=body)
    return r, time.monotonic() - t0


def main():
    msgs = [{"role": "user", "content": (
        "Investigate why this project's API is occasionally slow. "
        "1) read app.py routes 2) check debug.log slow requests "
        "3) run tests 4) give a conclusion. "
        "Every step must call a tool, do not guess.")}]
    calls_total = 0
    slowest = 0.0
    for step in range(1, 11):
        if step >= 4:
            # 真实客户端在工具已够用时会把工具摘掉，逼模型给结论。
            # 压测验证的是“给出结论、不停住”，不是“无限调工具”。
            r, dt = post(msgs, tools=None)
        else:
            r, dt = post(msgs)
        slowest = max(slowest, dt)
        if r.status_code != 200:
            print("  [%d] HTTP %s  %.1fs  %r" % (step, r.status_code, dt, r.text[:150]))
            print("RESULT: FAIL (non-200)")
            return 1
        msg = r.json()["choices"][0]["message"]
        content = msg.get("content") or ""
        calls = msg.get("tool_calls") or []
        print("  [%d] %.1fs  content=%dch calls=%d %r"
              % (step, dt, len(content), len(calls),
                 (content or (calls[0]["function"]["name"] if calls else ""))[:55]))
        if not calls:
            print("  final answer %d chars" % len(content))
            print("  工具调用合计 %d 次，最慢单次 %.1fs，上下文 %d 条"
                  % (calls_total, slowest, len(msgs)))
            ok = bool(content.strip())
            print("RESULT:", "PASS" if ok else "FAIL")
            return 0 if ok else 1
        calls_total += len(calls)
        msgs.append({"role": "assistant", "content": content, "tool_calls": calls})
        for c in calls:
            fn = c["function"]["name"]
            try:
                args = json.loads(c["function"]["arguments"])
            except Exception:
                args = {}
            if fn == "read":
                result = FAKE_LOG if "log" in str(args.get("path", "")) else FAKE_SRC
            else:
                result = "Tests: 12 passed, 0 failed in 1.4s"
            msgs.append({"role": "tool", "tool_call_id": c["id"],
                         "name": fn, "content": result})
    print("RESULT: FAIL (10 steps without conclusion)")
    return 1


raise SystemExit(main())
