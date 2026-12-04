# -*- coding: utf-8 -*-
"""畸形请求体必须返回带说明的 JSON，而不是 500。

对应线上 10 次 `TypeError: object of type 'int' has no len()`——
它们死在 chat() 开头的日志行（len(body["messages"])），整条请求直接 500，
客户端只看到“内部错误”。这里打真实的 HTTP 端点来回归。
"""
import json
import urllib.error
import urllib.request

URL = "http://127.0.0.1:8787/v1/chat/completions"
KEY = open("proxy.key", encoding="utf-8").read().strip()

ok = True


def post(payload):
    req = urllib.request.Request(URL, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + KEY})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, r.read()[:200]
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]


CASES = [
    ("messages 是数字", {"model": "DeepSeek-V4.1-Flash", "messages": 42}),
    ("messages 是字符串", {"model": "DeepSeek-V4.1-Flash", "messages": "hi"}),
    ("messages 是 null", {"model": "DeepSeek-V4.1-Flash", "messages": None}),
    ("messages 缺失", {"model": "DeepSeek-V4.1-Flash"}),
    ("最后一条是 null", {"model": "DeepSeek-V4.1-Flash",
                        "messages": [{"role": "user", "content": "hi"}, None]}),
    ("tools 是数字", {"model": "DeepSeek-V4.1-Flash",
                     "messages": [{"role": "user", "content": "hi"}], "tools": 5}),
]

for label, payload in CASES:
    try:
        code, body = post(payload)
        good = code != 500
        ok &= good
        print(("OK   " if good else "FAIL ") + label + f"  -> HTTP {code}")
        if not good:
            print("      ", body)
    except Exception as e:
        ok = False
        print("FAIL " + label + f"  连接失败: {e}")

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
