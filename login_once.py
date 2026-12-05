"""登录一次：打开浏览器你手动登录（SSO / 账号密码都行），脚本自动把 token 写入 token.txt。

用法：双击 `login-once.pyw`，或 `python login_once.py`

你只需要做一件事：在弹出的浏览器里正常登录（该输密码就输密码，该拖滑块就拖）。
登录成功后脚本会自动抓取 localStorage 里的 token 并存下登录态（state.json），
之后 `auto-refresh.pyw` 就能在没有密码的情况下自己去换新 token 了。
"""
import os
import sys
import time

from playwright.sync_api import sync_playwright

import tokenutil

LOGIN_URL = "https://genai.shanghaitech.edu.cn/user/login"
STATE = os.environ.get("GENAI_STATE_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "state.json")
TIMEOUT_SEC = 600  # 给你 10 分钟慢慢登录

READ_TOKEN_JS = """() => {
  for (const k of Object.keys(localStorage)) {
    if (k.endsWith('Access-Token')) return localStorage.getItem(k);
  }
  return null;
}"""

# 登录前先删掉 localStorage 里的旧 token。
# 否则页面会拿现存的 token 直接“秒成功”，窗口一闪就关，其实没换会话、也没续上 SSO。
CLEAR_TOKEN_JS = """() => {
  const gone = [];
  for (const k of Object.keys(localStorage)) {
    if (k.endsWith('Access-Token')) { localStorage.removeItem(k); gone.push(k); }
  }
  return gone;
}"""


def _accept_login(s):
    import threading
    def loop():
        while True:
            try:
                c, _ = s.accept()
                c.close()
            except OSError:
                return
    threading.Thread(target=loop, daemon=True).start()


def _acquire_login_lock():
    """同一个时间只允许一个登录窗口，否则托盘重试时会叠出好几个浏览器。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 47812))
        s.listen(8)
        _accept_login(s)   # 把探测连接接掉，避免 backlog 塞满导致误判
        return s
    except OSError:
        return None


def parse(raw):
    """localStorage 里可能是裸 JWT、带引号的 JSON 字符串，或 {value:...}。"""
    if not raw:
        return ""
    raw = str(raw).strip()
    if raw.startswith('"') and raw.endswith('"'):
        raw = raw[1:-1]
    if raw.startswith("{"):
        import json
        try:
            return (json.loads(raw) or {}).get("value", "") or ""
        except Exception:
            return ""
    return raw


def _try_auto_login(p):
    """有保存的账号密码时，先用无头浏览器自动登录一次。

    返回 (是否成功, token)。成功时已经顺手写好 state.json 和 token.txt。
    """
    try:
        import auto_login
    except Exception as e:
        print("自动登录模块不可用（%s: %s），跳过。" % (type(e).__name__, e))
        return False, ""
    if not auto_login.have_credentials():
        print("没有保存账号密码，跳过自动登录。")
        print("（想以后自动登录，运行一次「set-autologin.pyw」）")
        return False, ""

    creds = auto_login.load_credentials()
    print("检测到已保存的账号 %s，先尝试自动登录…" % creds.get("username"))
    browser = None
    try:
        browser = p.chromium.launch(headless=True, args=["--no-proxy-server"])
        ctx = browser.new_context()
        try:
            res = auto_login.sso_login(ctx, timeout=90, log=lambda m: print("  " + m))
            if not res.get("ok"):
                print("自动登录没成功：%s" % res.get("reason"))
                return False, ""
            tok = res["token"]
            tokenutil.write_json_atomic(STATE, ctx.storage_state())
            tokenutil.write_token(tok)
            return True, tok
        finally:
            try:
                ctx.close()
            except Exception:
                pass
    except Exception as e:
        print("自动登录出错：%s: %s" % (type(e).__name__, str(e)[:200]))
        return False, ""
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def _report_success(tok):
    print("\n登录成功，token 已写入 token.txt")
    print("  账号: %s" % _user_of(tok))
    print("  有效期剩余: %.2f 小时（到期时间 %s）"
          % (tokenutil.hours_left(tok), _exp_str(tok)))
    print("  登录态已保存到 %s（自动续期要用，别删）" % STATE)


def main():
    lock = _acquire_login_lock()
    if lock is None:
        print("已经有一个登录窗口在运行，请直接在那边完成登录。")
        return 3

    print("=" * 60)
    print("先尝试自动登录；不行的话会打开浏览器让你手动登录。")
    print("=" * 60)

    with sync_playwright() as p:
        ok, tok = _try_auto_login(p)
        if ok:
            _report_success(tok)
            return 0

        print("\n改为手动登录：请在打开的浏览器窗口里完成登录（学校 SSO）。")
        print("登录成功后这个窗口会自动关闭，不需要你手动关。")
        browser = p.chromium.launch(headless=False,
                                    args=["--start-maximized", "--no-proxy-server"])
        # 带上已有的登录态：如果 SSO 会话还在，打开后可能直接就是登录状态
        ctx = browser.new_context(no_viewport=True,
                                  **({"storage_state": STATE} if os.path.exists(STATE) else {}))
        page = ctx.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        # 清掉旧 token 再重载，逼学校重新走一次授权/登录。
        # 不清的话页面会复用现存的 token，窗口一闪就“成功”关闭，其实什么都没换。
        try:
            page.evaluate(CLEAR_TOKEN_JS)
            page.reload(wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass

        tok, deadline = "", time.time() + TIMEOUT_SEC
        while time.time() < deadline:
            try:
                tok = parse(page.evaluate(READ_TOKEN_JS))
            except Exception:
                tok = ""
            if tokenutil.looks_like_jwt(tok) and (tokenutil.hours_left(tok) or 0) > 0.1:
                break
            if page.is_closed():
                print("\n浏览器被关闭，退出。")
                return 1
            page.wait_for_timeout(1000)
        else:
            print("\n等待超时（10 分钟），没有检测到登录成功。可以重新运行本脚本。")
            browser.close()
            return 1

        page.wait_for_timeout(1500)  # 让前端把其它登录信息也写完
        # 原子写 + 备份：写一半崩掉会让自动续期永久失效
        tokenutil.write_json_atomic(STATE, ctx.storage_state())
        tokenutil.write_token(tok)
        _report_success(tok)
        browser.close()
    return 0


def _exp_str(tok):
    exp = tokenutil.jwt_exp(tok)
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "未知"


def _user_of(tok):
    import base64
    import json
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload))
        return obj.get("username") or obj.get("sub") or "未知"
    except Exception:
        return "未知"


if __name__ == "__main__":
    sys.exit(main())
