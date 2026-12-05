"""双击此文件 = 打开控制台，登录一次，token 自动写入 token.txt。

用 python.exe 运行，方便你看到控制台输出。"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(os.path.dirname(HERE))

exe = sys.executable.replace("pythonw.exe", "python.exe")
subprocess.run([exe, os.path.join(os.path.dirname(HERE), "login_once.py")],
               cwd=os.path.dirname(HERE), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
