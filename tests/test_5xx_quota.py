# -*- coding: utf-8 -*-
"""连接层重试的两处真实缺陷回归。

1) 上游“系统繁忙”常以 HTTP 500/502/503 返回。旧版只看错误文本里有没有
   transient 关键词，普通 HTTP 5xx 只给 3 次机会，且不算 is_transient，
   很容易在用户等得不耐烦之前就放弃 —— 表现就是“停住然后报错”。

2) 额度类错误（权限不足/未参与项目）不是瞬时故障，重试只会白耗 8 次。
   必须立刻把上游原话抛给用户，而不是包装成“上游繁忙”。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proxy  # noqa: E402

ok = True


def check(name, cond, detail=""):
    global ok
    ok = ok and bool(cond)
    print(("OK   " if cond else "FAIL ") + name + ("  " + detail if detail else ""))


async def main():
    # 1) HTTP 5xx 应被当成瞬时故障、允许更多次重试
    calls = {"n": 0}

    async def counting(payload):
        calls["n"] += 1
        yield {"__error__": "HTTP 503: 系统繁忙"}

    old_sleep = asyncio.sleep

    async def nosleep(_t):
        return None

    old = proxy._upstream_stream
    proxy._upstream_stream = counting
    proxy.asyncio.sleep = nosleep
    try:
        out = []
        async for obj in proxy.upstream_stream({"messages": []}):
            out.append(obj)
        check("HTTP 5xx 会重试 5 次", calls["n"] == 5, "calls=%d" % calls["n"])
        check("耗尽后把错误抛给上层", any("__error__" in o for o in out))
    finally:
        proxy._upstream_stream = old
        proxy.asyncio.sleep = old_sleep

    # 2) 额度类错误：只打一次，立刻抛
    qcalls = {"n": 0}

    async def quota(payload):
        qcalls["n"] += 1
        yield {"__error__": "权限不足：未参与任何项目，请先充值后再使用"}

    old = proxy._upstream_stream
    proxy._upstream_stream = quota
    try:
        proxy.asyncio.sleep = nosleep
        out = []
        async for obj in proxy.upstream_stream({"messages": []}):
            out.append(obj)
        check("额度错误只请求 1 次", qcalls["n"] == 1, "calls=%d" % qcalls["n"])
        err = " ".join(o.get("__error__", "") for o in out)
        check("额度错误原话透出", "权限不足" in err, err[:60])
    finally:
        proxy._upstream_stream = old
        proxy.asyncio.sleep = old_sleep

    print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
    raise SystemExit(0 if ok else 1)


asyncio.run(main())
