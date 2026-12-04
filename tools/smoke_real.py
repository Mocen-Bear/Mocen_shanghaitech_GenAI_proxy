"""对真实运行中的代理（127.0.0.1:8787）做一轮冒烟：
1) 工具调用：应返回标准 tool_calls
2) 工具结果回传后：应继续推进（要么再调工具，要么给最终答复）
3) 计划句：应被自动续跑，不会只回一句“我先看一下”就结束

跑法：python smoke_real.py
"""
import json
import sys
import time

import httpx

BASE = "http://127.0.0.1:8787"
MODEL = "DeepSeek-V4.1-Flash"
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "读取一个文件的指定行范围",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "offset": {"type": "integer", "description": "起始行"},
                    "limit": {"type": "integer", "description": "行数"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "列出一个目录下的文件",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
]

FAILS = []


def check(label, cond, extra=""):
    print(("  PASS " if cond else "  FAIL ") + label + (("   " + str(extra)) if extra and not cond else ""))
    if not cond:
        FAILS.append(label)


def ask(client, messages, tools=None, stream=False, timeout=180):
    body = {"model": MODEL, "messages": messages, "stream": stream}
    if tools:
        body["tools"] = tools
    t0 = time.time()
    r = client.post("/v1/chat/completions", json=body, timeout=timeout)
    dt = time.time() - t0
    try:
        data = r.json()
    except Exception:
        data = {"raw": r.text[:400]}
    return r.status_code, data, dt


def first_choice(data):
    try:
        return data["choices"][0]["message"]
    except Exception:
        return {}


def main():
    with httpx.Client(base_url=BASE) as c:
        h = c.get("/health", timeout=10).json()
        print("代理版本:", h.get("version"), " token:", (h.get("token") or {}).get("state"))

        print("\n[1] 工具调用")
        st, data, dt = ask(c, [{"role": "user",
                                "content": "用 read 工具读 E:/agents/opencode/反代genAI/proxy.py 的前 20 行"}], TOOLS)
        m = first_choice(data)
        calls = m.get("tool_calls") or []
        check("HTTP 200", st == 200, st)
        check("返回 tool_calls", bool(calls), json.dumps(data, ensure_ascii=False)[:200])
        check("工具名合法", (not calls) or calls[0]["function"]["name"] in {"read", "list_dir"},
              calls[0]["function"]["name"] if calls else "")
        print("        耗时 %.1fs" % dt)

        if not calls:
            print("\n工具调用都没拿到，后面两步跳过")
            return finish()

        call = calls[0]
        print("\n[2] 回传工具结果后继续推进")
        msgs = [{"role": "user", "content": "用 read 工具读 E:/agents/opencode/反代genAI/proxy.py 的前 20 行"},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": call["id"], "type": "function",
                                 "function": {"name": call["function"]["name"],
                                              "arguments": call["function"]["arguments"]}}]},
                {"role": "tool", "tool_call_id": call["id"],
                 "content": "1: import base64\n2: import json\n3: import os\n4: from fastapi import FastAPI"}]
        st, data, dt = ask(c, msgs, TOOLS)
        m = first_choice(data)
        more = m.get("tool_calls") or []
        text = m.get("content") or ""
        check("HTTP 200", st == 200, st)
        progressed = bool(more) or len(text) >= 40
        check("没有又空转（有后续调用或实质答复）", progressed,
              "calls=%d text=%r" % (len(more), text[:120]))
        print("        耗时 %.1fs  %s" % (dt, "继续调工具" if more else "给了答复"))

        print("\n[3] 计划句必须被自动续跑")
        st, data, dt = ask(c, [{"role": "user",
                                "content": "把 proxy.py 里所有 TODO 都找出来，然后逐个改好"}], TOOLS)
        m = first_choice(data)
        text = (m.get("content") or "").strip()
        calls = m.get("tool_calls") or []
        plan_only = bool(text) and not calls and len(text) < 80
        check("HTTP 200", st == 200, st)
        check("没有只回一句计划就结束", not plan_only, repr(text[:150]))
        print("        耗时 %.1fs  类型=%s" % (dt, "tool_calls" if calls else "文字答复(%d 字)" % len(text)))

    return finish()


def finish():
    print()
    if FAILS:
        print("RESULT: %d 项失败 -> %s" % (len(FAILS), FAILS))
        return 1
    print("RESULT: ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
