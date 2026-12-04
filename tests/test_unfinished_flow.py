"""端到端回归：半句话/半截流/只说不做，必须自动续跑，不能静默停住。

用假的 _upstream_stream 控制上游，不发真实请求。
"""
import asyncio
import json
from unittest.mock import patch

import httpx

import proxy

BASE = {"model": "DeepSeek-V4.1-Flash", "stream": True,
        "messages": [{"role": "user", "content": "帮我看看项目里的测试"}]}
TOOLS = [{"type": "function", "function": {
    "name": "read", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]


def text_frame(text):
    return {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


def finish_frame():
    return {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}


def done():
    return {"__done__": True}


async def call(body, upstream, extra_patches=None):
    transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 1))
    patches = [patch.object(proxy, "token_state", return_value={"present": True}),
               patch.object(proxy, "FIRST_BYTE_WAIT", .5),
               patch.object(proxy, "_upstream_stream", upstream)]
    for p in (extra_patches or []):
        patches.append(p)
    for p in patches:
        p.start()
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as c:
            return await c.post("/v1/chat/completions", json=body)
    finally:
        for p in patches:
            p.stop()


async def checks():
    # A. 普通聊天：先回一句计划句，再续跑出真正答案
    calls = {"n": 0}

    async def plain(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            yield text_frame("我先看一下测试目录。")
            yield finish_frame()
            yield done()
        else:
            yield text_frame("目录里只有 a.py，没有测试文件。")
            yield finish_frame()
            yield done()

    before = proxy.STATS["autoContinues"]
    r = await call(BASE, plain)
    assert r.status_code == 200, r.text
    assert "我先看一下测试目录。" in r.text and "没有测试文件" in r.text, r.text
    assert r.text.count("[DONE]") == 1, r.text
    assert r.text.count('"finish_reason": "stop"') == 1, r.text
    assert proxy.STATS["autoContinues"] == before + 1, proxy.STATS
    print("PASS A: 普通聊天计划句自动续跑，只收尾一次")

    # B. 普通聊天：流被截断（没有完成标记），续跑把后半段补上
    calls["n"] = 0

    async def cut(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            yield text_frame("第一部分：先检查依赖，")
            yield {"__truncated__": True}
        else:
            yield text_frame("再运行测试。全部通过。")
            yield finish_frame()
            yield done()

    r = await call(BASE, cut)
    assert "第一部分" in r.text and "全部通过" in r.text, r.text
    assert '"error"' not in r.text, r.text
    assert r.text.count("[DONE]") == 1
    print("PASS B: 半截流自动续跑，不再把半截当成品")

    # C. 工具请求：只说不做（还带句号），必须逼出真正的 tool_call
    calls["n"] = 0

    async def plan_then_call(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            yield text_frame("我改用 edit 工具直接修改，避免 shell 引号问题。")
            yield finish_frame()
            yield done()
        else:
            yield text_frame('<tool_call>{"name": "read", "arguments": {"path": "a.py"}}</tool_call>')
            yield finish_frame()
            yield done()

    r = await call(dict(BASE, stream=False, tools=TOOLS), plan_then_call)
    assert r.status_code == 200, r.text
    obj = r.json()
    msg = obj["choices"][0]["message"]
    assert msg.get("tool_calls"), r.text
    assert msg["tool_calls"][0]["function"]["name"] == "read"
    assert obj["choices"][0]["finish_reason"] == "tool_calls"
    print("PASS C: 工具请求的“我改用…”半句被拦下并续跑到真实调用")


asyncio.run(checks())
