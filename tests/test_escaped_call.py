# -*- coding: utf-8 -*-
"""整段回复被塞进 JSON 字符串、调用被转义的情况。

线上真实日志（09:5x）：模型把下一轮的 tool_call 当成文本内容写了出来，
于是回复长得像一个巨大的带引号字符串：
  "<tool_call>{\"name\": \"shell\", \"arguments\": {...}}</tool_call>\n..."
旧版解析不到，客户端就把这段字符串当最终答复显示，任务停住。
"""
import json

import proxy

ok = True


def check(label, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + label)
    ok = ok and bool(cond)


ALLOWED = {"shell": {"command"}, "read": {"path"}}

# 1) 整体是一个 JSON 字符串，里面包着合法的调用
inner = '<tool_call>{"name": "shell", "arguments": {"command": "ls"}}</tool_call>'
wrapped = json.dumps(inner, ensure_ascii=False)      # 带转义引号的一整串
calls = proxy.parse_tool_calls(wrapped, ALLOWED)
check("被转义的调用能解析", len(calls) == 1 and calls[0]["name"] == "shell")
check("参数正确", calls and calls[0]["arguments"].get("command") == "ls")

# 2) 正常调用不受影响
calls2 = proxy.parse_tool_calls('<tool_call>{"name": "read", "arguments": {"path": "a.py"}}</tool_call>', ALLOWED)
check("正常调用仍然可解析", len(calls2) == 1 and calls2[0]["name"] == "read")

# 3) 普通正文里出现 \"name\" 这种字样，不应被当成调用
calls3 = proxy.parse_tool_calls('这段代码里有个字段叫 "name"，它的值是 user。', ALLOWED)
check("普通正文不误判", calls3 == [])

# 4) 被转义但内容不是调用 → 不产出空调用
calls4 = proxy.parse_tool_calls(json.dumps("就是一句普通的话"), ALLOWED)
check("转义但无调用 → 空结果", calls4 == [])

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
