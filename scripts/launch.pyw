"""开机自启的入口：确保「代理」和「自动续期」各有一个在跑。

由启动文件夹里的快捷方式调用（无窗口）。也可以手动双击。
日志：boot.log
"""
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
LOG = os.path.join(HERE, "boot.log")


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


def port_open(port, host="127.0.0.1"):
    s = socket.socket()
    s.settimeout(0.4)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def proxy_healthy(timeout=5):
    """端口开着不代表能用：要 /health 回 proxy=up。"""
    import json
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8787/health", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("proxy") == "up"
    except Exception:
        return False


def pythonw():
    return sys.executable.replace("python.exe", "pythonw.exe")


def tray_stale(max_minutes=20):
    """托盘每 5 分钟写一次状态；超过 20 分钟没更新，多半是卡在某次续期里了。"""
    import json
    try:
        with open(os.path.join(HERE, "tray_status.json"), encoding="utf-8") as f:
            data = json.load(f)
        t = time.mktime(time.strptime(data["time"], "%Y-%m-%d %H:%M:%S"))
        return (time.time() - t) > max_minutes * 60
    except Exception:
        return False          # 读不到就当正常，宁可不动也不要误杀


def _port_pid(port):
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


def _restart_tray(reason):
    """只结束确实是本托盘（pythonw 跑 .pyw）的进程，避免误杀占用 47811 的其它程序。"""
    pid = _port_pid(47811)
    if not pid:
        return False
    try:
        ps = ('(Get-CimInstance Win32_Process -Filter "ProcessId=%d").CommandLine' % pid)
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=15).stdout.lower()
    except Exception:
        out = ""
    if "pythonw.exe" not in out or ".pyw" not in out:
        log("47811 被其它程序占用（PID %d），不擅自结束" % pid)
        return False
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, text=True, timeout=15)
        log("已结束卡死的托盘进程 %d（%s）" % (pid, reason))
        return True
    except Exception as e:
        log("结束托盘进程失败：%s" % e)
        return False


def spawn(script, out_name):
    out_path = os.path.join(HERE, out_name)
    try:
        if os.path.exists(out_path) and os.path.getsize(out_path) > 5 * 1024 * 1024:
            if os.path.exists(out_path + ".1"):
                os.remove(out_path + ".1")
            os.rename(out_path, out_path + ".1")
    except Exception:
        pass
    out = open(out_path, "a", encoding="utf-8", buffering=1)
    subprocess.Popen([pythonw(), os.path.join(HERE, script)], cwd=HERE,
                     stdout=out, stderr=subprocess.STDOUT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def main():
    # 1) 代理
    if proxy_healthy():
        log("代理已在运行且健康（8787）")
    else:
        if port_open(8787):
            # 端口被占用但健康检查不通：交给托盘去强制重启，这里先记录
            log("代理端口在但 /health 不通（可能刚启动或已卡死），交给托盘处理")
        else:
            spawn("proxy.py", "proxy.out.log")
            for _ in range(40):
                time.sleep(0.5)
                if proxy_healthy():
                    break
            log("代理已启动" if proxy_healthy() else "代理启动失败，见 proxy.out.log")

    # 2) 自动续期（它自己有单实例锁）
    if port_open(47811):
        if tray_stale():
            log("托盘状态超过 20 分钟没更新，判定卡死，重启")
            if _restart_tray("状态过期"):
                time.sleep(2)
                spawn("自动续期.pyw", "tray.out.log")
                time.sleep(3)
                log("托盘已重新拉起" if port_open(47811) else "托盘重启失败，见 tray.out.log")
            else:
                log("托盘状态偏旧，但无法安全重启，先观察")
        else:
            log("自动续期已在运行（47811）")
    else:
        spawn("自动续期.pyw", "tray.out.log")
        time.sleep(2)
        log("自动续期已拉起" if port_open(47811) else "自动续期启动失败，见 tray.out.log")


if __name__ == "__main__":
    main()
