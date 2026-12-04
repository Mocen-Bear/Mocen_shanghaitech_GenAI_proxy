"""稳定性压测：连续 5 轮工具循环，每轮都必须「调工具」或「给出最终答案」，
不允许出现「既没调用、也没有内容」的静默停住。"""
import json
import time

import httpx

BASE = "http://127.0.0.1:8787/v1"
MODEL = "DeepSeek-V4.1-Flash"
TOOLS = [{"type": "function", "function": {
    "name": "shell", "description": "执行 PowerShell 命令",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                   "required": ["command"]}}}]

FAKE = {
    "Get-ChildItem *.py": "bench.py\nproxy.py\ntest.py",
    "Get-Content proxy.py -TotalCount 5": "import base64\nimport json\nimport os",
    "Get-Location": "E:\\agents\\opencode\\反代genAI",
    "Get-ChildItem *.md": "README.md",
    "git status": "clean",
}

msgs = [{"role": "user", "content":
         "分步检查这个项目：1) 列出 .py 文件 2) 读 proxy.py 前 5 行 3) 看当前目录 "
         "4) 列出 .md 文件 5) 查 git 状态。每步都要真的调用 shell，一次只做一步。"}]
anomalies = []
for round_no in range(1, 8):
    try:
        r = httpx.post(BASE + "/chat/completions",
                       json={"model": MODEL, "stream": False, "tools": TOOLS, "messages": msgs},
                       timeout=300)
    except Exception as e:
        anomalies.append(f"第{round_no}轮 请求异常 {type(e).__name__}")
        break
    if r.status_code != 200:
        print(f"第{round_no}轮 HTTP {r.status_code}: {r.text[:120]}")
        anomalies.append(f"第{round_no}轮 HTTP {r.status_code}")
        break

    ch = r.json()["choices"][0]
    msg = ch["message"]
    tc = msg.get("tool_calls")
    txt = (msg.get("content") or "").strip()
    if tc:
        fn = tc[0]["function"]
        try:
            args = json.loads(fn["arguments"])
        except Exception:
            args = {}
        cmd = args.get("command", "")
        out = next((v for k, v in FAKE.items() if k.lower() in cmd.lower()), "OK")
        print(f"第{round_no}轮 → 调用 {fn['name']}: {cmd[:60]!r}")
        msgs += [
            {"role": "assistant", "content": None, "tool_calls": tc},
            {"role": "tool", "tool_call_id": tc[0]["id"], "name": fn["name"], "content": out},
        ]
    elif txt:
        print(f"第{round_no}轮 → 最终回答 {len(txt)} 字符: {txt[:60]!r}")
        break
    else:
        print(f"第{round_no}轮 → 既无工具调用也无内容（静默停住）")
        anomalies.append(f"第{round_no}轮 静默空白")
        break
    time.sleep(1)

print("\n结论:", "通过，没有静默停住" if not anomalies else "发现问题 " + "; ".join(anomalies))
