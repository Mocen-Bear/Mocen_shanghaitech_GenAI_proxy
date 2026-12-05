"""回归：模型陷入“复读同一句计划”时，代理必须能打破循环并拿到结论。

真实故障（debug.log 14:30:14）：
  TOOLS-AUTOCONTINUE round=1..5 text=我改用更稳的方式：直接读文件。
  TOOLS-PLAN-STUCK repeats=4 -> 报错停住

根因：重复句一直留在上下文里，模型每轮都照着复读。代理只追加“继续”没用。
修复：把重复句从历史里剔除 + 砍历史 + 换一个出发点，循环才能真正打破。
"""
import asyncio

import httpx

import proxy

# 离线测试用假 token，避免缺 token.txt 时被鉴权逻辑拦成 401
proxy.TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjQxMDI0NDQ4MDB9.x"
proxy.load_token = lambda force=False: proxy.TOKEN

REPEAT = "我改用更稳的方式：直接读文件。"
CONCLUSION = "结论：已经查完，问题出在历史全量重发，改成只发最近若干条即可。"

BASE = {"model": "DeepSeek-V4.1-Flash", "stream": False,
        "messages": [{"role": "user", "content": "查一下为什么慢"}]}
TOOLS = [{"type": "function", "function": {
    "name": "read",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]


def text_reply(s):
    return [
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"content": s}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"__done__": True},
    ]


class RepeatingUp:
    """只要上下文里还留着那句复读句，就继续复读；一旦被移除就给结论。

    这精确模拟了线上行为：重复是“上下文里有模板”导致的，不是模型随机抽风。
    """

    def __init__(self):
        self.calls = 0
        self.removed_seen = False

    def __call__(self, payload):
        self.calls += 1
        blob = "\n".join(
            str(m.get("content") or "") for m in (payload.get("messages") or []))
        if REPEAT in blob:
            return self._gen(text_reply(REPEAT))
        self.removed_seen = True
        return self._gen(text_reply(CONCLUSION))

    async def _gen(self, reply):
        for obj in reply:
            yield obj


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


async def main():
    ok = True

    # 1) 历史里已经有复读句 -> 代理应把它剔除，最终拿到结论
    msgs = [{"role": "user", "content": "查一下为什么慢"}]
    for _ in range(3):
        msgs.append({"role": "assistant", "content": REPEAT})
        msgs.append({"role": "user", "content": "继续"})
    fake = RepeatingUp()
    r = await post(dict(BASE, messages=msgs, tools=TOOLS), fake)
    body = r.json() if r.status_code == 200 else {}
    content = (body.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    calls = (body.get("choices") or [{}])[0].get("message", {}).get("tool_calls") or []
    ok &= check("不再把复读句当最终答复",
                r.status_code == 200 and not calls and REPEAT not in content,
                "status=%d calls=%d" % (r.status_code, fake.calls))
    ok &= check("能推进到结论", "结论" in content, repr(content[:50]))
    ok &= check("确实移除了复读模板", fake.removed_seen, "calls=%d" % fake.calls)

    # 2) 复读句一次都没出现 -> 不能被误触发（直接给结论）
    fake2 = RepeatingUp()
    r2 = await post(dict(BASE, tools=TOOLS), fake2)
    c2 = r2.json()["choices"][0]["message"].get("content") or ""
    ok &= check("正常请求一次给结论", r2.status_code == 200 and "结论" in c2 and fake2.calls == 1,
                "calls=%d" % fake2.calls)

    # 3) _drop_repeated_lines 不碰带 tool_calls 的消息（配对不能断）
    keep = proxy._drop_repeated_lines([
        {"role": "assistant", "content": REPEAT, "tool_calls": [
            {"id": "x", "type": "function",
             "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "assistant", "content": REPEAT},
    ], REPEAT)
    ok &= check("保留工具调用消息", len(keep) == 1 and keep[0].get("tool_calls"))

    print("RESULT:", "ALL PASS" if ok else "HAS FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
