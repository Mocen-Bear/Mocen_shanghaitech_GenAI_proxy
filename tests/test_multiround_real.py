"""真实上游多轮工具循环：连续 5 轮，每轮都可能空流/计划句。

目标：确认 .17 的重试预算在真实上游下不会让循环在中途静默结束。
任何一轮既没有 tool_calls 又没有实质正文，就算失败。
"""
import json
import sys
import time

import httpx

BASE = "http://127.0.0.1:8787"
MODEL = "DeepSeek-V4.1-Flash"
TOOLS = [{
    "type": "function",
    "function": {
        "name": "read",
        "description": "读取文件指定行范围",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "required": ["path"],
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "list_dir",
        "description": "列出目录",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
}]

FILES = {
    "E:/agents/opencode/反代genAI/proxy.py": "VERSION = '2026-12-01.17'\n...\n",
    "E:/agents/opencode/反代genAI/auto_login.py": "def sso_login():\n    ...\n",
    "E:/agents/opencode/反代genAI/token_refresh.py": "def sso_alive():\n    ...\n",
}

FAILS = []
SKIPPED = []


def check(label, cond, extra=""):
    print(("  PASS " if cond else "  FAIL ") + label
          + (("   " + str(extra)) if extra and not cond else ""))
    if not cond:
        FAILS.append(label)


def _upstream_busy(status, text):
    """真实上游限流/繁忙：这是环境状态，不是代理缺陷，应当跳过而不是判失败。"""
    if status == 200:
        return False
    blob = (text or "").lower()
    return any(k in blob for k in ("限流", "上游", "busy", "rate", "稍后再试", "繁忙"))


def main():
    with httpx.Client(base_url=BASE, timeout=240) as c:
        msgs = [{"role": "user", "content":
                 "依次读取这三个文件的开头，每读完一个再看下一个："
                 "proxy.py、auto_login.py、token_refresh.py。全部读完再总结。"}]
        rounds_ok = 0
        for i in range(6):
            t0 = time.time()
            r = c.post("/v1/chat/completions", json={
                "model": MODEL, "messages": msgs, "tools": TOOLS, "stream": False})
            dt = time.time() - t0
            if r.status_code != 200:
                if _upstream_busy(r.status_code, r.text):
                    print("  SKIP 第 %d 轮：上游限流/繁忙，跳过真实压测 (%s)"
                          % (i + 1, r.text[:80]))
                    SKIPPED.append("upstream-busy")
                    break
                check("第 %d 轮 HTTP 200" % (i + 1), False,
                      "%s %s" % (r.status_code, r.text[:150]))
                break
            msg = r.json()["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            text = (msg.get("content") or "").strip()
            ok = bool(calls) or len(text) >= 30
            check("第 %d 轮没有空转 (%.1fs)" % (i + 1, dt), ok,
                  "calls=%d text=%r" % (len(calls), text[:100]))
            if not ok:
                break
            rounds_ok += 1

            if not calls:
                print("    模型给出最终答复，循环自然结束")
                break

            # 回传工具结果
            msgs.append({"role": "assistant", "content": None,
                         "tool_calls": [{"id": x["id"], "type": "function",
                                         "function": x["function"]} for x in calls]})
            for x in calls:
                fn = x["function"]["name"]
                try:
                    args = json.loads(x["function"]["arguments"] or "{}")
                except Exception:
                    args = {}
                if fn == "read":
                    p = args.get("path", "")
                    content = FILES.get(p) or FILES.get(p.replace("\\", "/")) or "(文件不存在)"
                    msgs.append({"role": "tool", "tool_call_id": x["id"], "content": content})
                else:
                    msgs.append({"role": "tool", "tool_call_id": x["id"],
                                 "content": "\n".join(FILES)})

        check("至少推进了 3 轮", rounds_ok >= 3, "rounds_ok=%d" % rounds_ok)

    print()
    if SKIPPED:
        print("RESULT: SKIPPED (真实上游限流/繁忙，未计入失败)")
        return 0
    if FAILS:
        print("RESULT: %d 项失败 -> %s" % (len(FAILS), FAILS))
        return 1
    print("RESULT: ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
