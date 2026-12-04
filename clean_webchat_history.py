"""清理 WebChat 历史会话。

用法：
  python clean_webchat_history.py            # 只删测试垃圾（默认，先干跑列出来）
  python clean_webchat_history.py --yes      # 真删测试垃圾
  python clean_webchat_history.py --all --yes  # 删全部历史
  python clean_webchat_history.py --list     # 只列出，不删

删除接口：GET {BASE}/ai/history/delete/groupId?id=<chatGroupId>
"""
import argparse
import asyncio
import sys

import httpx

import proxy

BASE = "https://genai.shanghaitech.edu.cn/htk"
ORIGIN = "https://genai.shanghaitech.edu.cn"

# 明显由测试/自动跑产生的会话特征
TEST_MARKERS = (
    "只回复", "二分查找", "自我介绍", "Update the existing checkpoint",
    "（历史）", "(历史)", "当前目录", "分步检查这个项目", "依次读取这三个文件",
)
TEST_EXACT = {"hi", "hello", "Hello", "OK", "clean", "继续"}


def hdr():
    return {
        "accept": "application/json, text/plain, */*",
        "x-access-token": proxy.load_token(),
        "origin": ORIGIN,
        "referer": ORIGIN + "/dialogue",
    }


def fetch_all(client):
    out, page = [], 1
    while True:
        r = client.get(BASE + "/ai/history/listByContentGroup",
                       params={"pageNo": page, "pageSize": 30, "userId": "", "question": ""},
                       headers=hdr())
        d = r.json()
        if not d.get("success"):
            print("列取失败:", d.get("message"))
            break
        res = d.get("result") or {}
        recs = res.get("records") or []
        out.extend(recs)
        total = res.get("total") or 0
        if len(out) >= total or not recs:
            break
        page += 1
    return out


def is_test(item):
    q = (item.get("question") or "").strip().replace("\n", " ")
    if q in TEST_EXACT:
        return True
    return any(m in q for m in TEST_MARKERS)


async def delete_one(client, sem, gid, stats):
    async with sem:
        for attempt in range(4):
            try:
                r = await client.get(BASE + "/ai/history/delete/groupId",
                                     params={"id": gid}, headers=hdr())
                d = r.json()
                if d.get("success"):
                    stats["ok"] += 1
                    return
                msg = str(d.get("message") or "")
                if "限流" in msg or "稍后" in msg or "频繁" in msg:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                stats["fail"] += 1
                print("  删除失败", gid, msg[:80])
                return
            except Exception as e:
                await asyncio.sleep(1.0 * (attempt + 1))
        stats["fail"] += 1


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="删除全部历史")
    ap.add_argument("--yes", action="store_true", help="真正执行删除（否则只干跑）")
    ap.add_argument("--list", action="store_true", help="只列出")
    ap.add_argument("--concurrency", type=int, default=4)
    args = ap.parse_args()

    with httpx.Client(timeout=40) as c:
        recs = fetch_all(c)
    print("共发现历史会话:", len(recs))

    if args.all:
        targets = recs
    else:
        targets = [it for it in recs if is_test(it)]

    print("匹配待删:", len(targets))
    for it in targets[:10]:
        print("   -", it.get("createTime"), "|",
              (it.get("question") or "").replace("\n", " ")[:60])
    if len(targets) > 10:
        print("   ... 其余", len(targets) - 10, "条")

    if args.list:
        return 0
    if not targets:
        print("没有需要删除的。")
        return 0
    if not args.yes:
        print("\n这是干跑。确认无误后加 --yes 真删。")
        return 0

    print("\n开始删除...")
    stats = {"ok": 0, "fail": 0}
    sem = asyncio.Semaphore(max(1, args.concurrency))
    async with httpx.AsyncClient(timeout=40) as client:
        await asyncio.gather(*(delete_one(client, sem, it["chatGroupId"], stats)
                               for it in targets))

    print("删除成功:", stats["ok"], " 失败:", stats["fail"])
    with httpx.Client(timeout=40) as c:
        left = fetch_all(c)
    print("删除后剩余历史:", len(left))
    return 0 if stats["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
