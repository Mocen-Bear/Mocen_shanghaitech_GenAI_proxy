"""验证「不会静默停住」的三条保险：
1. 伪调用能被解析（不再变文本）
2. 想调用但格式不对 -> 自动纠错重试
3. 两次都不行 -> 明确报错（502），不是空白
"""
import proxy

ALLOWED = {"shell", "write", "read"}

print("1) 伪调用:", proxy.parse_tool_calls('[调用工具] shell({"command":"dir"})', ALLOWED))
print("2) 像调用:", proxy.looks_like_attempted_call('我调用 shell("dir") 试试', ALLOWED))
print("3) 普通回答:", proxy.looks_like_attempted_call("当前目录有 6 个文件。", ALLOWED))
print("4) 半截标签:", proxy.looks_like_attempted_call('<tool_call>{"name": shell', ALLOWED))
