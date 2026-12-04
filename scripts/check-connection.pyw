import json
import os
from pathlib import Path
from tkinter import Tk, Label, Button, StringVar
from urllib.request import build_opener, ProxyHandler
import webbrowser


def check():
    try:
        with build_opener(ProxyHandler({})).open('http://127.0.0.1:8787/health', timeout=2) as r:
            token = json.load(r)['token']
        if not token.get('present'):
            text = '代理在运行，但没有配置凭证。'
        elif token.get('expired'):
            text = '代理在运行，但凭证已过期。网页登录不会自动同步到代理。'
        elif token.get('expiresInHours') is None:
            text = '代理在运行，但无法读出凭证的到期时间。'
        else:
            text = '代理在运行，凭证标注的到期时间：' + str(token.get('expiresAt')) + '。\n回到 Agent 发「只回复 OK」验证。'
    except (OSError, ValueError, KeyError, TypeError):
        text = '没有读到本机代理状态。请先确认项目里的 proxy.py 正在运行。'
    status.set(text)


if __name__ == '__main__':
    root = Tk()
    root.title('检查 Agent 连接')
    status = StringVar(root)
    Label(root, textvariable=status, wraplength=440, padx=20, pady=16).pack()
    Button(root, text='打开学校 WebChat', command=lambda: webbrowser.open('https://genai.shanghaitech.edu.cn/dialogue')).pack(fill='x', padx=14)
    Button(root, text='打开项目文件夹', command=lambda: os.startfile(str(Path(__file__).resolve().parent))).pack(fill='x', padx=14)
    Button(root, text='重新检查', command=check).pack(fill='x', padx=14, pady=8)
    check()
    root.mainloop()
