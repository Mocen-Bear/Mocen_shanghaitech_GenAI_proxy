# -*- coding: utf-8 -*-
"""摘要 / 检查点 / 压缩请求不能被当成“工具调用格式错误”。

线上真实故障（10:07-10:09）：OpenCode 发来检查点更新请求，
lastUser = "Update the existing checkpoint in the conversation above into one
consolidated summary."，同时仍然带着完整 tools 列表。
模型输出的是包含 "<tool_call>"、'"arguments"' 字样的摘要正文，
旧版把它判成“想调用工具但格式错误”，重试两次后直接报错 ——
用户界面显示“会话压缩失败”，错误还被翻译成“学校登录已过期”。
"""
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("proxy_real", os.path.join(HERE, "proxy.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)

ok = True


def check(label, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + label)
    ok = ok and bool(cond)


CHECKPOINT = ("Update the existing checkpoint in the conversation above into one "
              "consolidated summary.\n\nNewer history always takes precedence over "
              "the existing checkpoint.")

COMPACT = ("You MUST summarize the conversation above into a structured summary "
           "that will be given to another agent to resume the work.")

PR_DESC = "Summarize what was done in this conversation. Write like a pull request description."

NORMAL = "帮我把 proxy.py 里的 max_tokens 改成 32768，然后跑一遍测试。"

ECHO = """## Objective
- 修复代理反复“说到一半就停住”的问题。历史里提到过 <tool_call>{"name": "shell", "arguments": {...}}</tool_call>
## Requirements
- 不要静默停止
## Work State
### Completed
- 已处理 arguments 解析
"""

check("检查点请求被识别", proxy.is_summary_task([{"role": "user", "content": CHECKPOINT}]))
check("压缩请求被识别", proxy.is_summary_task([{"role": "user", "content": COMPACT}]))
check("PR 描述式摘要被识别", proxy.is_summary_task([{"role": "user", "content": PR_DESC}]))
check("普通编码请求不被误判",
      not proxy.is_summary_task([{"role": "user", "content": NORMAL}]))
check("system 里的摘要指令也能识别",
      proxy.is_summary_task([
          {"role": "system", "content": "You summarize the conversation into a short history."},
          {"role": "user", "content": "go"},
      ]))

# 摘要正文里出现 tool_call/arguments 字样，不能再被判成“想调用工具”
looks, strong = proxy.looks_like_attempted_call(ECHO, {"shell": {"command"}})
check("检查点正文不算工具调用尝试", not looks and not strong)

# 真正的格式错误仍然要识别
looks2, strong2 = proxy.looks_like_attempted_call(
    '<tool_call>{"name": "shell", "arguments": {"command": "ls"', {"shell": {"command"}})
check("真正的半截调用仍然识别", looks2 and strong2)

# 工具格式错误的报错不能被翻译成“登录过期”
resp = proxy.err_response("模型想调用工具，但格式不对。原始片段里提到了 token。", kind="format")
check("格式错误返回 502 而不是 401", resp.status_code == 502)

resp2 = proxy.err_response("学校登录已过期或无效", kind="auth")
check("真正的登录错误仍然是 401", resp2.status_code == 401)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
