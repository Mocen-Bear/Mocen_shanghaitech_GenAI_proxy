"""离线验证托盘的续期失败退避：不会每 5 分钟硬试、也不会把登录窗口刷屏。

把联网/开浏览器/写真实状态的函数全部替换成桩，只在内存里跑逻辑。
"""
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("tray", os.path.join(HERE, "自动续期.pyw"))
tray = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tray)

TMP = tempfile.mkdtemp(prefix="genai_tray_")
tray.LOG_PATH = os.path.join(TMP, "t.log")
tray.STATUS_PATH = os.path.join(TMP, "status.json")

# ---- 桩：不联网、不开浏览器、不弹窗 ----
calls = {"refresh": 0, "login": 0, "notify": 0}


def fake_refresh_now(manual=False):
    calls["refresh"] += 1
    return False          # 永远失败，模拟会话彻底失效


class FakeIcon:
    def notify(self, *a, **k):
        calls["notify"] += 1


tray.refresh_now = fake_refresh_now
tray._ask_login = lambda icon=None: calls.__setitem__("login", calls["login"] + 1)
tray._proxy_health = lambda timeout=6: True
tray._port_open = lambda port, host="127.0.0.1": False
tray._spawn = lambda *a, **k: None
tray.token_refresh.sso_alive = lambda *a, **k: True
tray.tokenutil.hours_left = lambda tok: 1.0     # 剩余 1 小时 -> need=True
tray.tokenutil.read_token = lambda: "x"

# 起点：距离上次完整续期很久，确保第一轮就要续
tray._LAST_FULL[0] = 0.0
tray._FAILS[0] = 0
tray._NEXT_TRY[0] = 0.0
tray._LAST_NOTIFY[0] = 0.0
tray._LAST_LOGIN_PROMPT[0] = 0.0
tray._LAST_WARN[0] = 0.0

icon = FakeIcon()

# 第 1 轮：失败 -> 计数 1，进入 5 分钟退避，不弹登录（未达阈值）
tray._cycle(icon)
r1 = (calls["refresh"], tray._FAILS[0], tray._NEXT_TRY[0] > 0)
print("第1轮 失败:", r1)

# 第 2 轮（立即）：应处于退避，不再尝试
tray._cycle(icon)
r2 = (calls["refresh"], tray._FAILS[0])
print("第2轮 退避中不再试:", r2)

# 退避到期后第 3 轮：再试一次 -> 失败 2 次，弹一次登录
tray._NEXT_TRY[0] = 0.0
tray._cycle(icon)
r3 = (calls["refresh"], tray._FAILS[0], calls["login"])
print("第3轮 到期重试+首次弹登录:", r3)

# 第 4 轮（立即）：仍在退避，且 30 分钟内不再弹登录
tray._cycle(icon)
r4 = (calls["refresh"], calls["login"], tray._NEXT_TRY[0] > 0)
print("第4轮 不重复弹登录:", r4)

# 成功一次后应清零退避
tray._NEXT_TRY[0] = 0.0
tray.refresh_now = lambda manual=False: True
tray.tokenutil.hours_left = lambda tok: 24.0
tray._cycle(icon)
r5 = (tray._FAILS[0], tray._NEXT_TRY[0], tray.tokenutil.hours_left("x"))
print("成功后清零:", r5)

ok = (r1 == (1, 1, True) and r2 == (1, 1) and r3 == (2, 2, 1)
      and r4 == (2, 1, True) and r5 == (0, 0.0, 24.0))
print("=== 退避逻辑:", "通过" if ok else "失败", "===")
sys.exit(0 if ok else 1)
