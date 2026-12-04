"""客户端传来畸形 messages 时，代理必须正常处理或明确报错，绝不能 500。

对应线上事故：UNHANDLED TypeError: object of type 'int' has no len()（10 次），
以及 IndexError: pop from empty list（1 次）。
"""
import proxy

ok = True


def check(label, cond, extra=""):
    global ok
    print(("OK   " if cond else "FAIL ") + label
          + (("   " + str(extra)) if extra and not cond else ""))
    ok = ok and bool(cond)


BAD_CASES = [
    ("content 是 int", [{"role": "user", "content": 42}]),
    ("content 是 None", [{"role": "user", "content": None}]),
    ("content 是嵌套数组", [{"role": "user", "content": [1, 2, {"type": "text", "text": "hi"}]}]),
    ("消息本身是 None", [None, {"role": "user", "content": "hi"}]),
    ("消息是字符串", ["乱七八糟", {"role": "user", "content": "hi"}]),
    ("空 messages", []),
    ("全是非 user 角色", [{"role": "assistant", "content": "x"}]),
    ("tool_calls 是字符串", [{"role": "assistant", "content": None, "tool_calls": "oops"}]),
    ("tool_calls 里夹 None", [{"role": "assistant", "content": None,
                              "tool_calls": [None, {"function": None},
                                             {"function": {"name": "shell"}}]}]),
    ("tool 消息缺 name", [{"role": "tool", "tool_call_id": "t1", "content": "out"}]),
    ("role 缺失", [{"content": "hi"}]),
    ("整段 messages 不是列表", "not-a-list"),
]

for label, msgs in BAD_CASES:
    try:
        out = proxy.build_payload({"model": "DeepSeek-V4.1-Flash"}, msgs)
        sent = out.get("messages")
        check("不崩: " + label, isinstance(sent, list))
    except KeyError as e:
        check("不崩: " + label, False, "KeyError %s" % e)
    except Exception as e:
        check("不崩: " + label, False, "%s: %s" % (type(e).__name__, e))

# 正常输入不能受影响
out = proxy.build_payload(
    {"model": "DeepSeek-V4.1-Flash"},
    [{"role": "user", "content": "hi"},
     {"role": "assistant", "content": None,
      "tool_calls": [{"id": "t1", "type": "function",
                      "function": {"name": "shell", "arguments": "{\"command\": \"ls\"}"}}]},
     {"role": "tool", "tool_call_id": "t1", "content": "a\nb"},
     {"role": "user", "content": "继续"}])
m = out["messages"]
check("正常历史结构正确", len(m) >= 3, m)
check("工具结果被还原成文本",
      any("（历史）" in (x.get("content") or "") for x in m))
check("两个相邻 assistant 之间有空行", all(
      "</tool_call>\n\n<tool_call>" not in (x.get("content") or "") for x in m))

print()
print("RESULT:", "ALL PASS" if ok else "HAS FAILURES")
