"""把 debug.log 里真实踩过的「解析失败」原文收集成回归用例。

原则：能救的一定要救；真有歧义（参数名对应多个工具）宁可不猜，
让上层走格式纠错，也绝不猜错工具去执行。
"""
import proxy

ok = True


def check(label, cond, extra=""):
    global ok
    print(("OK   " if cond else "FAIL ") + label
          + (("   " + str(extra)) if extra and not cond else ""))
    ok = ok and bool(cond)


AM = {
    "shell": {"command", "timeout"},
    "read": {"path", "offset", "limit"},
    "edit": {"path", "oldString", "newString"},
    "write": {"path", "content"},
}


# 1) 裸参数 → 补工具名
for txt, want in [
    ('<tool_call>{"command": "Get-Location"}</tool_call>', "shell"),
    ('<tool_call>{"command": "git status"}</tool_call>', "shell"),
    ('<tool_call>{"path": "x.py"}</tool_call>', None),        # path 有歧义：不猜
    ('<tool_call>{"command": "ls", "timeout": 5}</tool_call>', "shell"),
]:
    got = proxy.parse_tool_calls(txt, AM)
    name = got[0]["name"] if got else None
    check("裸参数 %-42s -> %s" % (txt[:42], name), name == want, got)

# 2) 多个调用 + 带引号/转义参数
t = ('<tool_call>{"name": "read", "arguments": {"path": "E:\\a b\\c.py", "offset": 1}}</tool_call>'
     '<tool_call>{"name": "shell", "arguments": {"command": "echo \\"hi\\""}}</tool_call>')
got = proxy.parse_tool_calls(t, AM)
check("两个调用都被解析出来", len(got) == 2, got)
check("第一个是 read", got and got[0]["name"] == "read", got)
check("路径反斜杠正确", got and got[0]["arguments"].get("path") == r"E:\a b\c.py", got)

# 3) 属性式（没有 JSON 外壳）
got = proxy.parse_tool_calls(
    '<tool_call name="shell">{"command": "cd E:\\x"}</tool_call>', AM)
check("属性式+JSON", got == [{"name": "shell", "arguments": {"command": "cd E:\\x"}}], got)

got = proxy.parse_tool_calls(
    '<tool_call name="shell" command="Get-Location"></tool_call>', AM)
check("属性式+纯属性", got == [{"name": "shell", "arguments": {"command": "Get-Location"}}], got)

# 4) 未知工具绝不执行
got = proxy.parse_tool_calls('<tool_call>{"name":"rm_rf","arguments":{}}</tool_call>', AM)
check("未知工具不执行", got == [], got)

# 5) 截断的 JSON 不能被当成某个工具执行
got = proxy.parse_tool_calls('<tool_call>{"name": "shell", "arguments"</tool_call>', AM)
check("截断 JSON 不误执行", got == [], got)

# 6) 伪调用 name({...})
for txt, want in [
    ('shell({"command": "ls"})', "shell"),
    ('[调用工具] read({"path": "a.py"})', "read"),
]:
    got = proxy.parse_tool_calls(txt, AM)
    check("伪调用 %-34s -> %s" % (txt[:34], want),
          bool(got) and got[0]["name"] == want, got)

# 7) 普通代码块不能被误判成调用
got = proxy.parse_tool_calls("这里是代码：\n```python\nshell = 1\n```", AM)
check("普通代码不误判", got == [], got)

# 8) DSML 仍可解析
t = ('<tool_call>{"name": "read">\n'
     '<parameter name="path">E:\\x.py</parameter>\n'
     '<parameter name="offset" string="false">12</parameter>\n'
     '</invoke>')
got = proxy.parse_tool_calls(t, AM)
check("DSML 解析", got and got[0]["arguments"].get("offset") == 12, got)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
