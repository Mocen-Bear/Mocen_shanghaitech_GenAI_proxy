"""取消开机自启：删启动文件夹快捷方式 + 删“看护”计划任务（不删除任何文件）。"""
import os
import subprocess
import sys

NAME = "GenAI反代（代理+自动续期）.lnk"
TASK = "GenAI反代看护"


def main():
    startup = os.path.join(os.environ["APPDATA"],
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    lnk = os.path.join(startup, NAME)
    removed = []
    if os.path.exists(lnk):
        os.remove(lnk)
        removed.append("启动文件夹快捷方式")

    p = subprocess.run(["schtasks", "/Delete", "/TN", TASK, "/F"],
                       capture_output=True, text=True)
    if p.returncode == 0:
        removed.append("计划任务「%s」" % TASK)

    if removed:
        _box("已取消开机自启：\n\n- " + "\n- ".join(removed) +
             "\n\n代理和自动续期如果还在运行，需要手动关闭。", "完成")
    else:
        _box("没有找到开机自启项，可能本来就没装。", "提示")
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


if __name__ == "__main__":
    sys.exit(main())
