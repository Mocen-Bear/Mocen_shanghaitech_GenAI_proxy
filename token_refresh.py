"""续期一次：用已保存的登录态（state.json）无密码换新 token，写入 token.txt。

正常情况（IDS 会话还有效）：访问 /htk/user/login 会静默走完 OAuth2，
前端拿到新 token，本脚本把它写进 token.txt。代理会自动热加载，不用重启。

用法：
    python token_refresh.py            # 正常续期
    python token_refresh.py --check    # 只看状态，不写文件

退出码：0 成功 / 2 登录态已失效（需要人工登录）/ 3 其它错误
"""
import os
import sys
import time

import httpx
from playwright.sync_api import sync_playwright

import tokenutil
import browser_launch

HERE = os.path.dirname(os.path.abspath(__file__))

# 被 pythonw 拉起时没有控制台（sys.stdout/stderr 为 None）。
# 只兜 stderr：未捕获的异常堆栈会落到 token_refresh.out.log，不至于彻底丢失。
# stdout 不再兜到文件，否则 log() 里的 print 会把每条日志重复写一份、且那个文件没有轮转。
if sys.stderr is None:
    try:
        sys.stderr = open(os.path.join(HERE, "token_refresh.out.log"), "a",
                          encoding="utf-8", buffering=1)
    except Exception:
        pass

STATE = os.environ.get("GENAI_STATE_FILE") or os.path.join(HERE, "state.json")
# 直接打到 OAuth2 入口：有会话时无需密码，会自动跳回并下发新 token
SSO_ENTRY = "https://genai.shanghaitech.edu.cn/htk/user/login"
VERIFY_URL = "https://genai.shanghaitech.edu.cn/htk/sys/permission/getUserPermissionByToken"
LOG = os.path.join(HERE, "token_refresh.log")
LOCK_PATH = os.path.join(HERE, "refresh.lock")

READ_TOKEN_JS = """() => {
  for (const k of Object.keys(localStorage)) {
    if (k.endsWith('Access-Token')) return localStorage.getItem(k);
  }
  return null;
}"""

# 续期前先把本地存的 token 删掉，逼后端重新签发。
# 否则页面会直接用 localStorage 里那个快过期的旧 token，
# 出现“明明续期了，到期时间却没变”的假成功。
CLEAR_TOKEN_JS = """() => {
  const gone = [];
  for (const k of Object.keys(localStorage)) {
    if (k.endsWith('Access-Token')) { localStorage.removeItem(k); gone.push(k); }
  }
  return gone;
}"""


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    # 代理用 pythonw 触发续期时 sys.stdout 是 None，print 会抛异常；
    # 这里必须兜住，否则“写一行日志”就能让整个续期失败。
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def parse(raw):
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


def verify(tok, tries=3):
    """打一次接口确认真能用，返回 True / False / None（三态）。

    True  —— 接口明确说 token 有效
    False —— 接口明确拒绝（401/403，或响应里 success:false）
    None  —— 说不准（网络抖动、超时、200 但响应形状不认识）

    以前只有 True/False：网络抖一下、或接口偶发返回非预期内容，
    就被当成“会话被踢”，刚拿到的新 token 直接丢掉不写，
    token.txt 永远是旧的，用户只能反复人工重登。
    """
    last = ""
    for i in range(tries):
        try:
            r = httpx.get(VERIFY_URL, headers={"x-access-token": tok,
                                              "User-Agent": "Mozilla/5.0"}, timeout=20,
                          trust_env=False)
            body = (r.text or "").replace(" ", "")
            if r.status_code == 200 and '"success":true' in body:
                return True
            if r.status_code in (401, 403):
                log("token 接口验证被明确拒绝：HTTP %s" % r.status_code)
                return False
            if r.status_code == 200 and '"success":false' in body:
                # 学校限流也走 HTTP 200 + success:false。
                # 这不是“token 失效”，绝不能因此触发重登（重登还会再被限流，
                # 最后把账号折腾到要验证码）。
                low = body.lower()
                if any(k in body for k in ("限流", "频繁", "稍后", "too many")) or "rate" in low:
                    last = "接口限流"
                    log("token 接口验证遇到限流（不算失效）")
                elif any(k in low for k in ("token", "登录", "失效", "未登录", "unauthor")):
                    log("token 接口验证明确失败：success=false")
                    return False
                else:
                    last = "success=false（原因不明）"
            else:
                last = "HTTP %s" % r.status_code
        except Exception as e:
            last = type(e).__name__
        if i + 1 < tries:
            time.sleep(2 + 2 * i)
    log("token 接口验证结果不确定（%s），按可用处理" % last)
    return None


def _acquire_refresh_lock(wait=150):
    """跨进程互斥：托盘定时续期、菜单「立即续期」、命令行手动跑不能同时开浏览器。

    用 Windows 文件锁（msvcrt.locking），进程退出/崩溃时系统会自动释放。"""
    deadline = time.time() + wait
    while True:
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR)
        except Exception:
            return None
        try:
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return fd
        except OSError:
            try:
                os.close(fd)
            except Exception:
                pass
        if time.time() >= deadline:
            log("等待续期锁超时：另一个续期仍在运行，本次跳过")
            return None
        time.sleep(2)


def _release_refresh_lock(fd):
    if fd is None:
        return
    try:
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        os.close(fd)
    except Exception:
        pass


# 学校 SSO（金智 authserver）的 OAuth2 授权地址
IDS_AUTHORIZE = (
    "https://ids.shanghaitech.edu.cn/authserver/oauth2.0/authorize"
    "?response_type=code"
    "&redirect_uri=https%3A%2F%2Fgenai.shanghaitech.edu.cn%2Fhtk%2Foauth%2Fcallback"
    "&client_id=1220420163271622656"
)


def sso_alive(timeout=15, tries=2):
    """检查学校登录会话是否还有效（只带 cookie 打 authorize，不换 token）。

    返回 True=有效 / False=确定已失效 / None=判断不了（网络问题或页面形式变了）。

    重点：只有拿到“跳去登录页/401/403”这种明确证据才返回 False。
    以前只要不是带 code 的跳转就判 False，网络一抖或页面换成 200+JS 跳转，
    就会误报“登录态已失效”，半夜把人叫起来重登。
    这个请求本身也算一次会话活动，所以顺带起到保活作用。
    """
    try:
        import json
        st, used = tokenutil.load_json_with_bak(STATE)
        if st is None:
            return False
        if used and used != STATE:
            log("state.json 读取失败，已用备份 %s" % os.path.basename(used))
        ck = {c["name"]: c["value"] for c in st.get("cookies", [])
              if "ids.shanghaitech.edu.cn" in (c.get("domain") or "")}
    except FileNotFoundError:
        return False
    except Exception:
        return None
    if not ck:
        return False

    verdict = None
    for attempt in range(tries):
        try:
            r = httpx.get(IDS_AUTHORIZE, cookies=ck, follow_redirects=False,
                          timeout=timeout, headers={"User-Agent": "Mozilla/5.0"},
                          trust_env=False)
        except Exception as e:
            log("会话检查失败（网络）：%s" % type(e).__name__)
            if attempt + 1 < tries:
                time.sleep(2)
                continue
            return None

        if r.status_code in (301, 302, 303, 307, 308):
            loc = (r.headers.get("location") or "")
            if "code=" in loc:
                return True
            low = loc.lower()
            if "login" in low or "authserver/login" in low:
                return False
            verdict = None          # 其它跳转：不下结论
        elif r.status_code in (401, 403):
            return False
        elif r.status_code == 200:
            body = (r.text or "")[:6000]
            low = body.lower()
            if "code=" in body or "oauth2.0/authorize" in low:
                verdict = None      # 像是 JS 自动跳转，判断不了
            elif "password" in low and "login" in low:
                return False
            else:
                verdict = None
        else:
            verdict = None

        if attempt + 1 < tries:
            time.sleep(2)
    return verdict


def ensure_state() -> bool:
    """确保 state.json 存在且可解析；能用 state.json.bak 恢复就恢复。

    这个文件一旦写坏，自动续期就永久失效、只能人工重登，所以值得单独兜一层。
    """
    if not os.path.exists(STATE):
        if os.path.exists(STATE + ".bak"):
            try:
                import shutil
                shutil.copy2(STATE + ".bak", STATE)
                log("state.json 缺失，已从 state.json.bak 恢复")
            except Exception as e:
                log("从备份恢复 state.json 失败：%s" % e)
        if not os.path.exists(STATE):
            return False

    ok = False
    try:
        import json
        with open(STATE, encoding="utf-8") as f:
            json.load(f)
        ok = True
    except Exception:
        ok = False
    if not ok and os.path.exists(STATE + ".bak"):
        try:
            import shutil
            shutil.copy2(STATE + ".bak", STATE)
            log("state.json 内容损坏，已用 state.json.bak 覆盖恢复")
            ok = True
        except Exception as e:
            log("恢复损坏的 state.json 失败：%s" % e)
    return ok


def refresh(check_only=False, timeout=45):
    if not ensure_state():
        log("没有可用的 state.json：先运行一次 登录一次.pyw")
        return 2, ""

    lock = _acquire_refresh_lock()
    if lock is None:
        return 3, ""
    try:
        return _refresh_locked(check_only, timeout)
    except Exception as e:
        log("续期失败（异常）：%s: %s" % (type(e).__name__, str(e)[:200]))
        return 3, ""
    finally:
        _release_refresh_lock(lock)


def _try_auto_relogin(ctx, page):
    """登录态真失效时，用本机保存的账号自动重登一次（同一个浏览器 context）。

    成功返回 token；失败返回空串，并把原因写进日志。
    这里绝不反复试密码：密码错一次就停，避免账号被锁。
    """
    try:
        import auto_login
    except Exception as e:
        log("自动登录模块不可用（%s: %s）" % (type(e).__name__, e))
        return ""
    if not auto_login.have_credentials():
        log("没有保存账号密码，无法自动重登。运行「设置自动登录.pyw」可以开启。")
        return ""
    log("登录态已失效，尝试用本机保存的账号自动重登…")
    try:
        res = auto_login.sso_login(ctx, page, timeout=90, log=log)
    except Exception as e:
        log("自动重登异常：%s: %s" % (type(e).__name__, str(e)[:200]))
        return ""
    if res.get("ok"):
        log("自动重登成功")
        # auto_login 返回的是 localStorage 里的原样文本，形如 {"value":"eyJ..."}；
        # 不过一遍 parse() 就当成 token 去 verify，接口会回“Token失效”，
        # 续期于是永远判失败（2026-12-18 21:49 现场，连 19:35 那次也是这么卡住的）。
        tok = parse(res.get("token") or "")
        if tok:
            return tok
        log("自动重登拿到了结果，但不是有效 token（%r）" % (res.get("token") or "")[:60])
        return ""
    log("自动重登失败：%s" % res.get("reason"))
    return ""


def _open_context(browser):
    """用 state.json 建页面；state 里 cookie 有毛病时先修好再试，绝不因此整次续期失败。"""
    try:
        return browser.new_context(storage_state=STATE)
    except Exception as e:
        log("用 state.json 建上下文失败（%s: %s），修一遍 cookie 再试"
            % (type(e).__name__, str(e)[:160]))
        obj, used = tokenutil.load_json_with_bak(STATE)
        fixed = tokenutil.sanitize_state(obj)
        if fixed.get("cookies"):
            try:
                tokenutil.write_json_atomic(STATE, fixed)   # 修好的直接落盘，下次不用再修
            except Exception:
                pass
            try:
                return browser.new_context(storage_state=STATE)
            except Exception as e2:
                log("修复 cookie 后仍然建不了上下文：%s" % str(e2)[:160])
        # 最坏情况退到空上下文：至少让后面的自动登录有机会跑起来
        log("退到空浏览器上下文（原登录态不可用，将尝试自动登录）")
        return browser.new_context()


def _refresh_locked(check_only=False, timeout=45):
    with sync_playwright() as p:
        browser, bname = browser_launch.launch(p, headless=True)
        log("浏览器：%s" % bname)
        ctx = _open_context(browser)
        page = ctx.new_page()
        try:
            # 先落地到站点根，清掉旧 token，再走 OAuth 入口强制换新
            page.goto("https://genai.shanghaitech.edu.cn/",
                      wait_until="domcontentloaded", timeout=60000)
            page.evaluate(CLEAR_TOKEN_JS)
            page.goto(SSO_ENTRY, wait_until="domcontentloaded", timeout=60000)
            tok, deadline = "", time.time() + timeout
            while time.time() < deadline:
                try:
                    tok = parse(page.evaluate(READ_TOKEN_JS))
                except Exception:
                    tok = ""
                if tokenutil.looks_like_jwt(tok) and (tokenutil.hours_left(tok) or 0) > 0.2:
                    break
                page.wait_for_timeout(1000)

            if not (tokenutil.looks_like_jwt(tok) and (tokenutil.hours_left(tok) or 0) > 0.2):
                log("拿不到有效 token（登录态可能已失效，当前页面 %s）" % page.url)
                # 登录态真失效：如果本机存了账号密码，就在同一个浏览器里自动重登一次。
                # 成功后 tok 直接可用，后面 verify + 写 state 的流程完全复用。
                tok = _try_auto_relogin(ctx, page)

            if not (tokenutil.looks_like_jwt(tok) and (tokenutil.hours_left(tok) or 0) > 0.2):
                log("自动登录也拿不到有效 token，需要人工登录一次（运行 登录一次.pyw）")
                return 2, ""

            verdict = verify(tok)
            if verdict is False:
                log("token 被接口明确拒绝，可能是会话被踢，尝试自动重登一次")
                tok2 = _try_auto_relogin(ctx, page)
                if not (tokenutil.looks_like_jwt(tok2) and (tokenutil.hours_left(tok2) or 0) > 0.2):
                    log("自动重登也没能救回会话，先不覆盖 token.txt")
                    return 2, ""
                verdict2 = verify(tok2)
                if verdict2 is False:
                    log("重登后的 token 仍被接口拒绝，先不覆盖 token.txt")
                    return 2, ""
                # 重登后接口说不准（None）也必须写：这是一枚刚签发、JWT 未过期的 token，
                # 比继续用旧的过期 token 强得多。
                tok = tok2
            elif verdict is None:
                log("接口验证结果不确定，但 token 未过期（剩余 %.1f 小时），先保存"
                    % (tokenutil.hours_left(tok) or 0))

            new_state = ctx.storage_state()
            # 只在新登录态确实包含 ids 会话 cookie 时才覆盖，避免把好状态换成残缺的
            ids_now = sum(1 for c in (new_state or {}).get("cookies", [])
                          if "ids.shanghaitech.edu.cn" in (c.get("domain") or ""))
            try:
                old_state, _ = tokenutil.load_json_with_bak(STATE)
                ids_old = sum(1 for c in (old_state or {}).get("cookies", [])
                              if "ids.shanghaitech.edu.cn" in (c.get("domain") or ""))
            except Exception:
                ids_old = 0
            if ids_now >= max(1, ids_old):
                tokenutil.write_json_atomic(STATE, new_state)  # 顺手更新 cookie
            else:
                log("新登录态里的 ids cookie 变少（%d -> %d），保留旧的 state.json"
                    % (ids_old, ids_now))
            old = tokenutil.read_token()
            if check_only:
                log("检查通过：剩余 %.2f 小时（未写入）" % tokenutil.hours_left(tok))
                return 0, tok
            if tok == old:
                log("token 未变化，剩余 %.2f 小时" % tokenutil.hours_left(tok))
            else:
                tokenutil.write_token(tok)
                log("已更新 token.txt，剩余 %.2f 小时（%s 到期）"
                    % (tokenutil.hours_left(tok),
                       time.strftime("%Y-%m-%d %H:%M",
                                     time.localtime(tokenutil.jwt_exp(tok)))))
            return 0, tok
        except Exception as e:
            # 任何异常都转成“续期失败”，不要让托盘的状态卡在“正在续期…”
            log("续期过程异常：%s: %s" % (type(e).__name__, str(e)[:200]))
            return 3, ""
        finally:
            try:
                browser.close()
            except Exception:
                pass


def main():
    check_only = "--check" in sys.argv
    if check_only:
        code, _ = refresh(check_only=True)
    else:
        code, _ = refresh()
    return code


if __name__ == "__main__":
    sys.exit(main())
