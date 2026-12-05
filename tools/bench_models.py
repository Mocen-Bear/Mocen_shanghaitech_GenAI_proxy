"""横向评测 GenAI 校内模型（不含 GPT 原厂）——以「当 Agent 用」为标准

评分维度：
  tool   工具调用格式是否规范（能否被代理解析成 tool_calls）
  code   代码题是否能通过真实单元测试
  logic  逻辑题答案是否正确
  long   长文本里取数是否准确（考注意力）
  speed  首字/完整响应耗时
"""
import json
import re
import time

import httpx

BASE = "http://127.0.0.1:8787/v1"
MODELS = ["deepseek-pro", "kimi", "chatglm", "qwen-instruct"]

TOOLS = [
    {"type": "function", "function": {
        "name": "shell", "description": "在 Windows 上执行 PowerShell 命令",
        "parameters": {"type": "object",
                       "properties": {"command": {"type": "string"}},
                       "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "read", "description": "读取本地文件",
        "parameters": {"type": "object",
                       "properties": {"filePath": {"type": "string"}},
                       "required": ["filePath"]}}},
]


def call(model, msgs, tools=None, max_tokens=2048):
    body = {"model": model, "messages": msgs, "stream": False, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
    t0 = time.time()
    try:
        r = httpx.post(f"{BASE}/chat/completions", json=body, timeout=300)
        dt = time.time() - t0
    except Exception as e:
        return {"ok": False, "err": str(e), "dt": time.time() - t0}
    if r.status_code != 200:
        return {"ok": False, "err": f"HTTP {r.status_code} {r.text[:150]}", "dt": dt}
    j = r.json()
    ch = j["choices"][0]
    return {"ok": True, "dt": dt, "msg": ch["message"], "finish": ch.get("finish_reason")}


# ---------------------------------------------------------------- 题目
CODE_Q = """用 Python 写一个函数 merge_intervals(intervals)，输入是若干 [start, end] 闭区间（可能无序、可能重叠或相接），
返回合并后的区间列表，按起点升序。要求处理空列表、单元素、首尾相接（如 [1,4] 与 [4,5] 应合并）。
只输出一个 ```python 代码块，不要解释，不要写测试。"""

LOGIC_Q = """岛上只有两类人：骑士永远说真话，骗子永远说假话。三个人 A、B、C 各说了一句话：
A 说：B 是骗子。
B 说：C 是骗子。
C 说：A 和 B 都是骗子。
请判断每个人的身份，并在最后一行只写答案，格式为 `答案：A=骑士/骗子, B=骑士/骗子, C=骑士/骗子`。"""

LONG_TEXT = (
    "以下是某实验室的采购记录（与问题无关的说明已省略）。\n"
    "第一批：示波器 12,800 元；第二批：信号发生器 6,400 元；第三批：电源 2,150 元。"
    "中间还报销了差旅费 900 元，但这不属于设备采购。第四批：万用表 780 元。"
    "第五批：逻辑分析仪 15,300 元，其中 1,200 元是延保服务费，不属于设备本体。"
    "第六批：焊接台 3,600 元，另有运费 260 元不计入设备。"
    "第七批：示波器探头 4,050 元；第八批：机箱 1,180 元；第九批：线材 320 元。"
    "补充说明：以上价格均为含税价；第二批实际只到货一半，但发票金额不变。"
    "另外，去年结转的 5,000 元不纳入本次统计。"
)
LONG_Q = ("根据上面的采购记录，只统计**设备本体**金额（排除差旅、延保、运费和去年结转），"
          "求合计。最后一行只写 `合计：<数字>`。")


def run_code_test(src: str):
    """把模型生成的代码跑真实用例"""
    m = re.search(r"```(?:python)?\s*(.*?)```", src, re.S)
    code = m.group(1) if m else src
    ns = {}
    try:
        exec(code, ns)
    except Exception as e:
        return False, f"代码无法执行: {type(e).__name__}: {e}"
    fn = ns.get("merge_intervals")
    if not callable(fn):
        return False, "没有定义 merge_intervals"
    cases = [
        ([], []),
        ([[1, 3], [2, 6], [8, 10]], [[1, 6], [8, 10]]),
        ([[1, 4], [4, 5]], [[1, 5]]),
        ([[5, 7], [1, 2]], [[1, 2], [5, 7]]),
        ([[1, 10], [2, 3]], [[1, 10]]),
        ([[1, 2], [3, 4]], [[1, 2], [3, 4]]),
    ]
    bad = []
    for inp, want in cases:
        try:
            got = fn([list(x) for x in inp])
        except Exception as e:
            bad.append(f"{inp} 抛异常 {type(e).__name__}")
            continue
        got = [list(x) for x in got]
        if got != want:
            bad.append(f"{inp} -> {got} 期望 {want}")
    return (not bad), ("通过" if not bad else "; ".join(bad[:2]))


LONG_ANSWER = 12800 + 6400 + 2150 + 780 + (15300 - 1200) + 3600 + 4050 + 1180 + 320


def main():
    rows = []
    for model in MODELS:
        print(f"\n===== {model} =====", flush=True)
        row = {"model": model}

        # 1) 工具调用
        r = call(model, [{"role": "user", "content":
                          "我想知道当前工作目录，并且需要读一下 README.md。请先调用工具。"}], TOOLS, 512)
        if not r["ok"]:
            row["tool"] = "ERR " + r["err"][:60]
            row["tool_ok"] = False
        else:
            tc = r["msg"].get("tool_calls")
            if tc:
                fn = tc[0]["function"]
                try:
                    args = json.loads(fn["arguments"])
                    good = fn["name"] in ("shell", "read") and isinstance(args, dict) and args
                    row["tool"] = f"OK {fn['name']}({list(args)[:2]})"
                    row["tool_ok"] = bool(good)
                except Exception:
                    row["tool"] = "参数不是合法 JSON"
                    row["tool_ok"] = False
            else:
                txt = (r["msg"].get("content") or "")[:60].replace("\n", " ")
                row["tool"] = f"未调用，直接回答：{txt}"
                row["tool_ok"] = False
        row["t_tool"] = round(r["dt"], 1)
        print("tool  :", row["tool"], f"({row['t_tool']}s)", flush=True)

        # 2) 代码
        r = call(model, [{"role": "user", "content": CODE_Q}], None, 1500)
        if not r["ok"]:
            row["code"], row["code_ok"] = "ERR " + r["err"][:60], False
        else:
            ok, why = run_code_test(r["msg"].get("content") or "")
            row["code"], row["code_ok"] = why, ok
        row["t_code"] = round(r["dt"], 1)
        print("code  :", row["code"], f"({row['t_code']}s)", flush=True)

        # 3) 逻辑
        r = call(model, [{"role": "user", "content": LOGIC_Q}], None, 800)
        if not r["ok"]:
            row["logic"], row["logic_ok"] = "ERR " + r["err"][:60], False
        else:
            txt = r["msg"].get("content") or ""
            last = [ln for ln in txt.strip().splitlines() if ln.strip()][-1]
            ok = ("A=骗子" in last and "B=骑士" in last and "C=骗子" in last)
            row["logic"], row["logic_ok"] = last[:80], ok
        row["t_logic"] = round(r["dt"], 1)
        print("logic :", row["logic"], f"({row['t_logic']}s)", flush=True)

        # 4) 长文本取数
        r = call(model, [{"role": "user", "content": LONG_TEXT + "\n\n" + LONG_Q}], None, 800)
        if not r["ok"]:
            row["long"], row["long_ok"] = "ERR " + r["err"][:60], False
        else:
            txt = r["msg"].get("content") or ""
            nums = set(re.findall(r"\d[\d,]{3,}", txt))
            flat = {int(n.replace(",", "")) for n in nums}
            ok = LONG_ANSWER in flat
            row["long_ok"] = ok
            row["long"] = f"{'对' if ok else '错'}，期望 {LONG_ANSWER}，文中出现 {sorted(flat)[-3:]}"
        row["t_long"] = round(r["dt"], 1)
        print("long  :", row["long"], f"({row['t_long']}s)", flush=True)

        row["score"] = sum(bool(row[k]) for k in ("tool_ok", "code_ok", "logic_ok", "long_ok"))
        row["t_total"] = round(row["t_tool"] + row["t_code"] + row["t_logic"] + row["t_long"], 1)
        rows.append(row)

    with open("bench_result.json", "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)

    print("\n=== 汇总 ===")
    print(f"{'模型':16s} {'得分':4s} {'工具':4s} {'代码':4s} {'逻辑':4s} {'长文':4s} {'总耗时':8s}")
    for r in sorted(rows, key=lambda x: (-x["score"], x["t_total"])):
        print(f"{r['model']:16s} {r['score']}/4  "
              f"{'✓' if r['tool_ok'] else '✗':4s} {'✓' if r['code_ok'] else '✗':4s} "
              f"{'✓' if r['logic_ok'] else '✗':4s} {'✓' if r['long_ok'] else '✗':4s} {r['t_total']}s")


if __name__ == "__main__":
    main()
