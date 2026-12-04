# -*- coding: utf-8 -*-
"""Focused recheck: was the gateway DS long-extraction result a real miss or a token-budget cutoff?"""
import asyncio
import json
import time

import httpx

import bench_all as old

PROMPT = old.LONG_TEXT + "\n求本次发票设备本体金额合计。只输出整数，不加千位分隔。"


async def one(client, base, key, model, max_tokens):
    body = {"model": model, "messages": [{"role": "user", "content": PROMPT}],
            "stream": True, "max_tokens": max_tokens}
    text = ""
    finish = None
    t0 = time.monotonic()
    async with client.stream("POST", base + "/chat/completions", json=body,
                             headers={"Authorization": "Bearer " + key}) as r:
        if r.status_code != 200:
            return {"http": r.status_code, "text": (await r.aread()).decode("utf-8", "ignore")[:200]}
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            obj = json.loads(data)
            for ch in obj.get("choices") or []:
                text += (ch.get("delta") or {}).get("content") or ""
                finish = ch.get("finish_reason") or finish
    return {"http": 200, "finish": finish, "seconds": round(time.monotonic() - t0, 1),
            "has_answer": "45380" in text.replace(",", ""), "tail": text[-160:]}


async def main():
    async with httpx.AsyncClient(timeout=180) as c:
        for model, base, key in [
            ("deepseek-v4.1-flash", old.SG[0], old.SG[1]),
            ("DeepSeek-V4.1-Flash", old.PROXY, "dummy"),
        ]:
            for mt in (1200, 4000):
                print(model, "max_tokens=", mt, await one(c, base, key, model, mt), flush=True)


asyncio.run(main())
