"""token.txt 的读写与 JWT 过期判断（独立小模块，避免 import proxy 的副作用）。"""
import base64
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# 用绝对路径：无论从哪个目录启动（双击、计划任务、被别的脚本 import），
# 都读写同一份 token.txt，不会莫名其妙“找不到凭证”。
TOKEN_FILE = os.environ.get("GENAI_TOKEN_FILE") or os.path.join(HERE, "token.txt")


def jwt_exp(tok: str) -> int:
    """返回 JWT 的 exp（Unix 秒）；解析失败返回 0。"""
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload))
        return int(obj.get("exp") or 0)
    except Exception:
        return 0


def hours_left(tok: str):
    exp = jwt_exp(tok)
    return None if not exp else round((exp - time.time()) / 3600, 2)


def read_token() -> str:
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            raw = f.read().strip()
    except FileNotFoundError:
        return ""
    if raw.startswith("{"):
        try:
            raw = (json.loads(raw) or {}).get("value", "")
        except Exception:
            pass
    return raw.strip().strip('"').strip()


def write_token(tok: str, backup: bool = True) -> None:
    """原子写入，先留一份 .bak，避免写坏把好 token 弄丢。

    Windows 上 os.replace 需要目标文件的删除权限，而代理可能在同时读 token.txt，
    会偶发 WinError 5。所以重试几次，仍失败就退化成直接覆盖（内容很短，风险可接受）。
    """
    import time

    tok = (tok or "").strip()
    if not tok:
        raise ValueError("空 token，拒绝写入")
    old = read_token()
    if old and backup:
        try:
            with open(TOKEN_FILE + ".bak", "w", encoding="utf-8") as f:
                f.write(old)
        except Exception:
            pass
    tmp = TOKEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(tok)

    for i in range(6):
        try:
            os.replace(tmp, TOKEN_FILE)
            return
        except PermissionError:
            time.sleep(0.15 * (i + 1))
        except Exception:
            break

    # 兜底：直接覆盖
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(tok)
    try:
        os.remove(tmp)
    except Exception:
        pass


def looks_like_jwt(tok: str) -> bool:
    return bool(tok) and tok.count(".") == 2 and len(tok) > 50


def write_json_atomic(path: str, obj, keep_bak: bool = True) -> None:
    """原子写 JSON，并在覆盖前留一份 .bak。

    Playwright 的 storage_state(path=...) 是直接往目标文件写，进程或浏览器中途
    崩溃会留下半个 state.json —— 自动续期就永久失效，只能人工重登。
    先写 .tmp 再 os.replace，最坏情况也只是保留旧文件。
    """
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    if keep_bak and os.path.exists(path):
        try:
            import shutil
            shutil.copy2(path, path + ".bak")
        except Exception:
            pass
    for i in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.15 * (i + 1))
        except Exception:
            break
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    try:
        os.remove(tmp)
    except Exception:
        pass


def load_json_with_bak(path: str):
    """读 JSON；主文件坏了就退回 .bak。返回 (对象, 实际使用的路径)。"""
    for p in (path, path + ".bak"):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f), p
        except Exception:
            continue
    return None, None


def sanitize_state(obj):
    """把 storage_state 修成 Playwright 一定能吃的形状。

    线上出现过 `Browser.new_context: Error setting storage state:
    Cookie should have a url or a domain/path pair` —— 一整个续期流程
    在打开浏览器那一步就死了，token 拿不到，只能人工重登。
    畸形 cookie 通常来自浏览器导出、旧版本写入或手工编辑，
    这里把没有 domain/url 的、domain 是空的、字段类型不对的直接丢掉，
    而不是让整次续期失败。
    """
    if not isinstance(obj, dict):
        return {"cookies": [], "origins": []}
    cookies, dropped = [], 0
    for c in (obj.get("cookies") or []):
        if not isinstance(c, dict):
            dropped += 1
            continue
        c = dict(c)
        dom = c.get("domain")
        url = c.get("url")
        if not (isinstance(dom, str) and dom.strip()) and not (isinstance(url, str) and url.strip()):
            dropped += 1
            continue
        if not isinstance(c.get("name"), str) or not c.get("name"):
            dropped += 1
            continue
        if not isinstance(c.get("value"), str):
            c["value"] = "" if c.get("value") is None else str(c["value"])
        if isinstance(dom, str) and dom.strip():
            c["domain"] = dom.strip()
            if not isinstance(c.get("path"), str) or not c["path"].startswith("/"):
                c["path"] = "/"
            c.pop("url", None)      # domain 与 url 同时给，Playwright 会报冲突
        ss = c.get("sameSite")
        if ss not in ("Strict", "Lax", "None"):
            c.pop("sameSite", None)
        exp = c.get("expires")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool):
            c["expires"] = -1
        cookies.append(c)
    state = dict(obj)
    state["cookies"] = cookies
    if not isinstance(state.get("origins"), list):
        state["origins"] = []
    if dropped:
        try:
            print("[state] 丢弃 %d 条畸形 cookie" % dropped, flush=True)
        except Exception:
            pass
    return state

