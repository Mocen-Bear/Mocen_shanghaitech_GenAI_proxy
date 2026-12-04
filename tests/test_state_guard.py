"""离线验证：state.json 原子写/损坏恢复、非法 JSON 请求、未捕获异常返回 JSON。

全部在临时目录里跑，不碰真实 state.json，也不联网。
"""
import json
import os
import tempfile

TMP = tempfile.mkdtemp(prefix="genai_state_")
STATE = os.path.join(TMP, "state.json")
os.environ["GENAI_STATE_FILE"] = STATE
os.environ["GENAI_TOKEN_FILE"] = os.path.join(TMP, "token.txt")

import tokenutil          # noqa: E402
import token_refresh      # noqa: E402

print("临时目录:", TMP)

# 1) 原子写 + 自动备份
tokenutil.write_json_atomic(STATE, {"cookies": [{"name": "a", "value": "1"}]})
print("首次写:", json.load(open(STATE, encoding="utf-8"))["cookies"][0]["name"],
      "| bak 存在:", os.path.exists(STATE + ".bak"))

tokenutil.write_json_atomic(STATE, {"cookies": [{"name": "b", "value": "2"}]})
print("二次写:", json.load(open(STATE, encoding="utf-8"))["cookies"][0]["name"],
      "| bak 内容:", json.load(open(STATE + ".bak", encoding="utf-8"))["cookies"][0]["name"])

# 2) 主文件损坏 -> 读取时回退到 bak
with open(STATE, "w", encoding="utf-8") as f:
    f.write("{broken json")
obj, used = tokenutil.load_json_with_bak(STATE)
print("损坏回退读取:", obj["cookies"][0]["name"], "| 用了:", os.path.basename(used))

# 3) ensure_state() 用 bak 覆盖修好坏文件
ok = token_refresh.ensure_state()
print("ensure_state 修复:", ok,
      "| 现在内容:", json.load(open(STATE, encoding="utf-8"))["cookies"][0]["name"])

# 4) 主文件整个删掉 -> 从 bak 恢复
os.remove(STATE)
print("删掉主文件后 ensure_state:", token_refresh.ensure_state(),
      "| 文件回来了:", os.path.exists(STATE))

# 5) 代理：非法 JSON 应返回 400 而不是 500
import asyncio

import httpx

import proxy


async def post(raw, raise_exc=True):
    transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 5555),
                                    raise_app_exceptions=raise_exc)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/v1/chat/completions", content=raw,
                         headers={"content-type": "application/json"})
        return r


async def main():
    r = await post(b"{not json")
    print("非法 JSON:", r.status_code, r.json()["error"]["message"][:24])

    # messages 给个非法类型，触发未捕获异常 -> 应返回 JSON 500
    bad = json.dumps({"model": "DeepSeek-V4.1-Flash", "messages": 5}).encode()
    r = await post(bad, raise_exc=False)
    body = r.json()
    print("内部异常:", r.status_code, "content-type:", r.headers.get("content-type"),
          "|", body["error"]["message"][:40])


asyncio.run(main())

# 6) pythonw 下 sys.stdout 为 None 时，token_refresh.log 不能抛异常
import sys as _sys

token_refresh.LOG = os.path.join(TMP, "tr.log")
_real_out, _real_err = _sys.stdout, _sys.stderr
_sys.stdout = None
_sys.stderr = None
try:
    token_refresh.log("no-stdout 写日志")
    ok = True
except Exception as e:
    ok = False
    print("no-stdout 写日志失败:", e)
finally:
    _sys.stdout, _sys.stderr = _real_out, _real_err

print("pythonw 无 stdout 写日志:", ok and os.path.exists(token_refresh.LOG))
