"""双击这个文件 → 打开浏览器让你登录一次，token 自动写入 token.txt。

（用 python.exe 启动，方便你看到进度文字。）
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

exe = sys.executable.replace("pythonw.exe", "python.exe")
subprocess.run([exe, os.path.join(HERE, "login_once.py")],
               cwd=HERE, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
