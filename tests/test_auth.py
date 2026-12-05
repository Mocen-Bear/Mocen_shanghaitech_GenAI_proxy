"""验证：本机免 Key、其他电脑必须带 Key、/health 新字段。"""
import asyncio

import httpx

import proxy


async def main():
    # 离线自测：固定用一份临时 key，避免本机没有 proxy.key 时鉴权被整段跳过
    proxy.KEY_FILE = "_test_auth_key_"
    with open(proxy.KEY_FILE, "w", encoding="utf-8") as f:
        f.write("test-key-123456")
    key = proxy.current_key()
    print("proxy.key 已加载:", bool(key), "长度", len(key))

    async def req(client_host, headers=None, path="/v1/models"):
        transport = httpx.ASGITransport(app=proxy.app, client=(client_host, 5555))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.get(path, headers=headers or {})
            return r

    r = await req("127.0.0.1")
    print("本机无 Key:", r.status_code)
    r = await req("10.19.72.99")
    print("局域网无 Key:", r.status_code, r.json()["error"]["message"][:30])
    r = await req("10.19.72.99", {"Authorization": "Bearer " + key})
    print("局域网有 Key:", r.status_code, "模型数", len(r.json()["data"]))
    r = await req("10.19.72.99", {"x-api-key": key})
    print("局域网 x-api-key:", r.status_code)

    transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        h = await c.get("/health")
        d = h.json()
        print("health:", {k: d.get(k) for k in
                          ("pid", "uptimeSec", "authRequired", "tokenFileMtime", "lastError")})
        print("health.tray:", d.get("tray"))


asyncio.run(main())
import os as _os
try:
    _os.remove(proxy.KEY_FILE)
except OSError:
    pass
