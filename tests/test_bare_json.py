"""A/B/C 回归：裸 JSON 里字符串值内层引号未转义（模型写代码时的真实输出）。

坏样本关键点：
  {"name": "write","arguments":{"path":"E:\\...\\x.py","content":"... open("proxy.py") ..."}}
`content` 里的 "proxy.py" 双引号没有转义，不是合法 JSON。历史表现：
被当正文原样交给客户端，任务当场停住。修复后必须解析出 write 调用。
"""

import proxy

ALLOWED = {"write", "shell", "read"}

BAD = ('{"name": "write","arguments":{"path":"E:\\agents\\opencode\\_tmp_check.py",'
       '"content":"import ast\n\nsrc = open("proxy.py", encoding="utf-8").read()\n'
       'ast.parse(src)\nprint(1)\n"}}')


def _write_calls(calls):
    return [c for c in calls if c.get("name") == "write"]


def test_a_bare_json_in_body():
    calls = _write_calls(proxy.parse_tool_calls(BAD, ALLOWED))
    assert len(calls) == 1, calls
    content = calls[0]["arguments"]["content"]
    assert 'open("proxy.py", encoding="utf-8")' in content, content


def test_b_wrapped_in_tool_call():
    calls = _write_calls(proxy.parse_tool_calls("<tool_call>" + BAD + "</tool_call>", ALLOWED))
    assert len(calls) == 1, calls
    assert "print(1)" in calls[0]["arguments"]["content"]


def test_c_with_leading_sentence():
    text = "我来写一下：\n" + BAD + "\n完成"
    calls = _write_calls(proxy.parse_tool_calls(text, ALLOWED))
    assert len(calls) == 1, calls
    assert "ast.parse(src)" in calls[0]["arguments"]["content"]


def test_inner_quotes_are_escaped_not_dropped():
    """修复不能把内层引号吃掉：转义后内容里应保留那段引号本体。"""
    calls = _write_calls(proxy.parse_tool_calls(BAD, ALLOWED))
    content = calls[0]["arguments"]["content"]
    assert content.count('"proxy.py"') == 1, content
    assert content.count('"utf-8"') == 1, content
