"""验证「只说不做 / 中间结果没后续动作 / 垃圾碎片」的判定，覆盖真实日志里的失败句。

每条用例是 (名称, 样本, after_tool, 期望, 最后一条用户消息(可选))。
"""
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
PARENT = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location("proxy_real", os.path.join(PARENT, "proxy.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)

ECHO_SUMMARY = """## Objective
把学校 GenAI 代理彻底翻修，保证长时间多轮工具调用不会停住。
## Requirements
- 只能在演示时稳定不报错
- 不能静默停止
## Decisions
- 三类停住拆成独立预算
## Work State
### Completed
- 空流重试扩到 8 次
"""

CASES = [
    ("11:39:38 真实失败句",
     "推送成功：`0e4ba8e..d24654e`，但仓库 URL 看着不对。这是 `Deepsleep998244343/Deepsleep998244343.git`，"
     "不像 fintech2026，建议先核实远端再指向的对象", True, True, ""),
    ("我这句「我要…先把…看一遍」",
     "我要给「模型输出的 .」这种垃圾回复加检测。先把整个流式解析循环完整看一遍，找准收集文本的位置。",
     True, True, ""),
    ("原始49字计划句",
     "先别急着存。要自动登录，得先看清登录页实际长什么样、密码框在哪个元素上——这一步得读现有代码。",
     True, True, ""),
    ("只有「.」", ".", True, True, ""),
    ("只有「……」", "……", True, True, ""),
    ("工具后的极短碎片", "好的，我继续", True, True, ""),
    ("过渡句「现在确认…」", "现在确认整条 SSO 自动登录链路。", True, True, ""),
    ("过渡句「接下来…」", "接下来把三个测试都跑一遍。", True, True, ""),
    ("以「已」开头的短收尾", "已把配置改成 5000 端口。", True, False, ""),
    ("以「现在」开头的正常回答", "现在都正常了，没什么问题。", False, False, ""),
    ("以下面是开头", "下面是这次改动的完整说明：……", False, False, ""),
    ("工具后的事实答案", "文件开头是一段文档字符串，第一行是三个双引号。", True, False, "文件的第一行是什么？"),
    ("失败原因是答案", "上游失败后会继续重试，30 秒是累计退避时间。", False, False, "要停30秒再输出吗？"),
    ("英文重试解释", "The next attempt starts after that delay.", False, False, "How does retry work?"),
    ("对用户提问的短回答", "可以，这样做就行。", False, False, ""),
    ("明确完成", "结论：已经完成，全部正常。", True, False, ""),
    ("反问", "你希望我怎么做？", True, False, ""),
    ("带代码块", "```python\nprint(1)\n```", True, False, ""),
    ("长最终答复", "结论：这件事已经做完了。下面是完整说明……" + "细节" * 200, True, False, ""),
    # —— .17 新增：话说到一半就断（以冒号结尾），没有任何计划词 ——
    ("以「：」结尾、无计划词",
     "这是两个文件的现状，我先贴出来：", False, True, ""),
    ("以「，」结尾、无计划词",
     "刚才那个请求其实已经成功了，只是日志里还没体现出来，", False, True, ""),
    ("以「（」结尾、无计划词",
     "目前只剩最后一步，也就是把版本号改掉（", False, True, ""),
    # —— .17 新增：原样复述客户端注入的检查点摘要 ——
    ("复述「## Objective」摘要", ECHO_SUMMARY, False, True, ECHO_SUMMARY),
    # 同一段摘要，但用户消息里没有 → 不算复述
    ("同样文字但非复述", ECHO_SUMMARY, False, False, "你好，帮我看看这个 bug"),
]

ok = True
for case in CASES:
    name, sample, after_tool, want = case[0], case[1], case[2], case[3]
    last_user = case[4] if len(case) > 4 else ""
    got = proxy.looks_like_plan(sample, after_tool=after_tool, last_user=last_user)
    if got != want:
        ok = False
    print("%-4s %-22s after_tool=%-5s got=%-5s want=%s"
          % ("OK" if got == want else "FAIL", name, after_tool, got, want))

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
