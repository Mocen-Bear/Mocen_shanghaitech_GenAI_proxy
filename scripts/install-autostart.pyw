"""把「开机自启」装进 Windows 启动文件夹，并注册看护计划任务。

双击运行；出现提示框即成功。看护任务若因权限失败，会单独提示。
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "GenAI反代（代理+自动续期）.lnk"
TASK = "GenAI反代看护"


def install_task(pythonw):
    """每 5 分钟检查一次代理/托盘，挂了就拉起（已在跑则跳过）。"""
    tr = '"%s" "%s"' % (pythonw, os.path.join(HERE, "启动.pyw"))
    p = subprocess.run(["schtasks", "/Create", "/TN", TASK, "/TR", tr,
                        "/SC", "MINUTE", "/MO", "5", "/F"],
                       capture_output=True, text=True)
    return p.returncode == 0, (p.stderr or p.stdout).strip()


def main():
    pythonw = sys.executable.replace("python.exe", "pythonw.exe")
    startup = os.path.join(os.environ["APPDATA"],
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    lnk = os.path.join(startup, NAME)
    ps = r'''
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut("%s")
$sc.TargetPath = "%s"
$sc.Arguments = '"%s"'
$sc.WorkingDirectory = "%s"
$sc.WindowStyle = 7
$sc.Description = "启动 GenAI 反代与凭证自动续期"
$sc.Save()
''' % (lnk, pythonw, os.path.join(HERE, "启动.pyw"), HERE)

    p = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True)
    ok = os.path.exists(lnk)

    task_ok, task_msg = install_task(pythonw)

    if ok:
        msg = ("已安装开机自启。\n\n快捷方式：\n%s\n\n" % lnk)
        msg += ("看护任务：已安装（每 5 分钟检查，挂了自动拉起）\n\n"
                if task_ok else
                "看护任务：安装失败（需要管理员权限）。\n%s\n\n" % task_msg[:300])
        msg += "下次登录 Windows 会自动启动代理和自动续期（无窗口）。\n现在要不要顺便启动一次？"
    else:
        msg = "安装失败：\n%s" % (p.stderr or p.stdout)

    if not ok:
        _box(msg, "失败")
        return 1

    if _ask(msg):
        subprocess.Popen([pythonw, os.path.join(HERE, "启动.pyw")], cwd=HERE)
    return 0


def _box(text, title):
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw()
        messagebox.showinfo(title, text)
        r.destroy()
    except Exception:
        print(text)


def _ask(text):
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw()
        ans = messagebox.askyesno("已安装", text)
        r.destroy()
        return ans
    except Exception:
        return False


if __name__ == "__main__":
    sys.exit(main())
