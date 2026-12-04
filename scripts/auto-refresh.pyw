"""自动续期守护（托盘版）：常驻右下角，显示凭证剩余时间，异常时弹通知。

双击运行。托盘菜单：立即续期 / 重新登录 / 打开日志 / 退出。
日志：token_refresh.log
"""
import json
import os
import subprocess
import sys
import threading
import time
import traceback

import tokenutil
import token_refresh

INTERVAL_MIN = 5         # 每 5 分钟巡检一次（同时给学校会话保活）
RENEW_BELOW_HOURS = 6    # 剩余不足 6 小时就换
FORCE_REFRESH_HOURS = 6  # 即使不快到期，也每 6 小时完整走一次 OAuth 续期
FAILS_BEFORE_PROMPT = 2  # 连续失败几次才打扰你

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "token_refresh.log")
STATUS_PATH = os.path.join(HERE, "tray_status.json")


def _rotate(path, max_bytes=2 * 1024 * 1024, keep=2):
    try:
        if not os.path.exists(path) or os.path.getsize(path) < max_bytes:
            return
        for i in range(keep - 1, 0, -1):
            src, dst = "%s.%d" % (path, i), "%s.%d" % (path, i + 1)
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


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        _rotate(LOG_PATH)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


_LAST_LOG = {}


def log_throttled(key, msg, every=3600):
    """同样的状态每小时只记一次，避免 5 分钟一条把日志刷满。"""
    now = time.time()
    if now - _LAST_LOG.get(key, 0) >= every:
        _LAST_LOG[key] = now
        log(msg)


def write_status(**kw):
    """给 /health 和排障用的小状态文件；写失败不影响主流程。"""
    try:
        data = {"time": time.strftime("%Y-%m-%d %H:%M:%S")}
        data.update(kw)
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, STATUS_PATH)
    except Exception:
        pass


# ------------------------------------------------------------------ 托盘
def _make_icon(color):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((6, 6, 58, 58), fill=color)
    d.ellipse((24, 24, 40, 40), fill=(255, 255, 255, 235))
    return img


GREEN = (46, 204, 113, 255)   # 正常
ORANGE = (243, 156, 18, 255)  # 即将到期 / 正在续
RED = (231, 76, 60, 255)      # 失败 / 需要登录
GRAY = (149, 165, 166, 255)   # 启动中


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.left = None
        self.text = "启动中…"
        self.color = GRAY

    def set(self, left, text, color):
        with self.lock:
            self.left, self.text, self.color = left, text, color

    def get(self):
        with self.lock:
            return self.left, self.text, self.color


STATE = State()
STOP = threading.Event()


def _fmt(left):
    return "未知" if left is None else "%.1f 小时" % left


def refresh_now(manual=False):
    """执行一次续期，返回是否成功。"""
    import token_refresh
    STATE.set(STATE.get()[0], "正在续期…", ORANGE)
    code, _ = token_refresh.refresh()
    left = tokenutil.hours_left(tokenutil.read_token())
    if code == 0:
        STATE.set(left, "剩余 %s" % _fmt(left), GREEN if (left or 0) >= RENEW_BELOW_HOURS else ORANGE)
        log("续期成功，剩余 %s" % _fmt(left))
        return True
    STATE.set(left, "续期失败（需登录）", RED)
    log("续期失败，剩余 %s" % _fmt(left))
    return False


# ------------------------------------------------------------------ 工作线程
_HEARTBEAT = [0.0]   # 最近一次巡检完成的时间
_IN_CYCLE = [False]  # 是否正在巡检（避免重复拉起）
_WORKER_ALIVE = [False]


def _cycle(icon):
    """一次完整巡检：代理看护 → 会话保活/检测 → 按需续期。"""
    # 1) 代理看护：端口在不算数，要 /health 能回；卡死则强制重启
    healthy = _proxy_health()
    if not healthy and _port_open(8787):
        time.sleep(2)
        healthy = _proxy_health()
    if not healthy:
        if _port_open(8787):
            log("代理端口在但 /health 不通，判定为卡死，强制重启")
            _kill_port(8787)
            time.sleep(1)
        log("检测到代理未在运行，尝试拉起")
        _spawn("proxy.py", "proxy.out.log")
        for _ in range(15):
            time.sleep(1)
            if _proxy_health():
                break
        healthy = _proxy_health()
        if healthy:
            log("代理已重新拉起")
            try:
                icon.notify("代理已自动重启", "GenAI 反代")
            except Exception:
                pass
        else:
            log("代理拉起失败，见 proxy.out.log")
            try:
                icon.notify("代理没起来，见 proxy.out.log", "GenAI 反代")
            except Exception:
                pass

    # 2) 会话保活 + 提前发现失效（只带 cookie，开销很小）
    alive = token_refresh.sso_alive()
    left = tokenutil.hours_left(tokenutil.read_token())
    need = left is None or left < RENEW_BELOW_HOURS

    # 每 6 小时完整续期一次：不能只靠 cookie GET 保活，
    # 否则会话真失效时可能一直“看起来正常”，直到 token 到期才暴露。
    force = (time.time() - _LAST_FULL[0]) > FORCE_REFRESH_HOURS * 3600
    if force and alive is not False:
        need = True
        log_throttled("force", "已超过 %d 小时没完整续期，本轮强制续一次（验证会话真能用）"
                      % FORCE_REFRESH_HOURS, 3600)

    cooling = need and time.time() < _NEXT_TRY[0]

    if cooling:
        # 连续续期失败后退避，别每 5 分钟硬试一次：
        # 既会把登录窗口刷屏，也可能触发学校侧的风控/限流。
        mins = max(1, int((_NEXT_TRY[0] - time.time()) / 60))
        STATE.set(left, "续期失败，%d 分钟后再试" % mins, RED)
        log_throttled("cool", "连续失败 %d 次，%d 分钟后再试" % (_FAILS[0], mins), 1800)
    elif alive is False and not need:
        # 会话没了，但 token 还能用一阵：提前提醒，别等到过期才发现
        STATE.set(left, "登录态已失效，剩余 %s" % _fmt(left), ORANGE)
        log_throttled("dead", "学校会话已失效，但 token 仍可用 %s；到期前请重新登录" % _fmt(left))
        if time.time() - _LAST_WARN[0] > 3600:
            _LAST_WARN[0] = time.time()
            try:
                icon.notify("学校登录会话已失效。token 还能用到 %s，请抽空重新登录"
                            % _fmt(left), "GenAI 凭证")
            except Exception:
                pass
    elif not need:
        _FAILS[0] = 0          # 状态正常就清零，之前失败的历史不再影响后续
        _NEXT_TRY[0] = 0.0
        STATE.set(left, "剩余 %s" % _fmt(left),
                  GREEN if (left or 0) >= 12 else ORANGE)
        log_throttled("ok", "状态正常，剩余 %s，会话%s"
                      % (_fmt(left), "有效" if alive else "未知"))

    if need and not cooling:
        log("剩余 %s，开始续期" % _fmt(left))
        ok = refresh_now()
        if ok:
            _FAILS[0] = 0
            _NEXT_TRY[0] = 0.0
            _LAST_FULL[0] = time.time()
            left = tokenutil.hours_left(tokenutil.read_token())
            try:
                icon.notify("凭证已续期，剩余 %s" % _fmt(left), "GenAI 凭证")
            except Exception:
                pass
        else:
            _FAILS[0] += 1
            wait = min(3600, 300 * (2 ** (_FAILS[0] - 1)))   # 5→10→20→40→60 分钟封顶
            _NEXT_TRY[0] = time.time() + wait
            log("续期失败（连续 %d 次），%d 分钟后再试" % (_FAILS[0], wait // 60))
            STATE.set(left, "续期失败，%d 分钟后再试" % (wait // 60), RED)
            # 提醒和弹登录窗口各自限频，避免人不在时堆出一串浏览器
            now = time.time()
            if now - _LAST_NOTIFY[0] >= 1800:
                _LAST_NOTIFY[0] = now
                try:
                    icon.notify("续期失败（连续 %d 次），可能需要重新登录" % _FAILS[0],
                                "GenAI 凭证")
                except Exception:
                    pass
            # 登录窗口单独计时：只在真正要弹的时候才“消耗”这 30 分钟
            if _FAILS[0] >= FAILS_BEFORE_PROMPT and now - _LAST_LOGIN_PROMPT[0] >= 1800:
                _LAST_LOGIN_PROMPT[0] = now
                _ask_login(icon)

    write_status(ssoAlive=alive, tokenHours=left, needsRenew=need,
                 cooling=cooling, fails=_FAILS[0],
                 proxy="up" if healthy else "down")


def _token_mtime():
    try:
        return os.path.getmtime(tokenutil.TOKEN_FILE)
    except Exception:
        return 0.0


_FAILS = [0]
_LAST_WARN = [0.0]
# 上次完整续期成功的时间：直接用 token.txt 的写入时间，
# 这样托盘重启后不会立刻又强制续一次（避免反复启动/崩溃时把 OAuth 打成风暴）。
_LAST_FULL = [_token_mtime()]
_NEXT_TRY = [0.0]          # 连续失败后的下次允许重试时间（指数退避）
_LAST_NOTIFY = [0.0]       # 上次弹“续期失败”通知的时间
_LAST_LOGIN_PROMPT = [0.0]  # 上次弹登录窗口的时间


def worker(icon):
    """巡检循环。任何单次异常都只记日志，绝不让线程退出。

    之前这里因为少 import 一个模块，线程启动即崩、而且没有任何提示，
    结果“看起来在跑，其实什么都没做”——所以现在每轮都兜住异常。
    """
    _WORKER_ALIVE[0] = True
    try:
        while not STOP.is_set():
            _IN_CYCLE[0] = True
            try:
                _cycle(icon)
                _HEARTBEAT[0] = time.time()
            except Exception:
                log("巡检异常（已捕获，下轮继续）：\n" + traceback.format_exc())
                time.sleep(20)
            finally:
                _IN_CYCLE[0] = False

            # 分片睡眠，方便退出/立即续期
            for _ in range(INTERVAL_MIN * 2):
                if STOP.wait(30):
                    return
    finally:
        _WORKER_ALIVE[0] = False


def _spawn(script, out_name):
    out_path = os.path.join(HERE, out_name)
    try:
        if os.path.exists(out_path) and os.path.getsize(out_path) > 5 * 1024 * 1024:
            if os.path.exists(out_path + ".1"):
                os.remove(out_path + ".1")
            os.rename(out_path, out_path + ".1")
    except Exception:
        pass
    out = open(out_path, "a", encoding="utf-8", buffering=1)
    exe = sys.executable.replace("python.exe", "pythonw.exe")
    subprocess.Popen([exe, os.path.join(HERE, script)], cwd=HERE,
                     stdout=out, stderr=subprocess.STDOUT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _port_open(port, host="127.0.0.1"):
    import socket
    s = socket.socket()
    s.settimeout(0.4)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def _proxy_health(timeout=6):
    """不只看端口：能回 /health 且 proxy=up 才算活着。

    端口开着但事件循环卡死、进程半死的情况，只看端口是发现不了的。"""
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8787/health", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("proxy") == "up"
    except Exception:
        return False


def _port_pid(port):
    """找出占用某端口（LISTENING）的进程号，找不到返回 None。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    suffix = ":%d" % port
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(suffix) and parts[3].upper() == "LISTENING":
            try:
                return int(parts[4])
            except Exception:
                continue
    return None


def _kill_port(port):
    """只结束确实是本代理的进程。

    8787 万一被别的程序占用，直接 taskkill 会误杀无关进程，
    所以先核对命令行里有没有 proxy.py。"""
    pid = _port_pid(port)
    if not pid:
        return False
    try:
        ps = ("(Get-CimInstance Win32_Process -Filter \"ProcessId=%d\")"
              ".CommandLine" % pid)
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception:
        out = ""
    if "proxy.py" not in out.lower():
        log("端口 %d 被其它程序占用（PID %d，命令行：%s），不擅自结束"
            % (port, pid, (out or "未知")[:120]))
        return False
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, text=True, timeout=15)
        log("已结束卡死的代理进程 %d" % pid)
        return True
    except Exception as e:
        log("结束代理进程失败：%s" % e)
        return False


def _ask_login(icon=None):
    # 登录窗口自带单实例锁（47812）：已经开着就不再叠一个，避免人不在时堆一串浏览器
    if _port_open(47812):
        log("登录窗口已经开着，不再重复打开")
        return
    log("打开登录窗口，等待人工登录……")
    exe = sys.executable.replace("pythonw.exe", "python.exe")
    try:
        subprocess.Popen([exe, os.path.join(HERE, "login_once.py")], cwd=HERE,
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    except Exception as e:
        log("打开登录窗口失败：%s" % e)


# ------------------------------------------------------------------ 主程序
def main():
    if not _acquire_lock():
        log("已经有一个自动续期在运行，本次退出")
        return

    log("自动续期（托盘版）启动")
    # 一启动就先写一次状态：避免开机时快捷方式和计划任务同时跑 启动.pyw，
    # 拿着上次遗留的旧 tray_status.json 把刚起来的托盘误判成“卡死”。
    write_status(ssoAlive=None, note="starting")

    try:
        import pystray
        from pystray import MenuItem as Item, Menu
    except Exception as e:
        log("没有 pystray，退化为无界面模式：%s" % e)
        _run_headless()
        return

    left = tokenutil.hours_left(tokenutil.read_token())
    STATE.set(left, "剩余 %s" % _fmt(left), GREEN if (left or 0) >= RENEW_BELOW_HOURS else ORANGE)

    menu = Menu(
        Item("立即续期", lambda: threading.Thread(target=refresh_now, args=(True,), daemon=True).start()),
        Item(lambda item: "剩余：" + _fmt(STATE.get()[0]), None, enabled=False),
        Menu.SEPARATOR,
        Item("重新登录", lambda: threading.Thread(target=_ask_login, daemon=True).start()),
        Item("打开日志", lambda: os.startfile(LOG_PATH) if os.path.exists(LOG_PATH) else None),
        Menu.SEPARATOR,
        Item("退出", lambda: _quit()),
    )
    icon = pystray.Icon("genai_token", _make_icon(STATE.get()[2]),
                        "GenAI 凭证：%s" % STATE.get()[1], menu)
    _ICON[0] = icon

    _HEARTBEAT[0] = time.time()
    threading.Thread(target=worker, args=(icon,), daemon=True).start()
    _ticker(icon)
    icon.run()


_ICON = [None]


def _ticker(icon):
    """同步托盘图标，并看护巡检线程（它要是意外死了就再拉一个）。"""
    def run():
        while not STOP.is_set():
            left, text, color = STATE.get()
            try:
                icon.icon = _make_icon(color)
                icon.title = "GenAI 凭证：%s" % text
            except Exception:
                pass

            # 巡检线程看护：超过 3 个周期没动静、且线程确实不在了，才重新拉起
            stale = time.time() - _HEARTBEAT[0] > 3 * INTERVAL_MIN * 60
            if stale and not _IN_CYCLE[0] and not _WORKER_ALIVE[0]:
                log("巡检线程像是不动了，重新拉起一个")
                _HEARTBEAT[0] = time.time()
                threading.Thread(target=worker, args=(icon,), daemon=True).start()
            STOP.wait(2)
    threading.Thread(target=run, daemon=True).start()


def _quit():
    STOP.set()
    try:
        if _LOCK:
            _LOCK.close()
    except Exception:
        pass
    if _ICON[0]:
        try:
            _ICON[0].stop()
        except Exception:
            pass


def _acquire_lock():
    global _LOCK
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 47811))
        s.listen(8)
        _LOCK = s
        # 必须把连接接掉：只听不 accept 会把 backlog 塞满，
        # 之后 启动.pyw / 看护任务来探测时连不上，会误判“托盘没在跑”。
        threading.Thread(target=_accept_loop, args=(s,), daemon=True).start()
        return True
    except OSError:
        return False


def _accept_loop(s):
    while not STOP.is_set():
        try:
            conn, _ = s.accept()
            conn.close()
        except OSError:
            return
        except Exception:
            time.sleep(0.2)


def _run_headless():
    """没有 pystray 时的兜底：只跑逻辑，不显示图标。"""
    write_status(ssoAlive=None, note="headless")
    last_full = _token_mtime()
    fails = 0
    next_try = 0.0
    while not STOP.is_set():
        try:
            alive = token_refresh.sso_alive()
            left = tokenutil.hours_left(tokenutil.read_token())
            force = (time.time() - last_full) > FORCE_REFRESH_HOURS * 3600
            need = left is None or left < RENEW_BELOW_HOURS or (force and alive is not False)
            if need and time.time() >= next_try:
                code, _ = token_refresh.refresh()
                if code == 0:
                    last_full = time.time()
                    fails = 0
                    next_try = 0.0
                else:
                    fails += 1
                    next_try = time.time() + min(3600, 300 * (2 ** (fails - 1)))
            write_status(ssoAlive=alive,
                         tokenHours=tokenutil.hours_left(tokenutil.read_token()),
                         fails=fails, note="headless")
        except Exception:
            log("无界面巡检异常（已捕获）：\n" + traceback.format_exc())
        if STOP.wait(INTERVAL_MIN * 60):
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        _quit()
