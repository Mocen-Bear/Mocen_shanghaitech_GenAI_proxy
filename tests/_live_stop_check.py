"""真实复现：把 debug.log 里停住的会话历史原样喂给线上代理，看它现在是否还会停。

场景 1（14:30:14）：历史里反复出现「我改用更稳的方式：直接读文件。」
场景 2（截图 14:32:13）：工具刚跑完，模型说「现在解压到 E 盘。」
"""
import json
import time

import httpx

URL = "http://127.0.0.1:8787/v1/chat/completions"
MODEL = "DeepSeek-V4.1-Flash"
TOOLS = [{"type": "function", "function": {
    "name": "read", "description": "读取文件",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}},
}]


def post(messages, tools=TOOLS):
    body = {"model": MODEL, "messages": messages, "stream": False, "max_tokens": 1024}
    if tools:
        body["tools"] = tools
    t0 = time.monotonic()
    with httpx.Client(timeout=300) as c:
        r = c.post(URL, json=body)
    return r, time.monotonic() - t0


def show(tag, r, dt):
    if r.status_code != 200:
        print("%s  HTTP %s  %.1fs  %s" % (tag, r.status_code, dt, r.text[:180]))
        return None
    msg = r.json()["choices"][0]["message"]
    content = (msg.get("content") or "").strip()
    calls = msg.get("tool_calls") or []
    print("%s  %.1fs  calls=%d  text=%r" % (tag, dt, len(calls),
          (content or ("[tool] " + calls[0]["function"]["name"]))[:120]))
    return content, calls


def scenario_repeat():
    print("== 场景 1：历史里反复复读同一句计划 ==")
    msgs = [{"role": "user", "content": "把这个仓库的登录自动化做好。"}]
    stuck = "我改用更稳的方式：直接读文件。"
    for _ in range(4):
        msgs.append({"role": "assistant", "content": stuck})
        msgs.append({"role": "user", "content": "继续"})
    r, dt = post(msgs)
    got = show("  结果", r, dt)
    if not got:
        return False
    content, calls = got
    ok = bool(calls) or (len(content) >= 40 and stuck not in content)
    print("  判定:", "PASS（继续推进/给出结论，没停在原句）" if ok else "FAIL（又停住了）")
    return ok


def scenario_pending():
    print("== 场景 2：工具刚跑完，模型说“现在解压到 E 盘。” ==")
    msgs = [
        {"role": "user", "content": "下载这个工具并解压到 E 盘。"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read", "arguments": "{\"path\":\"https://example.com/tool.zip\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "read",
         "content": "代理可用，下载很快就完成了（434.7 MB）。文件已保存到 E:\\downloads\\tool.zip"},
    ]
    r, dt = post(msgs)
    got = show("  结果", r, dt)
    if not got:
        return False
    content, calls = got
    stopped = (not calls) and ("解压到 E 盘" in content and len(content) < 60)
    print("  判定:", "FAIL（又说一句就停）" if stopped else "PASS")
    return not stopped


def main():
    ok1 = scenario_repeat()
    print()
    ok2 = scenario_pending()
    print()
    print("RESULT:", "PASS" if (ok1 and ok2) else "FAIL")
    return 0 if (ok1 and ok2) else 1


raise SystemExit(main())
