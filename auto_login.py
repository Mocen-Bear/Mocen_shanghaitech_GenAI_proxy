"""自动登录：用本机加密保存的账号密码，走学校「统一身份认证（SSO）」把 token 拿回来。

设计原则（很重要，别改坏）：
1. 密码只从 DPAPI 加密文件读（`credentials.dat`，只有当前 Windows 用户能解），
   全程不打印、不落日志、不写进 state.json。
2. 只走 SSO 表单（`#username` / `#password` / `a#login_submit`）。
   另一个「账号密码登录」入口强制图形验证码，走不了。
3. 一旦发现出现验证码 / 二次验证 / 账号被锁提示：立刻停手返回 needs_human。
   绝不反复试密码——试错几次账号会被锁，那比重新登录麻烦得多。
4. 不识别验证码、不绕风控。这是自用账号，合规第一。

用法：
    python auto_login.py            # 用可见浏览器试一次，方便看清卡在哪
    python auto_login.py --headless # 无头（续期就是这么用的）
"""
import os
import sys
import time

from playwright.sync_api import sync_playwright

import secretstore
import tokenutil
import browser_launch

HERE = os.path.dirname(os.path.abspath(__file__))
CRED_PATH = os.environ.get("GENAI_CRED_FILE") or os.path.join(HERE, "credentials.dat")

# 学校 SSO 的 OAuth2 授权入口（和 token_refresh 里一致）
IDS_AUTHORIZE = (
    "https://ids.shanghaitech.edu.cn/authserver/oauth2.0/authorize"
    "?response_type=code"
    "&redirect_uri=https%3A%2F%2Fgenai.shanghaitech.edu.cn%2Fhtk%2Foauth%2Fcallback"
    "&client_id=1220420163271622656"
)

READ_TOKEN_JS = """() => {
  for (const k of Object.keys(localStorage)) {
    if (k.endsWith('Access-Token')) return localStorage.getItem(k);
  }
  return null;
}"""

USER_SEL = "#username"
PASS_SEL = "#password"
SUBMIT_SEL = "a#login_submit"
CAPTCHA_SEL = "#captcha"
ERR_SEL = "#showErrorTip"

# 页面上出现这些字样，说明不是“密码错了”而是需要人工
NEED_HUMAN_HINTS = (
    "验证码", "二次验证", "动态码", "手机验证", "扫码", "滑块",
    "账号已被锁定", "账号被锁定", "锁定", "冻结", "captcha",
)


def have_credentials() -> bool:
    c = load_credentials()
    return bool(c.get("username") and c.get("password"))


def load_credentials() -> dict:
    d = secretstore.load(CRED_PATH)
    return d if isinstance(d, dict) else {}


def save_credentials(username: str, password: str) -> None:
    secretstore.save(CRED_PATH, {
        "username": username,
        "password": password,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def _safe_eval(page, js, default=None):
    try:
        return page.evaluate(js)
    except Exception:
        # 页面正在跳转时执行上下文会被销毁，属正常
        return default


def _visible(page, sel, timeout=800) -> bool:
    try:
        return bool(page.is_visible(sel, timeout=timeout))
    except Exception:
        return False


def current_token(page) -> str:
    raw = _safe_eval(page, READ_TOKEN_JS, None)
    if not raw:
        return ""
    raw = str(raw).strip()
    if raw.startswith('"') and raw.endswith('"'):
        raw = raw[1:-1]
    return raw if tokenutil.looks_like_jwt(raw) else ""


def _wait_token(page, seconds: float) -> str:
    end = time.time() + seconds
    while time.time() < end:
        tok = current_token(page)
        if tok:
            return tok
        try:
            page.wait_for_timeout(400)
        except Exception:
            return ""
    return ""


def _err_tip(page) -> str:
    """读取 SSO 页面的错误提示（`#showErrorTip`）。

    只认“可见”的提示：该元素在页面里一直存在，只是平时隐藏，
    直接取 innerText 可能拿到模板里的占位文字，误判成密码错误。"""
    if not _visible(page, ERR_SEL, 200):
        return ""
    txt = _safe_eval(
        page,
        "() => { const e = document.querySelector('%s');"
        " return e ? (e.innerText || e.textContent || '').trim() : ''; }" % ERR_SEL,
        "",
    )
    return (txt or "").strip()


def sso_login(ctx, page=None, timeout=90, log=None) -> dict:
    """在给定 Playwright context 里自动登录。

    返回 {"ok": bool, "token": str, "reason": str}
    reason: ok / no-credentials / need-captcha / need-human / bad-password /
            not-logged-in / timeout / error:xxx
    """
    log = log or (lambda *_a, **_k: None)
    creds = load_credentials()
    user = (creds.get("username") or "").strip()
    pwd = creds.get("password") or ""
    if not user or not pwd:
        return {"ok": False, "token": "", "reason": "no-credentials"}

    own_page = page is None
    if own_page:
        page = ctx.new_page()
    try:
        # 先直接访问授权入口：如果 SSO 会话还在，会静默跳回并下发 token
        page.goto(IDS_AUTHORIZE, wait_until="domcontentloaded", timeout=60000)
        tok = _wait_token(page, 6)
        if tok:
            log("SSO 会话仍有效，直接拿到 token")
            return {"ok": True, "token": tok, "reason": "ok"}

        # 等登录表单出现（有的环境会先跳一次再回来）
        for _ in range(20):
            if _visible(page, USER_SEL):
                break
            if current_token(page):
                return {"ok": True, "token": current_token(page), "reason": "ok"}
            page.wait_for_timeout(500)
        else:
            return {"ok": False, "token": "", "reason": "not-logged-in"}

        # 验证码一旦可见就别填密码了，直接退回人工
        if _visible(page, CAPTCHA_SEL, 300):
            log("登录页出现验证码，自动登录放弃")
            return {"ok": False, "token": "", "reason": "need-captcha"}

        # 填表：先点一下再逐字输入，避免页面上的“禁止自动填充”脚本把值清掉
        page.click(USER_SEL)
        page.fill(USER_SEL, "")
        page.type(USER_SEL, user, delay=15)
        page.click(PASS_SEL)
        page.fill(PASS_SEL, "")
        page.type(PASS_SEL, pwd, delay=15)

        if _visible(page, CAPTCHA_SEL, 300):
            log("输入账号后出现验证码，自动登录放弃")
            return {"ok": False, "token": "", "reason": "need-captcha"}

        before_tip = _err_tip(page)
        page.click(SUBMIT_SEL)

        end = time.time() + timeout
        last_url = ""
        while time.time() < end:
            tok = current_token(page)
            if tok:
                log("自动登录成功")
                return {"ok": True, "token": tok, "reason": "ok"}

            tip = _err_tip(page)
            if tip and tip != before_tip:
                low = tip.lower()
                if any(h in tip or h in low for h in NEED_HUMAN_HINTS):
                    return {"ok": False, "token": "", "reason": "need-human:" + tip[:120]}
                return {"ok": False, "token": "", "reason": "bad-password:" + tip[:120]}

            if _visible(page, CAPTCHA_SEL, 200):
                return {"ok": False, "token": "", "reason": "need-captcha"}

            try:
                if page.is_closed():
                    return {"ok": False, "token": "", "reason": "error:page-closed"}
                last_url = page.url
                page.wait_for_timeout(500)
            except Exception:
                # 正在跨域跳转，等一下再看
                time.sleep(0.5)

        return {"ok": False, "token": "", "reason": "timeout:" + (last_url or "")[:120]}
    except Exception as e:
        return {"ok": False, "token": "", "reason": "error:%s: %s" % (type(e).__name__, str(e)[:150])}
    finally:
        if own_page:
            try:
                page.close()
            except Exception:
                pass


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    headless = "--headless" in argv

    if sys.stderr is None:
        try:
            sys.stderr = open(os.path.join(HERE, "auto_login.out.log"), "a",
                              encoding="utf-8", buffering=1)
        except Exception:
            pass

    if not have_credentials():
        print("还没有保存账号密码，先运行「设置自动登录.pyw」。")
        return 2

    creds = load_credentials()
    print("将用账号 %s 自动登录（密码不会显示）" % creds.get("username"))
    with sync_playwright() as p:
        browser, _ = browser_launch.launch(p, headless=headless)
        ctx = browser.new_context()
        try:
            res = sso_login(ctx, timeout=90, log=lambda m: print("  " + m))
            if res["ok"]:
                tok = res["token"]
                tokenutil.write_json_atomic(os.path.join(HERE, "state.json"), ctx.storage_state())
                tokenutil.write_token(tok)
                print("成功。剩余 %.2f 小时" % (tokenutil.hours_left(tok) or 0))
                return 0
            print("失败：%s" % res["reason"])
            return 1
        finally:
            try:
                browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
