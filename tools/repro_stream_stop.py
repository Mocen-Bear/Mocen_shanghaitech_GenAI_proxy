# -*- coding: utf-8 -*-
"""复现：普通聊天（非工具）请求校内 DeepSeek-V4.1-Flash，看流是不是中途断。"""
import json
import time

import httpx

BASE = "http://127.0.0.1:8787/v1"
MODEL = "DeepSeek-V4.1-Flash"

PROMPTS = [
    "写一段 300 字左右的说明，介绍 Python 的浅拷贝和深拷贝的区别，要举例子。",
    "请详细解释一下 HTTP/2 多路复用是怎么工作的，大概 400 字。",
    "用中文写一篇短文，讲讲为什么流式输出对用户体验重要，200 字。",
]


async def one(prompt):
    body = {"model": MODEL, "stream": True,
            "messages": [{"role": "user", "content": prompt}]}
    chunks, chars = 0, 0
    finish = None
    gap_max = 0.0
    prev = t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=180) as c:
        async with c.stream("POST", BASE + "/chat/completions", json=body) as r:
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
                for ch in obj.get("choices") or []:
                    delta = ch.get("delta") or {}
                    piece = delta.get("content") or ""
                    if piece:
                        now = time.monotonic()
                        chunks += 1
                        chars += len(piece)
                        gap_max = max(gap_max, now - prev)
                        prev = now
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
    print("finish=%s chunks=%d chars=%d 用时=%.1fs 最大间隔=%.1fs" % (
        finish, chunks, chars, time.monotonic() - t0, gap_max))


async def main():
    import asyncio
    for p in PROMPTS:
        print("PROMPT:", p[:40])
        try:
            await one(p)
        except Exception as exc:
            print("EXC", type(exc).__name__, str(exc)[:160])


import asyncio
asyncio.run(main())
