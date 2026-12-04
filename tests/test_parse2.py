"""校验工具解析：覆盖真实出问题的三种写法"""
import proxy

ALLOWED = {"shell", "write", "read", "edit"}

CASES = {
    "标准标签": '<tool_call>{"name":"shell","arguments":{"command":"dir"}}</tool_call>',
    "伪调用（历史污染那种）": '先确认一下环境状态。\n[调用工具] shell({"command":"cd E:\\\\x"})',
    "裸伪调用": '我要执行。\nwrite({"content":"hello","path":"a.txt"})',
    "两个调用": '<tool_call>{"name":"read","arguments":{"filePath":"a.py"}}</tool_call>\n'
                '<tool_call>{"name":"read","arguments":{"filePath":"b.py"}}</tool_call>',
    "代码块包裹": '```json\n{"name":"shell","arguments":{"command":"pwd"}}\n```',
    "带 thinking": '<thinking>用户想要目录</thinking>\n<tool_call>{"name":"shell","arguments":{"command":"ls"}}</tool_call>',
    "普通回答不该误判": '这段代码里调用了 foo({"a":1})，但它不是工具。',
    "未知工具名": '<tool_call>{"name":"rm_rf","arguments":{}}</tool_call>',
}

for name, raw in CASES.items():
    text = proxy.strip_thinking(raw)
    print(f"{name:22s} -> {proxy.parse_tool_calls(text, ALLOWED)}")
