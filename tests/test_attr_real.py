# -*- coding: utf-8 -*-
"""属性式 tool_call 的真实形态回归（贴到真实请求里能执行）。"""
import proxy

ALLOWED = {"shell": {"command", "timeout"}, "read": {"path"}}

CASES = [
    ('<tool_call name="shell">{"command": "ls"}</tool_call>',
     [{"name": "shell", "arguments": {"command": "ls"}}]),
    ('<tool_call name="shell" command="Get-Location"></tool_call>',
     [{"name": "shell", "arguments": {"command": "Get-Location"}}]),
    ('<tool_call name="read" path="a.py" limit=20></tool_call>',
     [{"name": "read", "arguments": {"path": "a.py", "limit": 20}}]),
    ('<tool_call name="nope">{"x": 1}</tool_call>', []),
]

ok = True
for text, want in CASES:
    got = proxy.parse_tool_calls(text, ALLOWED)
    good = got == want
    ok &= good
    print(("OK  " if good else "FAIL") + " " + text)
    if not good:
        print("     want:", want)
        print("     got :", got)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
