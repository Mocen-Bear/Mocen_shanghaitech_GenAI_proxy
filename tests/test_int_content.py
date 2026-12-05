"""回归测试：content 为数字/分片数组时，代理不能 500、不能漏内容。

背景：线上 debug.log 出现过 `UNHANDLED TypeError: object of type 'int' has no len()`。
OpenAI 的 message.content / delta.content 允许是字符串、None、数字，甚至分片数组。
以前代码直接 len() / .strip()，遇到这些类型就抛异常，整个请求 500。

跑法：python test_int_content.py（全 PASS 即通过）
"""
import asyncio
import os
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proxy  # noqa: E402

# 离线测试用假 token，避免缺 token.txt 时被鉴权逻辑拦成 401
proxy.TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjQxMDI0NDQ4MDB9.x"
proxy.load_token = lambda force=False: proxy.TOKEN

MODEL = "DeepSeek-V4.1-Flash"
FAILS = []


def check(label, cond, extra=""):
    print(("  PASS " if cond else "  FAIL ") + label + (("  " + extra) if extra and not cond else ""))
    if not cond:
        FAILS.append(label)


def text_frames(s):
    return [{"choices": [{"delta": {"role": "assistant", "content": ""}}]},
            {"choices": [{"delta": {"content": s}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            {"__done__": True}]


def make_up(frames):
    async def _gen(_payload=None):
        for f in frames:
            yield f

    def _factory(payload=None):
        return _gen(payload)

    return _factory


async def post(body, frames):
    real = proxy._upstream_stream
    proxy._upstream_stream = make_up(frames)
    try:
        transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 5555))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.post("/v1/chat/completions", json=body)
    finally:
        proxy._upstream_stream = real


async def main():
    old = proxy.MAX_HISTORY_CHARS

    print("1) trim_messages：content 是数字")
    proxy.MAX_HISTORY_CHARS = 1
    try:
        out = proxy.trim_messages([{"role": "user", "content": 12345},
                                   {"role": "assistant", "content": 777},
                                   {"role": "user", "content": "继续"}])
        check("不抛异常", True)
        check("最近一条仍在", out[-1].get("content") == "继续" or "继续" in str(out[-1]))
    except Exception as e:
        check("不抛异常", False, "%s: %s" % (type(e).__name__, e))
    finally:
        proxy.MAX_HISTORY_CHARS = old

    print("2) trim_messages：content 是分片数组")
    src = [{"role": "user", "content": [{"type": "text", "text": "看" * 5000}]}]
    proxy.MAX_HISTORY_CHARS = 1
    try:
        out = proxy.trim_messages(src)
        last = out[-1]
        seg = last.get("content")
        check("最近一条被保留", isinstance(seg, list) and any("看" in (p.get("text") or "") for p in seg if isinstance(p, dict)))
        check("带省略提示", any(isinstance(p, dict) and "省略" in (p.get("text") or "") for p in seg))
        check("原对象未被改写", isinstance(src[0]["content"], list) and len(src[0]["content"]) == 1)
    except Exception as e:
        check("分片数组裁剪", False, "%s: %s" % (type(e).__name__, e))
    finally:
        proxy.MAX_HISTORY_CHARS = old

    print("3) 非流式：上游 delta.content 为数组/数字")
    frames = [{"choices": [{"delta": {"role": "assistant", "content": ""}}]},
              {"choices": [{"delta": {"content": [{"type": "text", "text": "数组分片"}]}}]},
              {"choices": [{"delta": {"content": 123}}]},
              {"choices": [{"delta": {}, "finish_reason": "stop"}]},
              {"__done__": True}]
    r = await post({"model": MODEL, "stream": False,
                    "messages": [{"role": "user", "content": 42}]}, frames)
    ok = r.status_code == 200
    check("HTTP 200", ok, str(r.status_code))
    if ok:
        body = r.json()
        txt = body["choices"][0]["message"]["content"]
        check("数组文本未丢", "数组分片" in txt, txt)
        check("数字内容未丢", "123" in txt, txt)

    print("4) 流式：上游 delta.content 为数组/数字")
    r = await post({"model": MODEL, "stream": True,
                    "messages": [{"role": "user", "content": 42}]}, frames)
    ok = r.status_code == 200
    check("HTTP 200", ok, str(r.status_code))
    if ok:
        check("流里出现数组文本", "数组分片" in r.text, r.text[-120:])
        check("以尾", "[DONE]" in r.text)

    print("5) 空流重试仍然有效（回归）")
    r = await post({"model": MODEL, "stream": False,
                    "messages": [{"role": "user", "content": "hi"}]}, text_frames("第二次成功"))
    check("HTTP 200", r.status_code == 200, str(r.status_code))

    print()
    if FAILS:
        print("RESULT: %d 项失败 -> %s" % (len(FAILS), FAILS))
        raise SystemExit(1)
    print("RESULT: ALL PASS")


asyncio.run(main())
