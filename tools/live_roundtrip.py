# -*- coding: utf-8 -*-
"""真实端点回归：普通聊天长回答 + 完整工具往返（流式，和 OpenCode 同样的用法）。

关注两件事：
  1) 答复能完整结束（有 finish_reason、有 [DONE]，不是半截就停）；
  2) 没有出现“本来答完了却被续跑”的误判。
"""
import json
import time

import httpx

BASE = "http://127.0.0.1:8787/v1"
MODEL = "DeepSeek-V4.1-Flash"

TOOLS = [{"type": "function", "function": {
    "name": "run",
    "description": "在本机执行一条 PowerShell 命令并返回输出",
    "parameters": {"type": "object",
                   "properties": {"command": {"type": "string"}},
                   "required": ["command"]}}}]


async def stream_once(messages, tools=None):
    body = {"model": MODEL, "stream": True, "messages": messages}
    if tools:
        body["tools"] = tools
    text, calls, finish = "", [], None
    gaps, prev, t0 = [], time.monotonic(), time.monotonic()
    async with httpx.AsyncClient(timeout=300) as c:
        async with c.stream("POST", BASE + "/chat/completions", json=body) as r:
            if r.status_code != 200:
                return {"http": r.status_code, "body": (await r.aread())[:300]}
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if "error" in obj:
                    return {"error": obj["error"]}
                for ch in obj.get("choices") or []:
                    d = ch.get("delta") or {}
                    piece = d.get("content") or ""
                    if piece:
                        now = time.monotonic()
                        gaps.append(now - prev)
                        prev = now
                        text += piece
                    for x in d.get("tool_calls") or []:
                        calls.append(x)
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
    return {"text": text, "calls": calls, "finish": finish,
            "elapsed": round(time.monotonic() - t0, 1),
            "max_gap": round(max(gaps or [0]), 1)}


async def main():
    print("== A 普通聊天长回答")
    a = await stream_once([{"role": "user", "content":
        "请写一篇 800 字左右的说明，讲清楚 TCP 三次握手和四次挥手，"
        "包括每一步的报文、状态变化和为什么需要四次挥手。"}])
    print("finish=%s chars=%d 用时=%ss 最大间隔=%ss" % (
        a.get("finish"), len(a.get("text") or ""), a.get("elapsed"), a.get("max_gap")))
    print("结尾:", repr((a.get("text") or "")[-60:]))

    print("\n== B 工具往返（流式）")
    msgs = [{"role": "user", "content":
             "用 run 工具列出当前目录（E:\\agents\\opencode\\反代genAI）下 .py 文件的数量，"
             "然后只回答一个数字。必须真的执行命令，不要猜。"}]
    b1 = await stream_once(msgs, TOOLS)
    print("第1轮 finish=%s 用时=%ss calls=%d" % (
        b1.get("finish"), b1.get("elapsed"), len(b1.get("calls") or [])))
    for x in b1.get("calls") or []:
        print("  call:", (x.get("function") or {}).get("name"),
              (x.get("function") or {}).get("arguments"))
    if not b1.get("calls"):
        print("  第1轮没有工具调用，正文:", repr((b1.get("text") or "")[:200]))
        return

    import subprocess
    args = json.loads(b1["calls"][0]["function"]["arguments"])
    out = subprocess.run(["powershell", "-NoProfile", "-Command", args["command"]],
                         capture_output=True, text=True, timeout=120)
    result = (out.stdout or "") + (out.stderr or "")
    print("  本地执行输出:", repr(result[:200]))

    msgs = msgs + [
        {"role": "assistant", "content": None, "tool_calls": [b1["calls"][0]]},
        {"role": "tool", "tool_call_id": b1["calls"][0].get("id", "c1"),
         "content": result[:4000]},
    ]
    b2 = await stream_once(msgs, TOOLS)
    print("第2轮 finish=%s 用时=%ss calls=%d" % (
        b2.get("finish"), b2.get("elapsed"), len(b2.get("calls") or [])))
    print("  最终答复:", repr((b2.get("text") or "")[:200]))


import asyncio
asyncio.run(main())
