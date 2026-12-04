"""离线验证：模型“只说要做什么、却不调用工具”时，代理会自动续跑，不会让对话停住。

复现的是真实日志里的这句：
  11:19:50 TOOLS-TEXT len=49 '先别急着存。要自动登录，得先看清登录页……这一步得读现有代码。'
  11:19:50 TOOLS-PARSED (no tool_call, plain text)
"""
import asyncio

import httpx

import proxy


class FakeUp:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0
        self.payloads = []

    def __call__(self, payload):
        self.calls += 1
        self.payloads.append(payload)
        reply = self.replies.pop(0)
        return self._gen(reply)

    async def _gen(self, reply):
        for obj in reply:
            yield obj


def text_reply(s):
    return [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": s}}]},
        {"__done__": True},
    ]


def tool_reply(name, args_json):
    s = '<tool_call>{"name": "%s", "arguments": %s}</tool_call>' % (name, args_json)
    return text_reply(s)


async def post(body, fake):
    old = proxy.upstream_stream
    proxy.upstream_stream = fake
    try:
        transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 5555))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.post("/v1/chat/completions", json=body)
    finally:
        proxy.upstream_stream = old


PLAN = "先别急着存。要自动登录，得先看清登录页实际长什么样、密码框在某个元素上——这一步得读现有代码。"
TOOLS = [{"type": "function", "function": {
    "name": "read", "description": "read file",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                   "required": ["path"]}}}]


async def main():
    base = {"model": "DeepSeek-V4.1-Flash", "stream": False,
            "messages": [{"role": "user", "content": "你可以先试一下"}],
            "tools": TOOLS}

    # 1) 第一次只说计划 -> 自动续跑 -> 第二次真的调用工具
    fake = FakeUp([text_reply(PLAN), tool_reply("read", '{"path": "proxy.py"}')])
    r = await post(dict(base), fake)
    body = r.json()
    calls = body["choices"][0]["message"].get("tool_calls") or []
    print("计划->自动续跑->工具:", r.status_code, "upstream=", fake.calls,
          "tool=", (calls[0]["function"]["name"] if calls else None))
    # 自动续跑时，第二次请求里必须带上“继续”提示
    second = fake.payloads[1]
    msgs = second.get("messages") or []
    hinted = any("自动续跑" in (m.get("content") or "") for m in msgs)
    print("  第二次请求带续跑提示:", hinted)

    # 2) 正常长回答（不调用工具）不能被误判、不应多打一次上游
    long_answer = "结论：这件事已经做完了。下面是完整说明……" + "细节" * 200
    fake = FakeUp([text_reply(long_answer)])
    r = await post(dict(base), fake)
    print("长回答直接返回:", r.status_code, "upstream=", fake.calls,
          "content_len=", len(r.json()["choices"][0]["message"].get("content") or ""))

    # 3) 真正的短回答（不是计划）也不能被误判
    fake = FakeUp([text_reply("可以，这样做就行。")])
    r = await post(dict(base), fake)
    print("普通短回答不续跑:", r.status_code, "upstream=", fake.calls)

    # 客户端即使一直附带工具，解释限流的答复也必须一次原样返回。
    answer = "不是固定等 30 秒。上游失败后，代理会继续重试，然后返回结果。"
    fake = FakeUp([text_reply(answer)])
    r = await post(dict(base, messages=[{"role": "user", "content": "要停30秒再输出吗？"}]), fake)
    assert r.status_code == 200 and fake.calls == 1
    assert r.json()["choices"][0]["message"]["content"] == answer

    # 4) 连续多次都只说同一句计划 -> 不允许原样返回、不允许让用户点继续。
    #    新版要么一直推进，要么在“原地打转”达到阈值后报一条真错误。
    fake = FakeUp([text_reply(PLAN)] * 40)
    r = await post(dict(base), fake)
    if r.status_code == 200:
        txt = r.json()["choices"][0]["message"].get("content") or ""
        err = ""
    else:
        txt = ""
        err = (r.json().get("error") or {}).get("message") or ""
    joined = txt + err
    print("多次仍只给计划:", r.status_code, "upstream=", fake.calls,
          "无“请回复”=", "请回复" not in joined,
          "非原样返回=", joined.strip() != PLAN.strip(),
          "有内容=", bool(joined.strip()))
    assert "请回复" not in joined and joined.strip() and joined.strip() != PLAN.strip()

    # 5) 上次是工具结果、模型只回极短碎片（不含任何计划关键词）也必须续跑
    #    验证 started_after_tool 这个”工具刚跑完”的强信号确实接上了
    tool_ctx = [
        {"role": "user", "content": "去读一下文件"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read", "arguments": "{\"path\":\"proxy.py\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "..."},
    ]
    fake = FakeUp([text_reply("嗯，知道了。"), tool_reply("read", '{"path": "proxy.py"}')])
    r = await post(dict(base, messages=tool_ctx), fake)
    calls = r.json()["choices"][0]["message"].get("tool_calls") or []
    print("工具后短碎片->续跑->工具:", r.status_code, "upstream=", fake.calls,
          "tool=", (calls[0]["function"]["name"] if calls else None))

    # 6) 同样一句碎片，但上一轮是用户消息 -> 不应误续（保护正常短问答）
    fake = FakeUp([text_reply("嗯，知道了。")])
    r = await post(dict(base), fake)
    print("用户后短碎片不续跑:", r.status_code, "upstream=", fake.calls)

    # 7) 复现 16:32 那次事故：连续 3 次空流后，第 4 次只给计划句。
    #    旧代码把空流重试和续跑共用一个 attempts，第 4 次时循环已经到头，
    #    于是把计划句原样返回 —— 用户看到的就是“说到一半停住”。
    #    现在两个预算分开，必须自动续跑并最终拿到工具调用。
    empty = [{"choices": [{"delta": {"role": "assistant", "content": ""}}]},
             {"choices": [{"delta": {}, "finish_reason": "stop"}]},
             {"__done__": True}]
    fake = FakeUp([empty, empty, empty,
                   text_reply(PLAN),
                   tool_reply("read", '{"path": "proxy.py"}')])
    r = await post(dict(base), fake)
    body = r.json()
    calls = body["choices"][0]["message"].get("tool_calls") or []
    txt = body["choices"][0]["message"].get("content") or ""
    print("空流3次+计划句->必须续跑到工具:",
          "PASS" if (r.status_code == 200 and calls) else "FAIL",
          "| status=", r.status_code, "upstream=", fake.calls,
          "| tool=", (calls[0]["function"]["name"] if calls else None),
          "| 只剩计划句=", txt.strip()[:40])


asyncio.run(main())
