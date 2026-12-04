# -*- coding: utf-8 -*-
"""全面评测：正确率（提取最终答案）、格式遵守、工具链、稳定性、延迟。

判分原则：
- 正确率看最终答案，不看有没有写推理过程；
- 格式遵守单独统计（是否只输出要求的内容）；
- 429 / 空流 / 超时记为 N/A，不算模型答错；
- 每个任务重复 3 次，取多数；少于 2 次可用则整项 N/A。
"""
import asyncio
import json
import re
import statistics
import time
from pathlib import Path

import httpx

import bench_all as old

OUT = Path("bench_full_results.json")
REPEATS = 3
REQUEST_TIMEOUT = 115.0
BACKOFF = (3, 6, 9, 12)

TOOLS = [{"type": "function", "function": {
    "name": "lookup", "description": "读取指定票号的库存记录",
    "parameters": {"type": "object", "properties": {"ticket": {"type": "string"}},
                   "required": ["ticket"]}}}]

LONG_PROMPT = old.LONG_TEXT + "\n求本次发票设备本体金额合计。只输出整数，不加千位分隔。"
JSON_PROMPT = ("严格输出 JSON 对象：订单甲3件每件7元；订单乙2件每件11元，退回乙1件。"
               "仅含整数键值对 件数、金额，表示退货后净值。")

TASKS = {
    "logic": {
        "prompt": ("A、B、C各是骑士或骗子。骑士永远说真话，骗子永远说假话。"
                   "A说B是骗子，B说C是骗子，C说A和B都是骗子。"
                   "按ABC顺序只输出三个汉字，用真代表骑士，假代表骗子。"),
        "max_tokens": 2048,
    },
    "trace": {
        "prompt": ("Python代码如下，不运行工具。只输出print的结果。\n"
                   "a=[[1],[2]]; b=a[:]; b[0]+=[3]; b[1]=[4]; a.append(b[0]); "
                   "b[0].append(5); print(sum(map(sum,a)),sum(map(sum,b)))"),
        "max_tokens": 4096,
    },
    "extract": {"prompt": LONG_PROMPT, "max_tokens": 8192},
    "json": {"prompt": JSON_PROMPT, "max_tokens": 1024},
    "format": {"prompt": old.FORMAT_Q, "max_tokens": 512},
    "tool": {
        "prompt": "先调用 lookup 查询票号 BX-17。工具返回库存后，用库存减去预留量，只回答剩余数量的整数。",
        "max_tokens": 1024, "tools": True,
    },
    "loop": {
        "prompt": "先调用 lookup 查询票号 BX-17。工具返回库存后，用库存减去预留量，只回答剩余数量的整数。",
        "max_tokens": 1024, "tools": True,
    },
}

ROUTES = [
    ("school-genai", "http://127.0.0.1:8787/v1", "dummy", "Kimi-K3.1-Pro", 4),
    ("school-genai", "http://127.0.0.1:8787/v1", "dummy", "GLM-5.3-Flash", 4),
    ("school-genai", "http://127.0.0.1:8787/v1", "dummy", "Qwen-3.8", 4),
    ("school-genai", "http://127.0.0.1:8787/v1", "dummy", "DeepSeek-V4.1-Flash", 4),
    ("school-gateway", old.SG[0], old.SG[1], "deepseek-v4.1-flash", 2),
    ("school-gateway", old.SG[0], old.SG[1], "deepseek-v4.1-flash:1017", 2),
    ("school-gateway", old.SG[0], old.SG[1], "glm-5.3", 2),
    ("school-gateway", old.SG[0], old.SG[1], "glm-5.3-flash", 2),
    ("amd-radeon", old.AMD[0], old.AMD[1], "DeepSeek-V4.1-Flash", 2),
    ("amd-radeon", old.AMD[0], old.AMD[1], "GLM-5.3-Flash", 2),
    ("amd-radeon", old.AMD[0], old.AMD[1], "DeepSeek-V4-Flash", 2),
]

SKIPPED = [
    ("school-genai", "GPT-6.2-Sol", "本轮 403：账号额度不足"),
    ("school-genai", "GPT-6.2-Astra", "本轮 403：账号额度不足"),
    ("school-genai", "GPT-6.1-Terra", "本轮 403：账号额度不足"),
    ("school-genai", "GPT-6-Luna", "本轮 403：账号额度不足"),
]

SEM = {
    "school-genai": asyncio.Semaphore(4),
    "school-gateway": asyncio.Semaphore(2),
    "amd-radeon": asyncio.Semaphore(2),
}


def norm(text):
    return re.sub(r"\s+", "", text or "")


def grade(task, res):
    """Return (correct, bare). correct may be None when no usable answer."""
    if not res.get("usable"):
        return None, None
    text = res.get("text") or ""
    if task == "logic":
        hits = re.findall(r"[真假]{3}", text)
        ok = bool(hits) and hits[-1] == "假真假"
        bare = norm(text) == "假真假"
        return ok, bare
    if task == "trace":
        tail = text[-400:]
        ok = bool(re.search(r"(?<!\d)20(?!\d)[^\d]{0,12}(?<!\d)13(?!\d)", tail, re.S))
        bare = norm(text) == "2013"
        return ok, bare
    if task == "extract":
        clean = text.replace(",", "").replace("，", "")
        ok = "45380" in clean
        bare = norm(text) == "45380"
        return ok, bare
    if task == "json":
        m = re.search(r"\{.*\}", text, re.S)
        ok = False
        if m:
            try:
                obj = json.loads(m.group(0))
                ok = obj.get("件数") == 4 and obj.get("金额") == 32
            except Exception:
                ok = False
        bare = norm(text) in ('{"件数":4,"金额":32}', "{'件数':4,'金额':32}")
        return ok, bare
    if task == "format":
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        ok = len(lines) == 3 and all(
            re.fullmatch(rf"- 项目{i}：{n}", ln)
            for i, (ln, n) in enumerate(zip(lines, ("3", "7", "11")), 1))
        return ok, ok
    if task == "tool":
        calls = res.get("calls") or []
        ok = False
        if len(calls) == 1:
            fn = calls[0].get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            ok = fn.get("name") == "lookup" and args == {"ticket": "BX-17"}
        return ok, ok
    if task == "loop":
        calls = res.get("calls") or []
        ok = not calls and bool(re.search(r"(?<!\d)55(?!\d)", text))
        bare = norm(text) == "55"
        return ok, bare
    raise ValueError(task)


async def one_request(client, base, key, model, task, messages, tools):
    spec = TASKS[task]
    body = {"model": model, "messages": messages, "stream": True,
            "max_tokens": spec["max_tokens"]}
    if tools:
        body["tools"] = TOOLS
    t0 = time.monotonic()
    prev = t0
    row = {"task": task, "http": None, "error": None, "empty": False,
           "first": None, "max_gap": 0.0, "heartbeats": 0, "done": False,
           "finish": None, "text": "", "calls": [], "usable": False}
    calls = {}

    async def run():
        nonlocal prev
        async with client.stream("POST", base + "/chat/completions", json=body,
                                 headers={"Authorization": "Bearer " + key}) as r:
            row["http"] = r.status_code
            if r.status_code != 200:
                raw = (await r.aread()).decode("utf-8", "ignore")
                row["error"] = raw[:300].replace("\n", " ")
                return
            async for line in r.aiter_lines():
                if line.startswith(":"):
                    row["heartbeats"] += 1
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    row["done"] = True
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if "error" in obj:
                    row["error"] = str(obj["error"])[:300]
                    row["empty"] = "空内容" in row["error"]
                    break
                for ch in obj.get("choices") or []:
                    d = ch.get("delta") or {}
                    piece = d.get("content") or ""
                    rc = d.get("reasoning_content") or d.get("reasoning") or ""
                    tc = d.get("tool_calls") or []
                    if piece or rc or tc:
                        now = time.monotonic()
                        row["max_gap"] = max(row["max_gap"], now - prev)
                        prev = now
                        if piece and row["first"] is None:
                            row["first"] = round(now - t0, 2)
                    row["text"] += piece
                    row["reasoning_len"] = row.get("reasoning_len", 0) + len(rc)
                    for x in tc:
                        v = calls.setdefault(x.get("index", 0), {
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""}})
                        v["id"] += x.get("id") or ""
                        f = x.get("function") or {}
                        for k in ("name", "arguments"):
                            v["function"][k] += f.get(k) or ""
                    if ch.get("finish_reason"):
                        row["finish"] = ch["finish_reason"]
                        row["done"] = True
    try:
        await asyncio.wait_for(run(), REQUEST_TIMEOUT)
    except asyncio.TimeoutError:
        row["error"] = "TimeoutError"
    except Exception as exc:
        row["error"] = type(exc).__name__ + ": " + str(exc)[:120]

    row.update(seconds=round(time.monotonic() - t0, 2),
               max_gap=round(max(row["max_gap"], time.monotonic() - prev), 2),
               calls=list(calls.values()))
    visible = bool(row["text"].strip()) or bool(row["calls"])
    row["usable"] = bool(visible and row["done"] and row["finish"] in (
        "stop", "tool_calls", "length"))
    if not visible:
        row["empty"] = True
    row["text"] = row["text"][-600:]
    return row


async def fetch(client, base, key, model, task, messages, tools):
    delay = 0
    last = None
    for attempt in range(4):
        res = await one_request(client, base, key, model, task, messages, tools)
        last = res
        if res["usable"]:
            return res
        code = res.get("http")
        retryable = code in (429, 500, 502, 503, 504) or (
            res.get("error") and any(k in res["error"] for k in (
                "限流", "capacity", "超时", "Timeout", "ReadError")))
        if not retryable or attempt == 3:
            return res
        delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
        await asyncio.sleep(delay)
    return last


async def run_model(client, provider, base, key, model):
    print("START", model, flush=True)
    result = {"provider": provider, "model": model, "route": base,
              "tasks": {}, "skipped": False}
    for task in TASKS:
        attempts = []
        tool_correct = True
        for rep in range(REPEATS):
            if task == "loop":
                first = attempts  # not used
                prev = result["tasks"].get("tool", {})
                prev_attempt = prev.get("raw_attempts", [])
                if rep >= len(prev_attempt) or not prev_attempt[rep].get("calls"):
                    attempts.append({"correct": None, "usable": False,
                                     "error": "no valid first tool call"})
                    continue
                tool_call = prev_attempt[rep]["calls"][0]
                msgs = [{"role": "user", "content": TASKS["loop"]["prompt"]},
                        {"role": "assistant", "content": None,
                         "tool_calls": [tool_call]},
                        {"role": "tool", "tool_call_id": tool_call.get("id") or "c1",
                         "content": "库存=73，预留量=18"}]
            else:
                msgs = [{"role": "user", "content": TASKS[task]["prompt"]}]
            res = await fetch(client, base, key, model, task, msgs,
                              TASKS[task].get("tools", False))
            correct, bare = grade(task, res)
            attempts.append({
                "correct": correct, "bare": bare, "usable": res["usable"],
                "http": res["http"], "finish": res["finish"],
                "seconds": res["seconds"], "first": res["first"],
                "max_gap": res["max_gap"], "heartbeats": res["heartbeats"],
                "error": (res["error"] or "")[:160],
                "text": res["text"], "calls": res["calls"],
                "reasoning_len": res.get("reasoning_len", 0),
            })
            await asyncio.sleep(0.3)
        usable = [a for a in attempts if a.get("usable")]
        corrects = [a["correct"] for a in usable if a.get("correct") is not None]
        majority = bool(corrects) and sum(1 for x in corrects if x) * 2 > len(corrects)
        result["tasks"][task] = {
            "attempts": attempts,
            "graded": len(corrects),
            "correct": majority if corrects else None,
            "score": (sum(1 for x in corrects if x) / len(corrects)) if corrects else None,
            "bare": (sum(1 for a in usable if a.get("bare")) / len(usable)) if usable else None,
        }
        # keep raw attempts for loop chaining, then strip large text
        result["tasks"][task]["raw_attempts"] = attempts
        print(" ", task, "graded", len(corrects), "majority", majority,
              "score", result["tasks"][task]["score"], flush=True)

    # summary metrics
    all_att = [a for t in result["tasks"].values() for a in t["attempts"]]
    result["metrics"] = {
        "requests": len(all_att),
        "usable": sum(1 for a in all_att if a.get("usable")),
        "empty": sum(1 for a in all_att if a.get("error") and "空内容" in a["error"]),
        "timeout": sum(1 for a in all_att if a.get("error") == "TimeoutError"),
        "http_errors": sum(1 for a in all_att if a.get("http") not in (None, 200)),
        "max_gap": max((a.get("max_gap") or 0) for a in all_att),
        "median_first": statistics.median(
            [a["first"] for a in all_att if a.get("first")]) if any(
            a.get("first") for a in all_att) else None,
        "median_seconds": statistics.median(
            [a["seconds"] for a in all_att if a.get("usable")]) if any(
            a.get("usable") for a in all_att) else None,
    }
    # strip raw to keep output manageable
    for t in result["tasks"].values():
        t.pop("raw_attempts", None)
    print("DONE", model, result["metrics"], flush=True)
    return result


async def main():
    sem = SEM
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT + 15) as client:
        async def guarded(provider, base, key, model, limit):
            async with sem[provider]:
                return await run_model(client, provider, base, key, model)

        pending = [guarded(p, b, k, m, n) for p, b, k, m, n in ROUTES]
        results = []
        for fut in asyncio.as_completed(pending):
            results.append(await fut)
            payload = {"results": results, "skipped": [
                {"provider": p, "model": m, "reason": r} for p, m, r in SKIPPED]}
            OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")

    print("\n==== SUMMARY ====")
    print("%-14s %-27s %5s %5s %6s %8s %8s" % (
        "provider", "model", "ok", "n", "bare", "maxGap", "medSec"))
    for r in results:
        tasks = r["tasks"]
        ok = sum(1 for t in tasks.values() if t["correct"] is True)
        n = sum(1 for t in tasks.values() if t["correct"] is not None)
        bares = [t["bare"] for t in tasks.values() if t["bare"] is not None]
        bare = sum(bares) / len(bares) if bares else 0
        m = r["metrics"]
        print("%-14s %-27s %5d %5d %6.0f%% %8.1f %8.2f" % (
            r["provider"], r["model"], ok, n, bare * 100,
            m["max_gap"], m["median_seconds"] or 0))


if __name__ == "__main__":
    asyncio.run(main())
