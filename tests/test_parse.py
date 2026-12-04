"""校验 parse_tool_call 的容错能力（不联网，不启动服务）"""
import proxy

cases = {
    "正常": '<tool_call>{"name":"shell","arguments":{"command":"dir"}}</tool_call>',
    "尾部多字母": '<tool_call>{"name":"shell","arguments":{"command":"git status"}}m',
    "字符串里有裸换行": '<tool_call>{"name":"shell","arguments":{"command":"line1\nline2"}}</tool_call>',
    "arguments 是字符串": '<tool_call>{"name":"read","arguments":"{\\"filePath\\":\\"a.py\\"}"}</tool_call>',
    "两个块（取第一个）": '<tool_call>{"name":"read","arguments":{"filePath":"a.py"}}</tool_call>\n'
                          '<tool_call>{"name":"read","arguments":{"filePath":"b.py"}}</tool_call>',
}

for name, raw in cases.items():
    print(f"{name:16s} -> {proxy.parse_tool_call(raw)}")

q = proxy.err_response("权限不足：项目额度：未参与任何项目；个人充值：该模型无使用权限；免费额度不足")
print("quota status:", q.status_code)
t = proxy.err_response("Token 已失效")
print("token status:", t.status_code)

# --- 历史裁剪 ---
msgs = [{"role": "system", "content": "你是助手"}]
for i in range(300):
    msgs.append({"role": "user", "content": f"问题 {i} " + "x" * 500})
    msgs.append({"role": "assistant", "content": f"回答 {i} " + "y" * 500})
msgs.append({"role": "user", "content": "最后的问题"})

out = proxy.trim_messages(msgs, budget=20000)
print(f"裁剪: {len(msgs)} -> {len(out)} 条, 首条角色={out[0]['role']}, 末条={out[-1]['content'][:20]!r}")
print("提示语进入第一条 user:", out[1]["content"].startswith("（为控制请求长度"))
print("短历史不动:", len(proxy.trim_messages(msgs[:5], budget=20000)) == 5)
print("单条超预算也保留:", len(proxy.trim_messages([{"role": "user", "content": "z" * 99999}], budget=10)))
