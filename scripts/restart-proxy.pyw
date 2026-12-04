"""优雅重启代理：等在途请求跑完 → 让代理自己退出 → 再拉起来。

不要用 taskkill /F 直接杀：正在生成的回答会被切断，客户端会报
ECONNRESET（“socket connection was closed unexpectedly”）。

双击运行；或命令行 `python 重启代理.pyw`。日志写到 boot.log。
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
LOG = os.path.join(HERE, "boot.log")
HEALTH = "http://127.0.0.1:8787/health"
SHUTDOWN = "http://127.0.0.1:8787/admin/shutdown"


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1 * 1024 * 1024:
            if os.path.exists(LOG + ".1"):
                os.remove(LOG + ".1")
            os.rename(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _get_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _post_json(url, timeout=10):
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def health():
    try:
        return _get_json(HEALTH)
    except Exception:
        return None


def port_open(port=8787):
    import socket
    s = socket.socket()
    s.settimeout(0.4)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def wait_idle(timeout=180):
    """等上游没有在途请求。返回 True 表示可以安全重启。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = health()
        if h is None:
            return True          # 都连不上，本来就没在服务
        active = (h.get("stats") or {}).get("upstreamActive", 0)
        if not active:
            return True
        log("还有 %s 个上游请求在跑，等它结束……" % active)
        time.sleep(3)
    return False


def spawn():
    out_path = os.path.join(HERE, "proxy.out.log")
    try:
        if os.path.exists(out_path) and os.path.getsize(out_path) > 5 * 1024 * 1024:
            if os.path.exists(out_path + ".1"):
                os.remove(out_path + ".1")
            os.rename(out_path, out_path + ".1")
    except Exception:
        pass
    out = open(out_path, "a", encoding="utf-8", buffering=1)
    exe = sys.executable.replace("python.exe", "pythonw.exe")
    subprocess.Popen([exe, os.path.join(HERE, "proxy.py")], cwd=HERE,
                     stdout=out, stderr=subprocess.STDOUT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def main():
    force = "--force" in sys.argv[1:]
    h = health()
    if h is None:
        log("代理没在运行，直接启动")
    else:
        log("准备重启代理（版本 %s，当前在途 %s）"
            % (h.get("version"), (h.get("stats") or {}).get("upstreamActive", 0)))
        if force:
            log("--force：跳过等待在途请求（用于名额计数卡死的极端情况）")
        elif not wait_idle():
            log("等了 3 分钟仍有请求在跑，放弃本次重启（避免切断你的回答）")
            log("如果确认是名额卡死（在途一直不降），可运行：python 重启代理.pyw --force")
            return 1
        try:
            r = _post_json(SHUTDOWN)
            log("已请求优雅退出：%s" % r)
        except Exception as e:
            log("优雅退出请求失败（%s），改用普通结束" % e)
            pid = None
            try:
                out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                                     capture_output=True, text=True, timeout=10).stdout
                for line in out.splitlines():
                    p = line.split()
                    if len(p) >= 5 and p[1].endswith(":8787") and p[3].upper() == "LISTENING":
                        pid = int(p[4])
                        break
            except Exception:
                pass
            if pid:
                subprocess.run(["taskkill", "/PID", str(pid)],
                               capture_output=True, text=True, timeout=15)

        for _ in range(40):
            time.sleep(0.5)
            if not port_open():
                break
        if port_open():
            if force:
                pid = (h or {}).get("pid")
                if pid:
                    log("优雅退出没生效，--force 强制结束 PID %s" % pid)
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                   capture_output=True, text=True, timeout=15)
                    for _ in range(20):
                        time.sleep(0.5)
                        if not port_open():
                            break
            if port_open():
                log("代理没有按期退出，放弃（请稍后再试）")
                return 1
        log("代理已退出，重新启动")

    spawn()
    for _ in range(40):
        time.sleep(0.5)
        h = health()
        if h and h.get("proxy") == "up":
            log("代理已恢复：版本 %s，PID %s" % (h.get("version"), h.get("pid")))
            return 0
    log("代理重启失败，见 proxy.out.log")
    return 1


if __name__ == "__main__":
    sys.exit(main())
