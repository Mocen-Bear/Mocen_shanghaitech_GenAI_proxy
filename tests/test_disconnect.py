"""离线验证：客户端中途断开时，上游连接和并发名额必须被释放。

以前出错/重试的路径没有显式关闭上游流，靠 GC 兜底；一旦没及时回收，
4 个并发名额被占满，之后所有请求都会卡住。这里用真实 uvicorn 复现“提前断开”。
"""
import asyncio
import json

import httpx
import uvicorn

import proxy


async def slow_up(payload):
    yield {"choices": [{"delta": {"role": "assistant", "content": ""}}]}
    for i in range(300):
        await asyncio.sleep(0.02)
        yield {"choices": [{"delta": {"content": "x"}}]}


async def error_up(payload):
    yield {"__error__": "HTTP 500: 上游炸了"}
    return


async def wait_zero(timeout=6):
    for _ in range(int(timeout / 0.05)):
        if proxy.STATS["upstreamActive"] == 0:
            return True
        await asyncio.sleep(0.05)
    return False


async def main():
    original = proxy._upstream_stream
    body = {"model": "DeepSeek-V4.1-Flash", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}

    # ---- 1) 早期错误路径：必须释放名额 ----
    proxy._upstream_stream = error_up
    transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/v1/chat/completions", json=body)
    print("早期错误:", r.status_code, "| 并发名额已释放:", await wait_zero())

    # ---- 2) 客户端提前断开：必须释放名额 ----
    proxy._upstream_stream = slow_up
    cfg = uvicorn.Config(proxy.app, host="127.0.0.1", port=8799,
                         log_level="error", access_log=False)
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        await asyncio.sleep(0.05)
        if server.started:
            break
    print("测试服务器已启动:", server.started)

    async with httpx.AsyncClient(base_url="http://127.0.0.1:8799", timeout=10) as c:
        got = 0
        async with c.stream("POST", "/v1/chat/completions", json=body) as r:
            async for chunk in r.aiter_text():
                if chunk.strip():
                    got += 1
                if got >= 3:
                    break          # 模拟用户按 Esc / 关窗口
        print("收到分片后主动断开:", got)
        await asyncio.sleep(0.3)
        released = await wait_zero()
        print("断开后并发名额已释放:", released,
              "| upstreamActive =", proxy.STATS["upstreamActive"])

        # 断开后代理必须还能继续服务
        async with c.stream("POST", "/v1/chat/completions", json=body) as r2:
            first = ""
            async for chunk in r2.aiter_text():
                first = chunk
                break
        print("断开后仍可继续请求:", bool(first.strip()))

    proxy._upstream_stream = original
    server.should_exit = True
    await task


asyncio.run(main())
