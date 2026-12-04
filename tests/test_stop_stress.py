"""压力回归：把日志里真实出现过的“说几句就停住”的句型全部喂一遍。

不发真实请求，全部用假上游驱动。目标是任何一条都不能原样当成最终答复返回。
"""
import asyncio

import httpx
from unittest.mock import patch

import proxy

BASE = {"model": "DeepSeek-V4.1-Flash", "stream": False,
        "messages": [{"role": "user", "content": "继续"}]}
TOOLS = [{"type": "function", "function": {
    "name": "read", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]

# 这些全部取自 debug.log 里真实停住的原文
STUCK_LINES = [
    "先别急着存。要自动登录，得先看清登录页实际长什么样、密码框在某个元素上——这一步得读现有代码。",
    "现在先让测试文件那行缩进错位的代码改好。",
    "我是 OpenAI 的大语言模型。",
    "我改用更稳的方式：直接读文件。",
    "重新跑一遍看看。",
    "再试一次。",
    "继续。",
    "先看一下配置。",
    "要确认这个参数，得先读源码。",
    "接下来我检查一下路由。",
    "暂时先跳过这一项。",
    # 以下是 2026-12-03 真实会话里停住的原文（QQ_2026-12-03_14-32-13.png）
    "代理可用，下载很快就完成了（434.7 MB）。现在解压到 E 盘。",
    "现在解压到 E 盘。",
    "下载完成，现在开始解压。",
    "已下载完成（434.7 MB），现在解压。",
]


def text_reply(s):
    return [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": s}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"__done__": True},
    ]


def tool_reply(name, args_json):
    s = '<tool_call>{"name": "%s", "arguments": %s}</tool_call>' % (name, args_json)
    return text_reply(s)


class FakeUp:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        reply = self.replies.pop(0)
        return self._gen(reply)

    async def _gen(self, reply):
        for obj in reply:
            yield obj


async def post(body, fake):
    old = proxy.upstream_stream
    proxy.upstream_stream = fake
    try:
        transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 9))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.post("/v1/chat/completions", json=body)
    finally:
        proxy.upstream_stream = old


async def one(line):
    """每个停住句后面都必须续跑到工具调用，不能原样返回。"""
    fake = FakeUp([text_reply(line), tool_reply("read", '{"path": "proxy.py"}')])
    r = await post(dict(BASE, tools=TOOLS), fake)
    obj = r.json()
    calls = obj["choices"][0]["message"].get("tool_calls") or []
    ok = r.status_code == 200 and bool(calls) and fake.calls == 2
    return ok, fake.calls, (calls[0]["function"]["name"] if calls else None)


async def exhausted(line):
    """就算一直不调工具，也绝不允许把原句当最终答复，更不允许出现“请回复继续”。

    新版的行为是：只要能推进就一直推进，只有连续复述同一句到阈值才收尾；
    收尾拿不到内容就报真错误。两种结局都可以，只有“原样返回 / 让用户点继续”不行。
    """
    fake = FakeUp([text_reply(line)] * 40)
    r = await post(dict(BASE, tools=TOOLS), fake)
    body = r.json()
    txt = (body["choices"][0]["message"].get("content") or "") if r.status_code == 200 else ""
    err = ((body.get("error") or {}).get("message") or "") if r.status_code >= 400 else ""
    joined = txt + err
    ok = ("请回复" not in joined and "代理提示" not in joined
          and joined.strip() != line.strip() and bool(joined.strip()))
    return ok, fake.calls, (joined[-70:] or "<空>")


async def main():
    bad = []
    for line in STUCK_LINES:
        ok, calls, tool = await one(line)
        print("续跑", "PASS" if ok else "FAIL", "|", repr(line[:28]), "| calls=", calls, "tool=", tool)
        if not ok:
            bad.append(line)
    print("---")
    for line in STUCK_LINES[:4]:
        ok, calls, tail = await exhausted(line)
        print("兜底", "PASS" if ok else "FAIL", "|", repr(line[:20]), "| calls=", calls, "|", repr(tail))
        if not ok:
            bad.append("EXH:" + line)
    print("BAD:", bad if bad else "none")
    return 0 if not bad else 1


raise SystemExit(asyncio.run(main()))
