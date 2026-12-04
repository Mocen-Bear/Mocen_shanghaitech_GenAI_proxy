"""回归：代理自己新建的 WebChat 会话必须自动删掉。

背景：build_payload 每打一次上游就生成一个新 chatGroupId，学校网页的“历史会话”
里会堆一堆测试垃圾。现在 _upstream_stream 把 id 登记到本次 HTTP 请求，响应发完
后由 background 调 GET /ai/history/delete/groupId?id=... 删除。

本测试：
  * 起一个本地假删除接口（http.server），记录被删的 id
  * 用假 _upstream_stream 模拟真实上游（同时触发登记的 _remember_gid）
  * 走真实 ASGI 入口，覆盖 非流式 / 空流重试（一次请求多个 id） / 流式
"""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import httpx

import proxy

HITS = []


class DeleteRecorder(BaseHTTPRequestHandler):
    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        HITS.append(q.get("id", [""])[0])
        body = b'{"success":true,"message":"deleted","code":200}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def start_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), DeleteRecorder)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/htk/ai/history/delete/groupId" % srv.server_port


def frames(text, finish=True):
    out = [{"choices": [{"delta": {"role": "assistant", "content": ""}}]}]
    if text:
        out.append({"choices": [{"delta": {"content": text}}]})
    if finish:
        out.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    out.append({"__done__": True})
    return out


def make_up(calls):
    """按调用次序返回不同内容；同时像真实 _upstream_stream 那样登记 id。"""
    state = {"n": 0}

    async def up(payload):
        gid = payload.get("chatGroupId")
        if gid:
            proxy._remember_gid(gid)
        idx = min(state["n"], len(calls) - 1)
        state["n"] += 1
        for obj in calls[idx]:
            yield obj

    return up


async def post(body):
    tr = httpx.ASGITransport(app=proxy.app, client=("127.0.0.1", 9))
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        return await c.post("/v1/chat/completions", json=body)


async def run_case(name, body, calls):
    HITS.clear()
    proxy._PENDING_GIDS.clear()
    old = proxy._upstream_stream
    proxy._upstream_stream = make_up(calls)
    try:
        r = await post(body)
    finally:
        proxy._upstream_stream = old
    # background 在 ASGI 响应结束前执行完，这里应已删除
    return name, r, list(HITS), list(proxy._PENDING_GIDS)


def check(name, cond, extra=""):
    print(("OK   " if cond else "FAIL ") + name, extra)
    return bool(cond)


async def main():
    srv, url = start_server()
    old_url = proxy.HISTORY_DELETE_URL
    proxy.HISTORY_DELETE_URL = url
    ok = True

    base = {"model": "DeepSeek-V4.1-Flash",
            "messages": [{"role": "user", "content": "你好"}]}

    try:
        # 1) 非流式：一个会话
        name, r, hits, left = await run_case(
            "非流式", dict(base, stream=False), [frames("你好，我在。")])
        ok &= check(name + " 200", r.status_code == 200, "status=%d" % r.status_code)
        ok &= check(name + " 删了 1 个", len(hits) == 1, str(hits))
        ok &= check(name + " 登记表已空", not left, str(left))

        # 2) 非流式 + 第一次空流：一次请求里会出现两个 chatGroupId，都要删
        name, r, hits, left = await run_case(
            "空流重试", dict(base, stream=False),
            [[{"__done__": True}], frames("第二次成功。")])
        ok &= check(name + " 200", r.status_code == 200, "status=%d" % r.status_code)
        ok &= check(name + " 删了 2 个", len(hits) == 2, str(hits))
        ok &= check(name + " 两个 id 不同", len(set(hits)) == 2, str(hits))
        ok &= check(name + " 登记表已空", not left, str(left))

        # 3) 流式：流结束后同样要删
        name, r, hits, left = await run_case(
            "流式", dict(base, stream=True), [frames("流式的回答。")])
        ok &= check(name + " 200", r.status_code == 200, "status=%d" % r.status_code)
        ok &= check(name + " 删了 1 个", len(hits) == 1, str(hits))
        ok &= check(name + " 登记表已空", not left, str(left))

        # 4) 非流式工具调用：工具分支返回的是普通 dict，包装层必须能正确处理
        #    （曾经这里给 dict 设置 .background 直接 500）
        tool_body = dict(base, stream=False, tools=[{"type": "function", "function": {
            "name": "read",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}])
        name, r, hits, left = await run_case(
            "非流式工具", tool_body,
            [frames('<tool_call>{"name": "read", "arguments": {"path": "a.py"}}</tool_call>')])
        msg = (r.json().get("choices") or [{}])[0].get("message", {}) if r.status_code == 200 else {}
        ok &= check(name + " 200", r.status_code == 200, "status=%d %s" % (r.status_code, r.text[:120]))
        ok &= check(name + " 返回 tool_calls", bool(msg.get("tool_calls")), str(msg)[:120])
        ok &= check(name + " 删了 1 个", len(hits) == 1, str(hits))

        # 5) 关掉开关 -> 不删除
        proxy.AUTO_DELETE_HISTORY = False
        try:
            HITS.clear()
            proxy._PENDING_GIDS.clear()
            old = proxy._upstream_stream
            proxy._upstream_stream = make_up([frames("关掉也不该删。")])
            try:
                r = await post(dict(base, stream=False))
            finally:
                proxy._upstream_stream = old
            ok &= check("开关关闭时不删除", not HITS, str(HITS))
        finally:
            proxy.AUTO_DELETE_HISTORY = True
    finally:
        proxy.HISTORY_DELETE_URL = old_url
        srv.shutdown()

    print("\nRESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
