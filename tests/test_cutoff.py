# -*- coding: utf-8 -*-
"""“输出到一半就停住”的所有已知形态，必须被识别并拦住。

线上最常见、用户最痛的就是这一句：回复看着正常，但里面根本没东西可执行，
客户端于是把这段文本当最终答复，任务当场结束。
"""
import proxy

ok = True


def check(label, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + label)
    ok = ok and bool(cond)


ALLOWED = {"shell": {"command"}, "read": {"path"}, "write": {"path", "content"}}

# 1) 把命令写进正文（真实日志：shell("command": "...") 然后什么都没发生）
check("正文里写 shell(\"command\"… 要识别",
      proxy.looks_like_leaked_call('好的，我这就执行：\nshell("command": "ls")', ALLOWED))
check("正文里写 > shell --command 要识别",
      proxy.looks_like_leaked_call('下一步：\n> shell --command "ls"', ALLOWED))
check("行首 python 命令要识别",
      proxy.looks_like_leaked_call('先跑一下：\npython test.py', ALLOWED))
check("普通提到文件名不算",
      not proxy.looks_like_leaked_call('我读了 proxy.py，发现这里有问题。', ALLOWED))
check("空文本不算", not proxy.looks_like_leaked_call("", ALLOWED))

# 2) <tool_call> 开了没闭合（被 max_tokens 切断）
CUT = '<tool_call>{"name": "write", "arguments": {"path": "a.py", "content": "import os\\n'
check("开了 tool_call 没闭合要识别", proxy.looks_truncated_call(CUT))
check("只写了开头标签要识别", proxy.looks_truncated_call("<tool_call>"))
check("完整调用不算", not proxy.looks_truncated_call('<tool_call>{"name": "read"}</tool_call>'))
check("没有 tool_call 不算", not proxy.looks_truncated_call("普通回答"))

# 3) DSML 残渣必须清掉，不能污染客户端上下文
DIRTY = '<tool_call>{"name": "read"}</tool_call>\n</｜DSML｜_call>\n</｜DSML｜_function_calls>'
healed = proxy._heal_dsml_litter(DIRTY)
check("DSML 残渣被清掉", "DSML" not in healed)
check("干净的 tool_call 保留", '<tool_call>{"name": "read"}</tool_call>' in healed)
check("闭合成 </tool_call>", "</tool_call>" in healed)

# 4) 含糊的“文件/函数”短句：这类句子既可能是中间结论，也可能是计划。
#    为了不把正常答复打断，looks_like_plan 已收紧为“只认具体待执行动作”，
#    所以这句不再续跑；真正的计划句（下面那句）才续跑。
REAL = "这两个文件的位置改的很好，正确…tokenutil 里已经有 sanitize_state"
check("含糊的文件短句不再误续跑", not proxy.looks_like_plan(REAL, after_tool=True))
check("具体计划句要续跑",
      proxy.looks_like_plan("我先读一下 tokenutil.py 确认字段名。", after_tool=True))
check("真正收尾的不续跑", not proxy.looks_like_plan("已完成：三个文件都改好了，测试全部通过。", after_tool=True))

# 5) 输出预算必须够写大文件
check("默认输出预算 >= 32768", proxy.DEFAULT_MAX_TOKEN >= 32768)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
