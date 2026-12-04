"""设置自动登录：录入一次账号密码，用 Windows DPAPI 加密存到本机。

密码只存在 `credentials.dat` 里（DPAPI 加密，只有当前 Windows 用户能解），
不写日志、不上传、不显示明文。想改密码/清掉，再运行一次本文件即可。

双击运行。
"""
import os
import sys
import threading
import tkinter as tk
from tkinter import messagebox

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)


def main():
    import auto_login

    root = tk.Tk()
    root.title("设置自动登录（学校 GenAI 反代）")
    root.resizable(False, False)

    pad = {"padx": 12, "pady": 6}
    tk.Label(root, text="学号 / 工号：", anchor="e").grid(row=0, column=0, sticky="e", **pad)
    ent_user = tk.Entry(root, width=32)
    ent_user.grid(row=0, column=1, **pad)

    tk.Label(root, text="密码：", anchor="e").grid(row=1, column=0, sticky="e", **pad)
    ent_pwd = tk.Entry(root, width=32, show="●")
    ent_pwd.grid(row=1, column=1, **pad)

    tip = tk.Label(
        root, justify="left", fg="#555",
        text="密码用 Windows DPAPI 加密后存在本机，只有当前 Windows 账户能解密。\n"
             "不会上传、不会写进日志。遇到验证码会自动放弃并提示你手动登录。")
    tip.grid(row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(2, 8))

    status = tk.Label(root, text="", fg="#0a6", justify="left", wraplength=380)
    status.grid(row=4, column=0, columnspan=2, sticky="w", padx=12)

    cur = auto_login.load_credentials()
    if cur.get("username"):
        ent_user.insert(0, cur["username"])
        status.config(text="当前账号：%s（密码已保存，留空表示不修改）" % cur["username"], fg="#555")

    def do_save(test=False):
        user = ent_user.get().strip()
        pwd = ent_pwd.get()
        if not user:
            messagebox.showwarning("缺少账号", "请填写学号 / 工号。")
            return
        if not pwd:
            if not test and cur.get("password") and user == cur.get("username"):
                status.config(text="已保存的密码没有改动。", fg="#0a6")
                return
            messagebox.showwarning("缺少密码", "请填写密码。")
            return

        auto_login.save_credentials(user, pwd)
        ent_pwd.delete(0, "end")
        status.config(text="已保存（DPAPI 加密）。", fg="#0a6")
        if not test:
            messagebox.showinfo("已保存", "账号密码已加密保存到本机。\n"
                                          "之后登录态失效时代理会自动重新登录。")
            return

        status.config(text="正在用这个账号测试登录，请稍等…", fg="#555")
        btn_save.config(state="disabled")
        btn_test.config(state="disabled")

        def worker():
            res = {"ok": False, "reason": "未知"}
            try:
                from playwright.sync_api import sync_playwright
                import tokenutil
                with sync_playwright() as p:
                    b = p.chromium.launch(headless=True, args=["--no-proxy-server"])
                    ctx = b.new_context()
                    try:
                        res = auto_login.sso_login(ctx, timeout=90)
                        if res["ok"]:
                            tokenutil.write_json_atomic(
                                os.path.join(HERE, "state.json"), ctx.storage_state())
                            tokenutil.write_token(res["token"])
                    finally:
                        try:
                            b.close()
                        except Exception:
                            pass
            except Exception as e:
                res = {"ok": False, "reason": "error:%s: %s" % (type(e).__name__, e)}
            root.after(0, lambda: done(res))

        def done(res):
            btn_save.config(state="normal")
            btn_test.config(state="normal")
            if res["ok"]:
                status.config(text="测试成功：已登录并更新 token。", fg="#0a6")
                messagebox.showinfo("成功", "自动登录可用，token 已更新。")
            else:
                r = res["reason"]
                if r.startswith("need-captcha"):
                    msg = "登录页要求验证码——这台机器上自动登录走不通，需要你手动登录。"
                elif r.startswith("bad-password"):
                    msg = "账号或密码不对：\n" + r.split(":", 1)[-1]
                elif r.startswith("need-human"):
                    msg = "需要人工验证：\n" + r.split(":", 1)[-1]
                else:
                    msg = "测试失败：" + r
                status.config(text=msg, fg="#c00")
                messagebox.showwarning("未能自动登录", msg)

        threading.Thread(target=worker, daemon=True).start()

    btns = tk.Frame(root)
    btns.grid(row=3, column=0, columnspan=2, pady=(4, 4))
    btn_save = tk.Button(btns, text="保存", width=12, command=lambda: do_save(False))
    btn_save.pack(side="left", padx=6)
    btn_test = tk.Button(btns, text="保存并测试登录", width=16, command=lambda: do_save(True))
    btn_test.pack(side="left", padx=6)

    def do_clear():
        if not messagebox.askyesno("清除", "确定删掉本机保存的账号密码？"):
            return
        try:
            os.remove(auto_login.CRED_PATH)
        except FileNotFoundError:
            pass
        except Exception as e:
            messagebox.showerror("删除失败", str(e))
            return
        ent_pwd.delete(0, "end")
        status.config(text="已清除本机保存的账号密码。", fg="#c00")

    tk.Button(btns, text="清除", width=10, command=do_clear).pack(side="left", padx=6)

    root.mainloop()


if __name__ == "__main__":
    main()
