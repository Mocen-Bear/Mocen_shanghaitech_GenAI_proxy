"""验证：上游一直返回空内容时，代理会用“不带工具的收尾请求”拿回正文，
而不是把一串空回复重试到底、最后甩一个错误给用户。

复现 debug.log 17:19-17:22 那次事故：
  82 条消息的会话，带工具请求连续 8 次返回 finish_reason=stop 且正文为空，
  代理足足等了 60-77 秒，最后用户只看到一条错误，界面像停住了一样。
"""
import asyncio

import httpx

import proxy

# 离线测试用假 token，避免缺 token.txt 时被鉴权逻辑拦成 401
proxy.TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjQxMDI0NDQ4MDB9.x"
proxy.load_token = lambda force=False: proxy.TOKEN

TOOLS = [{"type": "function", "function": {
    "name": "read", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]

BASE = {"model": "DeepSeek-V4.1-Flash", "stream": False,
        "messages": [
            {"role": "user", "content": "把刚才那个文件建好"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "read", "arguments": '{"path":"a.py"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "read",
             "content": "Created file successfully: a.py"},
        ],
        "tools": TOOLS}


def text_reply(s):
    return [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": s}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"__done__": True},
    ]


def empty_reply():
    return [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"__done__": True},
    ]


class FakeUp:
    """带工具 -> 永远空；不带工具 -> 给出总结正文。"""

    def __init__(self):
        self.calls = 0
        self.tool_calls = 0

    def __call__(self, payload):
        self.calls += 1
        has_tools = any("可用工具" in str(m.get("content") or "")
                        for m in payload.get("messages") or [])
        if has_tools:
            self.tool_calls += 1
            return self._gen(empty_reply())
        return self._gen(text_reply("文件 a.py 已经创建好了，内容为空，可以直接继续下一步。"))

    async def _gen(self, reply):
        for obj in reply:
            yield obj


async def post(body, fake):
    old = proxy.upstream_stream
    proxy.upstream_stream = fake
    try:
        transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 7))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.post("/v1/chat/completions", json=body)
    finally:
        proxy.upstream_stream = old


async def main():
    fake = FakeUp()
    r = await post(dict(BASE), fake)
    txt = ""
    if r.status_code == 200:
        txt = r.json()["choices"][0]["message"].get("content") or ""
    ok = r.status_code == 200 and "a.py" in txt
    print("空流->收尾请求拿回正文:", "PASS" if ok else "FAIL")
    print("  status =", r.status_code, "| 总请求 =", fake.calls,
          "| 带工具的空请求 =", fake.tool_calls)
    print("  正文 =", repr(txt[:60]))

    # 2) 上游 502 也要重打，而不是立刻报错
    class Flaky502(FakeUp):
        def __call__(self, payload):
            self.calls += 1
            if self.calls == 1:
                async def gen():
                    yield {"__error__": "模型请求失败，上游状态码:502"}
                return gen()
            return self._gen(text_reply("已经处理完了。"))

    fake2 = Flaky502()
    r2 = await post(dict(BASE), fake2)
    txt2 = (r2.json()["choices"][0]["message"].get("content") or "") if r2.status_code == 200 else ""
    ok2 = r2.status_code == 200 and "处理完" in txt2
    print("502 自动重试:", "PASS" if ok2 else "FAIL", "| status =", r2.status_code,
          "| 请求数 =", fake2.calls)

    # 3) 历史一长就回空 -> 减负重来（_slim_context）应该先把上下文砍小，
    #    于是同一个任务能继续往下做，根本不需要拖到“极简兜底”。
    class OnlyLong(FakeUp):
        """上下文超过 8 条就回空；砍短之后就给正文。"""

        def __call__(self, payload):
            self.calls += 1
            msgs = payload.get("messages") or []
            if len(msgs) > 8:
                return self._gen(empty_reply())
            return self._gen(text_reply("减负后已经完成：文件创建好了。"))

    long_msgs = [{"role": "user", "content": "帮我建文件"}]
    for i in range(8):
        long_msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "c%d" % i, "type": "function",
             "function": {"name": "read", "arguments": '{"path":"a.py"}'}}]})
        long_msgs.append({"role": "tool", "tool_call_id": "c%d" % i, "name": "read",
                          "content": "Created file successfully: a.py"})
    long_msgs.append({"role": "user", "content": "好了吗？"})

    fake3 = OnlyLong()
    r3 = await post(dict(BASE, messages=long_msgs), fake3)
    txt3 = (r3.json()["choices"][0]["message"].get("content") or "") if r3.status_code == 200 else ""
    ok3 = r3.status_code == 200 and "减负后已经完成" in txt3
    print("长历史减负重来:", "PASS" if ok3 else "FAIL", "| status =", r3.status_code,
          "| 请求数 =", fake3.calls)
    print("  正文 =", repr(txt3[:50]))

    return 0 if (ok and ok2 and ok3) else 1


raise SystemExit(asyncio.run(main()))
