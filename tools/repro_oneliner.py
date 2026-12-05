# -*- coding: utf-8 -*-
"""在带 tools 的请求里，如果模型只回一句纯文本，代理会怎么处理？

复现你在其他会话里看到的“回了一句就停”：
- 带 tools、长历史、模型只回一句说明；
- 观察代理是续跑、报错，还是把这句话当最终答复返回。
"""
import asyncio
import json
import time

import httpx

BASE = "http://127.0.0.1:8787/v1"
MODEL = "DeepSeek-V4.1-Flash"

TOOLS = [{"type": "function", "function": {
    "name": "lookup", "description": "读取票号库存",
    "parameters": {"type": "object", "properties": {"ticket": {"type": "string"}},
                   "required": ["ticket"]}}}]

CASES = {
    "工具栏已执行_只回一句": [
        {"role": "user", "content": "查票号 BX-17 的库存，再减去预留量 18，告诉我剩余。"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "lookup", "arguments": "{\"ticket\": \"BX-17\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "库存=73"},
    ],
    "用户提问_只回一句": [
        {"role": "user", "content": "帮我把项目里的测试跑一遍然后告诉我结果。"},
        {"role": "assistant", "content": "好的，我先看一下测试目录。"},
        {"role": "user", "content": "继续。"},
    ],
    "纯聊天_长答复": [
        {"role": "user", "content": "详细解释 Python GIL 的成因、影响和绕过方式，500 字以上。"},
    ],
}


async def one(name, messages):
    body = {"model": MODEL, "stream": True, "messages": messages,
            "tools": TOOLS, "tool_choice": "auto"}
    content, calls, finish = "", [], None
    t0 = time.monotonic()
    gaps, prev = [], t0
    async with httpx.AsyncClient(timeout=180) as c:
        async with c.stream("POST", BASE + "/chat/completions", json=body) as r:
            if r.status_code != 200:
                print(name, "HTTP", r.status_code, (await r.aread())[:200])
                return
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
                    d = ch.get("delta") or {}
                    if d.get("content"):
                        now = time.monotonic()
                        gaps.append(now - prev)
                        prev = now
                        content += d["content"]
                    for x in d.get("tool_calls") or []:
                        calls.append(x)
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
    print("\n== %s == finish=%s 用时=%.1fs 最大间隔=%.1fs" % (
        name, finish, time.monotonic() - t0, max(gaps or [0])))
    print("content(%d): %r" % (len(content), content[:300]))
    for x in calls:
        print("tool_call:", (x.get("function") or {}).get("name"),
              (x.get("function") or {}).get("arguments"))


async def main():
    for name, msgs in CASES.items():
        try:
            await one(name, msgs)
        except Exception as exc:
            print(name, "EXC", type(exc).__name__, str(exc)[:160])
        await asyncio.sleep(1)


asyncio.run(main())
