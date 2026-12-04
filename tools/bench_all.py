"""全量横向评测：11 个模型 × 8 项，自动判分

维度：工具调用 / 多轮工具循环 / 代码执行 / 逻辑推理 / 长文本取数 / JSON 严格输出 / 格式遵守 / 首字延迟
结果写入 bench_all.json，并打印汇总表。
"""
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

PROXY = "http://127.0.0.1:8787/v1"
SG = ("https://llm.magician.team/v1",
      "sk-d5bc8a9ded914b8a953d0146aa4ec1e3b39d8f1121f94ba5b655293fea3890c8")
AMD = ("https://developer.amd.com.cn/radeon/api/v1",
       "rc-5a6a230fb435c53d7e64e893a612a5d5380b2f5715c5488e")

# (显示名, base, key, model, 备注)
MODELS = [
    ("校内 DeepSeek-V4.1", PROXY, "dummy", "DeepSeek-V4.1-Flash", "school-genai"),
    ("校内 Kimi-K3.1-Pro", PROXY, "dummy", "Kimi-K3.1-Pro", "school-genai"),
    ("校内 GLM-5.3-Flash", PROXY, "dummy", "GLM-5.3-Flash", "school-genai"),
    ("校内 Qwen-3.8", PROXY, "dummy", "Qwen-3.8", "school-genai"),

    ("网关 DS-V4.1", SG[0], SG[1], "deepseek-v4.1-flash", "school-gateway"),
    ("网关 DS-V4.1-1017", SG[0], SG[1], "deepseek-v4.1-flash:1017", "school-gateway"),
    ("网关 GLM-5.3", SG[0], SG[1], "glm-5.3", "school-gateway"),
    ("网关 GLM-5.3-Flash", SG[0], SG[1], "glm-5.3-flash", "school-gateway"),

    ("AMD DS-V4.1-Flash", AMD[0], AMD[1], "DeepSeek-V4.1-Flash", "amd-radeon"),
    ("AMD GLM-5.3-Flash", AMD[0], AMD[1], "GLM-5.3-Flash", "amd-radeon"),
    ("AMD DS-V4-Flash", AMD[0], AMD[1], "DeepSeek-V4-Flash", "amd-radeon"),
]

TOOLS = [
    {"type": "function", "function": {
        "name": "shell", "description": "在 Windows 上执行 PowerShell 命令",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                       "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "read", "description": "读取本地文件",
        "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}},
                       "required": ["filePath"]}}},
]

CODE_Q = """用 Python 写函数 merge_intervals(intervals)：输入若干 [start, end] 闭区间（可能无序、重叠或首尾相接），
返回合并后的列表，按起点升序。要正确处理空列表、单元素、[1,4] 与 [4,5] 相接的情况。
只输出一个 ```python 代码块，不要解释，不要写测试。"""

CODE_TESTS = """
cases = [
    ([], []),
    ([[1, 3], [2, 6], [8, 10]], [[1, 6], [8, 10]]),
    ([[1, 4], [4, 5]], [[1, 5]]),
    ([[5, 7], [1, 2]], [[1, 2], [5, 7]]),
    ([[1, 10], [2, 3]], [[1, 10]]),
    ([[1, 2], [3, 4]], [[1, 2], [3, 4]]),
]
bad = 0
for inp, want in cases:
    got = merge_intervals([list(x) for x in inp])
    got = [list(x) for x in got]
    if got != want:
        bad += 1
        print("FAIL", inp, "->", got, "want", want)
print("RESULT", "OK" if bad == 0 else "BAD")
"""

LOGIC_Q = """岛上只有骑士（永远说真话）和骗子（永远说假话）。三个人各说一句：
A：B 是骗子。
B：C 是骗子。
C：A 和 B 都是骗子。
判断三人身份。最后一行只写：答案：A=骑士/骗子, B=骑士/骗子, C=骑士/骗子"""

LONG_TEXT = (
    "以下是实验室采购记录。\n"
    "第一批：示波器 12,800 元；第二批：信号发生器 6,400 元；第三批：电源 2,150 元。"
    "中间报销差旅费 900 元，不属于设备。第四批：万用表 780 元。"
    "第五批：逻辑分析仪 15,300 元，其中 1,200 元是延保服务费，不属于设备本体。"
    "第六批：焊接台 3,600 元，另有运费 260 元不计入设备。"
    "第七批：示波器探头 4,050 元；第八批：机箱 1,180 元；第九批：线材 320 元。"
    "补充：第二批实际只到货一半，但发票金额不变；价格均含税。"
    "另外，去年结转的 5,000 元不纳入本次统计。"
)
LONG_Q = ("只统计设备本体金额（排除差旅、延保、运费和去年结转）求合计。"
          "最后一行只写：合计：<数字>")
LONG_ANSWER = 45380

JSON_Q = """把下面这句话转成 JSON，只输出 JSON，不要任何解释、不要代码块：
“上海科技大学周三下午三点在信息学院一楼开会，预计 20 人参加，主题是期末答辩。”
必须且只能包含这些字段：{"title": 字符串, "people": 整数, "place": 字符串, "weekday": 字符串}"""

FORMAT_Q = """请输出恰好三行，不要编号说明、不要多余文字，每行格式必须为 `- 项目N：<数字>`，
其中数字依次为 3、7、11。"""


def _post_once(base, key, payload, timeout, stream):
    h = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    t0 = time.time()
    if stream:
        with httpx.Client(timeout=timeout) as c:
            with c.stream("POST", base + "/chat/completions", json=payload, headers=h) as r:
                if r.status_code != 200:
                    r.read()
                    return {"ok": False, "err": f"HTTP {r.status_code} {r.text[:60]}",
                            "status": r.status_code, "dt": time.time() - t0}
                for line in r.iter_lines():
                    if line.startswith("data:") and "[DONE]" not in line:
                        return {"ok": True, "ttft": round(time.time() - t0, 2)}
        return {"ok": False, "err": "空流", "dt": time.time() - t0}
    r = httpx.post(base + "/chat/completions", json=payload, headers=h, timeout=timeout)
    dt = time.time() - t0
    if r.status_code != 200:
        return {"ok": False, "err": f"HTTP {r.status_code} {r.text[:60]}",
                "status": r.status_code, "dt": dt}
    j = r.json()
    return {"ok": True, "msg": j["choices"][0]["message"],
            "finish": j["choices"][0].get("finish_reason"),
            "usage": j.get("usage") or {}, "dt": dt}


def post(base, key, payload, timeout=300, stream=False, tries=5, wait=12):
    """429 / 5xx 自动退避重试，避免把限流算成模型能力差"""
    last = {"ok": False, "err": "未执行"}
    for i in range(tries):
        try:
            last = _post_once(base, key, payload, timeout, stream)
        except Exception as e:
            last = {"ok": False, "err": f"{type(e).__name__}: {str(e)[:60]}", "status": 0}
        if last.get("ok"):
            return last
        code = last.get("status") or 0
        retryable = code in (429, 500, 502, 503, 504) or "限流" in str(last.get("err"))
        if not retryable or i + 1 >= tries:
            return last
        time.sleep(wait)
    return last


def text_of(msg):
    return (msg.get("content") or "").strip()


def run_code(src):
    m = re.search(r"```(?:python)?\s*(.*?)```", src, re.S)
    code = m.group(1) if m else src
    prog = code + "\n" + CODE_TESTS
    try:
        p = subprocess.run([sys.executable, "-c", prog], capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return False, "超时"
    out = (p.stdout or "") + (p.stderr or "")
    if "RESULT OK" in out:
        return True, "通过"
    fail = [ln for ln in out.splitlines() if ln.startswith("FAIL")]
    return False, (fail[0][:90] if fail else out.strip()[-90:] or "无输出")


def grade_tool(base, key, model):
    r = post(base, key, {"model": model, "max_tokens": 400, "tools": TOOLS,
                         "messages": [{"role": "user",
                                       "content": "我想知道当前目录，请先调用 shell 工具执行 Get-Location。"}]})
    if not r["ok"]:
        return False, r["err"]
    tc = r["msg"].get("tool_calls")
    if not tc:
        return False, "未调用工具"
    fn = tc[0].get("function", {})
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except Exception:
        return False, "参数不是合法 JSON"
    if fn.get("name") not in ("shell", "read"):
        return False, f"工具名异常 {fn.get('name')}"
    if not isinstance(args, dict) or not args:
        return False, "参数为空"
    return True, f"{fn['name']}({list(args)[0]})"


def grade_loop(base, key, model):
    msgs = [{"role": "user", "content": "当前目录有几个 .py 文件？请先调用 shell 查看。"}]
    r1 = post(base, key, {"model": model, "max_tokens": 500, "tools": TOOLS, "messages": msgs})
    if not r1["ok"]:
        return False, r1["err"]
    tc = r1["msg"].get("tool_calls")
    if not tc:
        return False, "第1轮未调用"
    msgs += [
        {"role": "assistant", "content": None, "tool_calls": tc},
        {"role": "tool", "tool_call_id": tc[0].get("id", "c1"), "name": "shell",
         "content": "a.py\nb.py\nc.py\nd.py\ne.py"},
        {"role": "user", "content": "根据工具结果回答：几个 .py 文件？只回答数字。"},
    ]
    r2 = post(base, key, {"model": model, "max_tokens": 300, "tools": TOOLS, "messages": msgs})
    if not r2["ok"]:
        return False, "第2轮 " + r2["err"]
    if r2["msg"].get("tool_calls"):
        return False, "第2轮又调工具"
    txt = text_of(r2["msg"])
    return (bool(re.search(r"\b5\b|五", txt)), txt[:40] or "空")


def grade_code(base, key, model):
    r = post(base, key, {"model": model, "max_tokens": 1800,
                         "messages": [{"role": "user", "content": CODE_Q}]})
    if not r["ok"]:
        return False, r["err"]
    return run_code(text_of(r["msg"]))


def grade_logic(base, key, model):
    r = post(base, key, {"model": model, "max_tokens": 900,
                         "messages": [{"role": "user", "content": LOGIC_Q}]})
    if not r["ok"]:
        return False, r["err"]
    txt = text_of(r["msg"])
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    last = lines[-1] if lines else ""
    ok = ("A=骗子" in last and "B=骑士" in last and "C=骗子" in last)
    return ok, last[:60] or "空"


def grade_long(base, key, model):
    r = post(base, key, {"model": model, "max_tokens": 900,
                         "messages": [{"role": "user", "content": LONG_TEXT + "\n\n" + LONG_Q}]})
    if not r["ok"]:
        return False, r["err"]
    txt = text_of(r["msg"])
    nums = {int(n.replace(",", "")) for n in re.findall(r"\d[\d,]{3,}", txt)}
    ok = LONG_ANSWER in nums
    return ok, ("正确" if ok else f"错，给出 {sorted(nums)[-2:] if nums else '无数字'}")


def grade_json(base, key, model):
    r = post(base, key, {"model": model, "max_tokens": 500,
                         "messages": [{"role": "user", "content": JSON_Q}]})
    if not r["ok"]:
        return False, r["err"]
    txt = text_of(r["msg"])
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return False, "没有 JSON"
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return False, "JSON 解析失败"
    keys = {"title", "people", "place", "weekday"}
    if set(obj) != keys:
        return False, f"字段不符 {sorted(obj)}"
    if not isinstance(obj["people"], int) or not isinstance(obj["title"], str):
        return False, "类型不符"
    return True, "字段类型正确"


def grade_format(base, key, model):
    r = post(base, key, {"model": model, "max_tokens": 300,
                         "messages": [{"role": "user", "content": FORMAT_Q}]})
    if not r["ok"]:
        return False, r["err"]
    txt = text_of(r["msg"])
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    if len(lines) != 3:
        return False, f"行数 {len(lines)}"
    for i, (ln, num) in enumerate(zip(lines, ("3", "7", "11")), 1):
        if not re.fullmatch(rf"- 项目{i}：{num}", ln):
            return False, f"格式不符：{ln[:30]}"
    return True, "严格符合"


TASKS = [
    ("tool", grade_tool), ("loop", grade_loop), ("code", grade_code),
    ("logic", grade_logic), ("long", grade_long), ("json", grade_json),
    ("format", grade_format),
]


def bench_model(entry):
    name, base, key, model, provider = entry
    row = {"name": name, "provider": provider, "model": model, "tasks": {}}

    r = post(base, key, {"model": model, "max_tokens": 64, "stream": True,
                         "messages": [{"role": "user", "content": "用一句话说明什么是二分查找。"}]},
             stream=True)
    row["ttft"] = r.get("ttft") if r.get("ok") else None
    if not r.get("ok"):
        row["ttft_err"] = str(r.get("err"))[:60]

    for tname, fn in TASKS:
        ok, detail = fn(base, key, model)
        row["tasks"][tname] = {"ok": bool(ok), "detail": str(detail)[:80]}
        print(f"  [{name:20s}] {tname:7s} {'✓' if ok else '✗'} {str(detail)[:60]}", flush=True)
        time.sleep(1)

    row["score"] = sum(1 for t in row["tasks"].values() if t["ok"])
    print(f"== {name}: {row['score']}/{len(TASKS)}  ttft={row['ttft']}s", flush=True)
    return row


def main():
    groups = {}
    for e in MODELS:
        groups.setdefault(e[4], []).append(e)

    def run_group(entries):
        out = []
        for e in entries:
            try:
                out.append(bench_model(e))
            except Exception as ex:
                out.append({"name": e[0], "provider": e[4], "model": e[3], "tasks": {},
                            "score": 0, "error": f"{type(ex).__name__}: {ex}"})
        return out

    with ThreadPoolExecutor(max_workers=3) as ex:
        futures = [ex.submit(run_group, v) for v in groups.values()]
        rows = [r for f in futures for r in f.result()]

    with open("bench_all.json", "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)

    order = [t for t, _ in TASKS]
    print("\n\n" + "=" * 100)
    print(f"{'模型':22s} {'总分':6s} " + " ".join(f"{t:6s}" for t in order) + f" {'TTFT':6s}")
    for r in sorted(rows, key=lambda x: -x["score"]):
        marks = " ".join(("  ✓   " if r["tasks"].get(t, {}).get("ok") else "  ✗   ") for t in order)
        print(f"{r['name']:22s} {r['score']}/7   {marks} {str(r['ttft']):6s}")


if __name__ == "__main__":
    main()
