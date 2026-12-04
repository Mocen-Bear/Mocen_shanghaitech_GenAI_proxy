"""自测：DPAPI 加密写入 -> 读出 -> 文件里看不到明文。"""
import os
import tempfile

import secretstore

obj = {"username": "张三", "password": "P@ssw0rd-秘密"}
p = os.path.join(tempfile.gettempdir(), "genai-proxy-test", "_ss_test.bin")
os.makedirs(os.path.dirname(p), exist_ok=True)

secretstore.save(p, obj)
raw = open(p, "rb").read()
got = secretstore.load(p)

print("文件头:", raw[:7])
print("读出正确:", got == obj)
print("明文泄漏:", ("P@ssw0rd" in raw.decode("latin-1")) or ("秘密" in raw.decode("latin-1")))
print("文件字节数:", len(raw))
os.remove(p)
raise SystemExit(0 if got == obj else 1)
