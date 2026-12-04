"""回归：客户端历史里反复调同一个工具时，代理要剥掉工具、逼它给结论。"""
import asyncio

import httpx

import proxy

TOOLS = [{"type": "function", "function": {
    "name": "shell", "parameters": {"type": "object", "properties": {
        "command": {"type": "string"}}}}}]


def text_reply(s):
    return [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": s}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"__done__": True},
    ]


class Fake:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0
        self.last_payload = None

    def __call__(self, payload):
        self.calls += 1
        self.last_payload = payload
        r = self.replies.pop(0) if self.replies else text_reply("兜底")
        return self._gen(r)

    async def _gen(self, r):
        for o in r:
            yield o


async def post(body, fake):
    old = proxy.upstream_stream
    proxy.upstream_stream = fake
    try:
        tr = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 9))
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
            return await c.post("/v1/chat/completions", json=body)
    finally:
        proxy.upstream_stream = old


def check(name, cond, extra=""):
    print(("OK   " if cond else "FAIL ") + name, extra)
    return bool(cond)


def _has_stuck_prompt(payload) -> bool:
    """发往上游的请求里有没有那句“你已经连续 N 轮调用相同的工具”。"""
    for m in (payload or {}).get("messages") or []:
        c = m.get("content")
        if isinstance(c, str) and "轮调用完全相同的工具" in c:
            return True
    return False


def history(n, cmd="Get-Process"):
    msgs = [{"role": "user", "content": "查一下为什么慢"}]
    for i in range(n):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "c%d" % i, "type": "function",
             "function": {"name": "shell", "arguments": '{"command": "%s"}' % cmd}}]})
        msgs.append({"role": "tool", "tool_call_id": "c%d" % i,
                     "name": "shell", "content": "same output"})
    return msgs


async def main():
    ok = True

    # 1) 连续 3 轮同一调用 -> 剥工具，模型这次给结论
    fake = Fake([text_reply("结论：进程占满 CPU。")])
    r = await post({"model": "DeepSeek-V4.1-Flash", "stream": False,
                    "messages": history(3), "tools": TOOLS}, fake)
    sent_tools = fake.last_payload.get("tools") or []
    content = r.json()["choices"][0]["message"].get("content") or ""
    ok &= check("打转时剥掉工具", not sent_tools, "n=%d" % len(sent_tools))
    ok &= check("给出结论", "结论" in content, repr(content[:40]))

    # 2) 只有 2 轮相同 -> 不算打转：不该追加“停止调工具”的强制提示
    fake = Fake([text_reply("<tool_call>{\"name\": \"shell\", \"arguments\": {\"command\": \"x\"}}</tool_call>")])
    await post({"model": "DeepSeek-V4.1-Flash", "stream": False,
                "messages": history(2), "tools": TOOLS}, fake)
    ok &= check("2 轮不算打转", not _has_stuck_prompt(fake.last_payload))

    # 3) 每轮命令都不同 -> 正常推进，不算打转
    msgs = [{"role": "user", "content": "查"}]
    for i, cmd in enumerate(["a", "b", "c"]):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "d%d" % i, "type": "function",
             "function": {"name": "shell", "arguments": '{"command": "%s"}' % cmd}}]})
        msgs.append({"role": "tool", "tool_call_id": "d%d" % i,
                     "name": "shell", "content": "ok"})
    fake = Fake([text_reply("<tool_call>{\"name\": \"shell\", \"arguments\": {\"command\": \"d\"}}</tool_call>")])
    await post({"model": "DeepSeek-V4.1-Flash", "stream": False,
                "messages": msgs, "tools": TOOLS}, fake)
    ok &= check("命令不同不算打转", not _has_stuck_prompt(fake.last_payload))

    # 4) 参数只差空白也算同一调用 -> 应该触发强制提示
    h = history(3)
    h[1]["tool_calls"][0]["function"]["arguments"] = '{ "command" :  "Get-Process" }'
    fake = Fake([text_reply("结论：一样的问题。")])
    await post({"model": "DeepSeek-V4.1-Flash", "stream": False,
                "messages": h, "tools": TOOLS}, fake)
    ok &= check("参数空白差异仍判打转", _has_stuck_prompt(fake.last_payload))

    # 5) 不附工具（纯聊天）时不受影响
    fake = Fake([text_reply("直接回答：没问题。")])
    r = await post({"model": "DeepSeek-V4.1-Flash", "stream": False,
                    "messages": history(3)}, fake)
    ok &= check("无工具请求正常", r.status_code == 200 and fake.calls == 1)

    print("RESULT:", "ALL PASS" if ok else "HAS FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
