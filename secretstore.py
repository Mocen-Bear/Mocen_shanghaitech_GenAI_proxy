"""把账号密码存在本机，用 Windows DPAPI 加密（只有当前 Windows 用户能解密）。

为什么不用明文：密码一旦明文落盘，同目录的 config、日志、截图、备份都可能把它带出去。
为什么不用自定义对称加密：自己写的 AES 密钥同样要落盘，等于没加密。
DPAPI（CRYPTPROTECT）是操作系统级、绑定用户登录凭据，是 Windows 上不引入第三方库的最优解。

模块加载时**绝不读日志、绝不打印密码**。
"""
import base64
import ctypes
import ctypes.wintypes as wt
import json
import os

CRYPTPROTECT_UI_FORBIDDEN = 0x01


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


class _Crypt32:
    def __init__(self):
        self.crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(DATA_BLOB), wt.LPCWSTR, ctypes.POINTER(DATA_BLOB),
            ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(DATA_BLOB)]
        self.crypt32.CryptProtectData.restype = wt.BOOL
        self.crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DATA_BLOB), ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(DATA_BLOB),
            ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(DATA_BLOB)]
        self.crypt32.CryptUnprotectData.restype = wt.BOOL
        self.kernel32.LocalFree.argtypes = [wt.HLOCAL]
        self.kernel32.LocalFree.restype = wt.HLOCAL

    @staticmethod
    def _blob(data: bytes) -> DATA_BLOB:
        buf = ctypes.create_string_buffer(data, len(data))
        return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    def protect(self, data: bytes, entropy: bytes = b"") -> bytes:
        blin = self._blob(data)
        ent = self._blob(entropy) if entropy else DATA_BLOB(0, None)
        blout = DATA_BLOB()
        if not self.crypt32.CryptProtectData(
                ctypes.byref(blin), "genai-proxy", ctypes.byref(ent),
                None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blout)):
            raise OSError(ctypes.get_last_error(), "CryptProtectData 失败")
        try:
            return ctypes.string_at(blout.pbData, blout.cbData)
        finally:
            self.kernel32.LocalFree(blout.pbData)

    def unprotect(self, data: bytes, entropy: bytes = b"") -> bytes:
        blin = self._blob(data)
        ent = self._blob(entropy) if entropy else DATA_BLOB(0, None)
        blout = DATA_BLOB()
        if not self.crypt32.CryptUnprotectData(
                ctypes.byref(blin), None, ctypes.byref(ent),
                None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blout)):
            raise OSError(ctypes.get_last_error(), "CryptUnprotectData 失败（换了 Windows 账户或文件被拷到别的机器）")
        try:
            return ctypes.string_at(blout.pbData, blout.cbData)
        finally:
            self.kernel32.LocalFree(blout.pbData)


_C32 = None


def _c32():
    global _C32
    if _C32 is None:
        _C32 = _Crypt32()
    return _C32


HER_E = b"genai-proxy/secrets/v1"


def save(path: str, obj: dict) -> None:
    """加密保存 dict 到 path（原子写：先写临时文件再替换）。"""
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    enc = _c32().protect(raw, HER_E)
    blob = base64.b64encode(enc)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(b"DPAPI1\n" + blob)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def load(path: str) -> dict:
    try:
        with open(path, "rb") as f:
            head = f.readline()
            rest = f.read()
        if head.strip() != b"DPAPI1":
            return {}
        raw = _c32().unprotect(base64.b64decode(rest), HER_E)
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        return {}
