"""裸 JSON 修复的第二类难关：字符串值里出现 `\"...\",` 形式的中途逗号。

典型：content 是代码，里面有\x20open("a", "b")、args="x", 这种。
按“引号后是逗号就闭合”的旧逻辑会把内容引号当成值结束，修复整段作废。
"""

import json

import proxy

ALLOWED = {"write", "shell", "read"}

CASES = {
    "func_two_args": (
        '{"name":"write","arguments":{"path":"E:\\a\\b.py",'
        '"content":"x = open(\"a.txt\", \"w\")\n"}}'
    ),
    "kwarg_comma": (
        '{"name":"write","arguments":{"path":"E:\\a\\b.py",'
        '"content":"y = f(1, k=\"v\", z=2)\n"}}'
    ),
    "list_of_strings": (
        '{"name":"write","arguments":{"path":"E:\\a\\b.py",'
        '"content":"items = [\"a\", \"b\"]\n"}}'
    ),
    "dict_in_code": (
        '{"name":"write","arguments":{"path":"E:\\a\\b.py",'
        '"content":"d = {\"k\": \"v\", \"n\": 2}\n"}}'
    ),
    "colon_in_string": (
        '{"name":"write","arguments":{"path":"E:\\a\\b.py",'
        '"content":"url = \"http://x:8080/a\"\n"}}'
    ),
    "dict_in_list": (
        '{"name":"write","arguments":{"path":"E:\\a\\b.py",'
        '"content":"rows = [{\"k\": \"v\"}, {\"k\": \"w\"}]\n"}}'
    ),
}


def test_all_ambiguous_cases_parse():
    for name, raw in CASES.items():
        calls = proxy.parse_tool_calls(raw, ALLOWED)
        assert len(calls) == 1, (name, calls)
        assert calls[0]["name"] == "write", (name, calls)
        content = calls[0]["arguments"]["content"]
        # 内容必须完整、不被截断
        assert content.endswith("\n"), (name, repr(content))


def test_repair_keeps_inner_quotes():
    raw = CASES["list_of_strings"]
    calls = proxy.parse_tool_calls(raw, ALLOWED)
    content = calls[0]["arguments"]["content"]
    assert content.count('"') == 4, repr(content)
    assert '["a", "b"]' in content, repr(content)


def test_repair_result_is_valid_json():
    for name, raw in CASES.items():
        rep = proxy._repair_unescaped_json(raw)
        assert rep is not None, name
        # 与真实链路一致：引号修复后还要过一遍反斜杠修复，
        # 因为 Windows 路径（E:\a\b.py）本身是非法 JSON 转义。
        # 内容里的真实换行也不是合法 JSON 控制字符，同样要转义，
        # 真实链路用 raw_decode(strict=False) 容忍，这里一并模拟。
        fixed = proxy._fix_json_backslashes(rep)
        obj = json.loads(fixed, strict=False)
        assert obj["name"] == "write", name
