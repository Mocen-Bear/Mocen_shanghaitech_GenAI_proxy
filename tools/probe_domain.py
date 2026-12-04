# -*- coding: utf-8 -*-
"""探测 Playwright 对畸形 cookie 的真实反应，确认 test_state_cookie 的断言方向。"""
import json
import os
import tempfile

from playwright.sync_api import sync_playwright

CASES = {
    "只有 path、无 domain/url": {"cookies": [{"name": "a", "value": "1", "path": "/"}]},
    "domain 是空白": {"cookies": [{"name": "b", "value": "1", "domain": "  ", "path": "/"}]},
    "origins 不是列表": {"cookies": [], "origins": "x"},
    "条目是字符串": {"cookies": ["nope"]},
}

with sync_playwright() as p:
    b = p.chromium.launch(headless=True, args=["--no-proxy-server"])
    for label, state in CASES.items():
        tmp = os.path.join(tempfile.gettempdir(), "probe_state.json")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        try:
            ctx = b.new_context(storage_state=tmp)
            print("NO-ERROR  %-24s cookies=%d" % (label, len(ctx.cookies())))
        except Exception as e:
            print("ERROR     %-24s %s: %s" % (label, type(e).__name__, str(e)[:120]))
        try:
            os.remove(tmp)
        except Exception:
            pass
    b.close()
