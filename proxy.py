"""
上海科技大学 GenAI（WebChat 后端）-> OpenAI 兼容接口 的反向代理

实测结论（2026-11-30）：
  真实接口 : POST https://genai.shanghaitech.edu.cn/htk/chat/start/chat
  鉴权     : 请求头 x-access-token: <JWT>   (有效期约 24 小时)
  请求体   : 自定义格式（见 build_payload）
  返回     : 已经是 Azure/OpenAI 的 chat.completion.chunk 流，以 data: [DONE] 结束
             末尾还有一行 data:{"other":"..."} 需要丢弃
  限制     : 上游只支持 stream=true；不支持原生 tools（本文件用提示词模拟）

用法：
  1) 从浏览器 localStorage 的 pro__Access-Token 里取 .value，粘到 token.txt
     （或设置环境变量 GENAI_TOKEN）
  2) pip install fastapi uvicorn httpx
  3) python proxy.py
  客户端填 Base URL: http://127.0.0.1:8000/v1   API Key: 随便填
"""

import asyncio
import base64
import contextvars
import hmac
import html
import json
import os
import random
import re
import socket
import string
import struct
import subprocess
import sys
import threading
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

# pythonw 下 sys.stdout / sys.stderr 是 None，任何 print() 都会直接抛异常、
# 让进程秒退且没有任何窗口提示。这里先接一个日志文件兜底。
if sys.stdout is None or sys.stderr is None:
    try:
        _f = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy.out.log"),
                  "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = _f
        if sys.stderr is None:
            sys.stderr = _f
    except Exception:
        pass

CHAT_URL = "https://genai.shanghaitech.edu.cn/htk/chat/start/chat"
# 学校 WebChat 的历史会话删除接口（已实测：GET，返回 {"success":true,"message":"删除成功"}）
HISTORY_DELETE_URL = "https://genai.shanghaitech.edu.cn/htk/ai/history/delete/groupId"
ORIGIN = "https://genai.shanghaitech.edu.cn"
TOKEN = os.environ.get("GENAI_TOKEN", "").strip()
HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.environ.get("GENAI_TOKEN_FILE") or os.path.join(HERE, "token.txt")
# 输出上限：写大文件（一个测试脚本就 3000+ token）时 16384 常被卡在中间，
# 上游因此把 <tool_call> 的 JSON 切断 —— 用户看到的就是“命令写一半就停了”。
# 16 位模型的上下文足够，直接给到 32768；只有客户端显式要求更小的值时才听客户端的。
DEFAULT_MAX_TOKEN = 32768

# 客户端模型名 -> (上游 aiType, rootAiType)
# 键与学校网页下拉里显示的名字保持一致（2026-11-30 用 /htk/ai/aiModel/list 核过）
MODELS = {
    "GPT-6.2-Sol":         ("GPT-6.2-Sol",   "azure"),
    "GPT-6.3-Astra":       ("GPT-6.3-Astra", "azure"),
    "GPT-6.1-Terra":       ("GPT-6.1-Terra", "azure"),
    "GPT-6-Luna":          ("GPT-6-Luna",    "azure"),
    "Kimi-K3.1-Pro":       ("Kimi-k3",       "xinference"),
    "GLM-5.3-Flash":       ("chatglm",       "xinference"),
    "Qwen-3.8":            ("qwen-instruct", "xinference"),
    "DeepSeek-V4.1-Flash": ("deepseek-pro",  "xinference"),
}
# 兼容旧名字 / 常见 OpenAI 模型名
ALIAS = {
    "gpt-6.2-sol": "GPT-6.2-Sol",
    "gpt-6.3-astra": "GPT-6.3-Astra",
    # 上游已下线 GPT-6.2-Astra，旧名直接指向 6.3，避免老客户端突然不可用
    "GPT-6.2-Astra": "GPT-6.3-Astra",
    "gpt-6.2-astra": "GPT-6.3-Astra",
    "gpt-6.1-terra": "GPT-6.1-Terra",
    "gpt-6-luna": "GPT-6-Luna",
    "kimi": "Kimi-K3.1-Pro",
    "chatglm": "GLM-5.3-Flash",
    "qwen-instruct": "Qwen-3.8",
    "deepseek-pro": "DeepSeek-V4.1-Flash",
    "gpt-4o": "GPT-6.2-Sol",
    "gpt-4o-mini": "GPT-6-Luna",
    "gpt-4.1": "GPT-6.3-Astra",
    "o3": "GPT-6.3-Astra",
    "claude-3-5-sonnet": "GLM-5.3-Flash",
    "deepseek-chat": "DeepSeek-V4.1-Flash",
    "qwen-max": "Qwen-3.8",
}

app = FastAPI()

# 上游连接的池子大小显式写出来，出问题时能算清“到底占满了没有”。
CLIENT_LIMITS = httpx.Limits(max_connections=40, max_keepalive_connections=10,
                             keepalive_expiry=20.0)


def _new_client():
    # trust_env=False：绝不要让系统代理（Clash/WinINET 的 127.0.0.1:7897）插手。
    # 2026-12-18 21:38 现场：计划任务拉起的代理进程没有 NO_PROXY，
    # httpx 自动读到了注册表里的系统代理，而那条链路连校内域名会
    # TLS 握手直接 EOF（ConnectError: 空消息），所有会话齐刷刷失败；
    # 从终端拉起的进程因为有 NO_PROXY 才没踩到。学校上游是内网 10.x，只能直连。
    return httpx.AsyncClient(timeout=httpx.Timeout(240.0, connect=15.0),
                             limits=CLIENT_LIMITS, trust_env=False)


client = _new_client()
# 连续多少次“池子满了”才重建 client。1 次不重建：上游偶发慢不该打断正在跑的长流。
_POOL_STRIKES = [0]
# 连续多少次“连接层失败”（ConnectError / ClosedResourceError）才重建 client。
# 2026-12-17 现场：进程内的 client 坏掉后，一条请求重试 5 次全是 ConnectError，
# 之后一小时所有会话都连不上，只有重启进程才好 —— 这类坏状态必须自愈。
_CONNECT_FAILS = [0]
_CONNECT_RESET_TS = [0.0]
CONNECT_RESET_GAP = 30.0     # 两次自愈重建之间至少隔 30s，防止网络整体中断时反复重建


def pool_stats():
    """当前连接池占用（读 httpcore 内部结构，读不到就返回空，绝不影响请求）。"""
    try:
        conns = list(client._transport._pool.connections)
        return {
            "open": len(conns),
            "idle": sum(1 for c in conns
                        if getattr(c, "is_available", lambda: False)()),
            "limit": CLIENT_LIMITS.max_connections,
        }
    except Exception:
        return {}


async def _close_later(old, delay: float = 20.0):
    """延迟关闭被替换掉的旧 client。

    立刻关会把“还在用旧 client 收流的请求”打成 ClosedResourceError
    （用户看到的“连接上游失败：ClosedResourceError”，2026-12-17 现场）。
    旧池子已经坏了，多留 20 秒不影响新请求，却能让正在收尾的流正常结束。
    """
    try:
        await asyncio.sleep(delay)
    except BaseException:
        pass
    try:
        await asyncio.wait_for(old.aclose(), timeout=10)
    except BaseException:
        pass


async def reset_client(reason=""):
    """换一个新的 httpx client，把泄漏掉的连接一起扔掉。

    连接池被占满后，旧 client 上的所有请求都在等一个永远不回来的连接；
    只有换掉它才能恢复服务（现场验证过：重启进程立刻好，说明上游没问题）。
    旧 client 交给 _close_later 延迟关闭，避免误伤还在收流的请求。
    """
    global client
    old = client
    client = _new_client()
    _POOL_STRIKES[0] = 0
    STATS["clientResets"] = STATS.get("clientResets", 0) + 1
    dbg("CLIENT-RESET", "%s（第 %d 次）" % (reason or "-", STATS["clientResets"]))
    try:
        asyncio.ensure_future(_close_later(old))
    except BaseException:
        pass
    return True

# ---------- 上游域名解析加固（绕过本地 TUN 代理的 fake-IP） ----------
# 现象：本机开着 TUN 模式的代理（Clash 之类）时，学校域名会被解析成
# 198.18.x.x 的 fake-IP。只要它的分流规则把这个域名指到远程节点，
# 这个内网 10.x 的地址在节点那头根本不通，于是所有请求集体 ConnectError，
# 客户端看到的就是“工具请求未完成 / 一直重试”。
# 做法：自己走一次 UDP A 查询拿到真实 IP，只在 getaddrinfo 这一层替换
# 连接目标；URL、SNI、证书校验仍然用原域名，不牺牲 TLS 安全性。
def _host_of(url: str) -> str:
    try:
        return url.split("//", 1)[1].split("/", 1)[0].split("?", 1)[0]
    except Exception:
        return ""


UPSTREAM_HOST = _host_of(CHAT_URL)
_ORIG_GETADDRINFO = socket.getaddrinfo
_PIN_TTL = 600.0
_FAKE_PREFIXES = ("198.18.", "198.19.")
_UPSTREAM_IP = os.environ.get("UPSTREAM_IP", "").strip()
_UPSTREAM_DNS = [s.strip() for s in os.environ.get(
    "UPSTREAM_DNS", "223.5.5.5,119.29.29.29,114.114.114.114,8.8.8.8").split(",")
    if s.strip()]
_pin_lock = threading.Lock()
_pin_state = {"ip": "", "ts": 0.0}


def _looks_fake_ip(ip: str) -> bool:
    return ip.startswith(_FAKE_PREFIXES)


def _dns_a_lookup(name: str, server: str, timeout: float = 2.5):
    """极简 DNS A 查询（UDP，无第三方依赖）。失败返回空列表。"""
    if not name:
        return []
    qname = b"".join(bytes([len(p)]) + p.encode("ascii", "ignore")
                     for p in name.split(".") if p) + b"\x00"
    tid = random.randrange(0, 65536)
    packet = (struct.pack("!HHHHHH", tid, 0x0100, 1, 0, 0, 0)
              + qname + struct.pack("!HH", 1, 1))
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(packet, (server, 53))
        data, _ = s.recvfrom(4096)
    except OSError:
        return []
    finally:
        s.close()
    if len(data) < 12 or struct.unpack("!H", data[0:2])[0] != tid:
        return []
    ancount = struct.unpack("!H", data[6:8])[0]
    off = 12
    try:
        while data[off] != 0:          # 跳过问题段的域名
            off += data[off] + 1
        off += 5                       # 0 字节 + qtype + qclass
        out = []
        for _ in range(ancount):
            if data[off] & 0xC0 == 0xC0:
                off += 2
            else:
                while data[off] != 0:
                    off += data[off] + 1
                off += 1
            rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
            off += 10
            rdata = data[off:off + rdlen]
            off += rdlen
            if rtype == 1 and rdlen == 4:
                out.append(socket.inet_ntoa(rdata))
        return out
    except (IndexError, struct.error):
        return []


def _tcp_alive(ip: str, port: int = 443, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _resolve_upstream_ip() -> str:
    if not UPSTREAM_HOST:
        return ""
    if _UPSTREAM_IP and _tcp_alive(_UPSTREAM_IP):
        return _UPSTREAM_IP
    cands = []
    try:
        for info in _ORIG_GETADDRINFO(UPSTREAM_HOST, 443,
                                      type=socket.SOCK_STREAM):
            ip = info[4][0]
            if ":" not in ip and not _looks_fake_ip(ip) and ip not in cands:
                cands.append(ip)
    except OSError:
        pass
    for srv in _UPSTREAM_DNS:
        for ip in _dns_a_lookup(UPSTREAM_HOST, srv):
            if not _looks_fake_ip(ip) and ip not in cands:
                cands.append(ip)
    for ip in cands:
        if _tcp_alive(ip):
            return ip
    return ""


def _get_pinned_ip() -> str:
    now = time.time()
    with _pin_lock:
        ip = _pin_state["ip"]
        if ip and now - _pin_state["ts"] < _PIN_TTL:
            return ip
        ip = _resolve_upstream_ip()
        _pin_state["ip"] = ip
        _pin_state["ts"] = now
        if ip:
            dbg("UPSTREAM-PIN", ip)
        return ip


def invalidate_upstream_pin():
    """连接失败时调用：下次请求重新解析，避免一直用已经失效的 IP。"""
    with _pin_lock:
        _pin_state["ip"] = ""
        _pin_state["ts"] = 0.0


def _pinned_getaddrinfo(host, port, *args, **kwargs):
    if host == UPSTREAM_HOST:
        ip = _get_pinned_ip()
        if ip:
            host = ip
    return _ORIG_GETADDRINFO(host, port, *args, **kwargs)


socket.getaddrinfo = _pinned_getaddrinfo

VERSION = "2026-12-18.54"
DEBUG = os.environ.get("DEBUG", "1") == "1"
HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "debug.log")
KEY_FILE = os.path.join(HERE, "proxy.key")
TRAY_STATUS = os.path.join(HERE, "tray_status.json")
STATE_FILE = os.path.join(HERE, "state.json")
START_TS = time.time()
LAST_ERROR = [""]
STATS = {"requests": 0, "errors": 0, "emptyRetries": 0, "autoContinues": 0,
         "upstreamActive": 0, "clientResets": 0,
         "lastSuccess": None, "startedAt": time.strftime("%Y-%m-%d %H:%M:%S")}

# 同时打上游的请求数上限：避免多会话并发把学校接口打到限流
UPSTREAM_LIMIT = asyncio.Semaphore(int(os.environ.get("MAX_UPSTREAM_CONCURRENCY", "4")))

# 每个占用名额的请求都登记开始时间。客户端强断时任务会被取消，
# 极端情况下 finally 里也可能来不及跑，名额就会被永久占住；
# 有了时间戳，超过租期仍未归还的可以直接回收（上游单次最长 240s，留足余量）。
ACTIVE_UPSTREAMS = {}
_SLOT_SEQ = [0]
STREAM_LEASE_SEC = float(os.environ.get("STREAM_LEASE_SEC", "900"))


def _slot_begin():
    _SLOT_SEQ[0] += 1
    key = _SLOT_SEQ[0]
    ACTIVE_UPSTREAMS[key] = time.monotonic()
    STATS["upstreamActive"] = len(ACTIVE_UPSTREAMS)
    return key


def _slot_end(key):
    if key in ACTIVE_UPSTREAMS:
        ACTIVE_UPSTREAMS.pop(key, None)
        UPSTREAM_LIMIT.release()
    STATS["upstreamActive"] = len(ACTIVE_UPSTREAMS)


def reap_stuck_slots(max_age=None):
    """回收被卡死/忘记归还的上游名额。返回回收个数。

    正常情况下根本用不到；它是“万一计数错了也不会永久卡死”的保险。"""
    max_age = STREAM_LEASE_SEC if max_age is None else max_age
    now = time.monotonic()
    dead = [(k, now - t) for k, t in list(ACTIVE_UPSTREAMS.items()) if now - t > max_age]
    for k, age in dead:
        _slot_end(k)
        dbg("SLOT-REAP", "回收超期未归还的上游名额（持有 %.0fs）" % age)
    return len(dead)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    """任何没预料到的异常都返回 JSON，而不是一页 HTML 500。

    客户端拿到非 JSON 往往只显示“未知错误”，既难排查又像卡住。"""
    # 只记异常类型和消息，没有堆栈就永远只能靠猜；加上 traceback 才能一次定位。
    import traceback
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    dbg("UNHANDLED", f"{type(exc).__name__}: {exc}")
    dbg("UNHANDLED-TB", tb[-3000:])
    STATS["errors"] += 1
    LAST_ERROR[0] = f"{type(exc).__name__}: {exc}"[:300]
    return JSONResponse({"error": {"message":
        "代理内部错误：%s: %s" % (type(exc).__name__, str(exc)[:300])}}, status_code=500)


def _rotate(path, max_bytes=5 * 1024 * 1024, keep=3):
    """日志超过 max_bytes 就滚动，避免长期运行把磁盘写满。"""
    try:
        if not os.path.exists(path) or os.path.getsize(path) < max_bytes:
            return
        for i in range(keep - 1, 0, -1):
            src, dst = f"{path}.{i}", f"{path}.{i + 1}"
            if os.path.exists(src):
                if os.path.exists(dst):
                    os.remove(dst)
                os.rename(src, dst)
        dst = path + ".1"
        if os.path.exists(dst):
            os.remove(dst)
        os.rename(path, dst)
    except Exception:
        pass


def current_key():
    """客户端 API Key：优先环境变量，其次 proxy.key 文件；都没有就不校验。

    这样本机、局域网、以后换机器都用同一份 proxy.key，不用改代码。
    文件内容变化后下一条请求立即生效，不用重启。
    """
    key = os.environ.get("GENAI_PROXY_KEY", "").strip()
    if key:
        return key
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _is_local(request: Request):
    """本机访问免 Key；其他电脑必须带 Key。

    这样加鉴权不会把本机正在运行的客户端弄断，同时堵住局域网白嫖。
    """
    host = (request.client.host or "") if request.client else ""
    return host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")


def auth_ok(request: Request):
    key = current_key()
    if not key or _is_local(request):
        return True
    auth = request.headers.get("authorization", "")
    cand = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not cand:
        cand = (request.headers.get("x-api-key") or "").strip()
    return bool(cand) and hmac.compare_digest(cand, key)


def unauthorized():
    return JSONResponse({"error": {"message":
        "代理已启用 API Key。请在客户端填 Authorization: Bearer <proxy.key 的内容>，"
        "或加请求头 x-api-key: <同一个 key>。"}}, status_code=401)


def dbg(tag, obj):
    if not DEBUG:
        return
    try:
        _rotate(LOG_PATH)
        s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] {tag} {s[:3000]}\n")
    except Exception:
        pass


def norm_content(c):
    """客户端可能发 [{type:'text',text:'...'}] 这种数组，学校接口只认字符串"""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out = []
        for p in c:
            if isinstance(p, dict):
                if p.get("type") == "text" or "text" in p:
                    out.append(str(p.get("text", "")))
            elif isinstance(p, str):
                out.append(p)
        return "".join(out)
    return "" if c is None else str(c)


def extract_images(msgs):
    """从 chat messages 里把图片抽出来，返回 (纯文本消息列表, 图片DataURL列表)。

    学校上游用独立的 imageUrls 字段接收图片，不懂 OpenAI 的 image_url 内容段，
    所以这里先把图片从 content 数组里抽走，消息本体只留文字。"""
    urls = []
    out = []
    for m in msgs or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if not isinstance(content, list):
            out.append(m)
            continue
        texts = []
        for seg in content:
            if isinstance(seg, str):
                texts.append(seg)
                continue
            if not isinstance(seg, dict):
                continue
            typ = seg.get("type")
            if typ in ("image_url", "input_image", "image"):
                url = None
                iu = seg.get("image_url")
                if isinstance(iu, dict):
                    url = iu.get("url")
                elif isinstance(iu, str):
                    url = iu
                if not url:
                    url = seg.get("url") or seg.get("image") or seg.get("data")
                # Anthropic / Claude Code 风格：{"type":"image","source":{"type":"base64",
                # "media_type":"image/png","data":"..."}}。以前这里直接把图丢了，
                # 模型只看到文字，就会一本正经地瞎猜（2026-12-18 实测：答“白色”）。
                src = seg.get("source")
                if not url and isinstance(src, dict):
                    if (src.get("type") or "base64") == "base64" and src.get("data"):
                        url = "data:%s;base64,%s" % (
                            src.get("media_type") or "image/png", src.get("data"))
                    else:
                        url = src.get("url") or src.get("data")
                if isinstance(url, str) and url:
                    # 裸 base64（没有 data: 前缀）补成 DataURL
                    if not url.startswith("data:image") and not url.startswith("http"):
                        url = "data:image/png;base64," + url
                    urls.append(url)
                continue
            if typ == "text" or "text" in seg:
                texts.append(str(seg.get("text", "")))
        nm = dict(m)
        nm["content"] = "".join(texts)
        out.append(nm)
    return out, urls


# ---------------------------------------------------------------- 基础工具
_TOKEN_MTIME = 0.0


def load_token(force: bool = False) -> str:
    """每次请求都检查 token.txt 是否被改动过；改了就直接生效，不用重启代理。
    也兼容直接把 {"value":"...","expire":null} 整段粘进去。"""
    global TOKEN, _TOKEN_MTIME
    try:
        if not os.path.exists(TOKEN_FILE):
            return TOKEN
        mt = os.path.getmtime(TOKEN_FILE)
        if force or mt != _TOKEN_MTIME:
            with open(TOKEN_FILE, encoding="utf-8") as f:
                raw = f.read().strip()
            if raw.startswith("{"):
                try:
                    raw = (json.loads(raw) or {}).get("value", "")
                except Exception:
                    pass
            new = raw.strip().strip('"').strip()
            if new:
                if new != TOKEN:
                    TOKEN = new
                    dbg("TOKEN-RELOAD", f"len={len(TOKEN)}")
                # 即使内容没变也要记住 mtime，否则每个请求都会重复读一遍文件
                _TOKEN_MTIME = mt
    except Exception as e:
        dbg("TOKEN-ERR", str(e))
    return TOKEN


def token_state():
    """返回凭证状态：是否配置、是否过期、剩余小时、账号名"""
    tok = load_token()
    if not tok:
        return {"present": False, "expired": True, "username": None,
                "expiresInHours": None, "expiresAt": None}
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        info = json.loads(base64.urlsafe_b64decode(payload))
        exp = info.get("exp", 0)
        left = exp - int(time.time())
        return {
            "present": True,
            "expired": left <= 0,
            "username": info.get("username"),
            "expiresInHours": round(left / 3600, 2),
            "expiresAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp)) if exp else None,
        }
    except Exception:
        return {"present": True, "expired": False, "username": None,
                "expiresInHours": None, "expiresAt": None}


QUOTA_KEYS = ("权限不足", "额度", "未参与任何项目", "无使用权限", "配额", "quota", "insufficient")
LOCAL_MODELS = [k for k, v in MODELS.items() if v[1] == "xinference"]
AUTH_HINTS = ("401", "unauthorized", "登录已过期", "登录失效", "凭证", "token 失效",
              "token失效", "token 无效", "token无效", "未登录", "会话已失效",
              "其他地方登录", "重新登录")
_LAST_AUTO_REFRESH = [0.0]


def can_auto_refresh() -> bool:
    return os.path.exists(STATE_FILE)


def _token_mtime() -> float:
    try:
        return os.path.getmtime(TOKEN_FILE)
    except Exception:
        return 0.0


def spawn_auto_refresh() -> bool:
    """后台跑一次 token_refresh.py。60 秒内只触发一次，避免请求风暴里反复开浏览器。"""
    now = time.time()
    if now - _LAST_AUTO_REFRESH[0] < 60:
        return False
    _LAST_AUTO_REFRESH[0] = now
    try:
        exe = sys.executable.replace("python.exe", "pythonw.exe")
        subprocess.Popen([exe, os.path.join(HERE, "token_refresh.py")], cwd=HERE,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        dbg("AUTO-REFRESH", "上游报告凭证失效，已触发后台续期")
        return True
    except Exception as e:
        dbg("AUTO-REFRESH-SPAWN-ERR", str(e))
        return False


async def wait_new_token(old_mtime: float, timeout: int = 75) -> bool:
    """等后台续期把 token.txt 换掉。换到了就热加载，让当前请求直接重试成功。"""
    for _ in range(timeout):
        await asyncio.sleep(1)
        m = _token_mtime()
        if m and m != old_mtime:
            load_token(force=True)
            dbg("AUTO-REFRESH-OK", "token 已更新，剩余 %s 小时"
                % token_state().get("expiresInHours"))
            return True
    dbg("AUTO-REFRESH-TIMEOUT", "等待新 token 超时")
    return False


def looks_auth_error(err: str) -> bool:
    if not err:
        return False
    low = err.lower()
    return any(h.lower() in low for h in AUTH_HINTS)


def err_response(msg: str, kind: str = ""):
    """把学校的拒绝翻译成人话：
    额度/权限 -> 403（客户端不会重试，避免白打四次上游）
    凭证     -> 401
    其它     -> 502

    参数 kind 用来显式指定错误类型，避免靠关键词猜：
    以前“工具格式无法解析”的原文里只要带了 “token” 两个字（比如复述的摘要里
    提到了 token），就会被翻译成“学校登录已过期”，完全误导用户去重登。
    """
    m = msg or ""
    LAST_ERROR[0] = m[:300]
    STATS["errors"] += 1
    if kind == "format":
        return JSONResponse({"error": {"message": m}}, status_code=502)
    if kind == "auth":
        return JSONResponse({"error": {"message":
            "学校登录已过期或无效。请重新登录 WebChat，把新的 token 写进 token.txt，"
            "无需重启代理，下一条消息就会生效。原始信息：" + m}}, status_code=401)
    if any(k in m for k in QUOTA_KEYS):
        return JSONResponse({"error": {"message":
            "学校账号对该模型没有可用额度或权限，这不是代理故障。上游原文：" + m +
            "。常见原因：原厂模型的免费额度已用完，或该模型需要加入项目才能用。"
            "可以临时换用校内模型（" + " / ".join(LOCAL_MODELS) + "），它们走校内算力，"
            "一般不受这条额度限制；同一条消息重复发送也不会成功。"}},
            status_code=403)
    if any(k in m for k in ("Token", "token", "登录", "失效", "401", "Unauthorized")):
        return JSONResponse({"error": {"message":
            "学校登录已过期或无效。请重新登录 WebChat，把新的 token 写进 token.txt，"
            "无需重启代理，下一条消息就会生效。原始信息：" + m}}, status_code=401)
    return JSONResponse({"error": {"message": m}}, status_code=502)


def gid() -> str:
    return "".join(random.choices(string.ascii_letters + string.digits, k=20))


# ---------------------------------------------------------------------------
# WebChat 历史自动清理
#
# 每打一次上游请求，build_payload 都会生成一个新的 chatGroupId，学校网页的
# “历史会话”里就会多出一条。代理自己产生的这些会话对用户毫无意义，日积月累
# 非常碍眼。这里登记本次 HTTP 请求用到的所有 chatGroupId，等响应彻底发完后
# 异步删除；再配一个周期清扫兜底（客户端中途断开时 background 不保证会跑）。
# ---------------------------------------------------------------------------
AUTO_DELETE_HISTORY = os.environ.get("AUTO_DELETE_HISTORY", "1").lower() not in (
    "0", "false", "no", "off")
_REQ_GIDS: contextvars.ContextVar = contextvars.ContextVar("req_gids", default=None)
_PENDING_GIDS = {}          # chatGroupId -> 创建时间
_LAST_SWEEP = [0.0]


def _remember_gid(group_id: str):
    box = _REQ_GIDS.get()
    if box is not None:
        box.append(group_id)
    _PENDING_GIDS[group_id] = time.time()


def history_headers():
    return {
        "accept": "application/json, text/plain, */*",
        "x-access-token": load_token(),
        "origin": ORIGIN,
        "referer": ORIGIN + "/dialogue",
    }


async def _delete_one_group(client, group_id: str) -> bool:
    for attempt in range(3):
        try:
            r = await client.get(HISTORY_DELETE_URL, params={"id": group_id},
                                 headers=history_headers())
            try:
                d = r.json()
            except Exception:
                d = {}
            if d.get("success"):
                return True
            msg = str(d.get("message") or "")
            if any(k in msg for k in ("限流", "稍后", "频繁")):
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            dbg("WEBCHAT-CLEAN-FAIL", f"{group_id} {msg[:80]}")
            return False
        except Exception as e:
            dbg("WEBCHAT-CLEAN-RETRY", f"{group_id} {type(e).__name__}")
            await asyncio.sleep(1.0 * (attempt + 1))
    return False


async def delete_chat_groups(group_ids):
    """删除代理自己新建的 WebChat 会话（best-effort，失败不影响主流程）。"""
    ids = [g for g in dict.fromkeys(group_ids or []) if g]
    if not ids:
        return
    if not AUTO_DELETE_HISTORY:
        for g in ids:
            _PENDING_GIDS.pop(g, None)
        return
    ok = 0
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            for g in ids:
                if await _delete_one_group(client, g):
                    ok += 1
                _PENDING_GIDS.pop(g, None)
        dbg("WEBCHAT-CLEAN", f"deleted {ok}/{len(ids)}")
        if ok < len(ids):
            dbg("WEBCHAT-CLEAN-LOST", f"failed {len(ids) - ok} of {len(ids)}")
    except Exception as e:
        dbg("WEBCHAT-CLEAN-ERR", repr(e)[:160])


async def sweep_stale_gids(max_age: float = 600.0):
    """兜底：清理那些因客户端断开而没走 background 的会话。"""
    now = time.time()
    stale = [g for g, t in list(_PENDING_GIDS.items()) if now - t >= max_age]
    if stale:
        await delete_chat_groups(stale)


@app.on_event("startup")
async def _start_history_sweeper():
    async def loop():
        while True:
            await asyncio.sleep(120)
            try:
                await sweep_stale_gids()
            except Exception:
                pass

    asyncio.create_task(loop())


def headers():
    return {
        "content-type": "application/json",
        "accept": "*/*, text/event-stream",
        "x-access-token": load_token(),
        "origin": ORIGIN,
        "referer": ORIGIN + "/dialogue",
    }


def resolve(model: str):
    """把客户端传来的模型名翻译成上游 aiType；不认识的名字直接报错，
    不再悄悄顶替成某个模型（否则用户会以为自己在用 A，其实在跑 B）"""
    name = ALIAS.get(model, model)
    if name in MODELS:
        return name, *MODELS[name]
    raise KeyError(model)


def sanitize_messages(msgs):
    """把 OpenAI 的工具对话历史压平成纯文本，避免上游报
    'messages with role tool must be a response to a preceding message with tool_calls'。

    关键：助手那一轮的历史就写成它当时实际输出的 <tool_call> 格式。
    这样模型即使照抄历史，抄出来的也是**合法调用**（能被解析执行），
    而不是一段描述性文字（那会变成既不调用工具、又看起来像回答的“静默停住”）——
    之前写成 [调用工具] xxx({...}) 和“助手此前调用过工具：xxx，参数 ...”都被照抄过。"""
    out = []
    for m in msgs:
        if not isinstance(m, dict):     # 客户端偶尔塞进非对象（null/字符串），跳过而不是崩
            continue
        role = m.get("role")
        content = norm_content(m.get("content"))

        if role == "tool":
            name = m.get("name") or "工具"
            out.append({"role": "user",
                        "content": f"（历史）{name} 的执行结果：\n{content}"})
            continue

        if role == "assistant" and m.get("tool_calls"):
            blocks = []
            tcs = m["tool_calls"]
            if not isinstance(tcs, (list, tuple)):
                tcs = []
            _names = []
            for tc in tcs:
                _fn = tc.get("function") if isinstance(tc, dict) else None
                _nm = (_fn or {}).get("name") if isinstance(_fn, dict) else None
                if _nm:
                    _names.append(str(_nm))
            if content.strip() and _names:
                # 工具前的那句“我先看一下…”纯计划句不能留在历史里。
                # 模型有样学样：照抄计划句当输出，客户端看到的就是“说一句就停住”。
                content = ""
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if not isinstance(fn, dict):
                    fn = {}
                args = fn.get("arguments")
                if not isinstance(args, str):
                    try:
                        args = json.dumps(args, ensure_ascii=False)
                    except Exception:
                        args = "{}"
                args = (args or "").strip() or "{}"
                blocks.append('<tool_call>{"name": %s, "arguments": %s}</tool_call>'
                              % (json.dumps(str(fn.get("name")), ensure_ascii=False), args))
            joined = "\n".join(blocks)
            out.append({"role": "assistant",
                        "content": (content + "\n" + joined).strip() if content.strip() else joined})
            continue

        if role in ("system", "user", "assistant"):
            if content or role != "assistant":
                out.append({"role": role, "content": content})

    # 合并相邻同角色，减少上游挑剔。
    # 连续 assistant(tool_calls) 还原成文本后会产生「assistant 紧接 assistant」，
    # 合并时中间必须补一个空行，否则两个 <tool_call> 块会粘在一起，
    # 第二个块的 JSON 起点可能被前一个块的解析吞掉（历史上出现过）。
    merged = []
    for m in out:
        if merged and merged[-1]["role"] == m["role"]:
            left = merged[-1].get("content") or ""
            right = m.get("content") or ""
            if not left:
                merged[-1] = dict(m)
            elif not right:
                pass
            else:
                merged[-1] = {"role": m["role"], "content": left + "\n\n" + right}
        else:
            merged.append(dict(m))
    return merged


MAX_HISTORY_CHARS = int(os.environ.get("MAX_HISTORY_CHARS", "200000"))


def content_len(content) -> int:
    """估算一条消息的文本量。

    OpenAI 的 content 可能是 str、None、数字，也可能是**分片数组**
    （[{"type":"text","text":"..."}, {"type":"image_url",...}]）。
    以前直接 len(content)：一旦数组里夹了数字，就抛
    “TypeError: object of type 'int' has no len()”，整个请求 500 —— 这会表现为
    “对话突然停住/报未知错误”。这里统一兜成纯文本长度，任何类型都不崩。"""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, (int, float, bool)):
        return len(str(content))
    if isinstance(content, (list, tuple)):
        total = 0
        for part in content:
            if isinstance(part, str):
                total += len(part)
            elif isinstance(part, dict):
                # 文本分片取 text，其它（图片等）按固定开销估算
                if isinstance(part.get("text"), str):
                    total += len(part["text"])
                else:
                    total += 64
            else:
                total += len(str(part))
        return total
    return len(str(content))


def trim_messages(msgs, budget: int = None):
    """历史太长时只把最近的部分发给上游。
    原因：每次请求都会把整段历史重新计费，320 条消息的会话一次就能吃掉大量免费额度；
    同时超长上下文也更容易触发上游报错。
    客户端的完整历史不受影响，只是不再每次全量重发。"""
    budget = budget or MAX_HISTORY_CHARS
    msgs = [m for m in msgs if isinstance(m, dict)]   # 非对象条目直接丢掉，别让它带崩整个请求
    total = sum(content_len(m.get("content")) for m in msgs)
    if total <= budget:
        return msgs

    head = msgs[:1] if msgs and msgs[0].get("role") == "system" else []
    rest = msgs[len(head):]
    acc, kept = 0, []
    for m in reversed(rest):
        c = content_len(m.get("content"))
        # 至少保留最近一条（哪怕它本身就超预算），否则会裁成空历史。
        # 注意配合后面的合并：分片数组 content 若被就地改写会污染客户端下一轮请求。
        if kept and acc + c > budget:
            break
        acc += c
        kept.append(dict(m))    # 浅拷贝：后面可能改写 content，绝不能动客户端原对象
    kept.reverse()
    dropped = len(rest) - len(kept)
    note = (f"（为控制请求长度，更早的 {dropped} 条消息已省略。"
            f"需要之前的细节时，请重新读取对应文件或让我复述。）")
    while kept and kept[0].get("role") != "user":
        kept.pop(0)
    if kept:
        first = kept[0]
        fc = first.get("content")
        if isinstance(fc, str) or fc is None:
            first = {"role": "user", "content": note + "\n\n" + (fc or "")}
        else:
            # 数组/数字型 content：把提示单独作为前置文本分片，保留原内容结构
            first = {"role": "user", "content": [{"type": "text", "text": note}] + (
                fc if isinstance(fc, list) else [{"type": "text", "text": str(fc)}])}
        kept[0] = first
        out = head + kept
    else:
        out = head + [{"role": "user", "content": note}]
    dbg("HIST-TRIM", f"{len(msgs)}->{len(out)} 条, {total}->{sum(content_len(m.get('content')) for m in out)} 字符")
    return out


def build_payload(body: dict, messages: list, extra_prompt: str = "", budget: int = None):
    cid, ai_type, root = resolve(body.get("model", ""))
    if not isinstance(messages, (list, tuple)):
        messages = []
    messages, image_urls = extract_images(list(messages))
    if image_urls:
        # 客户端到底有没有把图发出来，只能看这一行；以前图片被静默丢掉时完全无迹可查。
        dbg("IMAGES", "n=%d totalChars=%d" % (
            len(image_urls), sum(len(u) for u in image_urls)))
    msgs = trim_messages(sanitize_messages(messages), budget)
    # 有些客户端把 system 放在顶层
    if body.get("system"):
        msgs.insert(0, {"role": "system", "content": norm_content(body["system"])})  # noqa: E501
    if extra_prompt:
        # 把工具说明塞进 system，放在最前面
        if msgs and msgs[0].get("role") == "system":
            msgs[0] = {"role": "system", "content": extra_prompt + "\n\n" + str(msgs[0].get("content", ""))}
        else:
            msgs.insert(0, {"role": "system", "content": extra_prompt})

    last_user = ""
    for m in reversed(msgs):
        if m.get("role") == "user":
            c = m.get("content")
            last_user = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
            break

    max_tok = body.get("max_tokens") or body.get("max_completion_tokens") or DEFAULT_MAX_TOKEN
    thinking = bool(body.get("thinking", False))
    reasoning = body.get("reasoning") or {}
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    if effort in ("low", "medium", "high"):
        thinking = True

    group_id = gid()

    return {
        "chatInfo": last_user,
        "messages": msgs,
        "type": "3",
        "stream": True,              # 上游强制流式
        "aiType": ai_type,
        "aiSecType": "1",
        "chatGroupId": group_id,
        "promptTokens": 0,
        "imageUrl": image_urls[0] if image_urls else "",
        "imageUrls": image_urls,
        "width": "",
        "height": "",
        "rootAiType": root,
        "maxToken": min(int(max_tok), 65536),
        "netGo": bool(body.get("netGo", False)),
        "thinking": thinking,
    }


RETRY_HINTS = ("限流", "稍后再试", "稍后重试", "服务暂时不可用",
               "rate limit", "too many requests", "429")

# 上游偶发的 5xx / 连接层故障：这类错误重发往往就好了，
# 不该像权限错误那样立刻把失败甩给用户（否则界面就是一串“尝试 N - 重试”）。
_TRANSIENT_ERR_HINTS = (
    "502", "503", "504", "500", "bad gateway", "gateway", "timeout", "timed out",
    "超时", "连接", "断开", "重置", "繁忙", "过载", "overload", "unavailable",
    "internal", "服务不可用", "不可用", "稍后", "系统内部错误", "网络",
    "not available", "system busy", "try again later",
)


def looks_transient_error(err: str) -> bool:
    e = (err or "").lower()
    if not e:
        return True          # 空错误也当瞬时故障重试，不要直接失败
    return any(h in e for h in _TRANSIENT_ERR_HINTS)

# 内部标记：上游流没收尾就断了（不是真错误，只在内部触发重试）
TRUNC_MARK = "__truncated__"


# 上游空流的重试节奏。
# 实测（523 次真实请求 / 913 次空流）：空流不是偶发，而是常态化的“上游正忙”，
# 而且成串出现。4 次额度经常不够用，最后只能报错——用户看到的就是“停住”。
# 所以改成：最多 8 次、总时长封顶，节奏先密后疏（带抖动，避免多会话同时重打）。
EMPTY_BACKOFF = (0.0, 1.5, 3.0, 6.0, 10.0, 12.0, 12.0, 12.0)
EMPTY_MAX_TRIES = int(os.environ.get("EMPTY_MAX_TRIES", "8"))
EMPTY_TOTAL_BUDGET = float(os.environ.get("EMPTY_TOTAL_BUDGET", "100"))
# 纯聊天（没带工具）没有"续跑"这层兜底，等太久体验更差，给个更短的封顶。
CHAT_EMPTY_BUDGET = float(os.environ.get("CHAT_EMPTY_BUDGET", "45"))

# 带工具的会话里，用户要的是“一直干到完，不要停”。
# 所以续跑没有次数上限，唯一判“真卡死”的标准是：模型连续复述同一句话、
# 一点新动作都不产生。达到这个次数才允许收尾，否则继续推进。
STUCK_REPEAT_LIMIT = int(os.environ.get("STUCK_REPEAT_LIMIT", "4"))
CONT_REFILL = 6                      # 续跑额度耗尽后每次补回的数量
# 空流/裸标签用尽额度后，不报错而是“减负重来”：砍掉远处历史、换新连接再打。
# 这是对付“历史越重越容易返空”的主力手段，允许重复多轮。
RECOVER_MAX = int(os.environ.get("RECOVER_MAX", "4"))
TOOL_MAX_ROUNDS = int(os.environ.get("TOOL_MAX_ROUNDS", "40"))
# 带工具的会话允许的总时长（秒）。超过它才报真错误，而不是中途让用户点继续。
TOOLS_TOTAL_BUDGET = float(os.environ.get("TOOLS_TOTAL_BUDGET", "300"))

# 上游"空流"绝大多数不是真空白：它先发若干空帧（choices 为空或 delta 为空），
# 正文要过几百毫秒到几秒才来。旧逻辑偷看 12 秒还看不到正文就当空流重试，
# 把本来会成功的请求白白重打一遍 —— 这就是用户感觉"经常卡"的主因之一。
# 改成：空帧不算"有内容"，但也不算"失败"，最多等 FIRST_BYTE_WAIT 秒。
FIRST_BYTE_WAIT = float(os.environ.get("FIRST_BYTE_WAIT", "20"))
# 纯空白帧最多容忍多少个（防止上游刷无限空帧）
BLANK_FRAME_LIMIT = int(os.environ.get("BLANK_FRAME_LIMIT", "200"))


def empty_backoff(attempt: int) -> float:
    """第 attempt 次失败之后等多久（attempt 从 1 开始）。"""
    if attempt <= 1:
        return 0.0
    base = EMPTY_BACKOFF[min(attempt - 1, len(EMPTY_BACKOFF) - 1)]
    return base + random.uniform(0, 0.35 * base) if base else 0.0


def retry_budget(attempt: int) -> int:
    """第 attempt 次重试时，历史最多留多少字符。

    思路：上游返空多半是“这次请求太重/太大”，越重试越要减负，
    但也不能一次砍到没有上下文，否则模型只会回一句“我先看看”。
    """
    full = MAX_HISTORY_CHARS
    if attempt <= 1:
        return max(60000, int(full * 0.6))
    if attempt == 2:
        return max(40000, int(full * 0.25))
    if attempt == 3:
        return 24000
    if attempt == 4:
        return 16000
    return 9000


FINAL_ANSWER_PROMPT = (
    "（系统收尾请求）本次不提供任何工具。请用一段完整的中文正文，"
    "把到目前为止已经完成的事情和结论直接写出来，作为对用户的最终答复。"
    "不要调用工具，不要只写“我先…/接下来…”，必须给出可读的完整内容。"
    "禁止回答“我无法调用工具”“我没有工具能力”“我没有真正读取”这类自我否认；"
    "如果还没有开始执行，就直接回答用户最初的问题，用你已有的知识给出可用的答复。"
)

# 收尾请求里模型常见的“自我否认”答复：有正文、但等于什么都没交。
# 实测原文：「很抱歉，我无法按你要求的方式给出最终答复……我实际上没有获得任何
# 可用的工具调用能力，也没有真正读取……」——这种不算兜底成功，要继续降级。
_SELF_DENIAL_RE = re.compile(
    r"(无法|不能|没法|没办法)\s*(按你|按您的|调用|使用|访问|读取|执行|完成|给出)"
    r"|没有\s*(任何)?\s*可用的?\s*(工具|接口|函数|能力)"
    r"|我\s*(实际上|其实)?\s*没有\s*(真正)?\s*(获得|读取|访问|执行|调用)"
    r"|不\s*具备\s*(工具|调用|访问)"
    r"|(工具|能力)\s*(并|也)?\s*(不|未)\s*(可用|提供|开放)"
    r"|我\s*(只|仅)\s*是\s*(一个|个)?\s*(文本|语言)"
    r"|I\s+(?:can(?:no|')t|do not have)\s+(?:access|use|call)", re.I)


def is_self_denial(text: str) -> bool:
    """这段兜底正文是不是在“自我否认”（没有工具 / 无法执行）。"""
    t = (text or "").strip()
    if not t or not _SELF_DENIAL_RE.search(t):
        return False
    # 只有在“没啥实质交付”时才判为否认：一段真正的总结里说一句“无法调用工具”
    # 无伤大雅，不能因此把好答案丢掉。
    return not _has_substantial_body(t) and len(t) <= 1200


async def _collect_text(payload: dict) -> str:
    """跑一次上游请求，只把正文收回来（错误/截断都算失败，返回空串）。"""
    text = ""
    up = upstream_stream(payload)
    try:
        async for obj in up:
            if "__error__" in obj or "__truncated__" in obj:
                return ""
            if "__done__" in obj:
                break
            try:
                text += delta_text(obj["choices"][0]["delta"])
            except Exception:
                pass
    except Exception as exc:
        dbg("FALLBACK-ERR", f"{type(exc).__name__}: {str(exc)[:120]}")
        return ""
    finally:
        try:
            await up.aclose()
        except Exception:
            pass
    return strip_thinking(text).strip()


def _strip_tools(body: dict) -> dict:
    """副本上去掉工具定义、关掉思考、放大输出预算。"""
    b = dict(body)
    for k in ("tools", "tool_choice", "functions", "function_call", "parallel_tool_calls"):
        b.pop(k, None)
    # 思考型模型可能把输出预算全花在推理上，正文一个字都不剩。收尾请求必须关掉。
    b["thinking"] = False
    b.pop("reasoning", None)
    b["max_tokens"] = _bump_max_tokens(body)
    b["stream"] = True
    return b


async def final_answer_fallback(body: dict, messages: list) -> str:
    """空流打满时的第一层兜底：去掉工具、关掉思考，只要一段纯文本答复。

    实测有一类空回复是“活儿其实干完了，但模型无话可说”：带着工具定义时它每次
    都回 finish_reason=stop 且正文为空，重试多少次都一样。把工具去掉、要求它
    直接总结，通常立刻能拿到正文 —— 这比把错误抛给用户有用得多。
    """
    b = _strip_tools(body)
    # 明确追加一句“收尾请求”，而不是仅靠去掉工具来暗示。
    # 有些模型在“最后一条是工具结果”时不知道该说什么，就会返回空正文。
    msgs = list(messages) + [{"role": "user", "content": FINAL_ANSWER_PROMPT}]
    return await _collect_text(build_payload(b, msgs, ""))


# 极简兜底：整段历史都可能让上游吐空（越长越容易），那就只留“最后一句要求”
# 和“最后一条工具结果”。实测有些会话只要历史一长就恒为空，砍到最小反而正常。
MINIMAL_RESULT_CHARS = 2000


def _last_text(messages, role):
    for m in reversed(messages or []):
        if not isinstance(m, dict) or m.get("role") != role:
            continue
        c = m.get("content")
        if isinstance(c, str) and c.strip():
            return c.strip()
        if isinstance(c, list):
            joined = norm_content(c).strip()
            if joined:
                return joined
    return ""


async def minimal_answer_fallback(body: dict, messages: list) -> str:
    """最后一层兜底：丢掉整段历史，只带最后一条用户消息 + 最后一条工具结果。

    触发条件是“完整历史 + 收尾请求”也拿不到内容。这时再谈上下文已经没有意义，
    能拿到一段能读的结论就比什么都强。
    """
    last_user = _last_text(messages, "user")
    last_tool = _last_text(messages, "tool")
    if not last_user and not last_tool:
        return ""
    msgs = []
    if last_user:
        msgs.append({"role": "user", "content": last_user[:4000]})
    if last_tool:
        msgs.append({"role": "user", "content":
                     "（上一步工具的执行结果，节选）\n" + last_tool[:MINIMAL_RESULT_CHARS]})
    msgs.append({"role": "user", "content": FINAL_ANSWER_PROMPT})
    dbg("FALLBACK-MINIMAL", f"user={len(last_user)} tool={len(last_tool)}")
    return await _collect_text(build_payload(_strip_tools(body), msgs, ""))


async def recover_answer(body: dict, messages: list) -> str:
    """拿不到正常输出时，按“由重到轻”逐级兜底，尽量给用户一段可读正文。"""
    text = await final_answer_fallback(body, messages)
    if text and not is_degenerate(text) and not is_self_denial(text):
        return text
    if text:
        dbg("FALLBACK-DENIAL", f"len={len(text)} {text[:80]!r}")
    return await minimal_answer_fallback(body, messages)


# 减负重来时保留的“近处”消息数（工具结果通常就在最近几条里）
SLIM_KEEP_TAIL = int(os.environ.get("SLIM_KEEP_TAIL", "6"))


def _slim_context(messages: list) -> list:
    """把上下文砍到最小但仍有意义：开头（系统提示 + 第一条用户消息）+ 最近几条。

    用于“空流额度用尽”后的减负重来。实测历史越长、请求越重，上游越容易回空；
    砍掉远处的旧对话后，同一个任务经常立刻就能继续。注意必须保留数组结构
    （tool_calls / tool_call_id 的配对不能断），否则上游会直接报 400。
    """
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    if len(msgs) <= SLIM_KEEP_TAIL + 2:
        return msgs
    head = []
    for m in msgs[:2]:
        if m.get("role") in ("system", "user"):
            head.append(m)
    tail = msgs[-SLIM_KEEP_TAIL:]
    # 尾部不能以孤立的 tool 消息开头（它的 assistant 调用已被砍掉，会 400）
    while tail and tail[0].get("role") == "tool":
        tail.pop(0)
    out = head + tail
    # 去重（head 与 tail 可能重叠）
    seen, res = set(), []
    for m in out:
        k = id(m)
        if k in seen:
            continue
        seen.add(k)
        res.append(m)
    return res or msgs[-SLIM_KEEP_TAIL:]


def _drop_repeated_lines(messages: list, stuck_text: str) -> list:
    """把历史里与“卡住那句话”重复的纯文本 assistant 回复删掉。

    模型反复吐同一句，是因为这句就在上下文里，等于给它一个复读模板。
    只删“没有工具调用”的纯文本回复 —— 带 tool_calls 的消息必须保留，
    否则会和后面的 tool 结果断配对，上游直接 400。
    """
    if not stuck_text:
        return list(messages or [])
    out = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if (m.get("role") == "assistant"
                and not m.get("tool_calls")
                and same_gist(norm_content(m.get("content")), stuck_text)):
            continue
        out.append(m)
    return out


def retry_payload(body: dict, messages: list, prompt: str, attempt: int):
    """上游返回空内容时的重试请求。

    三件事一起做：
    1) 加一句提醒（同时改变请求内容，避免又抽到同一个空结果）；
    2) 放大输出预算（被 max_tokens 截断是另一种“半截”）；
    3) 按 retry_budget 逐级减负（历史越长，上游越容易返空）。
    """
    b = dict(body)
    mt = b.get("max_tokens") or b.get("max_completion_tokens") or DEFAULT_MAX_TOKEN
    try:
        b["max_tokens"] = min(max(int(mt), 16384) * 2, 65536)
    except Exception:
        b["max_tokens"] = 32768
    # 思考型模型可能把预算全花在推理上、正文一个字都不剩 —— 这时上游会给出
    # “finish_reason=stop 但 content 为空”，重试多少次都一样。后几次直接关掉思考，
    # 先把正文拿到手（质量差一点也远好过让用户对着空气等）。
    if attempt >= 3:
        b["thinking"] = False
        b.pop("reasoning", None)
    budget = retry_budget(attempt)

    nudge = (
        "\n\n【系统提醒】上一次请求上游返回了空内容（既没有正文也没有工具调用）。"
        "请这次务必给出实质输出：需要继续操作就按格式调用工具，"
        "否则直接给出完整回答。不要返回空内容，也不要只返回空白字符。"
    )
    return build_payload(b, messages, (prompt or "") + nudge, budget=budget)


def delta_text(d) -> str:
    """安全取一段增量文本：content 可能是 str / None / 数字 / 分片数组。
    直接 (d.get("content") or "").strip() 遇到数组或数字会抛 TypeError，
    那会让整个请求 500、看起来像“突然停住”。"""
    c = d.get("content")
    if isinstance(c, str):
        return c
    if c is None:
        return ""
    if isinstance(c, (list, tuple)):
        parts = []
        for p in c:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "".join(parts)
    return str(c)


def has_content(obj: dict) -> bool:
    """这一帧里有没有“真正的内容”（正文或工具调用）。

    注意：上游会先发 choices=[] 或 delta={"role":"assistant","content":""} 这种
    占位帧，它们不携带任何正文。以前把角色帧也算作“有内容”，会让偷看提前结束，
    把空占位当成成功响应。这里只认真正的正文/工具调用。"""
    try:
        ch = obj.get("choices")
        if not isinstance(ch, list) or not ch:
            return False          # choices: [] 是占位/过滤信息，不含内容
        d = ch[0].get("delta") or {}
    except Exception:
        return False
    if d.get("tool_calls"):
        return True
    return bool(delta_text(d).strip())


async def peek_stream(up, max_chunks: int = 400, max_wait: float = None):
    """先偷看几帧，直到出现第一段正文/工具调用，或流结束。

    返回 (已取到的帧, 是否已结束, 错误信息)。
    作用：流式请求能在还没给客户端发响应头之前判断“这次是不是空的”，
    从而透明重试，而不是把空内容当成回答发出去。

    关键：上游常常先发一串空占位帧（choices=[] 或 delta 只有 role），
    真正的正文要过一会儿才来。这些占位帧要原样保留（客户端需要 role 帧），
    但绝不能因为它们就认为“已经有内容了”。"""
    if max_wait is None:
        max_wait = FIRST_BYTE_WAIT
    chunks = []
    t0 = time.monotonic()
    while len(chunks) < max_chunks:
        left = max_wait - (time.monotonic() - t0)
        if left <= 0:
            break
        try:
            obj = await asyncio.wait_for(up.__anext__(), timeout=left)
        except StopAsyncIteration:
            return chunks, True, None
        except asyncio.TimeoutError:
            break
        if "__error__" in obj:
            return chunks, False, obj["__error__"]
        if "__truncated__" in obj:
            # 半截流：不把内部标记当成正常帧，交给上层按“没有正文”处理
            return chunks, True, None
        if "__done__" in obj:
            return chunks, True, None
        chunks.append(obj)
        if has_content(obj):
            return chunks, False, None
        if len(chunks) > BLANK_FRAME_LIMIT:
            # 上游一直刷空白占位帧，别无限等
            break
    # No usable frame: wait_for may already have cancelled the generator.
    # Never commit HTTP 200 for this attempt; the caller closes it and retries.
    return chunks, True, None


TRANSIENT_HINTS = ("connecterror", "connecttimeout", "readerror", "remoteprotocol",
                   "connection reset", "connection aborted", "connection refused",
                   "http 500", "http 502", "http 503", "http 504",
                   "系统繁忙", "服务繁忙", "稍后", "超时", "timeout", "busy", "temporarily")


def _is_connect_level(err: str) -> bool:
    """错误是不是“连接层坏了”（而不是上游回了错误内容）。

    这类失败和 token、限流、模型都无关，只说明本进程到上游的连接/客户端不可用了，
    换 client 就能恢复（现场：重启进程立刻好）。"""
    low = (err or "").lower()
    return any(h in low for h in (
        "connecterror", "closedresourceerror", "connecttimeout",
        "connection reset", "connection aborted", "connection refused",
        "连接上游失败"))


async def upstream_stream(payload: dict):
    """向上游发请求，逐条 yield 解析后的 JSON 对象（已过滤杂音行）。

    对「限流 / 429 / 5xx / 连接瞬断」自动退避重试，最多 3 次（超时最多 2 次）。
    只有在还没收到任何正文时才重试，避免把已输出的内容重复一遍。
    每条上游连接用完就显式关闭，防止长跑时连接池被泄漏的流占满。"""
    pool_fixes = 0           # 本次请求最多自愈重建 2 次，别无限重建
    for attempt in range(1, 6):
        got_content = False
        err = None
        agen = _upstream_stream(payload)
        await UPSTREAM_LIMIT.acquire()
        slot = _slot_begin()
        try:
            async for obj in agen:
                if "__error__" in obj:
                    err = obj["__error__"]
                    break
                if "__truncated__" in obj:
                    # 半截流：还没交给客户端任何正文时，直接在这里重试一次（内部缓冲，
                    # 用户完全无感）；已经发过内容就只能把信号往上抛，让上层报错而不是装成完成。
                    if not got_content and attempt < 3:
                        dbg("UP-RETRY-TRUNCATED", f"try={attempt}")
                        err = "__truncated__"
                        break
                    yield obj
                    return
                if has_content(obj):
                    got_content = True
                yield obj
        except httpx.PoolTimeout as ex:
            # 池子废了（拆开看 open 甚至可能是 0：取消请求时 httpcore 的并发名额被漏掉了）。
            # 立刻换新 client 并原样重试这一次 —— 用户不该因为我们自己的池子问题看到报错。
            dbg("UP-POOL-TIMEOUT", f"try={attempt} {pool_stats()}")
            invalidate_upstream_pin()
            _POOL_STRIKES[0] += 1
            if pool_fixes < 2:
                pool_fixes += 1
                try:
                    await reset_client("连接池耗尽")
                except Exception:
                    pass
                attempt -= 1          # 这次重建不算请求次数，重建后重来
                continue
            err = f"上游超时（{type(ex).__name__}）"
        except (asyncio.TimeoutError, httpx.TimeoutException) as ex:
            dbg("UP-TIMEOUT", f"try={attempt} {type(ex).__name__}")
            err = f"上游超时（{type(ex).__name__}）"
        except Exception as ex:
            dbg("UP-EXC", f"try={attempt} {type(ex).__name__}: {ex}")
            err = f"连接上游失败：{type(ex).__name__}: {str(ex)[:150]}"
        finally:
            # 先归还名额，再关上游流。顺序很关键：
            # 客户端断开时任务会被取消，`await agen.aclose()` 可能抛 CancelledError
            # （BaseException，不是 Exception）。以前先 aclose 再减计数，一旦在
            # aclose 处被取消，计数就永远减不回去 —— 泄漏 4 个名额后所有请求都会
            # 卡死，表现就是“突然不动了，而且再也不会自己好”。
            _slot_end(slot)
            try:
                await agen.aclose()
            except BaseException:
                pass

        if err is None:
            _POOL_STRIKES[0] = 0     # 真跑通了，说明池子是好的，清掉失败计数
            _CONNECT_FAILS[0] = 0
            return
        low = err.lower()
        # 连接层失败时清掉域名固定：可能是代理节点换了、真实 IP 变了，
        # 下一次重试会重新解析，而不是一直撞同一个连不通的地址。
        if "connecterror" in low or "connect" in low and "fail" in low:
            invalidate_upstream_pin()
        # 连续两次连不上 = 进程里的 client 可能已经坏了（不是上游的问题）。
        # 换 client 再重试，让这次请求自己恢复，不必等用户重启进程。
        if _is_connect_level(err):
            _CONNECT_FAILS[0] += 1
        else:
            _CONNECT_FAILS[0] = 0
        if _CONNECT_FAILS[0] >= 2 and time.monotonic() - _CONNECT_RESET_TS[0] > CONNECT_RESET_GAP:
            _CONNECT_FAILS[0] = 0
            _CONNECT_RESET_TS[0] = time.monotonic()
            dbg("UP-CONNECT-HEAL", f"try={attempt} {err[:120]}")
            invalidate_upstream_pin()
            try:
                await reset_client("连续连接失败自愈")
            except Exception:
                pass
            attempt -= 1          # 这次重建不算请求次数，重建后重来
            continue
        is_auth = looks_auth_error(err)
        is_rate = any(h in low for h in RETRY_HINTS)
        is_timeout = "timeout" in low or "超时" in low
        # 上游忙碌/系统繁忙也走 HTTP 非 200（常见 500/502/503），
        # 以前这类只按“连接失败”处理，2 次就放弃；实际这就是最典型的可重试场景。
        is_transient = any(h in low for h in TRANSIENT_HINTS) or bool(
            re.match(r"^http 5\d\d", low.lstrip()))
        # 额度类（权限不足/未参与项目）不是瞬时故障，重试只会白等，必须立刻报出原话。
        if any(k in err for k in QUOTA_KEYS):
            yield {"__error__": err}
            return

        # 凭证类错误：先自己续一次期再重试，能救回绝大多数“看起来过期”的情况
        if is_auth and not got_content and attempt < 3 and can_auto_refresh():
            old = _token_mtime()
            if spawn_auto_refresh() and await wait_new_token(old):
                continue
            yield {"__error__": err}
            return

        # 限流通常等十几秒就恢复，多给几次机会；超时/瞬断按原样。
        max_tries = 5 if is_rate else (3 if is_timeout else 3)
        # “上游忙碌/返回空”以前只给 3 次，常常重试完刚好卡在用户等到不耐烦的边缘。
        # 空内容会由外层（工具模式）继续兜底，这里只负责把连接层修好，给到 5 次。
        if is_transient and not is_rate:
            max_tries = 5
        retryable = (not got_content) and attempt < max_tries and (
            is_rate or is_timeout or is_transient or err == TRUNC_MARK)
        if not retryable:
            yield {"__error__": err}
            return
        wait = 3 * attempt if is_rate else 2 * attempt
        dbg("UP-RETRY", f"try={attempt} wait={wait}s rate={is_rate} timeout={is_timeout} err={err[:120]}")
        await asyncio.sleep(wait)


async def sse_data(resp):
    # httpx handles LF, CRLF and line endings split across network reads.
    fields = []
    async for line in resp.aiter_lines():
        if not line:
            if fields:
                yield '\n'.join(fields)
                fields.clear()
        elif line.startswith('data:'):
            fields.append(line[5:].removeprefix(' '))


async def _send_shielded(req):
    """发请求这一步不能被取消打断。

    先偷看首帧超时、或客户端提前断开时，任务会被取消。如果取消正好落在
    “已拿到池子名额、连接还没建好”的瞬间，httpcore 的名额就永远还不回去：
    攒够 40 次，池子看起来是空的（open=0）却每次都 PoolTimeout，只能重启进程。
    所以这里把 send 放到独立任务里跑：外层被取消时，让它自己在后台把响应收完并关掉。
    """
    task = asyncio.ensure_future(client.send(req, stream=True))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        async def _drain(t):
            try:
                resp = await t
                await resp.aclose()
            except BaseException:
                pass
        asyncio.ensure_future(_drain(task))
        raise


async def _upstream_stream(payload: dict):
    # 只有真正发到学校上游的会话才需要清理；测试替身不会走到这里，
    # 这样单元测试不会误删或去打真实接口。
    _group = payload.get("chatGroupId")
    if _group:
        _remember_gid(_group)
    # 不用 `async with client.stream(...)`：请求被取消时（客户端断开、先偷看超时），
    # 退出块里的 aclose 自身也可能被取消，连接就永远还不回池子。泄漏几十条之后池子占满，
    # 所有会话都会卡在“等一个不回来的连接”上，而 /health 仍然回 up。这里用 shield 兜住关闭。
    req = client.build_request("POST", CHAT_URL, json=payload, headers=headers())
    resp = await _send_shielded(req)
    try:
        if resp.status_code != 200:
            text = (await resp.aread()).decode("utf-8", "ignore")
            dbg("UP-STATUS", f"{resp.status_code} {text[:800]}")
            yield {"__error__": f"HTTP {resp.status_code}: {text[:300]}"}
            return

        ctype = resp.headers.get("content-type", "")
        if "event-stream" not in ctype:
            # 上游偶尔会直接返回 JSON（例如 token 失效）
            text = (await resp.aread()).decode("utf-8", "ignore")
            dbg("UP-NOT-STREAM", text[:800])
            try:
                obj = json.loads(text)
                if obj.get("success") is False:
                    yield {"__error__": obj.get("message", text[:300])}
                    return
            except Exception:
                pass
            yield {"__error__": text[:300]}
            return

        seen = 0
        completed = False
        try:
            async for data in sse_data(resp):
                if seen < 3:
                    dbg("UP-RAW", data[:600])
                    seen += 1
                if data.strip() == "[DONE]":
                    yield {"__done__": True}
                    return
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("success") is False or obj.get("errMsg") or obj.get("code") not in (None, 200):
                    dbg("UP-IN-STREAM-ERR", obj)
                    yield {"__error__": obj.get("errMsg") or obj.get("message") or "上游错误"}
                    return
                if "other" in obj and "choices" not in obj:
                    continue
                choices = obj.get("choices") or []
                if choices and choices[0].get("finish_reason"):
                    completed = True
                yield obj
        except Exception as ex:
            dbg("UP-STREAM-BROKEN", "%s: %s" % (type(ex).__name__, str(ex)[:150]))
            yield {"__error__": "上游流中途断开（%s）" % type(ex).__name__}
            return
        # 流结束了却没有 [DONE]/finish_reason：多半是上游被切断，
        # 这时手里的文字是“半截”，绝不能当成品返回，交给上层重试。
        if not completed:
            dbg("UP-STREAM-TRUNCATED", "流结束但没收到完成标记")
            yield {"__truncated__": True}
        else:
            yield {"__done__": True}
    finally:
        # shield：即使本任务已经被取消，关闭连接这个动作也要跑完，否则连接泄漏。
        try:
            await asyncio.shield(resp.aclose())
        except BaseException:
            pass


# ---------------------------------------------------------------- 工具调用模拟
TOOL_PROMPT = """你可以使用以下工具。需要调用工具时，必须且只能输出一行：
<tool_call>{"name":"工具名","arguments":{参数JSON}}</tool_call>
不要输出任何解释、不要用代码块包裹。不需要调用工具就直接正常回答。

【硬性规则】禁止只写“我先看一下 / 让我查一下 / 接下来我会…”这类计划句然后停下。
任务没做完时，每一条回复都必须二选一：
① 立刻输出 <tool_call>…</tool_call> 继续执行；
② 已经做完，就给出完整最终答复。
只写计划、不调用工具 = 本轮作废。

【重要】历史记录里助手写过的 <tool_call> 是上一轮已经执行过的调用，结果在紧随其后的
“（历史）xxx 的执行结果”里。不要原样重复已经做过的调用；要继续操作就输出一个新的 <tool_call>。
全部做完后直接用正常文字回答，不要再输出 <tool_call>。

可用工具：
%s
"""


def tools_to_prompt(tools: list) -> str:
    lines = []
    for t in tools:
        fn = t.get("function", t)
        lines.append(json.dumps({
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
        }, ensure_ascii=False))
    return TOOL_PROMPT % "\n".join(lines)


def _fix_json_backslashes(s: str) -> str:
    r"""把 Windows 路径里非法的单反斜杠转义成合法 JSON。

    模型经常把双反斜杠的路径写成单反斜杠，严格 JSON 会直接报
    “Invalid \escape”。这是 Windows 上工具调用失败的高频原因。
    """
    out = []
    i, n = 0, len(s)
    hexset = set("0123456789abcdefABCDEF")
    while i < n:
        ch = s[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        nxt = s[i + 1] if i + 1 < n else ""
        if nxt == "\\":
            out.append("\\\\")
            i += 2
        elif nxt == "u" and i + 5 < n and all(c in hexset for c in s[i + 2:i + 6]):
            out.append(s[i:i + 6])
            i += 6
        elif nxt in '"bfnrt/':
            out.append("\\" + nxt)
            i += 2
        else:
            out.append("\\\\")
            i += 1
    return "".join(out)


def _json_lenient(raw: str):
    """尽量把模型吐出来的 JSON 读出来。
    模型经常干三件事：字符串里塞真实换行、闭合括号后面多打一个字母、
    Windows 路径少写一个反斜杠。对应：strict=False、raw_decode、修反斜杠。"""
    raw = (raw or "").strip()
    dec = json.JSONDecoder(strict=False)
    candidates = [raw]
    s, e = raw.find("{"), raw.rfind("}")
    if s >= 0 and e > s:
        candidates.append(raw[s:e + 1])
    last = None
    for text in candidates:
        if not text:
            continue
        for cand in (text, _fix_json_backslashes(text)):
            try:
                obj, _ = dec.raw_decode(cand)
                if isinstance(obj, dict):
                    return obj
            except Exception as ex:
                last = ex
    raise last or ValueError("no json object")


FIX_PROMPT = """你上一条回复里的工具调用没有被执行，因为格式不对。
如果确实要调用工具，请只输出一行：
<tool_call>{"name":"工具名","arguments":{参数JSON}}</tool_call>
不要任何解释、不要代码块、不要写“调用工具”这三个字。不需要调用工具就直接回答问题。
注意：参数必须是合法 JSON；Windows 路径里的反斜杠要写成两个（例如 C:\\\\Users\\\\me\\\\a.txt）。
如果你其实已经不需要调用工具、任务已完成，请直接给出完整的最终答复，不要再输出任何 <tool_call> 片段。"""

# 空流时在前端给用户看的状态注释。直接吐一个 data: 注释帧，
# 客户端按 SSE 规范会忽略它，但连接不会长时间静默（避免中间层/代理把空闲连接掐掉，
# 也让人能确认“确实在重试”而不是卡死）。
HEARTBEAT = b": keepalive\n\n"
HEARTBEAT_INTERVAL = 5.0
TOOL_REQUEST_TIMEOUT = float(os.environ.get("TOOL_REQUEST_TIMEOUT", "600"))


async def buffered_tool_stream(work):
    """先为快速失败保留 HTTP 状态码；慢请求开流保活，错误写入 SSE。"""
    task = asyncio.create_task(work)

    async def cleanup():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    try:
        ready, _ = await asyncio.wait({task}, timeout=HEARTBEAT_INTERVAL)
        if ready:
            return task.result()
    except BaseException:
        await cleanup()
        raise

    async def frames():
        while not task.done():
            yield HEARTBEAT
            await asyncio.wait({task}, timeout=HEARTBEAT_INTERVAL)
        try:
            result = task.result()
            if isinstance(result, JSONResponse):
                yield b'data: ' + result.body + b'\n\n'
                yield b'data: [DONE]\n\n'
            else:
                async for chunk in result.body_iterator:
                    yield chunk
        except Exception as exc:
            dbg('TOOL-STREAM-ERR', type(exc).__name__)
            yield b'data: {"error":{"message":"Proxy could not finish the tool request"}}\n\n'
            yield b'data: [DONE]\n\n'

    class PendingStream(StreamingResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                await cleanup()

    return PendingStream(frames(), media_type='text/event-stream',
                         headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

THINK_RE = re.compile(r"<(?:thinking|thought|think)>.*?</(?:thinking|thought|think)>", re.S | re.I)
THINK_TAG_RE = re.compile(r"</?(?:thinking|thought|think)>", re.I)


def looks_like_attempted_call(text: str, allowed=None):
    """返回 (像在调用, 证据强度)：
    强证据 -> 解析失败时中断并报错；弱证据 -> 只自动纠错一次，仍失败就加提示返回。"""
    if not text:
        return False, False
    # 摘要/检查点正文里会成段出现 <tool_call>、"arguments" 这些字样 ——
    # 那是被总结的材料，不是模型在调用工具。带检查点小标题的文本一律不算。
    if any(h in text[:4000] for h in _ECHO_HEADINGS):
        return False, False
    low = text.lower()
    if "<tool_call" in low or "function_call" in low or '"arguments"' in low:
        return True, True
    for name in (allowed or []):
        if re.search(r"(?<![\w\-])" + re.escape(name) + r"\s*\(", text):
            return True, True
    # 模仿历史写法（实测出现过）：把“调用工具 + 参数”当成叙述写出来。
    # 收紧条件，避免正常回答里出现“你可以调用工具”就被误判。
    if re.search(r"调用(过)?工具\s*[:：]?.*参数", text) or "已返回结果" in text:
        return True, False
    return False, False


def strip_thinking(text: str) -> str:
    """模型会把 <thinking>…</thinking> 当正文吐出来（有的还不闭合），都要剥掉"""
    if not text:
        return text
    text = THINK_RE.sub("", text)
    text = THINK_TAG_RE.sub("", text)
    return text.strip()


# 摘要 / 检查点 / 压缩类请求的特征句。这类请求即使带着 tools 列表，
# 产物也必须是纯文本摘要，绝不能进入工具解析逻辑。
_SUMMARY_TASK_MARKERS = (
    "update the existing checkpoint",
    "consolidated summary",
    "checkpoint in the conversation above",
    "summarize the conversation",
    "summarise the conversation",
    "summary of the conversation",
    "summarize our conversation",
    "summarize what was done in this conversation",
    "summarize the conversation above",
    "structured summary",
    "return the summary as text",
    "do not call tools",
    "compact the conversation",
    "conversation compaction",
    "更新现有检查点",
    "更新检查点",
    "会话压缩",
    "压缩对话",
    "对话摘要",
    "总结上述对话",
    "总结上面的对话",
)


def is_summary_task(messages) -> bool:
    """这次请求是不是“摘要 / 检查点 / 压缩”？

    客户端的检查点请求会把整段对话（天然包含大量 <tool_call> 文本）当材料，
    让模型产出摘要。它仍然会传完整的 tools 列表。
    以前这类请求被当成普通的工具请求：模型复述出来的摘要里只要出现
    <tool_call> 或 "arguments"，就被判成“工具调用格式错误”，
    重试几次后直接报错 —— 用户看到“会话压缩失败”，错误还被翻译成“登录过期”。
    现在一开始就把它分流到纯文本路径，彻底绕开工具解析。
    """
    if not isinstance(messages, (list, tuple)):
        return False
    last_user, system_text = "", ""
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        txt = norm_content(m.get("content"))
        if role == "system" and not system_text:
            system_text = txt[:6000]
        elif role == "user" and txt.strip():
            last_user = txt[:6000]
    if any(k in (last_user + "\n" + system_text).lower()
           for k in _SUMMARY_TASK_MARKERS):
        return True
    # 一般的“摘要 system 提示”：只在 system 里找，避免普通请求误判。
    low_sys = system_text.lower()
    if ("summar" in low_sys or "摘要" in low_sys) and any(
            k in low_sys for k in ("conversation", "history", "对话", "历史")):
        return True
    # 最后一条用户消息本身就是摘要指令
    head = last_user.strip().lower()
    if head.startswith(("summarize", "summarise", "总结", "摘要", "请总结", "请摘要")):
        return True
    return False


# --- “只说不做 / 中途停住”的判定 -------------------------------------------
# 通用约定：助手只要返回纯文本、没有 tool_calls，就被当成“本轮结束”。
# 所以模型一旦把“我要做什么/我做到了哪一步”写成普通文字，任务就当场停住。
# 这里的原则是：宁可多问一句“继续”，也绝不悄悄停住；但用强信号把误判压到最低。

# 计划句：明确表示“接下来要动手”，却没有调用工具
PLAN_HINTS = (
    "我先", "让我", "我来", "我这就", "接下来", "下一步", "然后我", "先看", "先查",
    "先读", "先确认", "先检查", "先运行", "先执行", "先打开", "先把", "先试", "先跑",
    "先测", "先核对", "先核实", "先验证", "得先", "需要先", "我得", "我要", "我会",
    "我将", "准备", "现在开始", "就开始", "我开始", "着手",
    "看一下", "查一下", "读一下", "确认一下", "检查一下", "看看", "查查", "读读",
    "看下", "查下", "读下", "运行一下", "执行一下",
    "let me", "i'll", "i will", "next, i", "first, i", "i need to", "i'm going to",
)
# 后续动作：报告了中间结果、暗示后面还有活要干（如“推送成功…建议先核实远端”）
FOLLOW_UP_HINTS = (
    "然后", "接着", "继续", "下一步", "再试", "再测", "再跑", "再验证", "再核实",
    "再确认", "再检查", "再指向", "再去", "随后", "之后", "验证一下", "核实一下",
    "建议先", "建议再", "还要", "仍需", "还没", "尚未", "得去", "我再",
    "then", "next", "after that", "afterwards",
)
# 明确收尾：出现这些通常代表真的做完了，不再自动续跑
DONE_HINTS = (
    "已完成", "完成了", "已经完成", "全部完成", "都完成", "完成", "搞定", "已就绪",
    "已修好", "已经修好", "修好", "已处理", "已加上", "已补上", "已改", "改好",
    "已保存", "已提交", "已推送", "已运行", "已跑", "测试通过", "通过", "成功",
    "没问题", "可以了", "结论", "总结", "综上", "全部正常",
    "done", "finished", "completed", "all set", "in summary",
)
# 明确没做完：即使句子里同时出现“完成/成功”字样，也要优先判为没做完
NOT_DONE_HINTS = (
    "未完成", "没完成", "未通过", "没通过", "失败", "还没", "尚未", "仍需",
    "未改", "没改", "未解决", "没解决", "未修", "没修",
)

# 【永不静默停住】兜底用：句中任意位置出现动作意图即可命中。
# 与上面几个 ^/句首锚定的正则不同，这里只要句子里出现过动作动词就算 ——
# 「我已经加了 wire()……现在重写这几道题，优先让相邻元件之间走导线」这种
# 前面像完成、结尾又不像动作词开头的句子，就是靠它兜住的。
_ACTION_ANYWHERE_RE = re.compile(
    r"(重写|重排|重做|重画|重连|重生成|重跑|重测|重新|改用|换用|改为|接着|继续|着手|准备"
    r"|接下来|下一步|马上|立刻|稍后|待会|随后|然后|我先|让我|我来|我将|我要|我会|我这就"
    r"|现在(?:去|来|开始|就|先|再|要|将|把|重|改|修|查|看|读|写|跑|测|试)|开始"
    r"|rewrite|rewrite|refactor|next,? i|let me|i'?ll|i will)")

# 整段只有标点/空白（实测出现过模型只回一个「.」），明显是抽风，不是答复
_DEGEN_RE = re.compile(r"[\s\.。…·,，、!！?？\-—*#~`'\"“”‘’()（）\[\]【】]+")

# “过渡句”几乎都以这些词开头：现在…/接下来…/下面…/然后…/让我…/我要…。
# 实测「现在确认整条 SSO 自动登录链路。」就是这样一句——它不含任何关键词、
# 又比碎片长，之前的规则拦不住，于是客户端当场停住。
_ACTION_START_RE = re.compile(
    r"^(现在(去|来|开始|就|确认|检查|运行|执行|看|查|读|写|改|跑|试|做|处理|把|要|将|我|先|再|让|换|重|继续|暂)"
    r"|接下来|下面(?!是)|然后|随后|接着|让我|我来|我先|我将|我要|我会|准备|开始"
    # 补上一批实测漏网的“动作开头”：直接停住时最常见的就是这些句式。
    # 例如「先别急着存。要自动登录，得先看清登录页…」「我改用更稳的方式：…」
    r"|先(?!生|后)|要(?!么|是|点|求|不)|我改用|改用|换用|重新|再试|重试|暂(?:时|且)|继续)")


# 同一批动作词，但允许出现在任意分句句首（多句计划句：「现在先让…」）。
# _ACTION_START_RE 因为是 ^ 锚定，只能判断整段开头，没法发现第二句起的动作。
_ACTION_START_RE_ANY = re.compile(
    r"(?:^|[。！!？?\n])\s*(?:现在(?:去|来|开始|就|确认|检查|运行|执行|看|查|读|写|改|跑|试|做|处理|把|要|将|我|先|再|让|换|重|继续|暂)"
    r"|接下来|下面(?!是)|然后|随后|接着|让我|我来|我先|我将|我要|我会|准备|开始"
    r"|先(?!生|后)|要(?!么|是|点|求|不)|我改用|改用|换用|重新|再试|重试|暂(?:时|且)|继续)")


# Match an action at the start of a clause, not a quotation inside an explanation.
_PENDING_ACTION = re.compile(
    r"(?:^|[。！!\n，,：:；;—]\s*)(?:好的[，,]\s*)?(?:"
    r"(?:我(?:现在|接下来)?(?:先|再|会|将|要|来|这就)|让我(?:先)?|接下来(?:我)?|现在(?:我)?|先|这一步得)"
    r"(?:把|给|检查|核对|确认|核实|查看|查|看|读|写|改|修|执行|运行|跑|测|验证|打开|调用|试|处理|找|比对"
    r"|解压|压缩|下载|上传|安装|启动|创建|生成|部署|编译|打包|复制|移动|删除|合并|提交|推送|拉取|克隆"
    r"|清理|刷新|重启|导出|导入|重试|继续)"
    r"|我继续[。！!]*$|(?:let me|i(?:'ll| will))\s+(?:check|read|inspect|run|edit|test|open|extract|download|install)\b)", re.I)


# “最后一句”是待执行动作时，句号收尾也算没干完（「…现在解压到 E 盘。」）。
# 只看最后一个分句，避免整段里出现过一次动作词就误判。
_PENDING_VERB = (
    r"(?:解压|压缩|下载|上传|安装|启动|创建|生成|部署|编译|打包|复制|移动|删除|合并|提交|推送"
    r"|拉取|克隆|清理|刷新|重启|导出|导入|重试|继续|执行|运行|跑|测|验证|打开|调用|试|处理|找|比对"
    r"|检查|核对|确认|核实|查看|查|看|读|写|改|修|把|给)")
_PENDING_LEAD = (
    r"(?:我现在|我接下来|接下来|现在|然后|随后|接着|下一步|马上|立刻|正在|我这就|我先|让我|我将|我要|我会|再)")
_PENDING_TAIL_RE = re.compile(_PENDING_LEAD + r"[^。！!？?\n]{0,26}?" + _PENDING_VERB)
_CLAUSE_DONE_RE = re.compile(r"(已完成|完成|已经|好了|成功|结束|搞定|已保存|已创建|已下载|已解压|已就绪|已生成|了$)")


def _last_clause(text: str) -> str:
    parts = [p.strip() for p in re.split(r"[。！!？?\n]", text or "") if p.strip()]
    return parts[-1] if parts else ""


def _ends_with_pending_action(text: str) -> bool:
    """最后一个分句是不是“接下来要做某事”却已经句号收尾。"""
    clause = _last_clause(text)
    if not clause:
        return False
    # 同一句里用逗号/冒号并列时，只看最后一个子句：“下载完成，现在开始解压”。
    tail = re.split(r"[，,：:；;]", clause)[-1].strip() or clause
    if _CLAUSE_DONE_RE.search(tail):
        return False
    return bool(_PENDING_TAIL_RE.search(tail))



def is_degenerate(text: str) -> bool:
    return not _DEGEN_RE.sub("", text or "")


# ---------------------------------------------------------------- 未完成判定
# 目标：任何“说了一半就没了”的纯文本回复，都不能被当成最终答复交出去。
# 之前只靠计划句正则（我先/让我/接下来…），像“我改用 X 直接修改”这种句式
# 一个都匹配不上，于是被当完成返回，客户端当场停住。
# 这里改成两个互补的信号：
#   A) 结构性信号：以冒号/逗号/顿号等结尾，或开了代码块/列表/引号却没闭合；
#   B) 语义性信号：句子在描述“接下来要做的动作”，但没有任何可交付的实质内容。

# 有这些，基本可以认为是一条“有内容的答复”，不再续跑。
_SUBSTANTIAL_RE = re.compile(r"(```|\n\s*[-*+]\s|\n\s*\d+[.、)]\s|=|：\s*\n)")
# 结尾这些符号 = 话没说完
_INCOMPLETE_TAIL = "：:，,、；;（(【[《“‘\"'"

# 模型把“自我介绍/复述身份”当成对任务的回答（实测：「我是 OpenAI 的大语言模型。」
# 出现在让它继续干活的回合里，客户端当场停住）。这类短文本没有任何交付内容。
_IDENTITY_RE = re.compile(
    r"^\s*(?:我(?:是|就是|作为)|作为)\s*(?:一个|一名)?\s*(?:AI|人工智能|大?语言模型|助手|OpenAI|DeepSeek|GPT)"
    r"|我是\s*(?:OpenAI|DeepSeek|GPT|Claude)", re.I)


# 回复里出现这些，说明已经把结果交出来了（不再当“半句”处理）。
_DELIVERED_HINT = re.compile(
    r"(已完成|已经完成|已经|完成|搞定|已修|已改|已保存|已提交|已推送|已部署|结论|总结|综上"
    r"|测试通过|全部通过|全绿|通过|结果如下|如下|见下|版本|好了|创建|写入)")

# 【永不静默停住】优先级最高的一组规则：只要命中，就一定判“没干完”，
# 不再被上面的 _DELIVERED_HINT（含“已经/完成”这类宽词）救回去。
# 背景：模型爱写「我已经加了 wire()……现在重写这几道题」——前面像完成，
# 结尾才是真正的动作，旧规则先被“已经/完成”命中、直接 return False，于是停住。
#
# A) 「现在/接下来 + 动作动词」出现：这是在说要动手，不是结果。
_ACT_NOW_RE = re.compile(
    r"(现在(?:去|来|就|开始|要|将|先|再|重|改|修|写|画|跑|测|试|生成|创建|执行|处理|把|让)"
    r"|接下来(?:我|要|会|就|去|来)?(?:重|改|修|写|画|跑|测|试|生成|创建|执行|处理|把|让|确认|检查|查看)"
    r"|下一步(?:我)?(?:要|会|就|去|来|重|改|修|写|画|跑|测|试|生成|执行|处理)"
    r"|然后(?:我)?(?:就)?(?:重|改|修|写|画|跑|测|试|生成|创建|执行|处理|把|让)"
    r"|(?:重写|重排|重做|重画|重连|重生成|重跑|重测|重算|重建)(?:这|那|一下|整个|全部)?)")

# B) 只描述了“我做了什么准备”，没有任何交付物（路径、代码块、结果数字）。
_PREP_ONLY_RE = re.compile(
    r"(我已经|我已|刚才(?:我)?已|先把|先给|已经给|已经加|已经改|加了|加好了|改好了)"
    r"[^。！!？?\n]{0,40}?(?:方法|函数|接口|参数|变量|类|模块|配置|选项|字段|逻辑|结构)")


def _has_deliverable_evidence(text: str) -> bool:
    """有没有“真实交付证据”——只有这些才配把一条回复判成最终结论。

    刻意把“我已经/完成/通过”这类嘴上说说的词排除在外：它们太容易被计划句
    顺带带上，正是旧规则被救回去、导致停住的根源。
    认可的硬证据：
      - 成功/通过 + 具体数量（5/5 通过、6 个测试全过）
      - 明确的文件路径或写入动作
      - 代码块
      - 明确的“结果/结论”标题 + 后续列表
    """
    t = text or ""
    if "```" in t:
        return True
    if re.search(r"\d+\s*/\s*\d+", t) and re.search(r"(通过|pass|成功|全绿|ok)", t, re.I):
        return True
    if re.search(r"(已保存|保存到|写入到|写到|输出到|生成到|导出到)[^。！!？?\n]{0,80}"
                 r"(?:[A-Za-z]:\\|/|\.(?:py|circ|json|md|txt|log|csv|html|js|ts))", t):
        return True
    if re.search(r"[A-Za-z]:\\[^\s。！!？?]{2,}", t):
        return True
    if re.search(r"(结果如下|结论如下|最终结果|总结如下)\s*[:：]?\s*\n", t):
        return True
    return False
# 结尾这些符号 = 正常收句
_COMPLETE_TAIL = "。！？.!?）)】]》”’\"'`"


def _has_substantial_body(text: str) -> bool:
    """这条回复里有没有“可交付的东西”（代码块、列表、表格、明确的结论/结果）。"""
    t = text or ""
    if _SUBSTANTIAL_RE.search(t):
        return True
    if re.search(r"\d[\d,\.]*\s*(?:元|件|个|次|秒|%|px|KB|MB|行)", t):
        return True
    return False


def looks_unfinished(text: str, after_tool: bool = False, last_user: str = "",
                     allow_short: bool = True) -> bool:
    """这条纯文本回复是不是“没说完/没做完”？

    比 looks_like_plan 更宽，覆盖三类之前漏掉的形态：
      1) 计划句（沿用原判定）；
      2) 以冒号/逗号等结尾的半句话；
      3) 只有过渡/动作描述、没有任何实质内容的极短回复。

    参数 allow_short：是否把“很短且没有收句标点”也算没写完。
    工具请求里应该开（模型回一句“我改用 X”基本等于没干完）；
    普通聊天必须关，否则“ok / 可以 / 是的”这类正常短答复会被强行续写。
    """
    t = (text or "").strip()
    if not t:
        return True
    # 【最高优先级】只要没调工具、又没有任何硬交付证据，
    # 一旦出现“现在+动作 / 重写 / 接下来改 / 我已经加了xx方法”这类句子，
    # 立刻判没干完 —— 必须排在所有返回 False 的规则之前，
    # 否则会被“已经/完成”这类宽词、被短结果规则先放行（就是之前一直停的原因）。
    if allow_short and not _has_deliverable_evidence(t):
        if _ACT_NOW_RE.search(t) or _PREP_ONLY_RE.search(t):
            return True
        # 句子里带着“接下来要做”的动作意图，且结尾不是正常收句（“结果是 42”这类
        # 短结论通常以句号收尾，不能被误伤）。不含硬交付证据时，一律判没干完。
        if _ACTION_ANYWHERE_RE.search(t) and not re.search(
                r"(?:结果|答案|结论|值|返回)\s*(?:是|为)\s*[^。！!？?\n]{1,40}[。！!？?]?\s*$", t):
            return True
    if looks_like_plan(t, after_tool=after_tool, last_user=last_user):
        return True
    # 结构上没说完
    if t[-1] in _INCOMPLETE_TAIL:
        return True
    # 代码块/引用没闭合
    if t.count("```") % 2 == 1:
        return True
    # 工具请求里（allow_short=True）模型却以“接下来做什么”收尾（句号也一样）：
    # 「代理可用，下载完成（434.7 MB）。现在解压到 E 盘。」——客户端看到就停了。
    if allow_short and _ends_with_pending_action(t):
        return True
    # 以数字/英文字母结尾的短结果（“78”“ok”“done”）：完整答案的常见形态
    if len(t) <= 40 and (t[-1].isdigit() or (t[-1].isascii() and t[-1].isalnum())):
        return False
    # 普通聊天：一段像样的长文 + 正常收句标点，就当真答完了。
    # 否则正文里随便出现一次“我先…/接下来…”就会被误判成没写完，
    # 实测把一篇 1200 字的 TCP 说明又续写了一整段。
    if not allow_short and len(t) >= 80 and t[-1] in _COMPLETE_TAIL:
        return False
    if looks_like_plan(t, after_tool=after_tool, last_user=last_user):
        return True
    # 很短、又没有实质内容、也没有正常收句标点：几乎必然是半句
    if allow_short and len(t) <= 120 and not _has_substantial_body(t) \
            and t[-1] not in _COMPLETE_TAIL:
        return True
    # 短句且“以动作词开头”：句号收尾也一样算没干完。
    # 这是实测漏得最多的一类 —— 「先别急着存。要自动登录，得先看清登录页…。」
    # 「现在先让测试文件那行缩进错位的代码改好。」都是完整标点结尾的计划句，
    # 但它们后面没有任何动作，客户端看到就停住了。
    # 注意用 search("^(?:…)") 而不是 _ACTION_START_RE.search ——
    # 后者是 ^ 锚定的整段开头正则，中间句首的动作词（「现在先让…」里的「先」）匹配不到。
    if allow_short and len(t) <= 160 and not _has_substantial_body(t) \
            and _ACTION_START_RE_ANY.search(t) and not _DELIVERED_HINT.search(t):
        return True
    # 自我介绍式复述（「我是 OpenAI 的大语言模型。」）：对干活回合来说等于没回答。
    if allow_short and len(t) <= 160 and not _has_substantial_body(t) \
            and _IDENTITY_RE.search(t):
        return True
    # 短句里出现“改用/重写/下一步”等动作意图，但没有任何可交付内容
    if allow_short and len(t) <= 200 and not _has_substantial_body(t) and re.search(
            r"(改用|换用|重新|改为|开始|着手|准备|接下来|下一步|马上|立刻|稍后|待会"
            r"|我先|让我|我来|我将|我要|我会|我这就|重写|重做|再看|再试)", t) \
            and not _DELIVERED_HINT.search(t):
        return True

    # 【永不静默停住】最后一道护栏。工具请求里，只要模型这一轮没有发出任何工具调用
    # （走到这里就说明 calls 为空），而它写的正文又不像一条能收尾的最终答案，
    # 就一律判为“还没干完”，自动续跑 —— 绝不把半截计划交给客户端让它当场停住。
    # 背景：实测“我已经给生成器加了 wire() 方法……现在重写这几道题，优先让相邻元件
    # 之间走导线。”这种句式，前面像“已完成”、结尾又不像动作词，前几条规则全部漏判，
    # 于是客户端停住。这里用“没调工具 + 没给出可信结论”兜底，宁可多续一轮。
    if allow_short:
        if _has_substantial_body(t):
            return False
        # 有明确“交付/收尾”信号，而且正文够短（说明它真在交代结论而非复述计划）
        if _DELIVERED_HINT.search(t) and len(t) >= 30:
            return False
        # 判断是不是“只在讲要做什么/做了什么准备”：句中出现任何动作意图
        if _ACTION_ANYWHERE_RE.search(t):
            return True
        # 极短又没有任何交付内容：几乎必然是过渡句
        if len(t) <= 120:
            return True

    return False


def looks_cut_off(text: str) -> bool:
    """只看“结构上明显断掉”的信号：冒号/逗号结尾、代码块没闭合、空文本。

    用于“续跑额度用完了，要不要在正文里加一句可见提示”这种场合：
    这里不能再用 looks_unfinished 的宽口径，否则一条正常短答复也会被标成未完成。
    """
    t = (text or "").strip()
    if not t:
        return True
    if t[-1] in _INCOMPLETE_TAIL:
        return True
    return t.count("```") % 2 == 1


# 模型偶尔会把客户端注入的「对话检查点」当成任务，原样复述一遍。
# 典型形态：以 “## Objective / ## Requirements” 开头，内容与最后一条用户消息高度重合。
_ECHO_HEADINGS = ("## Objective", "## Requirements", "## Decisions", "## Work State",
                  "## Next Move", "## 目标", "## 需求", "## 已完成")

# 以这些符号结尾，说明话没说完（实测出现过：「…先看它们目前的写法：」然后就没有了）
_MID_SENTENCE_END = "：:，,、；;（(【[-—"

# 只保留中日韩文字和字母数字，用来比较两句“计划句”是不是同一句。
# 去掉标点、空白、语气词后，模型把同一句稍微改几个字也认得出来。
_SAME_LINE_STRIP_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")


def same_gist(a: str, b: str, min_len: int = 8) -> bool:
    """两段文本去掉标点空白后是否高度重合（用于识别“反复复述同一句计划”）。"""
    ca = _SAME_LINE_STRIP_RE.sub("", a or "")
    cb = _SAME_LINE_STRIP_RE.sub("", b or "")
    if len(ca) < min_len or len(cb) < min_len:
        return False
    short, long_ = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
    if short in long_:
        return True
    # 换了几个词（“看清”/“看清楚”）时做一次符号集合相似度兜底。
    sa, sb = set(ca), set(cb)
    inter = len(sa & sb)
    union = len(sa | sb) or 1
    return inter / union >= 0.75


# --- 工具调用的“原地打转”检测 ---
# 实测：模型可以一直合法地调工具（每轮都解析成功），却永远不给结论。
# 表现是反复执行同一条命令 / 反复读同一个文件。工具名一模一样，参数只差无关紧要的空白。
STUCK_CALL_LIMIT = int(os.environ.get("STUCK_CALL_LIMIT", "3"))


def _call_signature(calls) -> str:
    """把一轮工具调用压成一个可比对的指纹（工具名 + 归一化后的参数）。"""
    parts = []
    for c in calls or []:
        try:
            fn = (c.get("function") or {})
            name = (fn.get("name") or "").strip()
            raw = fn.get("arguments")
            if isinstance(raw, str):
                try:
                    args = json.loads(raw)
                except Exception:
                    args = raw
            else:
                args = raw
            if isinstance(args, dict):
                norm = json.dumps(args, ensure_ascii=False, sort_keys=True)
            else:
                norm = str(args or "")
            norm = " ".join(norm.split())
            parts.append(name + "|" + norm)
        except Exception:
            continue
    return " ; ".join(sorted(parts))


def _history_stuck_streak(messages: list) -> int:
    """从请求历史里数一数：最近是不是一直重复同一个工具调用。

    代理一次 HTTP 请求只跑一轮，看不到“跨请求”的重复；但客户端每轮都会把
    完整历史发过来，所以在这里回溯即可。返回连续相同的轮数。
    只看紧挨着的 assistant 工具调用，遇到真正的新用户要求就断开。
    """
    sigs = []
    for m in reversed(messages or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "tool":
            continue
        if role == "assistant":
            calls = m.get("tool_calls") or []
            if calls:
                sigs.append(_call_signature(calls))
                continue
            # 助手给了正文说明这一轮结束了，打断统计
            break
        if role == "user":
            # 用户新指令才打断；工具结果是以 role=tool 回来的，已在上面跳过
            break
    if not sigs:
        return 0
    first = sigs[0]
    n = 0
    for s in sigs:
        if s == first:
            n += 1
        else:
            break
    return n


def ends_mid_sentence(text: str) -> bool:
    t = (text or "").rstrip()
    if not t or "```" in t:
        return False
    return t[-1] in _MID_SENTENCE_END


def looks_like_echo(reply: str, last_user: str) -> bool:
    """回复是不是在复述用户消息里的检查点摘要（而不是真的在干活）。"""
    r = (reply or "").strip()
    u = (last_user or "").strip()
    if not r or not u or len(u) < 120:
        return False
    # 强信号：回复开头就是检查点的小标题，而用户消息里也有同样的小标题。
    # 这条不看回复长度——模型可能只复述了摘要的前半段。
    r_head = r[:400]
    common = [h for h in _ECHO_HEADINGS if h in r_head and h in u]
    if common:
        return True
    if len(r) < 180:
        return False
    hits = 0
    for line in r.splitlines():
        s = line.strip()
        if len(s) >= 10 and s in u:
            hits += 1
            if hits >= 3:
                return True
    return False


def looks_like_plan(text: str, after_tool: bool = False, last_user: str = "") -> bool:
    """判断这条纯文本回复是不是“没干完却停住了”，需要自动补一句「继续」。

    参数 after_tool：本次请求的最后一条消息是否是工具执行结果。
    工具刚跑完、模型却只回了短文字——这几乎必然是它想说“我接着做”而没说完整。
    参数 last_user：最后一条用户消息，用来识别“原样复述检查点摘要”。
    """
    t = (text or "").strip()
    if not t:
        return False
    if "```" in t:                     # 带代码块的是实质答复
        return False
    if looks_like_echo(t, last_user):
        return True                    # 在复述检查点，不是真答复
    if t.endswith(("？", "?")):        # 反问/征求确认是正常收尾
        return False
    # “失败”“然后”“再试”也常见于完整解释；它们本身不是助手要行动的证据。
    if is_degenerate(t):
        return True                    # 只有「.」「…」之类，续跑
    if ends_mid_sentence(t):
        return True                    # 话说到一半（以「：」「，」结尾）
    if after_tool and re.fullmatch(r"(?:嗯[，, ]*)?(?:好的|知道了|明白了|收到|我继续)[。！!]*", t):
        return True
    # Require a concrete pending action, not just a transition word, a file name,
    # or a short factual result. Explanations routinely contain all three.
    if after_tool and re.search(r"(?:不对|不一致|不匹配)[^。！？]*[。；，].{0,100}建议先(?:核实|检查|验证)[^。！？]*$", t):
        return True  # 工具报告了具体不一致，还有待核查的步骤
    return bool(_PENDING_ACTION.search(t))


# 出现这些词，说明句子在描述已经发生/客观存在的事实，而不是“还差一步”
_DONE_FACT_HINTS = (
    "已", "刚才", "前面", "上面", "第一行", "开头是", "包含", "就是",
    "可以", "没问题", "正常", "正确", "很好",
)


# “提到了文件/函数，却没说做完”的模糊句（长短都算，配合长度门槛用）
_VAGUE_FILE_HINTS = (
    "文件", "代码", "函数", "这个值", "参数", "脚本", "模块", "配置",
    "file", "function", "script",
)

# 真正“停住”的形态：模型把下一步动作写进了**正文**，而客户端永远不会执行正文。
# 这不是措辞问题，而是输出通道用错了——必须让模型改用 <tool_call> 重新输出。
_LEAKED_CALL_RE = re.compile(
    r"(^|\n)\s*(?:>\s*)?(?:\$\s+)?"
    r"(shell|bash|powershell|pwsh|cmd|python|node|git|npm|pip|cd|ls|dir|cat|type)"
    r"\s*[\(（]?\s*[\"'`{]?"
)


def looks_like_leaked_call(text: str, allowed) -> bool:
    """模型是不是把“要执行的命令/要调的工具”当成普通正文吐了出来？

    实测最坑的一种：它输出一段说明，然后跟一行
        shell("command": "...")
    或者
        > shell --command "..."
    客户端只看到文本，任务立刻停下；用户感觉就是“话没说完就断了”。
    这里只认“行首像是命令/工具名”的强信号，避免误伤正文里的普通提及。

    参数 allowed：本次请求允许的工具名集合；文本里出现这些名字的行首时更可信。
    """
    t = text or ""
    if not t.strip():
        return False
    for m in _LEAKED_CALL_RE.finditer(t):
        word = m.group(2).lower()
        if allowed and word in {str(a).lower() for a in allowed}:
            return True
        # 不是工具名但明显是可执行命令的行首（shell/python/git…）也算
        if word in ("shell", "bash", "powershell", "pwsh", "cmd",
                    "python", "node", "git", "npm", "pip"):
            return True
    return False


# 上游偶尔在正常 JSON 后面挂一串 DSML 残渣，例如：
#   </tool_call>\n</｜DSML｜_call>\n</｜DSML｜_function_calls>
# 它既不是正文也不是合法 XML，原样返回会污染客户端上下文。
_DSML_LITTER_RE = re.compile(
    r"</?\s*[｜|]?\s*DSML\s*[｜|]?[\w\-]*\s*>", re.I)


def _heal_dsml_litter(text: str) -> str:
    """去掉结尾的 DSML 残渣；顺手修好被半角化/乱码的 <tool_call> 标签。"""
    if not text:
        return text
    if "DSML" in text:
        text = _DSML_LITTER_RE.sub("", text)
    # 上游偶尔把闭合标签写成 </｜DSML｜_call> 或 </ │DSML│ call>，统一成 </tool_call>
    text = re.sub(r"</\s*[｜|│]?\s*DSML\s*[｜|│]?\s*_?\s*call\s*>", "</tool_call>", text, flags=re.I)
    return text.strip()


def looks_truncated_call(text: str) -> bool:
    """回复里开了 <tool_call> 却没有闭合、JSON 也接不上 —— 典型的“输出到一半被切断”。

    .22 之前这种会被当成“普通文本”直接返回，用户看到的就是“命令写到一半就没了”。
    现在识别出来，宁可重试也不要交出去。
    """
    t = text or ""
    if "<tool_call" not in t:
        return False
    tail = t[t.rfind("<tool_call"):]
    if "</tool_call>" in tail:
        return False
    # 没闭合：看剩下的部分是不是“还在写参数”
    body = tail.split(">", 1)[-1] if ">" in tail else tail
    if not body.strip():
        return True
    if body.count("{") > body.count("}"):
        return True
    if body.lstrip().startswith("{"):
        return True
    return False


def _bump_max_tokens(body: dict) -> int:
    """输出预算被 max_tokens 卡住时，重试需要更大的预算。"""
    mt = body.get("max_tokens") or body.get("max_completion_tokens") or DEFAULT_MAX_TOKEN
    try:
        return min(max(int(mt), 16384) * 2, 65536)
    except Exception:
        return 32768


# 只吐了一个开标签、后面什么都没有：`<tool_call>` / `\n<tool_call>` 之类。
# 这种输出既没有正文也没有调用，客户端会把它当成空答复，界面直接停住。
_BARE_CALL_RE = re.compile(r"^\s*(?:</?tool_call\s*>|<\|?tool_call\|?>)\s*$", re.I)


def _is_bare_call_open(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if _BARE_CALL_RE.match(t):
        return True
    # 以开标签收尾（还没写 name/arguments）：同样是写一半
    if t.endswith(">") and t.rfind("<tool_call") >= 0:
        tail = t[t.rfind("<tool_call"):]
        return len(tail) <= 40
    return False


CONTINUE_PROMPT = (
    "（系统自动续跑）你上一条回复只是在说明接下来要做什么，但并没有调用任何工具，"
    "对话会因此停在这里。现在请直接继续：\n"
    "1) 如果要继续操作，立即按 <tool_call>{\"name\": \"工具名\", \"arguments\": {...}}</tool_call> "
    "格式调用工具，一次可以调用多个；\n"
    "2) 如果你确实已经完成任务，请给出完整最终结论。\n"
    "不要只重复计划，也不要返回空内容。"
)


# 普通聊天（没有工具）用的续跑提示。和工具版不同：这里不需要再调工具，
# 只需要把没说完的话接着说完，所以明确禁止重复已经发出去的内容。
PLAIN_CONTINUE_PROMPT = (
    "（系统自动续跑）你上一条回复看起来没有写完，只说了半句或只给了一个过渡句，"
    "客户端会以为你已经答完，对话就停在这里。\n"
    "请直接接着把剩下的内容写完，形成一条完整答复：\n"
    "1) 不要重复已经发出去的部分；\n"
    "2) 不要只说“好的/继续/我来”这类空话；\n"
    "3) 如果确实已经答完，就补一句明确的结论收尾。"
)


def _balanced_json_span(s: str):
    """从 s 开头（必须是 {）开始，按括号配对切出第一个完整 JSON 片段。

    只在字符串外计数，跳过 \" 转义，避免把 arguments 里的花括号算进去。
    如果 JSON 本身被截断（实测 {"name": "shell", "arguments"），切不出来，
    返回 None，让调用方退回 raw_decode。
    """
    if not s or s[0] != "{":
        return None
    depth = 0
    in_str = False
    esc = False
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return s[:i + 1]
    return None


def _scan_json_str_end(s: str, start: int):
    """从 s[start]（必须是引号）开始，按“已正确转义”的假设扫到配对的引号。

    返回闭合引号的下标；扫不到返回 -1。仅用于向后探查，不修改文本。
    """
    n = len(s)
    i = start + 1
    while i < n:
        ch = s[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return i
        i += 1
    return -1


def _rest_looks_like_json_continuation(s: str, k: int, in_array: bool) -> bool:
    """从 k 开始，判断剩余文本能否作为“值之后”的合法 JSON 续写。

    只关心局部：跳过空白后，
      - 遇到 } 或 ]：合法（值结束）；
      - 遇到 ,：值结束，再看逗号后面（对象里应跟键名字符串，数组里应跟值）；
      - 其它字符：非法（说明当前引号是内容里的，不是值结束）。
    """
    n = len(s)
    while k < n and s[k] in " \t\r\n":
        k += 1
    if k >= n:
        return True          # 截断容错
    ch = s[k]
    if ch in "}]":
        return True
    if ch != ",":
        return False
    k += 1
    while k < n and s[k] in " \t\r\n":
        k += 1
    if k >= n:
        return True
    nxt = s[k]
    if in_array:
        # 数组下一个元素：字符串、数字、对象、数组、true/false/null 之一
        return nxt in '"{-0123456789tfn'
    # 对象下一个键：必须是字符串，且该字符串后跟冒号。
    # 但内容里塞代码时也会出现 `, "n": 2}` 这种“键名 + 冒号”，
    # 若只看形态会把代码误当成结构。这里再要求：这个假想键名闭合后，
    # 冒号后面的“值”必须一直走到同层闭合括号，中间不能提前出现
    # 同层 } —— 代码里的 `{"k": "v"}` 往往在更近处就有 }。
    if nxt != '"':
        return False
    end = _scan_json_str_end(s, k)
    if end < 0:
        return False
    m = end + 1
    while m < n and s[m] in " \t\r\n":
        m += 1
    if m >= n or s[m] != ":":
        return False
    # 检查冒号后的值：如果是引号串，且该串闭合后紧跟 , 或 }/
    # 那么这更像代码里的字典字面量；只有紧跟 } 才当成结构结束。
    v = m + 1
    while v < n and s[v] in " \t\r\n":
        v += 1
    if v < n and s[v] == '"':
        vend = _scan_json_str_end(s, v)
        if vend >= 0:
            w = vend + 1
            while w < n and s[w] in " \t\r\n":
                w += 1
            if w < n and s[w] == ",":
                # 键值对后面还有逗号：在代码字典里很常见，不像末尾
                return False
            # 值后面紧跟同层 }，但 } 后面若还有引号（代码收尾的 "}} 或换行）
            # 这说明前面的 { 和这里的 } 是代码字典，不是外层结构。
            if w < n and s[w] in "}]":
                x = w + 1
                while x < n and s[x] in " \t\r\n":
                    x += 1
                if x < n and s[x] == '"':
                    return False
    return True


def _value_looks_like_key_name(s: str, quote_idx: int) -> bool:
    """这个引号里的内容像不像一个 JSON 键名（标识符风格）。

    值里塞的代码引号串通常含空格、等号、括号、路径、URL、斜杠等；
    而键名几乎都是 path/content/command 这种纯标识符。歧义时用它
    做最终的倾向判断：像键名 → 更可能是结构里的键；不像 → 更像内容。
    """
    end = _scan_json_str_end(s, quote_idx)
    if end < 0:
        return False
    inner = s[quote_idx + 1:end]
    if not inner or len(inner) > 40:
        return False
    return all(c.isalnum() or c in "_-" for c in inner)


def _value_can_end_here(s: str, quote_idx: int, stack) -> bool:
    """判断 s[quote_idx] 处的引号是否真的结束了一个“字符串值”。

    难点：字符串内容里也有引号、逗号、冒号、括号（模型把代码直接塞进
    content）。所以不能只看后一个字符，要看“闭合这个引号之后，剩余文本
    是否还能构成合法 JSON 结构”。

    判据（局部）：
      1) 引号后紧跟非分隔普通字符（字母/数字/括号等）→ 内容引号，否；
      2) 跳过空白后是 } / ] → 值结束，是；
      3) 是逗号 → 看逗号之后的续写是否合法：
         - 对象层：后面必须是「字符串 + 冒号」（下一个键名）；
         - 数组层：后面必须是下一个值的起始字符。
      4) 是冒号且当前在对象内 → 其实是键名，否。
    """
    n = len(s)
    j = quote_idx + 1
    # 1) 紧跟普通字符：几乎一定是内容里的引号（如 open("a") 的右引号）。
    if j < n and s[j] not in " \t\r\n,}]:":
        return False
    while j < n and s[j] in " \t\r\n":
        j += 1
    if j >= n:
        return True
    nxt = s[j]
    # 2) 后面是冒号：在对象里这是键名，不是值结束。
    if nxt == ":":
        if stack and stack[-1] == "obj":
            return False
        return True
    # 3) 后面是闭合括号：内容里的 "b"]\n、2}\n 会被误当成值结束。
    #    判据：括号后跳过空白若还有引号，且该引号串闭合后紧跟
    #    }/] 或 “, 再闭合括号”，说明这是代码收尾，不是结构。
    if nxt in "}]":
        # 先把连续的闭合括号一起吞掉：代码内容常以 }] 或 }} 收尾，
        # 例如 rows = [{"k": "v"}, {"k": "w"}]\n"}}  这里引号后是 }]
        k = j
        while k < n and s[k] in "}]":
            k += 1
        while k < n and s[k] in " \t\r\n":
            k += 1
        if k >= n:
            return True
        # 括号后若出现 `,` 且其后是 `{` / `[`，说明括号只是代码内容里的
        # 中间结构（如 {"k": "v"}, {"k": "w"}），不是外层 JSON 的闭合，
        # 当前引号因此也不是“值的结束”，返回 False。
        if s[k] == ",":
            t = k + 1
            while t < n and s[t] in " \t\r\n":
                t += 1
            if t < n and s[t] in "{[":
                return False
        # 括号后出现引号：代码内容收尾（items = ["a", "b"]\n"}} 之类），
        # 返回 False，表明括号属于内容、当前引号不是值结束。
        if s[k] == '"':
            return False
        return True
    # 4) 后面是逗号：对象层必须是「键名 + 冒号」且该键值对后面不像代码；
    #    数组层看下一个元素是否像值。
    if nxt == ",":
        in_array = bool(stack) and stack[-1] == "arr"
        if not _rest_looks_like_json_continuation(s, j, in_array):
            return False
        # 续写看起来合法，但还要排除“在代码字典内部”的情况：
        # 若当前已经在一个值里，后面又出现 “键名: 引号值}” 这种紧贴代码
        # 收尾的形态，说明这个逗号属于代码内容，不是 JSON 分隔。
        if not in_array:
            k = j + 1
            while k < n and s[k] in " \t\r\n":
                k += 1
            end = _scan_json_str_end(s, k) if k < n and s[k] == '"' else -1
            if end >= 0:
                m = end + 1
                while m < n and s[m] in " \t\r\n":
                    m += 1
                if m < n and s[m] == ":":
                    v = m + 1
                    while v < n and s[v] in " \t\r\n":
                        v += 1
                    if v < n and s[v] in '0123456789-\"':
                        # 跳过这个值，看是否紧跟 } 且其后是引号（代码收尾）
                        if s[v] == '"':
                            ve = _scan_json_str_end(s, v)
                        else:
                            ve = v
                            while ve < n and s[ve] not in ",}]":
                                ve += 1
                        if ve >= 0:
                            x = ve + 1 if s[v] == '"' else ve
                            while x < n and s[x] in " \t\r\n":
                                x += 1
                            if x < n and s[x] in "}]":
                                y = x + 1
                                while y < n and s[y] in " \t\r\n":
                                    y += 1
                                if y < n and s[y] == '"':
                                    return False
        return True
    return False


def _repair_unescaped_json(raw: str):
    """修复“字符串值里出现未转义双引号”的 JSON（模型写代码时的常见病）。

    实测坏样本：
      {"name": "write","arguments":{"content":"open("proxy.py") ..."}}
    值内部的裸引号会让 raw_decode / 括号配对全部错位。

    做法：逐字符扫描，维护一个“容器栈 + 当前位置是否期待键名”的显式状态：
      - 键名字符串：进去后遇到下一个引号直接闭合（键名几乎不含裸引号）；
      - 值字符串：遇到引号时看后面第一个非空白字符，只有是 , } ] 或 :
        （对象内键值对分隔）才认为字符串结束，否则转义成 \"；
      - 值可以是字符串/数字/对象/数组；进入对象后期待键名，进入数组后
        期待的是值而不是键名。
    只做最小改动；修不好返回 None，让调用方继续走原有兜底。
    """
    if not raw or not raw.lstrip().startswith("{"):
        return None
    s = raw.strip()
    out = []
    i, n = 0, len(s)
    # 栈元素："obj"（对象，下一个字符串是键名）或 "arr"（数组，下一个字符串是值）
    stack = []
    # 当前位置是否期待键名（对象内且刚 { 或 , 之后）
    want_key = False
    in_str = False
    str_is_key = False
    changed = False
    while i < n:
        ch = s[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(s[i + 1])
                i += 2
                continue
            if ch == '"':
                if str_is_key:
                    # 键名：直接闭合，并在闭合后进入“期待冒号”的状态
                    out.append(ch)
                    in_str = False
                    want_key = False
                    i += 1
                    continue
                # 值字符串：判断这个引号是不是真的结束了字符串。
                # 绝不能只看下一个非空白字符 —— 代码里的英文逗号
                # （如 read(), args="a", ...）后面常跟空格或字母，
                # 若按“后面是 , 就闭合”会中途误收，导致后面整段字符被
                # 当成 JSON 结构解析，最终 in_str 残留、整段修复作废。
                # 正解：按当前容器深度，向后扫描到下一个结构分隔符，
                # 看这一段其余部分能否构成合法的“值 + (逗号|闭合括号)”。
                if _value_can_end_here(s, i, stack):
                    out.append(ch)
                    in_str = False
                else:
                    out.append('\\"')
                    changed = True
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        # 不在字符串里
        out.append(ch)
        if ch == '"':
            in_str = True
            # 只有“对象内且期待键名”时，这个字符串才是键名
            str_is_key = bool(stack) and stack[-1] == "obj" and want_key
            if str_is_key:
                want_key = False
            i += 1
            continue
        if ch == "{":
            stack.append("obj")
            want_key = True
        elif ch == "[":
            stack.append("arr")
            want_key = False
        elif ch in "}]":
            if stack:
                stack.pop()
            want_key = False
        elif ch == ",":
            want_key = bool(stack) and stack[-1] == "obj"
        elif ch == ":":
            want_key = False
        i += 1
    if in_str:
        return None
    if not changed:
        return None
    return "".join(out)


def _json_after(text: str, start: int):
    """从 start 之后找第一个 {，取出后面那个 JSON 对象及其结束位置。

    多级兜底，越往后越宽松：
      1) 原始片段 / 修好 Windows 单反斜杠的片段
      2) 括号配对切出的完整片段（应对后面还跟着别的标签或说明文字）
    """
    i = text.find("{", start)
    if i < 0:
        return None, start
    tail = text[i:]
    dec = json.JSONDecoder(strict=False)
    cands = [tail, _fix_json_backslashes(tail)]
    span = _balanced_json_span(tail)
    if span:
        cands += [span, _fix_json_backslashes(span)]
    for cand in cands:
        try:
            obj, end = dec.raw_decode(cand)
            if isinstance(obj, dict):
                return obj, (i + end if cand is tail else i + len(cand))
        except Exception:
            continue
    # 最后一招：字符串值里的引号没转义（实测模型写代码时极易犯）。
    #   {"name":"write","arguments":{"content":"... open("proxy.py") ..."}}
    # 上面的 raw_decode 一定失败，整段就被当正文交给客户端 —— 任务当场停住。
    repaired = _repair_unescaped_json(span or tail)
    if repaired:
        # 修复引号之后，路径里的单反斜杠（E:\a\b.py）依然是非法转义，
        # 必须再走一次反斜杠修复，否则 raw_decode 还是失败。
        for cand in (repaired, _fix_json_backslashes(repaired)):
            try:
                obj, end = dec.raw_decode(cand)
                if isinstance(obj, dict):
                    dbg("TOOLS-REPAIR-JSON", f"len={len(cand)}")
                    return obj, (i + len(span) if span else i + end)
            except Exception:
                continue
    return None, start


def _infer_tool(obj, allowed):
    """模型偶尔只吐参数、不写工具名（实测：<tool_call>{"command": "Get-Location"}</tool_call>）。

    如果这些参数名唯一对应一个允许的工具，就补上工具名，直接执行，
    不必再浪费一轮格式纠错（那一轮还可能正好碰上空流）。
    """
    if not isinstance(allowed, dict) or not isinstance(obj, dict) or not obj:
        return None
    keys = set(obj.keys())
    # 明显不是“裸参数”的对象（已经带名字/参数外壳）不要猜
    if keys & {"name", "arguments", "function", "parameters", "tool", "tool_name"}:
        return None
    hits = [n for n, params in allowed.items() if params and keys <= params]
    return hits[0] if len(hits) == 1 else None


def _norm_call(obj, allowed=None, infer=False):
    """把各种形状统一成 {name, arguments}"""
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or (obj.get("function") or {}).get("name")
    bare = False
    if not name and infer:
        name = _infer_tool(obj, allowed)
        bare = bool(name)
    if not name:
        return None
    if bare:
        # 整个对象就是参数本身（模型没写 name/arguments 外壳）
        args = dict(obj)
    else:
        args = obj.get("arguments", obj.get("parameters", {}))
    if isinstance(args, str):
        try:
            args = _json_lenient(args)
        except Exception:
            pass
    if not isinstance(args, dict):
        args = {}
    if allowed is not None and name not in allowed:
        return None
    return {"name": name, "arguments": args}


DSML_PARAM_RE = re.compile(r"<parameter\s+name=\"([^\"]+)\"([^>]*)>(.*?)</parameter>", re.S)


def parse_dsml_calls(text: str, allowed=None):
    """解析模型偶尔吐出的 DSML 风格调用（不是我们要求的 JSON）：

        <tool_call>{"name": "read">
        <parameter name="path">E:\\a\\b.py</parameter>
        <parameter name="offset" string="false">1</parameter>
        </invoke>

    这种格式之前会被判为“解析失败”，白白多打一次上游；而重试的那次又可能
    返回空流。直接认出来可以少一次往返，也少一次踩空的机会。
    """
    if "<tool_call>" not in text or "<parameter" not in text:
        return []
    out = []
    for part in text.split("<tool_call>")[1:]:
        m = re.search(r"\"name\"\s*:\s*\"([^\"]+)\"", part)
        if not m:
            continue
        name = m.group(1)
        if allowed is not None and name not in allowed:
            continue
        end = len(part)
        for tag in ("</invoke>", "</calls>", "</tool_call>"):
            i = part.find(tag, m.end())
            if 0 <= i < end:
                end = i
        seg = part[m.end():end]
        args = {}
        for pm in DSML_PARAM_RE.finditer(seg):
            pname, attrs, val = pm.group(1), pm.group(2), pm.group(3)
            val = THINK_TAG_RE.sub("", val).strip()
            if 'string="false"' in attrs or "string='false'" in attrs:
                try:
                    val = json.loads(val)
                except Exception:
                    pass
            args[pname] = val
        out.append({"name": name, "arguments": args})
    return out


# 属性式的两种形态（实测都出现过）：
#   <tool_call name="shell">{"command": "ls"}</tool_call>
#   <tool_call name="shell" command="Get-Location"></tool_call>
# 必须定义在函数之前：否则模块导入时函数体内引用不到（AttributeError）。
ATTR_CALL_RE = re.compile(
    r'<tool_call\s+name\s*=\s*"([^"]+)"([^>]*)>(.*?)(?:</tool_call>|$)', re.S)
ATTR_PAIR_RE = re.compile(r'([A-Za-z_][\w\-]*)\s*=\s*(?:"([^"]*)"|(\'[^\']*\')|([^\s>/]+))')
_ATTR_SKIP = {"name", "arguments", "parameters", "tool", "tool_name", "function"}
VAL_IS_INT_RE = re.compile(r"-?\d{1,18}")


def _parse_attr_calls(text: str, allowed=None):
    """<tool_call name="shell">{"command": "..."}</tool_call>

    实测频率不低。参数部分常常只写 values、或把 JSON 挤在一行里；
    这里只要能取出一个对象就当参数，别的形态一律放弃（交给上层纠错）。
    """
    out = []
    for m in ATTR_CALL_RE.finditer(text or ""):
        name = m.group(1)
        if allowed is not None and name not in allowed:
            continue
        seg = m.group(3) or ""
        obj, _ = _json_after(seg, 0)
        if obj is None:
            # 退化写法：<tool_call name="shell" command="...">
            # 属性只从「标签头」里找（m.group(2)），不能扫全文，
            # 否则标签体里的 JSON/命令文本会被误当成属性拆碎。
            obj = {}
            for am in ATTR_PAIR_RE.finditer(m.group(2) or ""):
                k = am.group(1)
                if k in _ATTR_SKIP:
                    continue
                val = am.group(2)            # 双引号
                if val is None and am.group(3) is not None:
                    val = am.group(3)[1:-1]  # 单引号：去掉引号
                if val is None:
                    val = am.group(4) or ""  # 裸值
                val = html.unescape(val)
                if VAL_IS_INT_RE.fullmatch(val):
                    val = int(val)
                obj[k] = val
            if not obj:
                continue
        out.append({"name": name, "arguments": obj})
    return out


def parse_tool_calls(text: str, allowed=None):
    """从模型输出里抠出工具调用，支持三种写法：
    1) <tool_call>{...}</tool_call>（提示词要求的）
    2) 模仿历史的伪调用：write({...}) / [调用工具] shell({...})
    3) 整段就是一个 {"name":...,"arguments":...}
    只接受 allowed 里的工具名，避免把普通代码片段误认成调用。"""
    if not text:
        return []

    # 1) 标准标签（可能多次）
    if "<tool_call" in text:
        calls = []
        for m in re.finditer(r"<tool_call\s*>", text):
            obj, _ = _json_after(text, m.end())
            call = _norm_call(obj, allowed, infer=True)
            if call:
                calls.append(call)
        if calls:
            return calls
        dsml = parse_dsml_calls(text, allowed)
        if dsml:
            dbg("TOOLS-DSML", f"解析出 {len(dsml)} 个")
            return dsml
        # 属性式写法：<tool_call name="shell">{"command": ...}</tool_call>
        # 注意它的标签是 `<tool_call ` 带空格，上面的 `<tool_call\s*>` 匹配不到，
        # 所以这一支必须独立判断，不能挂在 if "<tool_call>" 里面。
        attr = _parse_attr_calls(text, allowed)
        if attr:
            dbg("TOOLS-ATTR", f"解析出 {len(attr)} 个")
            return attr
        dbg("TOOLS-PARSE-ERR", f"标签内 JSON 无法解析 | {text[:300]!r}")

    # 2) 伪调用 name({...})
    cand = []
    if allowed:
        for name in allowed:
            for m in re.finditer(r"(?<![\w\-])" + re.escape(name) + r"\s*\(", text):
                obj, _ = _json_after(text, m.end())
                if isinstance(obj, dict):
                    cand.append((m.start(), {"name": name, "arguments": obj}))
    if cand:
        cand.sort(key=lambda x: x[0])
        dbg("TOOLS-PSEUDO", f"按伪调用解析出 {len(cand)} 个")
        return [c for _, c in cand]

    # 2.5) JSON 字符串里被转义成 \"name\": \"shell\" 的调用。
    # 线上真出现过整整一次的完整回复都被塞进一个 JSON 字符串里
    # （模型把下一轮的 tool_call 当成文本内容写了出来）：
    #   "<tool_call>{\"name\": \"shell\", \"arguments\": {...}}</tool_call>\n..."
    # 正则和伪调用都看不到它，客户端只会把这段字符串当答复显示出来。
    if "\\\"name\\\"" in text or "\\\\\"name\\\\\"" in text:
        try:
            unescaped = json.loads('"' + text.replace('"', '\\"').replace("\\\\\"", '\\"') + '"')
        except Exception:
            unescaped = text.replace('\\"', '"')
        if unescaped != text:
            inner = parse_tool_calls(unescaped, allowed)
            if inner:
                dbg("TOOLS-ESCAPED", f"解析出 {len(inner)} 个（内容是一段被转义的调用）")
                return inner

    # 2.7) 裸 JSON 调用混在正文里（前面带一句“我来读一下：”之类）。
    # 实测客户端会把这段 JSON 原样显示成回复，任务当场停住。
    # 只认同时含 name 与 arguments 的对象，且工具名必须在 allowed 里。
    if "{" in text and "\"name\"" in text and "\"arguments\"" in text:
        bare = []
        for m in re.finditer(r"\{", text):
            obj, _ = _json_after(text, m.start())
            call = _norm_call(obj, allowed)
            if call and call not in bare:
                bare.append(call)
        if bare:
            dbg("TOOLS-BARE-JSON", f"从正文里解析出 {len(bare)} 个调用")
            return bare

    # 3) 整段就是一个 JSON 对象
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("```"):
        obj = None
        try:
            obj = _json_lenient(stripped.strip("`").replace("json\n", "", 1))
        except Exception:
            obj, _ = _json_after(stripped, 0)
        call = _norm_call(obj, allowed, infer=True)
        if call:
            return [call]

    return []


def parse_tool_call(text: str, allowed=None):
    """兼容旧调用：返回第一个"""
    calls = parse_tool_calls(text, allowed)
    return calls[0] if calls else None


# ---------------------------------------------------------------- 路由
@app.post("/admin/shutdown")
async def admin_shutdown(request: Request):
    """优雅退出：正在处理的请求会先跑完，客户端不会收到 ECONNRESET。

    只允许本机或带 Key 的调用；重启脚本用它代替 taskkill /F。"""
    if not auth_ok(request):
        return unauthorized()
    srv = getattr(app.state, "server", None)
    if srv is None:
        return JSONResponse({"error": {"message": "当前实例没有注册 server，无法优雅退出"}},
                            status_code=503)
    srv.should_exit = True
    dbg("SHUTDOWN", "收到优雅退出请求")

    async def _force_exit():
        # uvicorn 在还有长连接（客户端 SSE 一直挂着）时会把优雅退出无限期拖住，
        # 进程就变成“不再监听、但还活着”的僵尸，还会和重启后的新实例
        # 抢着写同一份日志/state 文件。留 15 秒收尾时间，到点强制结束。
        await asyncio.sleep(15)
        dbg("SHUTDOWN-FORCE", "优雅退出超时，强制结束进程")
        os._exit(0)

    try:
        asyncio.get_running_loop().create_task(_force_exit())
    except RuntimeError:
        pass
    return {"ok": True, "inFlight": STATS["upstreamActive"]}


@app.post("/admin/reset")
async def admin_reset(request: Request):
    """重建上游连接池（不重启进程、不断开客户端）。

    现场故障：连接泄漏把池子占满，所有会话都卡住，但 /health 仍是 up，
    托盘也不会重启。有入口之后托盘/脚本可以直接治好，不用杀掉进程。
    """
    if not auth_ok(request):
        return unauthorized()
    before = pool_stats()
    await reset_client("admin 手动重建")
    invalidate_upstream_pin()
    return {"ok": True, "before": before, "after": pool_stats(),
            "clientResets": STATS.get("clientResets", 0)}


@app.get("/health")
async def health(request: Request):
    # /health 里有账号名、到期时间、托盘状态，不能对局域网裸奔
    if not auth_ok(request):
        return unauthorized()
    reap_stuck_slots()
    st = token_state()
    try:
        mtime = os.path.getmtime(TOKEN_FILE)
        last_refresh = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
    except Exception:
        last_refresh = None
    out = {
        "proxy": "up",
        "version": VERSION,
        "pid": os.getpid(),
        "uptimeSec": int(time.time() - START_TS),
        "authRequired": bool(current_key()),
        "token": st,
        "tokenFileMtime": last_refresh,
        "lastError": LAST_ERROR[0][:300] or None,
        "stats": STATS,
        "pool": pool_stats(),
        "models": list(MODELS),
    }
    try:
        with open(TRAY_STATUS, encoding="utf-8") as f:
            out["tray"] = json.load(f)
    except Exception:
        pass
    # SSO cookie 到期时间：提前很久就能看到“大概什么时候必须重登”
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            ck = json.load(f).get("cookies", [])
        now = time.time()
        exps = [c.get("expires") for c in ck
                if isinstance(c.get("expires"), (int, float)) and c.get("expires") > 0]
        out["ssoCookies"] = {
            "count": len(ck),
            "earliestExpiresInHours": round((min(exps) - now) / 3600, 2) if exps else None,
        }
    except Exception:
        pass
    if st.get("expired"):
        out["hint"] = "凭证已过期：重新登录后把新 token 写入 token.txt 即可，无需重启"
    elif st.get("expiresInHours") is not None and st["expiresInHours"] < 0.5:
        out["hint"] = "凭证将在 30 分钟内过期，建议先更新 token.txt"
    return out


@app.get("/v1/models")
async def models(request: Request):
    if not auth_ok(request):
        return unauthorized()
    return {
        "object": "list",
        "data": [{"id": k, "object": "model", "owned_by": "shanghaitech"} for k in MODELS],
    }


@app.post("/v1/chat/completions")
async def chat(request: Request):
    """入口包装：登记本次请求新建的学校会话 ID，响应发完后自动删除。"""
    ids = []
    # 注意：这里**不能**在返回前 reset。流式响应的生成器/工具任务在本函数返回后
    # 才真正跑，续跑时还会新建会话；它们继承同一个 Context，往 ids 里追加即可。
    # 每个 HTTP 请求本身就是独立 context，不会串到别的请求。
    _REQ_GIDS.set(ids)
    resp = await _chat_impl(request)
    # 工具模式非流式分支返回的是普通 dict（不是 Response），不能直接设 background。
    if isinstance(resp, dict):
        resp = JSONResponse(resp)
    if ids and AUTO_DELETE_HISTORY:
        # StreamingResponse 的 background 会在整个流发完之后才执行，
        # 正好保证删除时上游已经不再写这个会话。
        resp.background = BackgroundTask(delete_chat_groups, ids)
    return resp


async def _chat_impl(request: Request):
    if not auth_ok(request):
        return unauthorized()
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"message":
            "请求体不是合法 JSON，代理无法解析。请检查客户端发送的内容。"}}, status_code=400)
    STATS["requests"] += 1
    reap_stuck_slots()   # 顺手清掉可能被卡死的历史名额，保证不会被永久占满
    # 请求体从这里开始逐步归一化。日志里那 10 次 `object of type 'int' has no len()`
    # 全都死在下面两行：客户端把 messages 传成数字、或最后一条不是对象。
    # 归一只做一次，后面所有分支（含日志）都拿到干净结构，不需要各自防御。
    body = body if isinstance(body, dict) else {}
    _raw_msgs = body.get("messages")
    if not isinstance(_raw_msgs, (list, tuple)):
        _raw_msgs = []
    _msgs = [m for m in _raw_msgs if isinstance(m, dict)]
    body["messages"] = _msgs
    _raw_tools = body.get("tools")
    if not isinstance(_raw_tools, (list, tuple)):
        _raw_tools = []
    body["tools"] = [t for t in _raw_tools if isinstance(t, dict)]
    dbg("REQ", {"model": body.get("model"), "stream": body.get("stream"),
                "tools": [(t.get("function") or {}).get("name") for t in body["tools"]],
                "nMessages": len(_msgs),
                "lastUser": norm_content((_msgs[-1].get("content") if _msgs else ""))[:200]})
    want_stream = bool(body.get("stream", False))
    tools = body["tools"]
    messages = _msgs

    # 跨请求原地打转：客户端历史里已经连续 N 轮调同一个工具、参数都没变。
    # 继续让它调下去永远不会有新结果，所以这次直接剥掉工具、逼它给结论。
    if tools and messages:
        _streak = _history_stuck_streak(messages)
        if _streak >= STUCK_CALL_LIMIT:
            dbg("REQ-CALL-STUCK", f"streak={_streak} -> strip tools, force conclusion")
            body["tools"] = []
            tools = []
            messages = messages + [{"role": "user", "content": (
                "你已经连续 %d 轮调用完全相同的工具、参数一点没变，结果不会再有变化。"
                "现在不要再调用任何工具，直接根据已有结果写出最终答复："
                "说明你查到了什么、结论是什么、哪些地方没能验证。" % _streak)}]
            body["messages"] = messages

    # 前置检查：没凭证 / 已过期，先尝试自动续期；救不回来才给明确原因
    st = token_state()
    if not st.get("present") or st.get("expired"):
        if can_auto_refresh():
            old = _token_mtime()
            dbg("PRE-AUTO-REFRESH", "请求前发现 token 缺失/过期，先续一次")
            if spawn_auto_refresh() and await wait_new_token(old, timeout=75):
                st = token_state()
    if not st.get("present"):
        return JSONResponse({"error": {"message":
            "还没有配置 token，且自动续期没有拿到新 token。"
            "请运行一次「登录一次.pyw」登录；已有登录态的话也可以运行 token_refresh.py 手动续期。"}},
            status_code=401)
    if st.get("expired"):
        return JSONResponse({"error": {"message":
            "学校登录已过期，自动续期也没能救回来。请运行「登录一次.pyw」重新登录一次，"
            "之后会自动续期，无需重启代理。"}}, status_code=401)
    if st.get("expiresInHours") is not None and st["expiresInHours"] < 0.5:
        dbg("TOKEN-WARN", f"仅剩 {st['expiresInHours']} 小时")

    try:
        model_name = resolve(body.get("model", ""))[0]
    except KeyError:
        return JSONResponse({"error": {"message":
            "未知模型：" + str(body.get("model")) + "。可用：" + ", ".join(MODELS)}}, status_code=400)

    # 摘要/检查点/压缩请求：忽略 tools，按纯文本处理（见 is_summary_task 注释）。
    # 必须在 build_payload 之前改 tools，否则工具说明会被塞进 system，
    # 模型会真的去尝试调用工具，摘要请求反而更容易失败。
    summary_task = is_summary_task(messages)
    if summary_task and tools:
        dbg("SUMMARY-TASK", "识别为摘要/检查点请求，本次忽略 tools，按纯文本处理")
        tools = []
        body = dict(body)
        body["tools"] = []

    summary_note = ("这是一次摘要/检查点任务：只输出更新后的摘要正文，"
                    "不要调用任何工具，也不要输出 <tool_call> 之类的调用标记。") if summary_task else ""
    payload = build_payload(body, messages, summary_note if summary_task
                            else (tools_to_prompt(tools) if tools else ""))

    # Buffer before parsing: incomplete arguments must never reach the client.
    async def tool_response(payload):
        # 名字 -> 参数名集合。既用于“只接受已知工具”，也用于把模型漏写的工具名补回来
        # （实测模型会只吐 <tool_call>{"command": "..."}</tool_call>）。
        allowed = {}
        for t in tools:
            fn = t.get("function", t)
            nm = fn.get("name")
            if not nm:
                continue
            props = ((fn.get("parameters") or {}).get("properties") or {})
            allowed[nm] = set(props.keys()) if isinstance(props, dict) else set()
        prompt = tools_to_prompt(tools)
        # 三个互不侵占的预算。以前空流重试和“计划句续跑”共用一个 attempts，
        # 空流把 4 次额度吃光后再遇到计划句就必然退出循环 ——
        # 那句计划句会被当成最终答复原样返回，用户看到的就是“说到一半停住”。
        # 空流额度不再用固定计数器，而是 empty_used + 时间盒（见 EMPTY_MAX_TRIES）。
        fmt_left = 6        # 工具调用格式不对（用完会自动补，见下）
        # “只说不做”不再有硬上限：只要模型还在推进，就一直续跑。
        # 唯一的停止条件是它连续复述同一句话、原地打转（见 STUCK_REPEAT_LIMIT）。
        cont_left = 6       # 只说不做（计划句 / 中间结果）；耗尽后自动补满
        # 上面 3 次实测不够：模型能连着换好几种措辞把计划复述一遍，
        # 每复述一次就消耗一次额度，3 次用完就把计划句当最终答复交出去了。
        # 这里还额外设一个“连续同一句计划”的硬上限，见 repeat_plan。
        prev_plan = ""      # 上一轮被判定为“计划句”的原文，用来识别反复复述
        cont_used_no_action = 0   # 连续“续跑了还是没有动作”的次数
        leak_used = 0       # 把工具调用写进正文的次数（用于防止无限纠正）
        recover_used = 0    # “减负重来”的轮数（空流/裸标签用尽额度后）
        prev_call_sig = ""  # 上一轮工具调用指纹（识别原地打转）
        same_call_streak = 0  # 连续相同工具调用的次数
        no_tool_rounds = 0  # 强制收尾的次数
        text, calls = "", []
        # 本次请求是不是“工具刚执行完、等模型决定下一步”。
        # 这种时候模型只回一句文字、不调工具，几乎必然意味着还没干完，必须续跑。
        started_after_tool = bool(messages) and messages[-1].get("role") == "tool"
        last_user_text = ""
        for _m in reversed(messages):
            if _m.get("role") == "user":
                _c = _m.get("content")
                last_user_text = _c if isinstance(_c, str) else norm_content(_c)
                break
        convo = list(messages)      # 续跑时往副本里追加，绝不改客户端传来的数组
        rounds = 0
        empty_used = 0
        empty_t0 = time.monotonic()
        while True:
            rounds += 1
            if rounds > TOOL_MAX_ROUNDS:
                # 内部循环保护：到顶时不再用一句“请联系维护者”把活儿掐死 ——
                # 先剥掉工具让模型基于现有进展写最终答复；实在拿不到就明确告诉用户
                # 是内部重试过多、新开会话通常可继续，而不是丢一个不可操作的报错。
                dbg("TOOLS-ROUND-LIMIT", f"rounds={rounds} slim")
                slim = _slim_context(convo)
                slim = slim + [{"role": "user", "content": CONTINUE_PROMPT}]
                fb = await recover_answer({"model": model_name}, slim)
                if fb and not is_degenerate(fb) and not is_self_denial(fb):
                    text, calls = fb, []
                    break
                LAST_ERROR[0] = "内部重试轮数达到上限"
                return err_response(
                    f"这一轮内部重试已达上限（{rounds - 1} 轮），可能是上下文过长或上游反复空回。"
                    "已停止以免一直空转。通常新开会话即可继续；若反复出现，把这条错误发给维护者。")
            text, err, truncated = "", "", False
            up = upstream_stream(payload)
            try:
                async for obj in up:
                    if "__error__" in obj:
                        err = obj["__error__"]
                        break
                    if "__truncated__" in obj:
                        truncated = True
                        break
                    if "__done__" in obj:
                        break
                    try:
                        d = obj["choices"][0]["delta"]
                        text += delta_text(d)
                    except Exception:
                        pass
            finally:
                try:
                    await up.aclose()
                except Exception:
                    pass
            dbg("TOOLS-TEXT", f"round={rounds} len={len(text)} head={text[:400]!r} tail={text[-200:]!r}")
            if err:
                # upstream_stream 内部已经做过限流 / 401 自愈 / 瞬断重试。
                # 但上游偶发的 5xx（实测出现过 errMsg="模型请求失败，上游状态码:502"）
                # 到这里还没被判成瞬时故障，直接报错会让一次本可成功的请求白断。
                # 这类先按空流处理：退避后重打，实在不行再走收尾请求。
                if looks_transient_error(err) and not looks_auth_error(err) \
                        and not any(k in err for k in QUOTA_KEYS):
                    STATS["emptyRetries"] += 1
                    empty_used += 1
                    elapsed = time.monotonic() - empty_t0
                    dbg("TOOLS-TRANSIENT", f"tries={empty_used} err={err[:160]}")
                    if empty_used >= EMPTY_MAX_TRIES or elapsed > EMPTY_TOTAL_BUDGET:
                        fb = await recover_answer(body, convo)
                        if fb and not is_degenerate(fb) and not is_self_denial(fb):
                            dbg("TOOLS-FALLBACK-OK", f"final tries={empty_used} len={len(fb)}")
                            text = fb
                            calls = []
                            if looks_like_plan(fb, after_tool=started_after_tool,
                                               last_user=last_user_text) or looks_cut_off(fb):
                                # 兜底拿回的仍是半截计划：就地重新进入主循环续跑，
                                # 绝不把“请回复继续”交给用户。
                                dbg("TOOLS-FALLBACK-PLAN-CONTINUE", fb[:120])
                                convo = convo + [{"role": "user", "content": CONTINUE_PROMPT}]
                                empty_used = 0
                                empty_t0 = time.monotonic()
                                payload = retry_payload(body, convo, prompt, 1)
                                continue
                            break
                        dbg("TOOLS-ERR-GIVEUP", f"tries={empty_used} err={err[:160]}")
                        LAST_ERROR[0] = err
                        # 上游整体不可用时，把“这不是你的问题、等一会儿再发”说清楚，
                        # 而不是把一句生硬的上游原文丢给用户。
                        return err_response(
                            f"学校上游持续不可用（{err[:80]}），代理已自动重试 {empty_used} 次仍未恢复。"
                            "这不是你的操作或会话的问题，等 1~2 分钟再发一次通常就好。")
                    wait = empty_backoff(empty_used)
                    if wait:
                        dbg("TOOLS-EMPTY-BACKOFF", f"wait={wait:.1f}s")
                        await asyncio.sleep(wait)
                    payload = retry_payload(body, convo, prompt, empty_used)
                    continue
                dbg("TOOLS-ERR", err)
                LAST_ERROR[0] = err
                return err_response(err)

            text = strip_thinking(text)
            text = _heal_dsml_litter(text)

            # 空流 / 流被中途切断：上游只回一个 role、或没发完成标记就把连接关了。
            # 这时手里要么没内容、要么只是“半截文字”，绝不能当成品返回，
            # 否则客户端会把它当成最终答复——用户看到的就是“输出到一半就停住”。
            if truncated or not text.strip():
                STATS["emptyRetries"] += 1
                empty_used += 1
                elapsed = time.monotonic() - empty_t0
                dbg("TOOLS-EMPTY", f"round={rounds} tries={empty_used} truncated={truncated}")
                # 第 2 次空流时先试一次“不要工具、只要总结”的收尾请求。
                # 这类空回复多半是“活儿干完了但没话说”，收尾请求通常一次就能出正文，
                # 让用户拿到真答案，而不是等满 8 次再看一条错误。
                # 只试一次：每轮都试会让“上游持续空”时白白多打一倍请求。
                if not truncated and empty_used == 2:
                    fb = await final_answer_fallback(body, convo)
                    if fb and not is_degenerate(fb) and not is_self_denial(fb):
                        # 兜底文本是计划句/半截时，不能交出去，重新进入主循环继续推进。
                        if looks_like_plan(fb, after_tool=started_after_tool,
                                           last_user=last_user_text) or looks_cut_off(fb):
                            dbg("TOOLS-FALLBACK-PLAN-CONTINUE", fb[:120])
                            convo = convo + [{"role": "user", "content": CONTINUE_PROMPT}]
                            empty_t0 = time.monotonic()
                            payload = retry_payload(body, convo, prompt, 1)
                            continue
                        dbg("TOOLS-FALLBACK-OK", f"tries={empty_used} len={len(fb)}")
                        text = fb
                        calls = []
                        break
                    if fb:
                        dbg("TOOLS-FALLBACK-REJECT", f"len={len(fb)} {fb[:80]!r}")
                    dbg("TOOLS-FALLBACK-EMPTY", f"tries={empty_used}")
                # 空流额度用完：不再报错。任务没干完就换个角度重来 ——
                # 历史越重越容易返空，所以这里狠狠减负（只留近处上下文）+ 换措辞，
                # 直到拿到工具调用或正文。只有“连续多次减负后仍然一个字节都没有”
                # 才算真死，那时才报错（这是唯一还允许报错的地方，且与用户操作无关）。
                if empty_used >= EMPTY_MAX_TRIES or elapsed > EMPTY_TOTAL_BUDGET:
                    recover_used += 1
                    dbg("TOOLS-RECOVER", f"round={recover_used} tries={empty_used} "
                                        f"elapsed={elapsed:.1f}s")
                    if recover_used > RECOVER_MAX:
                        fb = await recover_answer(body, convo)
                        if fb and not is_degenerate(fb) and not is_self_denial(fb):
                            text, calls = fb, []
                            break
                        dbg("TOOLS-EMPTY-GIVEUP", f"round={recover_used} tries={empty_used}")
                        LAST_ERROR[0] = "上游流被中断/返回空内容"
                        return err_response(
                            f"学校上游连续 {empty_used} 次返回空内容，减负重来 {recover_used - 1} 轮"
                            f"（共等了 {elapsed:.0f} 秒）仍然拿不到任何内容。"
                            "这不是你的问题，也不是代理故障，是上游临时繁忙。"
                            "稍后重发即可；如果某个会话一直如此，建议新建会话。")
                    # 减负重来：清空计数，只带最近几条上下文，换一条新连接。
                    convo = _slim_context(convo)
                    convo = convo + [{"role": "user", "content": CONTINUE_PROMPT}]
                    empty_used = 0
                    empty_t0 = time.monotonic()
                    payload = retry_payload(body, convo, prompt, 1)
                    continue
                wait = empty_backoff(empty_used)
                if wait:
                    dbg("TOOLS-EMPTY-BACKOFF", f"wait={wait:.1f}s")
                    await asyncio.sleep(wait)
                # 每次重打都换一条新连接：复用旧 payload 容易又抽到同一份空结果
                payload = retry_payload(body, convo, prompt, empty_used)
                continue

            calls = parse_tool_calls(text, allowed)
            dbg("TOOLS-PARSED", calls if calls else "(no tool_call, plain text)")
            # 注：跨请求的“原地打转”检测放在请求入口（_history_stuck_streak），
            # 因为代理一次请求只跑一轮，单轮内看不到重复。
            if calls:
                break

            # 开了 <tool_call> 却没闭合 / JSON 接不上：直接当“被截断”重试。
            if looks_truncated_call(text) and fmt_left > 0:
                fmt_left -= 1
                dbg("TOOLS-CUT-CALL", f"left={fmt_left} tail={text[-200:]!r}")
                convo = convo + [
                    {"role": "assistant", "content": text[-1500:]},
                    {"role": "user", "content": FIX_PROMPT},
                ]
                b = dict(body)
                b["max_tokens"] = _bump_max_tokens(body)
                payload = build_payload(b, convo, prompt)
                continue

            # 只发了开头标签 <tool_call>（后面什么都没有）：
            # 这是最典型的“输出到一半就没了”，报格式错没用，只能原样重发。
            if _is_bare_call_open(text):
                STATS["emptyRetries"] += 1
                empty_used += 1
                elapsed = time.monotonic() - empty_t0
                dbg("TOOLS-BARE-CALL", f"tries={empty_used} text={text[:120]!r}")
                if empty_used >= EMPTY_MAX_TRIES or elapsed > EMPTY_TOTAL_BUDGET:
                    # 不报错：减负重来（这通常是历史太重导致模型刚开口就被掐断）。
                    recover_used += 1
                    dbg("TOOLS-RECOVER", f"bare-call round={recover_used}")
                    if recover_used > RECOVER_MAX:
                        return err_response(
                            "模型多次只输出工具调用的开头标签就中断，减负重来也没能恢复。"
                            "通常是上游临时不稳，稍后重发即可。")
                    convo = _slim_context(convo)
                    convo = convo + [{"role": "user", "content": FIX_PROMPT}]
                    empty_used = 0
                    empty_t0 = time.monotonic()
                    payload = retry_payload(body, convo, prompt, 1)
                    continue
                wait = empty_backoff(empty_used)
                if wait:
                    await asyncio.sleep(wait)
                payload = retry_payload(body, convo, prompt, empty_used)
                continue

            # 把命令/工具名写进正文（shell("command": ...) 之类）：客户端不会执行，等于停住。
            # 不设次数上限：写进正文就纠正，直到它改用工具调用格式。
            if looks_like_leaked_call(text, allowed):
                leak_used += 1
                dbg("TOOLS-LEAK-CALL", f"tries={leak_used} {text[:200]}")
                if leak_used > STUCK_REPEAT_LIMIT * 3:
                    LAST_ERROR[0] = "模型反复把工具调用写进正文"
                    return err_response(
                        "模型反复把命令写进正文而没有调用工具（%d 次），已停止。"
                        "通常是上游状态异常，请稍后重发。" % leak_used)
                convo = convo + [
                    {"role": "assistant", "content": text[:1500]},
                    {"role": "user", "content": (
                        "你刚才把要执行的命令写进了正文，客户端不会执行正文，对话会就此停住。"
                        "请改用工具调用格式重新输出：" + FIX_PROMPT)},
                ]
                payload = build_payload(body, convo, prompt)
                continue

            # 输出看着像在调用工具却解析不出来 —— 自动纠错重试，绝不静默当普通回答
            looks, strong = looks_like_attempted_call(text, allowed)
            if looks and fmt_left > 0:
                fmt_left -= 1
                dbg("TOOLS-RETRY", f"left={fmt_left} {text[:300]}")
                # 工具参数被 max_tokens 截断时，原样重试还会再截断，所以顺便放大输出预算
                b = dict(body)
                mt = b.get("max_tokens") or b.get("max_completion_tokens") or DEFAULT_MAX_TOKEN
                try:
                    b["max_tokens"] = min(max(int(mt), 16384) * 2, 65536)
                except Exception:
                    b["max_tokens"] = 32768
                convo = convo + [
                    {"role": "assistant",
                     "content": "（你上一条回复里的工具调用格式不对，没有被执行）：\n" + text[:1500]},
                    {"role": "user", "content": FIX_PROMPT},
                ]
                payload = build_payload(b, convo, prompt)
                continue
            if looks and strong:
                dbg("TOOLS-GIVEUP", f"strong={strong} {text[:300]}")
                LAST_ERROR[0] = "工具调用格式无法解析"
                return err_response(
                    "模型想调用工具，但多次输出都不是可解析的格式，已中断以免任务悄悄停住。"
                    "原始片段：" + text[:200], kind="format")
            if looks:
                # 弱信号：别报错打断，但也不能让它看起来“成功”
                # 注意：如果这段文字本身还夹着别的可疑内容（比如一大段被包围的调用），
                # 追加提示只会让它更乱，所以直接走后面的续跑判断。
                text = (text + "\n\n（代理提示：这条回复像是在描述工具调用，但格式不对，"
                                "所以没有执行。请重发那条指令。）").strip()

            # 只说不做：模型说“我先看一下/接下来查一下/报告了中间结果但没调工具”。
            # 客户端会把这句当成最终答复、当场停住 —— 这里自动替用户发一次“继续”，
            # 逼它真正执行。注意不要把计划句作为 assistant 消息塞回历史，
            # 否则模型会照着重复一遍。
            if looks_unfinished(text, after_tool=started_after_tool, last_user=last_user_text):
                STATS["autoContinues"] += 1
                # 判“原地打转”：连续复述同一句话才算真卡死，其余一律继续推进。
                if same_gist(text, prev_plan):
                    cont_used_no_action += 1
                else:
                    cont_used_no_action = 0
                dbg("TOOLS-AUTOCONTINUE",
                    f"round={rounds} repeats={cont_used_no_action} text={text[:150]}")
                # 关键：重复成立的根因是“模型每轮看到的上下文几乎一样”，所以它必然
                # 再吐同一句。只追加一句“别说计划了”没用 —— 必须把这句话真的从
                # 上下文里挪走/换掉，换一个新的出发点，它才可能给出不同的输出。
                repeating = bool(prev_plan) and same_gist(text, prev_plan)
                if looks_like_echo(text, last_user_text):
                    nudge = (CONTINUE_PROMPT +
                             "\n\n注意：你刚才是在复述上面的「对话检查点」，不是在继续执行任务。"
                             "不要复述任何摘要，直接从下一步动作开始。")
                elif repeating:
                    dbg("TOOLS-REPEAT-PLAN", text[:120])
                    nudge = ("别再说你要做什么了，直接做。"
                             "从现在开始只允许两种输出：① 一个 <tool_call>{...}</tool_call> 块；"
                             "② 如果你真的认为已经全部完成，就输出最终结果正文。"
                             "禁止任何“我先…/接下来…/让我…”的句子。")
                else:
                    nudge = CONTINUE_PROMPT + "\n\n你刚才只写了：" + text[:200]

                if repeating:
                    # 重复的根因是“上下文里还留着这句复读模板”。我们之前注入的提示
                    # 又把原句原样带回去，等于亲手给它续了口粮，所以循环打不破。
                    # 这里做三件事：① 回到原始客户端历史（丢掉我们注入的所有提示）；
                    # ② 剔除与这句重复的 assistant 回复；③ 加一条不含原句的新指令。
                    convo = _drop_repeated_lines(list(messages), text)
                    convo = _slim_context(convo)
                    convo = convo + [
                        {"role": "user", "content": (
                            "（系统提示）你上一步只是重复了一句计划，没有任何新进展，"
                            "那句话已经作废，不会再出现在上下文里。"
                            "现在请直接执行：立刻调用合适的工具；"
                            "如果你确实已经完成，就写出最终结论正文。")},
                    ]
                else:
                    convo = convo + [{"role": "user", "content": nudge}]
                payload = build_payload(body, convo, prompt)
                prev_plan = text

                if cont_used_no_action >= STUCK_REPEAT_LIMIT:
                    # 反复复述同一句话：先剥掉工具 + 极简上下文强制收尾，
                    # 只要收尾能拿到新的正文就直接交给用户，绝不原地报错停住。
                    dbg("TOOLS-PLAN-STUCK", f"repeats={cont_used_no_action}")
                    fb = await recover_answer(body, convo)
                    if (fb and not is_degenerate(fb) and not is_self_denial(fb)
                            and not same_gist(fb, text)):
                        text, calls = fb, []
                        break
                    fb2 = await minimal_answer_fallback(body, convo)
                    if (fb2 and not is_degenerate(fb2) and not is_self_denial(fb2)
                            and not same_gist(fb2, text)):
                        text, calls = fb2, []
                        break
                    # 实在拿不到任何新内容：说清楚卡在哪，但把已经做过的部分交代出来，
                    # 而不是只丢一句“上游异常”。
                    LAST_ERROR[0] = "模型反复复述同一句话，无法推进"
                    return err_response(
                        "模型连续 %d 次重复同一句说明（原话：「%s」），没有任何新动作，"
                        "收尾请求也拿不到新内容。任务目前停在这里，没有别的进展。"
                        "这通常是上游抽到了同一份坏结果；重发一次或新建会话可以继续。"
                        % (cont_used_no_action + 1, text.strip()[:120]), kind="format")
                continue

            # 走到这里：既没有工具调用，也没有被判为“没干完”。
            # 如果连正文都没有，绝不能当成功返回空白。
            if not text.strip():
                if empty_used < EMPTY_MAX_TRIES and (time.monotonic() - empty_t0) <= EMPTY_TOTAL_BUDGET:
                    empty_used += 1
                    dbg("TOOLS-BLANK-CONTINUE", f"round={rounds} tries={empty_used}")
                    convo = convo + [{"role": "user", "content": CONTINUE_PROMPT}]
                    payload = retry_payload(body, convo, prompt, empty_used)
                    continue
                return err_response(
                    "代理没有从上游拿到任何可用内容（多次重试后仍为空）。请稍后重发一次。")
            break

        dbg("REQ-END", f"tools rounds={rounds} empty={empty_used} "
                       f"calls={len(calls)} len={len(text)} "
                       f"elapsed={time.monotonic() - empty_t0:.1f}s")

        if calls or text.strip():
            STATS["lastSuccess"] = time.strftime("%Y-%m-%d %H:%M:%S")

        if want_stream:
            async def gen():
                yield ("data: " + json.dumps({
                    "id": "chatcmpl-" + gid()[:8], "object": "chat.completion.chunk", "model": model_name,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
                }, ensure_ascii=False) + "\n\n").encode()

                if calls:
                    # 一轮里可以有多个调用：各自独立的 index/id，最后只发一次 tool_calls
                    payload_calls = [{
                        "index": i,
                        "id": "call_" + gid()[:8],
                        "type": "function",
                        "function": {"name": c["name"],
                                     "arguments": json.dumps(c["arguments"], ensure_ascii=False)},
                    } for i, c in enumerate(calls)]
                    yield ("data: " + json.dumps({
                        "id": "chatcmpl-" + gid()[:8], "object": "chat.completion.chunk", "model": model_name,
                        "choices": [{"index": 0, "delta": {"tool_calls": payload_calls}, "finish_reason": None}],
                    }, ensure_ascii=False) + "\n\n").encode()
                    finish = "tool_calls"
                else:
                    yield ("data: " + json.dumps({
                        "id": "chatcmpl-" + gid()[:8], "object": "chat.completion.chunk", "model": model_name,
                        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
                    }, ensure_ascii=False) + "\n\n").encode()
                    finish = "stop"

                yield ("data: " + json.dumps({
                    "id": "chatcmpl-" + gid()[:8], "object": "chat.completion.chunk", "model": model_name,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                }) + "\n\n").encode()
                yield b"data: [DONE]\n\n"

            return StreamingResponse(gen(), media_type="text/event-stream")

        msg = {"role": "assistant", "content": None if calls else text}
        finish = "stop"
        if calls:
            msg["tool_calls"] = [{
                "id": "call_" + gid()[:8],
                "type": "function",
                "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)},
            } for c in calls]
            finish = "tool_calls"

        return {
            "id": "chatcmpl-" + gid()[:8], "object": "chat.completion", "model": model_name,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
        }

    if tools:
        async def bounded_response():
            try:
                return await asyncio.wait_for(tool_response(payload), TOOL_REQUEST_TIMEOUT)
            except asyncio.TimeoutError:
                # 把最后一条上游错误带出来，别让用户只看到一个光秃秃的“超时”，
                # 那样分不清是网络断了、上游挂了，还是单纯生成太慢。
                tail = (LAST_ERROR[0] or "").strip()
                extra = f"；最后的上游错误：{tail[:200]}" if tail else ""
                return err_response(
                    f"工具请求在 {TOOL_REQUEST_TIMEOUT:g} 秒内未完成，已停止等待"
                    f"（可能是上游网络不通或生成过慢）{extra}。")

        if not want_stream:
            return await bounded_response()
        return await buffered_tool_stream(bounded_response())

    # --- 无工具：流式。先偷看到第一段正文，空流就重试；错误仍能带状态码返回 ---
    if want_stream:
        up, chunks, done, early = None, [], False, None
        attempts = 0
        # 无工具聊天的续跑额度：模型只回半句/过渡句时，自动补一句“继续写完”。
        # 关键点：是否“没写完”必须等这次流真正结束才能判断，所以必须压住上游的
        # finish 帧，由 gen() 在决定不再续跑之后再补发；否则客户端一看到
        # finish_reason 就把消息收尾了，后面的内容根本不会显示。
        cont_left = 6          # 无工具续写额度；用完自动补满，不把半句话交给用户
        stuck = 0              # 连续续写都拿不到新内容的次数
        prompt = summary_note
        chat_t0 = time.monotonic()
        while True:
            attempts += 1
            up = upstream_stream(payload)
            chunks, done, early = await peek_stream(up)
            if early:
                dbg("STREAM-EARLY-ERR", early[:200])
                LAST_ERROR[0] = early
                try:
                    await up.aclose()   # 不关会一直占着上游并发名额和连接
                except Exception:
                    pass
                if looks_transient_error(early) and not looks_auth_error(early) \
                        and not any(k in early for k in QUOTA_KEYS):
                    return err_response(
                        f"学校上游暂时不可用（{early[:80]}），代理已自动重试过。"
                        "稍等 1~2 分钟再发一次通常就好。")
                return err_response(early)
            if done and not any(has_content(c) for c in chunks):
                STATS["emptyRetries"] += 1
                dbg("STREAM-EMPTY", f"try={attempts}")
                try:
                    await up.aclose()
                except Exception:
                    pass
                elapsed = time.monotonic() - chat_t0
                if attempts >= EMPTY_MAX_TRIES or elapsed > CHAT_EMPTY_BUDGET:
                    LAST_ERROR[0] = "上游连续返回空内容"
                    return err_response(
                        f"上游连续 {attempts} 次返回空内容（空流，共等了 {elapsed:.0f} 秒）。"
                        "请稍后重试；如果只有某个会话反复出现，建议新建会话。")
                wait = empty_backoff(attempts)
                if wait:
                    dbg("STREAM-EMPTY-BACKOFF", f"wait={wait:.1f}s")
                    await asyncio.sleep(wait)
                payload = retry_payload(body, messages, summary_note, attempts)
                continue
            break

        # 无工具对话也算成功：否则 /health 的 lastSuccess 永远为空，
        # 出事时没法区分“从来没通过”和“以前通过、现在全挂”。
        if any(has_content(c) for c in chunks):
            STATS["lastSuccess"] = time.strftime("%Y-%m-%d %H:%M:%S")

        def _delta_of(obj):
            try:
                return delta_text((obj.get("choices") or [{}])[0].get("delta") or {})
            except Exception:
                return ""

        def _finish_of(obj):
            try:
                return bool((obj.get("choices") or [{}])[0].get("finish_reason"))
            except Exception:
                return False

        def _sse(obj):
            return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode()

        def _empty_error():
            return _sse({"error": {"message":
                "上游返回空流（没有正文）。请重试；反复出现建议新建会话。"}})

        async def gen():
            nonlocal up, payload, cont_left
            saw = any(has_content(c) for c in chunks)
            text_so_far = ""
            seg = ""            # 本次上游响应新增的文字（判断“有没有写完”只看这一段）
            finish_obj = None
            batch = chunks
            while True:
                finished = False
                truncated = False
                try:
                    for obj in batch:
                        if not isinstance(obj, dict):
                            continue
                        if "__error__" in obj:
                            dbg("STREAM-IN-ERR", str(obj["__error__"])[:160])
                            yield _sse({"error": {"message": obj["__error__"]}})
                            yield b"data: [DONE]\n\n"
                            return
                        if "__truncated__" in obj:
                            # 流被切断：先记下来，交给下面决定“续跑”还是“明确报错”
                            truncated = True
                            break
                        if "__done__" in obj:
                            finished = True
                            break
                        if has_content(obj):
                            saw = True
                        piece = _delta_of(obj)
                        text_so_far += piece
                        seg += piece
                        if _finish_of(obj):
                            # 完成帧先压住。若这一帧同时带了正文，只把正文发出去。
                            finish_obj = obj
                            if piece:
                                safe = dict(obj)
                                safe["choices"] = [
                                    dict(ch, finish_reason=None)
                                    for ch in (obj.get("choices") or [])]
                                yield _sse(safe)
                            continue
                        yield _sse(obj)
                    if not finished and not truncated:
                        async for obj in up:
                            if "__error__" in obj:
                                dbg("STREAM-IN-ERR", str(obj["__error__"])[:160])
                                yield _sse({"error": {"message": obj["__error__"]}})
                                yield b"data: [DONE]\n\n"
                                return
                            if "__truncated__" in obj:
                                truncated = True
                                break
                            if "__done__" in obj:
                                finished = True
                                break
                            if has_content(obj):
                                saw = True
                            piece = _delta_of(obj)
                            text_so_far += piece
                            seg += piece
                            if _finish_of(obj):
                                finish_obj = obj
                                if piece:
                                    safe = dict(obj)
                                    safe["choices"] = [
                                        dict(ch, finish_reason=None)
                                        for ch in (obj.get("choices") or [])]
                                    yield _sse(safe)
                                continue
                            yield _sse(obj)
                finally:
                    try:
                        await up.aclose()
                    except Exception:
                        pass

                # 一次上游响应结束：判断是不是“半句话 / 只说不做 / 被切断”。
                if not text_so_far.strip():
                    break
                # 普通聊天里“只说不做”的判定必须关掉（allow_short=False），
                # 但“计划句开头 + 正常句号结尾”这类短计划必须照样续写，
                # 否则客户端收到一句「接下来我检查一下配置。」就当场停住。
                if (truncated or looks_unfinished(seg, allow_short=False)
                        or (len(seg.strip()) <= 160
                            and not _has_substantial_body(seg)
                            and _ACTION_START_RE.search(seg.strip())
                            and not _DELIVERED_HINT.search(seg))):
                    cont_left -= 1
                    STATS["autoContinues"] += 1
                    dbg("STREAM-CONTINUE",
                        f"left={cont_left} truncated={truncated} seg={seg[-120:]!r}")
                    halt = messages + [
                        {"role": "assistant", "content": text_so_far},
                        {"role": "user", "content": PLAIN_CONTINUE_PROMPT},
                    ]
                    payload = build_payload(body, halt, prompt)
                    up = upstream_stream(payload)
                    batch, sub_done, sub_early = await peek_stream(up)
                    seg = ""
                    if sub_early:
                        dbg("STREAM-CONTINUE-ERR", sub_early[:160])
                        break
                    if sub_done and not any(has_content(c) for c in batch):
                        # 续跑没拿到任何内容：再试几次，实在不行才收尾（已有正文保留）
                        stuck += 1
                        dbg("STREAM-CONTINUE-EMPTY", f"stuck={stuck}/{STUCK_REPEAT_LIMIT}")
                        if stuck >= STUCK_REPEAT_LIMIT:
                            break
                        payload = retry_payload(body, halt, prompt, stuck)
                        up = upstream_stream(payload)
                        batch, sub_done, sub_early = await peek_stream(up)
                        if sub_early:
                            break
                        if sub_done and not any(has_content(c) for c in batch):
                            continue
                        continue
                    stuck = 0
                    if cont_left <= 0:
                        cont_left = CONT_REFILL
                    continue
                if truncated:
                    # 一律再续写一次，而不是把半句话交给用户。
                    if stuck < STUCK_REPEAT_LIMIT:
                        stuck += 1
                        dbg("STREAM-TRUNCATED-RETRY", f"stuck={stuck}")
                        halt = messages + [
                            {"role": "assistant", "content": text_so_far},
                            {"role": "user", "content": PLAIN_CONTINUE_PROMPT},
                        ]
                        payload = build_payload(body, halt, prompt)
                        up = upstream_stream(payload)
                        batch, sub_done, sub_early = await peek_stream(up)
                        seg = ""
                        if not sub_early and not (sub_done and not any(has_content(c) for c in batch)):
                            continue
                    dbg("STREAM-TRUNCATED-GIVEUP", text_so_far[-120:])
                    yield _sse({"choices": [{"index": 0, "delta": {
                        "content": "\n\n（上游连接在输出途中被切断，这条回复可能不完整。请重试一次。）"},
                        "finish_reason": None}]})
                break

            if not saw:
                yield _empty_error()
            elif finish_obj is not None:
                yield _sse(finish_obj)
            else:
                # 没有从上游拿到完成帧（例如续跑后收尾）：补一个标准 finish 帧
                yield _sse({"id": "chatcmpl-" + gid()[:8],
                            "object": "chat.completion.chunk",
                            "created": int(time.time()), "model": model_name,
                            "choices": [{"index": 0, "delta": {},
                                         "finish_reason": "stop"}]})
            yield b"data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    # 非流式：完整聚合；空内容同样重试
    text = ""
    usage = {}
    attempts = 0
    chat_t0 = time.monotonic()
    while True:
        attempts += 1
        text, usage = "", {}
        truncated = False
        up = upstream_stream(payload)
        try:
            async for obj in up:
                if "__error__" in obj:
                    _e = obj["__error__"]
                    LAST_ERROR[0] = _e
                    if looks_transient_error(_e) and not looks_auth_error(_e) \
                            and not any(k in _e for k in QUOTA_KEYS):
                        return err_response(
                            f"学校上游暂时不可用（{_e[:80]}），稍等 1~2 分钟再发一次通常就好。")
                    return err_response(_e)
                if "__truncated__" in obj:
                    truncated = True
                    break
                if "__done__" in obj:
                    break
                try:
                    d = obj["choices"][0]["delta"]
                    text += delta_text(d)
                except Exception:
                    pass
                if obj.get("usage"):
                    usage = obj["usage"]
        finally:
            try:
                await up.aclose()
            except Exception:
                pass
        if text.strip() and not truncated:
            break
        dbg("NONSTREAM-EMPTY", f"try={attempts} truncated={truncated}")
        STATS["emptyRetries"] += 1
        elapsed = time.monotonic() - chat_t0
        if attempts >= EMPTY_MAX_TRIES or elapsed > CHAT_EMPTY_BUDGET:
            LAST_ERROR[0] = "上游流被中断/返回空内容"
            return err_response(
                f"上游连续 {attempts} 次没有完整返回内容（截断或空流，共等了 {elapsed:.0f} 秒）。"
                "这不是你的操作问题，通常是上游临时繁忙。请稍等十几秒再发一次；反复出现建议新建会话。")
        wait = empty_backoff(attempts)
        if wait:
            dbg("NONSTREAM-EMPTY-BACKOFF", f"wait={wait:.1f}s")
            await asyncio.sleep(wait)
        payload = retry_payload(body, messages, summary_note, attempts)

    STATS["lastSuccess"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return JSONResponse({
        "id": "chatcmpl-" + gid()[:8], "object": "chat.completion", "model": model_name,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": usage,
    })


# ---------------------------------------------------------------------------
# OpenAI **Responses API** 兼容层（供 Codex CLI 等只支持 responses 协议的客户端使用）
# 实现思路：把 responses 请求翻译成内部 chat 请求，复用 _chat_impl 的完整
# 容错/续写/工具修复逻辑，再把结果翻译回 responses 的 JSON 或 SSE 事件。
# ---------------------------------------------------------------------------


def _resp_id(prefix: str = "resp_") -> str:
    return prefix + gid().replace("-", "")[:24]


def _flatten_responses_input(inp):
    """把 responses 的 input（字符串 / 消息数组 / input_text 段）拍平成 chat messages。"""
    msgs = []
    if isinstance(inp, str):
        return [{"role": "user", "content": inp}]
    if not isinstance(inp, (list, tuple)):
        return msgs
    for item in inp:
        if not isinstance(item, dict):
            continue
        role = item.get("role") or "user"
        if role == "developer":
            role = "system"
        if "type" in item and item.get("type") not in ("message", None):
            typ = item.get("type")
            if typ == "function_call_output":
                out = item.get("output")
                if not isinstance(out, str):
                    try:
                        out = json.dumps(out, ensure_ascii=False)
                    except Exception:
                        out = str(out)
                msgs.append({"role": "tool", "tool_call_id": item.get("call_id") or "",
                             "content": out})
                continue
            if typ == "function_call":
                msgs.append({"role": "assistant", "content": "", "tool_calls": [{
                    "id": item.get("call_id") or "", "type": "function",
                    "function": {"name": item.get("name") or "",
                                 "arguments": item.get("arguments") or "{}"}}]})
                continue
            if typ == "reasoning":
                continue
        content = item.get("content")
        if isinstance(content, list):
            parts = []
            for seg in content:
                if isinstance(seg, str):
                    parts.append({"type": "text", "text": seg})
                elif isinstance(seg, dict):
                    typ = seg.get("type")
                    if typ in ("input_image", "image_url", "image"):
                        # responses 的 input_image 段：转成 chat 的 image_url 结构，
                        # 后面 extract_images() 会把图片抽到上游的 imageUrls 字段。
                        url = None
                        iu = seg.get("image_url")
                        if isinstance(iu, dict):
                            url = iu.get("url")
                        elif isinstance(iu, str):
                            url = iu
                        if not url:
                            url = seg.get("url") or seg.get("image") or seg.get("data")
                        if isinstance(url, str) and url:
                            parts.append({"type": "image_url",
                                          "image_url": {"url": url}})
                        continue
                    txt = seg.get("text") or seg.get("input_text") or seg.get("output_text")
                    if txt:
                        parts.append({"type": "text", "text": txt})
            if any(isinstance(p, dict) and p.get("type") == "image_url" for p in parts):
                content = parts
            else:
                content = "".join(p.get("text", "") if isinstance(p, dict) else str(p)
                                  for p in parts)
        msgs.append({"role": role, "content": content if content is not None else ""})
    return msgs


def _responses_tools_to_chat(tools):
    """responses 的扁平工具定义 -> chat 的 {"type":"function","function":{...}} 结构。"""
    out = []
    if not isinstance(tools, (list, tuple)):
        return out
    for t in tools:
        if not isinstance(t, dict):
            continue
        if t.get("type") and t.get("type") != "function":
            continue
        if isinstance(t.get("function"), dict):
            out.append({"type": "function", "function": t["function"]})
            continue
        name = t.get("name")
        if not name:
            continue
        fn = {"name": name}
        if t.get("description"):
            fn["description"] = t["description"]
        fn["parameters"] = t.get("parameters") or {"type": "object", "properties": {}}
        out.append({"type": "function", "function": fn})
    return out


def _responses_request_to_chat(body: dict):
    """responses 请求体 -> chat 请求体。"""
    msgs = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        msgs.append({"role": "system", "content": instructions})
    msgs.extend(_flatten_responses_input(body.get("input")))
    chat = {"model": body.get("model") or MODELS[0], "messages": msgs,
            "stream": bool(body.get("stream", False))}
    for src, dst in (("max_output_tokens", "max_tokens"), ("temperature", "temperature"),
                     ("top_p", "top_p")):
        if body.get(src) is not None:
            chat[dst] = body[src]
    tools = _responses_tools_to_chat(body.get("tools"))
    if tools:
        chat["tools"] = tools
        tc = body.get("tool_choice")
        if tc in ("auto", "none", "required") or isinstance(tc, dict):
            chat["tool_choice"] = tc
        if body.get("parallel_tool_calls") is not None:
            chat["parallel_tool_calls"] = bool(body["parallel_tool_calls"])
    if not msgs:
        msgs.append({"role": "user", "content": ""})
        chat["messages"] = msgs
    return chat


def _usage_to_responses(u):
    if not isinstance(u, dict):
        return None
    it = u.get("prompt_tokens") or u.get("input_tokens") or 0
    ot = u.get("completion_tokens") or u.get("output_tokens") or 0
    return {"input_tokens": it, "output_tokens": ot,
            "total_tokens": u.get("total_tokens") or (it + ot),
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0}}


def _text_to_output_item(text: str):
    return {"type": "message", "id": _resp_id("msg_"), "status": "completed",
            "role": "assistant", "content": [{"type": "output_text", "text": text,
                                                "annotations": []}]}


def _toolcalls_to_output_items(calls):
    items = []
    for c in calls or []:
        fn = c.get("function") or {}
        items.append({"type": "function_call", "id": _resp_id("fc_"),
                      "call_id": c.get("id") or _resp_id("call_"),
                      "name": fn.get("name") or "",
                      "arguments": fn.get("arguments") or "{}", "status": "completed"})
    return items


def _responses_payload(text, tool_calls, model_name, usage, rid):
    items = []
    if text:
        items.append(_text_to_output_item(text))
    items.extend(_toolcalls_to_output_items(tool_calls))
    has_tools = bool(tool_calls)
    return {"id": rid, "object": "response", "created_at": int(time.time()),
            "status": "completed", "model": model_name, "output": items,
            "output_text": text or "", "parallel_tool_calls": True,
            "tool_choice": "auto", "tools": [],
            "usage": _usage_to_responses(usage),
            "error": None, "incomplete_details": None,
            "instructions": None, "metadata": {},
            "temperature": None, "top_p": None, "max_output_tokens": None,
            "previous_response_id": None,
            "reasoning": {"effort": None, "summary": None}}


def _sse_resp_event(obj):
    return ("event: " + obj.get("type", "message") + "\ndata: " +
            json.dumps(obj, ensure_ascii=False) + "\n\n").encode()


@app.post("/v1/responses")
async def responses(request: Request):
    """Responses API 入口：翻译成 chat 请求，复用 _chat_impl，再把结果翻译回来。"""
    if not auth_ok(request):
        return unauthorized()
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"message": "请求体不是合法 JSON",
                                        "type": "invalid_request_error"}}, status_code=400)
    if not isinstance(body, dict):
        body = {}
    chat_body = _responses_request_to_chat(body)
    want_stream = bool(body.get("stream", False))
    model_name = chat_body.get("model") or MODELS[0]
    rid = _resp_id()

    chat_req = Request(request.scope, request.receive)

    async def _fake_json():
        return chat_body

    chat_req.json = _fake_json  # type: ignore[assignment]
    inner = await _chat_impl(chat_req)
    if isinstance(inner, dict):
        inner = JSONResponse(inner)

    # ---- 非流式 ----
    if not want_stream:
        raw = getattr(inner, "body", b"") or b""
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return inner
        if isinstance(data, dict) and data.get("error"):
            return JSONResponse({"error": {"message": str(
                (data.get("error") or {}).get("message") or data["error"]),
                "type": "upstream_error"}}, status_code=getattr(inner, "status_code", 500))
        try:
            ch = (data.get("choices") or [{}])[0].get("message") or {}
        except Exception:
            ch = {}
        text = ch.get("content") or ""
        if isinstance(text, list):
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        return JSONResponse(_responses_payload(text, ch.get("tool_calls"),
                                               model_name, data.get("usage"), rid))

    # ---- 流式 ----
    status_code = getattr(inner, "status_code", 200)
    if status_code >= 400:
        return inner
    inner_iter = getattr(inner, "body_iterator", None)

    async def gen():
        seq = 0

        def ev(obj):
            nonlocal seq
            obj = dict(obj)
            obj["sequence_number"] = seq
            seq += 1
            return _sse_resp_event(obj)

        created = int(time.time())
        base_resp = {"id": rid, "object": "response", "created_at": created,
                     "status": "in_progress", "model": model_name,
                     "output": [], "parallel_tool_calls": True,
                     "tool_choice": "auto", "tools": [], "error": None,
                     "incomplete_details": None, "instructions": None,
                     "metadata": {}, "temperature": None, "top_p": None,
                     "max_output_tokens": None, "previous_response_id": None,
                     "reasoning": {"effort": None, "summary": None}}
        yield ev({"type": "response.created", "response": base_resp})
        yield ev({"type": "response.in_progress", "response": base_resp})

        text_parts = []
        item_added = False
        msg_id = _resp_id("msg_")
        tools_by_index = {}
        usage = {}
        errored = None

        def _safe_ev(obj):
            try:
                return ev(obj)
            except Exception:
                return b""

        try:
            if inner_iter is not None:
                async for chunk in inner_iter:
                    if isinstance(chunk, (bytes, bytearray)):
                        chunk = chunk.decode("utf-8", "ignore")
                    for line in str(chunk).splitlines():
                        line = line.strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            obj = json.loads(payload)
                        except Exception:
                            continue
                        if isinstance(obj, dict) and obj.get("error"):
                            errored = (obj.get("error") or {}).get("message") or str(obj["error"])
                            break
                        if obj.get("usage"):
                            usage = obj["usage"]
                        try:
                            choice = (obj.get("choices") or [{}])[0]
                        except Exception:
                            continue
                        delta = choice.get("delta") or {}
                        piece = delta_text(delta)
                        if piece:
                            if not item_added:
                                item_added = True
                                yield _safe_ev({"type": "response.output_item.added",
                                                "output_index": 0,
                                                "item": {"type": "message", "id": msg_id,
                                                         "status": "in_progress",
                                                         "role": "assistant",
                                                         "content": []}})
                            text_parts.append(piece)
                            yield _safe_ev({"type": "response.output_text.delta",
                                            "item_id": msg_id, "output_index": 0,
                                            "content_index": 0, "delta": piece})
                        for tc in (delta.get("tool_calls") or []):
                            idx = tc.get("index", 0)
                            slot = tools_by_index.setdefault(idx, {"id": "", "name": "",
                                                                   "arguments": ""})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"]
            else:
                raw = getattr(inner, "body", b"") or b""
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    data = {}
                if isinstance(data, dict) and data.get("error"):
                    errored = (data.get("error") or {}).get("message") or str(data["error"])
                else:
                    ch = (data.get("choices") or [{}])[0].get("message") or {}
                    text = ch.get("content") or ""
                    if isinstance(text, list):
                        text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
                    if text:
                        if not item_added:
                            item_added = True
                            yield _safe_ev({"type": "response.output_item.added",
                                            "output_index": 0,
                                            "item": {"type": "message", "id": msg_id,
                                                     "status": "in_progress",
                                                     "role": "assistant", "content": []}})
                        text_parts.append(text)
                        yield _safe_ev({"type": "response.output_text.delta",
                                        "item_id": msg_id, "output_index": 0,
                                        "content_index": 0, "delta": text})
                    for i, c in enumerate(ch.get("tool_calls") or []):
                        fn = c.get("function") or {}
                        tools_by_index[i] = {"id": c.get("id") or _resp_id("call_"),
                                             "name": fn.get("name") or "",
                                             "arguments": fn.get("arguments") or "{}"}
                    usage = data.get("usage") or {}
        except Exception as exc:  # noqa: BLE001
            dbg("RESPONSES-STREAM-ERR", str(exc)[:200])
            errored = str(exc)

        full_text = "".join(text_parts)
        if errored:
            yield _safe_ev({"type": "response.failed", "response": dict(
                base_resp, status="failed", error={"message": errored, "code": "upstream_error"})})
            return

        if item_added:
            yield _safe_ev({"type": "response.output_text.done",
                            "item_id": msg_id, "output_index": 0,
                            "content_index": 0, "text": full_text})
            yield _safe_ev({"type": "response.output_item.done", "output_index": 0,
                            "item": {"type": "message", "id": msg_id,
                                     "status": "completed", "role": "assistant",
                                     "content": [{"type": "output_text", "text": full_text,
                                                   "annotations": []}]}})

        out_items = []
        if item_added:
            out_items.append({"type": "message", "id": msg_id, "status": "completed",
                              "role": "assistant",
                              "content": [{"type": "output_text", "text": full_text,
                                            "annotations": []}]})
        for idx in sorted(tools_by_index):
            s = tools_by_index[idx]
            item = {"type": "function_call", "id": _resp_id("fc_"),
                    "call_id": s["id"] or _resp_id("call_"),
                    "name": s["name"], "arguments": s["arguments"] or "{}",
                    "status": "completed"}
            out_items.append(item)
            yield _safe_ev({"type": "response.output_item.done",
                            "output_index": len(out_items) - 1, "item": item})

        final_resp = dict(base_resp, status="completed", output=out_items,
                          output_text=full_text, usage=_usage_to_responses(usage))
        yield _safe_ev({"type": "response.completed", "response": final_resp})

    return StreamingResponse(gen(), media_type="text/event-stream")


if __name__ == "__main__":
    import socket

    import uvicorn

    port = int(os.environ.get("PORT", "8787"))
    if not load_token():
        print("!! 没有找到 token：请把 JWT 写进 token.txt，或设置 GENAI_TOKEN")
    else:
        print("token:", token_state())
    print("提示：token.txt 改动后自动生效，无需重启代理")

    # 优先双栈监听：OpenCode(Bun) 连 127.0.0.1 时可能落到 IPv6。
    # 某些系统禁用了 IPv6，要能退化为纯 IPv4，否则整个代理起不来。
    sock = None
    try:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s6.bind(("::", port))
        s6.setblocking(False)
        sock = s6
        print(f"listening on [::]:{port}  (IPv4 + IPv6)")
    except OSError as ex:
        print(f"IPv6 双栈监听失败（{ex}），退化为 IPv4 0.0.0.0:{port}")
        s4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.bind(("0.0.0.0", port))
        s4.setblocking(False)
        sock = s4
        print(f"listening on 0.0.0.0:{port}  (IPv4)")

    # access_log 关掉：每个请求一行会无限长，请求详情已经在 debug.log 里。
    # timeout_keep_alive 调大：默认 5 秒就关空闲连接，客户端复用到正被关闭的连接
    # 时会偶发 ECONNRESET（Bun/OpenCode 上表现为“连接被意外关闭”）。
    server = uvicorn.Server(uvicorn.Config(app, access_log=False,
                                          timeout_keep_alive=75))
    app.state.server = server
    server.run(sockets=[sock])
if __name__ == "__main__":
    import socket

    import uvicorn

    port = int(os.environ.get("PORT", "8787"))
    if not load_token():
        print("!! 没有找到 token：请把 JWT 写进 token.txt，或设置 GENAI_TOKEN")
    else:
        print("token:", token_state())
    print("提示：token.txt 改动后自动生效，无需重启代理")

    # 优先双栈监听：某些客户端连 127.0.0.1 时可能落到 IPv6。
    # 某些系统禁用了 IPv6，要能退化为纯 IPv4，否则整个代理起不来。
    sock = None
    try:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s6.bind(("::", port))
        s6.setblocking(False)
        sock = s6
        print(f"listening on [::]:{port}  (IPv4 + IPv6)")
    except OSError as ex:
        print(f"IPv6 双栈监听失败（{ex}），退化为 IPv4 0.0.0.0:{port}")
        s4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.bind(("0.0.0.0", port))
        s4.setblocking(False)
        sock = s4
        print(f"listening on 0.0.0.0:{port}  (IPv4)")

    # access_log 关掉：每个请求一行会无限长，请求详情已经在 debug.log 里。
    # timeout_keep_alive 调大：默认 5 秒就关空闲连接，客户端复用到正被关闭的连接
    # 时会偶发 ECONNRESET（客户端上表现为“连接被意外关闭”）。
    server = uvicorn.Server(uvicorn.Config(app, access_log=False,
                                          timeout_keep_alive=75))
    app.state.server = server
    server.run(sockets=[sock])
