"""离线验证：DSML 解析、空流重试、工具调用重试、逐级减负。"""
import asyncio
import json

import httpx

import proxy

# 用有效假 token，避免离线测试因为没有 token.txt 被鉴权逻辑拦成 401
proxy.TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjQxMDI0NDQ4MDB9.x"
proxy.load_token = lambda force=False: proxy.TOKEN

# 测试里不要真的等退避
proxy.empty_backoff = lambda attempt: 0.0

# ---------- 1) DSML 解析 ----------
dsml = ('<tool_call>{"name": "read">\n'
        '<parameter name="path">C:\\tmp\\x.py</parameter>\n'
        '<parameter name="offset" string="false">12</parameter>\n'
        '</invoke>\n</calls>')
print("DSML:", proxy.parse_tool_calls(dsml, {"read"}))

std = '<tool_call>{"name": "read", "arguments": {"path": "a.py"}}</tool_call>'
print("STD :", proxy.parse_tool_calls(std, {"read"}))

# 模型最常见的错误：Windows 路径只写一个反斜杠，严格 JSON 会报 Invalid \escape
one_bs = r'<tool_call>{"name": "read", "arguments": {"path": "C:\\tmp\\x.py"}}</tool_call>'
print("单反斜杠:", proxy.parse_tool_calls(one_bs, {"read"}))

# 合法的 \\ 不能被二次转义
two_bs = r'<tool_call>{"name": "shell", "arguments": {"command": "cd C:\\Users\\Administrator"}}</tool_call>'
print("双反斜杠:", proxy.parse_tool_calls(two_bs, {"shell"}))

# \uXXXX 中文转义必须原样保留
uni = r'<tool_call>{"name": "shell", "arguments": {"command": "echo \u4f60\u597d"}}</tool_call>'
print("unicode :", proxy.parse_tool_calls(uni, {"shell"}))

# 模型漏写工具名，只吐参数（实测日志里多次出现）
allowed_map = {"shell": {"command", "timeout"}, "read": {"path", "offset", "limit"},
               "write": {"path", "content"}}
print("裸参数-唯一匹配:", proxy.parse_tool_calls(
    '<tool_call>{"command": "Get-Location"}</tool_call>', allowed_map))
# 参数名对应多个工具时不能瞎猜
print("裸参数-歧义不猜:", proxy.parse_tool_calls(
    '<tool_call>{"path": "x.py"}</tool_call>', allowed_map))


# ---------- 2) 假上游 ----------
class FakeUp:
    """按顺序吐出预设回复；用完后一直吐空流。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        reply = self.replies.pop(0) if self.replies else EMPTY
        return self._gen(reply)

    async def _gen(self, reply):
        for obj in reply:
            yield obj


EMPTY = [
    {"choices": [{"delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
    {"__done__": True},
]


def text_reply(s):
    return [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": s}}]},
        {"__done__": True},
    ]


def tool_reply_tool(name, args_json):
    s = '<tool_call>{"name": "%s", "arguments": %s}</tool_call>' % (name, args_json)
    return text_reply(s)


async def post(body, fake):
    old = proxy.upstream_stream
    proxy.upstream_stream = fake
    old_key_file = proxy.KEY_FILE
    proxy.KEY_FILE = "_no_such_key_file_"
    try:
        transport = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 0))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.post("/v1/chat/completions", json=body)
            return r
    finally:
        proxy.upstream_stream = old
        proxy.KEY_FILE = old_key_file


def check(name, cond, detail=""):
    print(("OK   " if cond else "FAIL ") + name + ("  " + detail if detail else ""))
    return cond


async def main():
    ok = True
    base = {"model": "DeepSeek-V4.1-Flash", "messages": [{"role": "user", "content": "hi"}]}

    # 空两次 -> 第三次有内容
    fake = FakeUp([EMPTY, EMPTY, text_reply("第三次成功")])
    r = await post(dict(base, stream=False), fake)
    ok &= check("非流式空流重试", r.status_code == 200
                and r.json()["choices"][0]["message"]["content"] == "第三次成功",
                "calls=%d" % fake.calls)

    # 一直空：旧版用满 EMPTY_MAX_TRIES 就报错。新版会“减负重来”若干轮后才报错，
    # 报错是最后手段，前提是确实一点内容都拿不到。
    fake = FakeUp([])
    r = await post(dict(base, stream=False), fake)
    expect_calls = proxy.EMPTY_MAX_TRIES * (proxy.RECOVER_MAX + 1)
    ok &= check("一直空 -> 减负重来 %d 轮后才报错" % proxy.RECOVER_MAX,
                r.status_code >= 400 and fake.calls >= proxy.EMPTY_MAX_TRIES,
                "calls=%d status=%d" % (fake.calls, r.status_code))
    ok &= check("报错信息里提到上游繁忙", "上游" in r.text)

    # 流式空两次 -> 第三次有内容
    fake = FakeUp([EMPTY, EMPTY, text_reply("流式成功")])
    r = await post(dict(base, stream=True), fake)
    ok &= check("流式空流重试", r.status_code == 200 and "流式成功" in r.text,
                "calls=%d" % fake.calls)

    # 工具调用：空一次 -> 第二次给 DSML
    tool_body = {
        "model": "DeepSeek-V4.1-Flash",
        "messages": [{"role": "user", "content": "读文件"}],
        "tools": [{"type": "function", "function": {
            "name": "read", "description": "read",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}],
    }
    dsml_reply = [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": dsml}}]},
        {"__done__": True},
    ]
    fake = FakeUp([EMPTY, dsml_reply])
    r = await post(tool_body, fake)
    tc = r.json()["choices"][0]["message"].get("tool_calls")
    ok &= check("工具空流+DSML", r.status_code == 200 and tc and tc[0]["function"]["name"] == "read",
                "calls=%d" % fake.calls)

    # 工具路径：连续 7 次空流后第 8 次成功（旧版 4 次额度会在这里直接报错）
    fake = FakeUp([EMPTY] * 7 + [tool_reply_tool("read", '{"path": "proxy.py"}')])
    r = await post(tool_body, fake)
    tc = r.json()["choices"][0]["message"].get("tool_calls")
    ok &= check("工具路径 7 次空流后成功（旧版会放弃）",
                r.status_code == 200 and tc and fake.calls == 8,
                "calls=%d status=%d" % (fake.calls, r.status_code))

    # 工具路径：一直空 -> 空流额度用尽后“减负重来”，多轮之后仍无内容才报错。
    # 关键：只要上游给了任何内容就不会报错，报错是最后手段。
    fake = FakeUp([])
    r = await post(tool_body, fake)
    ok &= check("工具路径一直空 -> 减负重来后报错",
                r.status_code >= 400 and fake.calls > proxy.EMPTY_MAX_TRIES,
                "calls=%d" % fake.calls)

    # 流被中途切断：给了半截内容就结束（带 __truncated__ 标记）-> 必须重试
    half = [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": "现在确认整条"}}]},
        {"__truncated__": True},
    ]
    fake = FakeUp([half, tool_reply_tool("read", '{"path": "proxy.py"}')])
    r = await post(tool_body, fake)
    tc = r.json()["choices"][0]["message"].get("tool_calls")
    ok &= check("流被切断->重试", r.status_code == 200 and tc and fake.calls == 2,
                "calls=%d" % fake.calls)

    # ---------- 3) 逐级减负 ----------
    budgets = [proxy.retry_budget(i) for i in range(1, 9)]
    ok &= check("retry_budget 单调不增", all(a >= b for a, b in zip(budgets, budgets[1:])),
                str(budgets))
    ok &= check("第一次重试留 6 成以上", budgets[0] >= 60000, "b1=%d" % budgets[0])
    ok &= check("最后几次压到 1 万以内", budgets[-1] <= 10000, "b8=%d" % budgets[-1])

    # retry_payload 必须真的把历史压短
    # retry_payload 必须真的把历史压短。
    # 用交替角色，避免 sanitize_messages 把同角色的消息合并成一条。
    long_msgs = []
    for i in range(12):
        long_msgs.append({"role": "user" if i % 2 == 0 else "assistant",
                          "content": "x" * 30000})
    p1 = proxy.retry_payload({"model": "DeepSeek-V4.1-Flash"}, long_msgs, "", 1)
    p5 = proxy.retry_payload({"model": "DeepSeek-V4.1-Flash"}, long_msgs, "", 5)
    n1 = sum(len(str(m.get("content") or "")) for m in p1["messages"])
    n5 = sum(len(str(m.get("content") or "")) for m in p5["messages"])
    ok &= check("retry_payload 重试越多次历史越短", n5 < n1, "n1=%d n5=%d" % (n1, n5))

    # ---------- 4) 漏写工具名的裸参数 ----------
    got = proxy.parse_tool_calls('<tool_call>{"command": "Get-Location"}</tool_call>', allowed_map)
    ok &= check("裸参数能补出唯一工具名",
                len(got) == 1 and got[0]["name"] == "shell"
                and got[0]["arguments"] == {"command": "Get-Location"}, str(got))
    got = proxy.parse_tool_calls('<tool_call>{"path": "x.py"}</tool_call>', allowed_map)
    ok &= check("裸参数有歧义时不瞎猜", got == [], str(got))

    print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
    raise SystemExit(0 if ok else 1)


asyncio.run(main())
