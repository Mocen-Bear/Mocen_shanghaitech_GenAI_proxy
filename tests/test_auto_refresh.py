"""离线验证：上游报凭证失效时，代理自动续期并用新 token 重试一次。

不联网、不真的开浏览器：把 spawn_auto_refresh / wait_new_token 换成本地假实现。
"""
import asyncio

import httpx

import proxy

CALLS = {"n": 0}
FAIL_REFRESH = {"v": False}


async def fake_up(payload):
    CALLS["n"] += 1
    if CALLS["n"] == 1:
        yield {"__error__": 'HTTP 401: {"success":false,"message":"token已失效，请重新登录"}'}
        return
    yield {"choices": [{"delta": {"role": "assistant", "content": ""}}]}
    yield {"choices": [{"delta": {"content": "续期后成功"}}]}
    yield {"__done__": True}


def fake_spawn():
    return True


async def fake_wait(old, timeout=100):
    return not FAIL_REFRESH["v"]


async def post(body):
    transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.post("/v1/chat/completions", json=body)


async def main():
    proxy._upstream_stream = fake_up
    proxy.spawn_auto_refresh = fake_spawn
    proxy.wait_new_token = fake_wait
    proxy.can_auto_refresh = lambda: True

    base = {"model": "DeepSeek-V4.1-Flash", "stream": False,
            "messages": [{"role": "user", "content": "hi"}]}

    CALLS["n"] = 0
    r = await post(base)
    txt = r.json()["choices"][0]["message"]["content"] if r.status_code == 200 else r.text
    print("自动续期后重试:", r.status_code, txt, "| 上游调用次数", CALLS["n"])

    CALLS["n"] = 0
    FAIL_REFRESH["v"] = True
    r = await post(base)
    print("续期失败:", r.status_code, r.json()["error"]["message"][:36], "| 上游调用次数", CALLS["n"])

    print("凭证错误识别:",
          proxy.looks_auth_error("HTTP 401: token已失效"),
          proxy.looks_auth_error("HTTP 403: 权限不足"),
          proxy.looks_auth_error("HTTP 500: busy"))


asyncio.run(main())
