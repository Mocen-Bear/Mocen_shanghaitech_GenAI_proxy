# -*- coding: utf-8 -*-
"""Inspect the raw delta fields the gateway DS emits for the long task."""
import asyncio
import json

import httpx

import bench_all as old

PROMPT = old.LONG_TEXT + "\n求本次发票设备本体金额合计。只输出整数，不加千位分隔。"


async def main():
    body = {"model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": PROMPT}],
            "stream": True, "max_tokens": 4000}
    content = reasoning = ""
    finish = None
    keys = set()
    async with httpx.AsyncClient(timeout=180) as c:
        async with c.stream("POST", old.SG[0] + "/chat/completions", json=body,
                            headers={"Authorization": "Bearer " + old.SG[1]}) as r:
            print("http", r.status_code)
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                obj = json.loads(data)
                for ch in obj.get("choices") or []:
                    d = ch.get("delta") or {}
                    keys.update(d)
                    content += d.get("content") or ""
                    reasoning += d.get("reasoning_content") or d.get("reasoning") or ""
                    finish = ch.get("finish_reason") or finish
    print("delta keys:", sorted(keys))
    print("finish:", finish, "content_len:", len(content), "reasoning_len:", len(reasoning))
    print("content tail:", repr(content[-200:]))
    print("reasoning tail:", repr(reasoning[-300:]))


asyncio.run(main())
