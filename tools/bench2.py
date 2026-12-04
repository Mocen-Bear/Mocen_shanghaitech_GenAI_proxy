"""补测：1) 多轮工具循环（Agent 的关键能力）2) 被限流的模型重试"""
import json
import re
import time

import httpx

BASE = "http://127.0.0.1:8787/v1"
TOOLS = [{"type": "function", "function": {
    "name": "shell", "description": "在 Windows 上执行 PowerShell 命令",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                   "required": ["command"]}}}]


def call(model, msgs, tools=None, max_tokens=1024, tries=4, wait=20):
    body = {"model": model, "messages": msgs, "stream": False, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
    last = ""
    for i in range(tries):
        t0 = time.time()
        try:
            r = httpx.post(f"{BASE}/chat/completions", json=body, timeout=300)
        except Exception as e:
            last = f"EXC {e}"
        else:
            dt = round(time.time() - t0, 1)
            if r.status_code == 200:
                return {"ok": True, "dt": dt, "msg": r.json()["choices"][0]["message"]}
            last = f"HTTP {r.status_code} {r.text[:80]}"
            if "限流" in r.text:
                print(f"    (限流，等 {wait}s 重试 {i + 1}/{tries})", flush=True)
                time.sleep(wait)
                continue
        if i + 1 < tries:
            time.sleep(wait)
    return {"ok": False, "dt": 0, "err": last}


FAKE_RESULT = "a.py\nb.py\nc.py\nd.py\ne.py"


def agent_loop(model):
    """第一轮：要求调工具；第二轮：把工具结果塞回去，看它能否据此作答"""
    msgs = [{"role": "user", "content": "统计当前目录下有多少个 .py 文件。请先调用 shell 工具查看。"}]
    r1 = call(model, msgs, TOOLS, 600)
    if not r1["ok"]:
        return "ERR", r1["err"][:70], 0
    tc = r1["msg"].get("tool_calls")
    if not tc:
        return "第1轮没调工具", (r1["msg"].get("content") or "")[:50].replace("\n", " "), r1["dt"]

    msgs += [
        {"role": "assistant", "content": None, "tool_calls": tc},
        {"role": "tool", "tool_call_id": tc[0].get("id", "call_1"), "name": "shell", "content": FAKE_RESULT},
        {"role": "user", "content": "根据上面的工具结果回答：有几个 .py 文件？只回答数字。"},
    ]
    r2 = call(model, msgs, TOOLS, 400)
    if not r2["ok"]:
        return "第2轮失败", r2["err"][:70], r1["dt"]
    txt = (r2["msg"].get("content") or "").strip()
    if r2["msg"].get("tool_calls"):
        return "第2轮又去调工具（没利用结果）", txt[:40], r1["dt"] + r2["dt"]
    ok = bool(re.search(r"\b5\b|五", txt))
    return ("通过" if ok else "答错"), txt[:60].replace("\n", " "), round(r1["dt"] + r2["dt"], 1)


print("=== 多轮工具循环 ===", flush=True)
for m in ("deepseek-pro", "kimi", "qwen-instruct", "chatglm"):
    verdict, detail, dt = agent_loop(m)
    print(f"{m:15s} {verdict:24s} {detail}  ({dt}s)", flush=True)
    time.sleep(3)

print("\n=== chatglm 单独复测（拉长间隔避开限流）===", flush=True)
time.sleep(15)
for name, msgs, tools, mt in [
    ("工具调用", [{"role": "user", "content": "我想看当前目录，请调用 shell 工具执行 Get-Location。"}], TOOLS, 600),
    ("逻辑题", [{"role": "user", "content":
                 "三个人 A、B、C。A 说：B 是骗子。B 说：C 是骗子。C 说：A 和 B 都是骗子。"
                 "骑士永远说真话，骗子永远说假话。最后一行只写 `答案：A=骑士/骗子, B=骑士/骗子, C=骑士/骗子`"}], None, 600),
]:
    r = call("chatglm", msgs, tools, mt, tries=3, wait=30)
    if r["ok"]:
        msg = r["msg"]
        if msg.get("tool_calls"):
            print(f"{name}: 调用了 {msg['tool_calls'][0]['function']['name']}  ({r['dt']}s)")
        else:
            print(f"{name}: {(msg.get('content') or '')[:100]}  ({r['dt']}s)")
    else:
        print(f"{name}: 失败 {r['err']}")
    time.sleep(8)
