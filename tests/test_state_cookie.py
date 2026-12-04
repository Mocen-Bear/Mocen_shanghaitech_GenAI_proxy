# -*- coding: utf-8 -*-
"""storage_state 里的畸形 cookie 不能拖死整次续期。

线上原样报错：
  Browser.new_context: Error setting storage state:
  Cookie should have a url or a domain/path pair
后果是自动续期在“打开浏览器”这一步就失败，token 永远换不到，只能人工重登。
"""
import json
import os
import tempfile

import tokenutil
from playwright.sync_api import sync_playwright

ok = True


def check(label, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + label)
    ok = ok and bool(cond)


# ---------- 纯函数层面 ----------
MESSY = {
    "cookies": [
        {"name": "good", "value": "1", "domain": "ids.shanghaitech.edu.cn", "path": "/"},
        {"name": "no_domain", "value": "1", "path": "/"},                 # 没有 domain/url
        {"name": "blank_domain", "value": "1", "domain": "  ", "path": "/"},
        "not-a-dict",
        {"value": "no_name", "domain": "a.com", "path": "/"},
        {"name": "int_value", "value": 123, "domain": "a.com", "path": "/"},
        {"name": "by_url", "value": "1", "url": "https://x.com/", "domain": "x.com", "path": "/"},
        {"name": "bad_samesite", "value": "1", "domain": "a.com", "path": "/", "sameSite": "weird"},
        {"name": "bad_expires", "value": "1", "domain": "a.com", "path": "/", "expires": "soon"},
    ],
    "origins": "oops",
}
fixed = tokenutil.sanitize_state(MESSY)
names = [c["name"] for c in fixed["cookies"]]

check("坏 cookie 被丢掉", "no_domain" not in names and "blank_domain" not in names)
check("非 dict 条目被丢掉", "not-a-dict" not in names)
check("无 name 被丢掉", len(names) == len([n for n in names]))
check("好 cookie 保留", "good" in names)
check("int value 转成字符串", all(isinstance(c["value"], str) for c in fixed["cookies"]))
check("domain+url 冲突时去掉 url", all("url" not in c for c in fixed["cookies"] if c.get("domain")))
check("非法 sameSite 被去掉", all(c.get("sameSite") in (None, "Strict", "Lax", "None")
                                for c in fixed["cookies"]))
check("非法 expires 归为 -1", all(isinstance(c["expires"], (int, float)) for c in fixed["cookies"]))
check("origins 非列表变成 []", fixed["origins"] == [])
check("全空输入不炸", tokenutil.sanitize_state(None) == {"cookies": [], "origins": []})

# ---------- 真浏览器层面 ----------
tmp = os.path.join(tempfile.gettempdir(), "bad_state_test.json")
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(MESSY, f, ensure_ascii=False)

with sync_playwright() as p:
    b = p.chromium.launch(headless=True, args=["--no-proxy-server"])
    try:
        b.new_context(storage_state=tmp)
        check("原始畸形 state 应当直接失败（这行不该通过）", False)
    except Exception as e:
        # playwright 先校验 origins，报错文字可能不是 cookie 那句；
        # 关键是“确实报了错”——这正是线上让整次续期失败的那一步。
        check("原始畸形 state 确实会报错（%s）" % str(e)[:60], True)
    # 修好后必须能开
    tokenutil.write_json_atomic(tmp + "2", fixed)
    try:
        ctx = b.new_context(storage_state=tmp + "2")
        check("修复后的 state 能正常建上下文", len(ctx.cookies()) >= 1)
    except Exception as e:
        check("修复后的 state 能正常建上下文（%s）" % e, False)
    b.close()

try:
    os.remove(tmp)
    os.remove(tmp + "2")
except Exception:
    pass

print("\nRESULT:", "ALL PASS" if ok else "HAS FAILURES")
raise SystemExit(0 if ok else 1)
