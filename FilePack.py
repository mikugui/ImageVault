# -*- coding: utf-8 -*-
"""
FilePack（文件加密封装）· PySide6 版
功能：
  1) 图片加密：把文件 / 文件夹压缩加密后追加到一张图片末尾（图片仍可正常打开）
  2) 普通压缩：把文件 / 文件夹压缩成 7z / zip（可选密码）
  3) 解压还原：解压普通压缩包，或直接还原伪装在图片里的内容
压缩 / 解压程序可在右上角 ⚙ 设置里自选：默认使用随软件内置的 7-Zip 官方引擎。

依赖：pillow、py7zr、pyzipper、PySide6；内置 7za.exe（7-Zip 官方命令行引擎）

许可：ImageVault Non-Commercial Source-Available License v1.0（见仓库 LICENSE）
  - 仅限非商业用途，禁止商用；
  - 禁止利用本软件绕过安全监管或从事任何违法活动；
  - 软件按现状提供，作者不承担因使用或误用产生的相关责任。
"""

import os
import sys
import json
import datetime
import re
import shutil
import secrets
import string
import tempfile
import threading
import queue
import subprocess
import time
import zlib
import ctypes
import base64
import stat
import hashlib

APP_TITLE = "FilePack"
APP_VERSION = "2.8.0"

# 支持的语言：简体中文 / 繁體中文 / English
SUPPORTED_LANGS = (("zh_CN", "简体中文"), ("zh_TW", "繁體中文"), ("en", "English"))
LANG = "zh_CN"
_TRANSLATIONS = {}          # 由文件末尾的翻译表填充

# 不再内置任何默认密码。新安装时密码库应为空，由用户自行添加密码。


def set_language(lang):
    global LANG
    if lang in [k for k, _ in SUPPORTED_LANGS]:
        LANG = lang
    else:
        LANG = "zh_CN"


def normalize_lang(lang):
    return lang if lang in [k for k, _ in SUPPORTED_LANGS] else "zh_CN"


def T(text):
    """把简体中文原文翻译成当前界面语言；没有译文时回退原文"""
    if LANG == "zh_CN":
        return text
    table = _TRANSLATIONS.get(LANG)
    if not table:
        return text
    return table.get(text, text)

# 本身已经是压缩格式的扩展名（再拿去 LZMA/Deflate 基本压不动，只会白耗时间）
ALREADY_COMPRESSED_EXT = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".3gp", ".mpg", ".mpeg",
    ".ts", ".rmvb", ".rm", ".vob",
    ".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif", ".heic", ".heif", ".avif", ".ico",
    ".mp3", ".aac", ".m4a", ".ogg", ".opus", ".flac", ".wma", ".amr",
    ".zip", ".rar", ".7z", ".bz2", ".xz", ".zst", ".gz", ".apk", ".ipa", ".jar", ".cab",
    ".lz4", ".br", ".tgz",
    ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub",
}


class Cancelled(Exception):
    """用户中途取消压缩"""
SEVENZ_SIG = b"7z\xbc\xaf\x27\x1c"
ZIP_SIG = b"PK\x03\x04"

IMG_EXT = (".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp", ".tif", ".tiff")
PDF_EXT = (".pdf",)
MEDIA_EXT = (".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg")
CARRIER_EXT = IMG_EXT + PDF_EXT + MEDIA_EXT
MTIME_KEEP = "keep"
MTIME_FIXED = "fixed"
MTIME_NOW = "now"
MTIME_NOW_TOKEN = "__NOW__"
MULTI_MAGIC = b"IVMULTI1"

# 压缩 / 解压引擎标识
ENGINE_BUILTIN = "builtin"       # 内置 7-Zip 官方命令行 7za.exe（默认，随软件打包）
ENGINE_BANDIZIP = "bandizip"     # 本机安装的 Bandizip bz.exe
ENGINE_SYSTEM7Z = "system7z"     # 本机安装的 7-Zip 7z.exe
ENGINE_INTERNAL = "internal"     # Python 内置库（py7zr / pyzipper），兼容兜底
ENGINE_ORDER = (ENGINE_BUILTIN, ENGINE_BANDIZIP, ENGINE_SYSTEM7Z, ENGINE_INTERNAL)
ENGINE_LABELS = {
    ENGINE_BUILTIN: "内置 7-Zip",
    ENGINE_BANDIZIP: "Bandizip",
    ENGINE_SYSTEM7Z: "系统 7-Zip",
    ENGINE_INTERNAL: "内置兼容引擎",
}
DEFAULT_FIXED_MTIME_DATE = "2099-01-01"
DEFAULT_FIXED_MTIME_DATETIME = "2099-01-01 00:00"
ZIP_MIN_YEAR = 1980
ZIP_MAX_YEAR = 2107
DEFAULT_SETTINGS = {
    "compress_engine": ENGINE_BUILTIN,
    "extract_engine": ENGINE_BUILTIN,
    "language": "",
    "theme": "light",
    "mtime_enabled": True,
    "fixed_mtime_enabled": True,
    "fixed_mtime": DEFAULT_FIXED_MTIME_DATETIME,
    "mtime_mode": MTIME_FIXED,
    "last_output_dir": "",
    "recent_tasks": [],
}


def parse_fixed_datetime(value):
    """解析固定修改时间，返回 (year, month, day, hour, minute)；
    支持 'YYYY-MM-DD'（时分按 00:00 处理）与 'YYYY-MM-DD HH:MM'；无效或超出 ZIP 范围（1980~2107）返回 None"""
    if value is None:
        return None
    try:
        if isinstance(value, (tuple, list)):
            if len(value) == 3:
                y, m, d = (int(x) for x in value); hh, mi = 0, 0
            elif len(value) >= 5:
                y, m, d, hh, mi = (int(x) for x in value[:5])
            else:
                return None
        else:
            m0 = re.match(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2}))?\s*$", str(value))
            if not m0:
                return None
            y, m, d = int(m0.group(1)), int(m0.group(2)), int(m0.group(3))
            hh = int(m0.group(4)) if m0.group(4) is not None else 0
            mi = int(m0.group(5)) if m0.group(5) is not None else 0
        dt = datetime.datetime(y, m, d, hh, mi)
    except Exception:
        return None
    if not (ZIP_MIN_YEAR <= dt.year <= ZIP_MAX_YEAR):
        return None
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute)


def parse_fixed_mtime(value):
    """解析固定修改日期，返回 (year, month, day)；无效或超出 ZIP 支持范围（1980~2107）返回 None"""
    dt = parse_fixed_datetime(value)
    return dt[:3] if dt else None


def fixed_mtime_to_timestamp(date_tuple):
    """把 (year, month, day[, hour, minute]) 转成本地时间 Unix 时间戳（7-Zip 内部用 UTC 存储）"""
    vals = tuple(date_tuple)
    y, m, d = vals[0], vals[1], vals[2]
    hh = vals[3] if len(vals) >= 5 else 0
    mi = vals[4] if len(vals) >= 5 else 0
    return time.mktime((y, m, d, hh, mi, 0, 0, 0, -1))


def app_base_dir():
    """exe 所在目录（开发模式为脚本目录）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(name):
    """打包进单文件 exe 的资源所在路径；开发模式则找脚本目录"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        p = os.path.join(base, name)
        if os.path.exists(p):
            return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def app_data_dir():
    """用户数据目录（设置 / 密码库）：%APPDATA%\\ImageVault，不在桌面或 exe 旁生成任何文件"""
    d = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ImageVault")
    os.makedirs(d, exist_ok=True)
    return d


def settings_path():
    """设置文件：固定保存在用户数据目录（可用 IV_SETTINGS_PATH 覆盖，仅测试用）"""
    env = os.environ.get("IV_SETTINGS_PATH")
    if env:
        return env
    return os.path.join(app_data_dir(), "settings.json")


def load_settings():
    data = dict(DEFAULT_SETTINGS)
    candidates = [settings_path()]
    # 兼容旧版：旧版把 图藏设置.json 放在 exe 同目录；只读取一次，不再新建
    if not os.environ.get("IV_SETTINGS_PATH"):
        candidates.append(os.path.join(app_base_dir(), "图藏设置.json"))
    for p in candidates:
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            continue
        if isinstance(raw, dict):
            for k in ("compress_engine", "extract_engine"):
                v = raw.get(k)
                if v in ENGINE_ORDER:
                    data[k] = v
            v = raw.get("language")
            if v in [x for x, _ in SUPPORTED_LANGS]:
                data["language"] = v
            theme = raw.get("theme")
            if theme in ("dark", "light"):
                data["theme"] = theme
            elif theme in ("lavender", "sky", "mint", "peach", "gray"):
                # 2.8.0 起主题改为浅色 / 深色两套液态玻璃，旧主题统一迁移为浅色
                data["theme"] = "dark" if theme == "dark" else "light"
            if "fixed_mtime_enabled" in raw:
                data["fixed_mtime_enabled"] = bool(raw.get("fixed_mtime_enabled"))
            fm = parse_fixed_datetime(raw.get("fixed_mtime"))
            if fm:
                data["fixed_mtime"] = "%04d-%02d-%02d %02d:%02d" % fm
            mm = raw.get("mtime_mode")
            if mm in (MTIME_KEEP, MTIME_FIXED, MTIME_NOW):
                data["mtime_mode"] = mm
            elif "fixed_mtime_enabled" in raw and not raw.get("fixed_mtime_enabled"):
                data["mtime_mode"] = MTIME_KEEP
            if "mtime_enabled" in raw:
                data["mtime_enabled"] = bool(raw.get("mtime_enabled"))
            elif "fixed_mtime_enabled" in raw:
                data["mtime_enabled"] = bool(raw.get("fixed_mtime_enabled"))
            if data["mtime_enabled"]:
                data["fixed_mtime_enabled"] = True
                data["mtime_mode"] = MTIME_FIXED
            else:
                data["fixed_mtime_enabled"] = False
                data["mtime_mode"] = MTIME_KEEP
            lod = raw.get("last_output_dir")
            if isinstance(lod, str) and os.path.isdir(lod):
                data["last_output_dir"] = lod
            rt = raw.get("recent_tasks")
            if isinstance(rt, list):
                clean_rt = []
                for it in rt[:10]:
                    if isinstance(it, dict) and isinstance(it.get("out"), str):
                        clean_rt.append({
                            "time": str(it.get("time", "")),
                            "mode": str(it.get("mode", "")),
                            "detail": str(it.get("detail", "")),
                            "out": it.get("out", ""),
                            "ok": bool(it.get("ok", True)),
                        })
                data["recent_tasks"] = clean_rt
            break
    return data


def save_settings(data):
    # 合并已有设置，避免保存局部设置时清空最近任务、上次输出目录等字段
    data = {**load_settings(), **(data or {})}
    clean = dict(DEFAULT_SETTINGS)
    for k in ("compress_engine", "extract_engine"):
        v = data.get(k)
        if v in ENGINE_ORDER:
            clean[k] = v
    v = data.get("language")
    clean["language"] = v if v in [x for x, _ in SUPPORTED_LANGS] else ""
    theme = data.get("theme", "light")
    clean["theme"] = "dark" if theme == "dark" else "light"
    enabled = bool(data.get("mtime_enabled", data.get("fixed_mtime_enabled", True)))
    clean["mtime_enabled"] = enabled
    fm = parse_fixed_datetime(data.get("fixed_mtime"))
    clean["fixed_mtime"] = ("%04d-%02d-%02d %02d:%02d" % fm) if fm else DEFAULT_FIXED_MTIME_DATETIME
    clean["mtime_mode"] = MTIME_FIXED if enabled else MTIME_KEEP
    clean["fixed_mtime_enabled"] = enabled
    lod = data.get("last_output_dir")
    clean["last_output_dir"] = lod if isinstance(lod, str) and os.path.isdir(lod) else ""
    rt = data.get("recent_tasks")
    if isinstance(rt, list):
        clean["recent_tasks"] = [dict(x) for x in rt[:10] if isinstance(x, dict) and isinstance(x.get("out"), str)]
    p = settings_path()
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp_fd, tmp = tempfile.mkstemp(prefix=".iv-settings-", suffix=".tmp", dir=d or os.getcwd())
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return clean


def find_builtin_7z():
    """随软件打包的 7-Zip 官方命令行 7za.exe"""
    env = os.environ.get("IV_7Z_PATH")
    if env and os.path.isfile(env):
        return os.path.normpath(env)
    cands = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cands += [os.path.join(meipass, "7za.exe"), os.path.join(meipass, "7z.exe")]
    base = app_base_dir()
    cands += [os.path.join(base, "7za.exe"), os.path.join(base, "bin", "7za.exe")]
    for c in cands:
        if os.path.isfile(c):
            return os.path.normpath(c)
    return None


# --------------------------------------------------------------------------
# 密码库
# --------------------------------------------------------------------------
def password_lib_path():
    """密码库数据文件：保存在用户数据目录的 passwords.json（不再在桌面生成 txt）
    可用 IV_PASSWORD_LIB 覆盖（仅测试用）"""
    env = os.environ.get("IV_PASSWORD_LIB")
    if env:
        return env
    return os.path.join(app_data_dir(), "passwords.json")


def _dedupe(items):
    out = []
    for x in items:
        x = (x or "").strip()
        if x and x not in out:
            out.append(x)
    return out


def _read_legacy_password_txt():
    """旧版的 密码库.txt（若用户桌面还留着）：读取里面的条目做一次性导入，不新建也不修改它"""
    if os.environ.get("IV_PASSWORD_LIB"):
        return []
    p = os.path.join(app_base_dir(), "密码库.txt")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except OSError:
        return []


_PASSWORD_STORE_MAGIC = "IVDPAPI1:"


def _dpapi_transform(data, protect=True):
    """使用 Windows DPAPI 保护/解保护数据，密钥由 Windows 当前用户配置文件管理。"""
    if os.name != "nt":
        raise RuntimeError("密码库系统保护目前仅支持 Windows。")

    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    raw = bytes(data)
    in_buffer = ctypes.create_string_buffer(raw, len(raw))
    in_blob = DATA_BLOB(len(raw), ctypes.cast(in_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    out_blob = DATA_BLOB()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if protect:
        fn = crypt32.CryptProtectData
        fn.argtypes = [ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR,
                       ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
                       wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
        fn.restype = wintypes.BOOL
        ok = fn(ctypes.byref(in_blob), "ImageVault password library", None,
                None, None, 0, ctypes.byref(out_blob))
    else:
        fn = crypt32.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
                       ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
                       wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
        fn.restype = wintypes.BOOL
        description = wintypes.LPWSTR()
        ok = fn(ctypes.byref(in_blob), ctypes.byref(description), None,
                None, None, 0, ctypes.byref(out_blob))
        if description:
            kernel32.LocalFree(description)
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, "Windows DPAPI 操作失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _encode_password_store(passwords):
    payload = json.dumps({"version": 1, "passwords": _dedupe(passwords)},
                         ensure_ascii=False).encode("utf-8")
    protected = _dpapi_transform(payload, protect=True)
    return (_PASSWORD_STORE_MAGIC + base64.b64encode(protected).decode("ascii")).encode("ascii")


def _decode_password_store(raw):
    text = raw.decode("ascii")
    if not text.startswith(_PASSWORD_STORE_MAGIC):
        raise ValueError("不是受 Windows 保护的密码库")
    protected = base64.b64decode(text[len(_PASSWORD_STORE_MAGIC):], validate=True)
    payload = _dpapi_transform(protected, protect=False)
    obj = json.loads(payload.decode("utf-8"))
    if not isinstance(obj, dict) or obj.get("version") != 1 or not isinstance(obj.get("passwords"), list):
        raise ValueError("密码库数据格式无效")
    return _dedupe([str(x) for x in obj["passwords"]])


# --------------------------------------------------------------------------
# 密码库（Windows DPAPI 系统保护，无需主密码；兼容旧版明文迁移与 2.5.1 主密码库恢复）
# --------------------------------------------------------------------------
VAULT_FORMAT = "ImageVaultVault"
VAULT_VERSION = 2
VAULT_KDF = "pbkdf2-sha256"
VAULT_SALT_LEN = 16
VAULT_NONCE_LEN = 12
VAULT_TAG_LEN = 16
VAULT_AAD = b"ImageVaultVault:v2"


class VaultWrongPassword(Exception):
    """旧版主密码错误或密文被篡改"""


class VaultCorruptError(Exception):
    """旧版密码库文件损坏或格式无效"""


def _vault_crypto():
    try:
        from Cryptodome.Cipher import AES
        return AES
    except Exception as exc:
        raise RuntimeError("缺少加密组件 pycryptodomex，无法读取旧版主密码密码库") from exc


def _derive_vault_key(master_password, salt, iterations):
    return hashlib.pbkdf2_hmac(
        "sha256", str(master_password).encode("utf-8"), bytes(salt),
        int(iterations), dklen=32)


def _decrypt_vault_payload(nonce, blob, key):
    AES = _vault_crypto()
    if len(blob) < VAULT_TAG_LEN:
        raise VaultWrongPassword("旧版密码库密文无效")
    ct, tag = blob[:-VAULT_TAG_LEN], blob[-VAULT_TAG_LEN:]
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    cipher.update(VAULT_AAD)
    try:
        return cipher.decrypt_and_verify(ct, tag)
    except ValueError as exc:
        raise VaultWrongPassword("旧版主密码错误或密码库已损坏") from exc


def _looks_like_vault_bytes(raw):
    try:
        obj = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        return False
    return isinstance(obj, dict) and obj.get("format") == VAULT_FORMAT


def _is_master_vault_file(path=None):
    p = path or password_lib_path()
    try:
        with open(p, "rb") as f:
            return _looks_like_vault_bytes(f.read())
    except OSError:
        return False


def _read_vault_file(path, master_password):
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception as exc:
        raise VaultCorruptError("密码库文件损坏，无法读取") from exc
    if not isinstance(obj, dict) or obj.get("format") != VAULT_FORMAT or obj.get("version") != VAULT_VERSION:
        raise VaultCorruptError("密码库格式无效")
    if obj.get("kdf") != VAULT_KDF:
        raise VaultCorruptError("不支持的密钥派生方式")
    try:
        iterations = int(obj.get("iterations"))
        salt = base64.b64decode(obj.get("salt", ""), validate=True)
        nonce = base64.b64decode(obj.get("nonce", ""), validate=True)
        blob = base64.b64decode(obj.get("ciphertext", ""), validate=True)
    except Exception as exc:
        raise VaultCorruptError("密码库数据损坏") from exc
    if (iterations < 100000 or iterations > 5000000 or
            len(salt) != VAULT_SALT_LEN or len(nonce) != VAULT_NONCE_LEN):
        raise VaultCorruptError("密码库参数无效")
    key = _derive_vault_key(master_password, salt, iterations)
    payload = _decrypt_vault_payload(nonce, blob, key)
    try:
        data = json.loads(payload.decode("utf-8"))
        if (not isinstance(data, dict) or data.get("version") != VAULT_VERSION or
                not isinstance(data.get("passwords"), list)):
            raise ValueError("bad payload")
        return _dedupe([str(x) for x in data["passwords"]])
    except Exception as exc:
        raise VaultCorruptError("密码库内容损坏") from exc


def password_store_needs_migration():
    """检测旧版明文密码库或 2.5.1 主密码密码库；已迁移为 DPAPI 后不再提示。"""
    p = password_lib_path()
    if os.path.isfile(p):
        try:
            with open(p, "rb") as f:
                raw = f.read()
        except OSError:
            return True
        return not raw.startswith(_PASSWORD_STORE_MAGIC.encode("ascii"))
    if not os.environ.get("IV_PASSWORD_LIB"):
        return os.path.isfile(os.path.join(app_base_dir(), "密码库.txt"))
    return False


def _read_legacy_passwords_for_migration():
    items = []
    p = password_lib_path()
    if os.path.isfile(p):
        with open(p, "rb") as f:
            file_bytes = f.read()
        if _looks_like_vault_bytes(file_bytes):
            raise RuntimeError("检测到旧版主密码密码库，请使用主密码恢复功能。")
        if file_bytes.startswith(_PASSWORD_STORE_MAGIC.encode("ascii")):
            items.extend(_decode_password_store(file_bytes))
        else:
            raw_text = file_bytes.decode("utf-8-sig")
            try:
                obj = json.loads(raw_text)
                if isinstance(obj, dict):
                    obj = obj.get("passwords", [])
                if isinstance(obj, list):
                    items.extend(str(x) for x in obj)
                else:
                    raise ValueError("旧版密码库格式无法识别")
            except json.JSONDecodeError:
                items.extend(line.strip() for line in raw_text.splitlines()
                             if line.strip() and not line.strip().startswith("#"))
    if not os.environ.get("IV_PASSWORD_LIB"):
        legacy_txt = os.path.join(app_base_dir(), "密码库.txt")
        if os.path.isfile(legacy_txt):
            with open(legacy_txt, "r", encoding="utf-8") as f:
                items.extend(line.strip() for line in f
                             if line.strip() and not line.strip().startswith("#"))
    return _dedupe(items)


def _write_encrypted_passwords(passwords, allow_legacy=False):
    p = password_lib_path()
    existing = b""
    if os.path.exists(p):
        with open(p, "rb") as f:
            existing = f.read()
        if existing.startswith(_PASSWORD_STORE_MAGIC.encode("ascii")):
            # 必须先成功解密，避免覆盖损坏文件或其他 Windows 用户的数据。
            _decode_password_store(existing)
        elif not allow_legacy:
            raise RuntimeError("检测到旧版明文密码库，请先在密码库管理中确认迁移。")
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    encoded = _encode_password_store(passwords)
    # 迁移旧版密码库时先保留一份备份，再替换为 DPAPI 数据。
    if existing and allow_legacy and not existing.startswith(_PASSWORD_STORE_MAGIC.encode("ascii")):
        backup = p + ".legacy.bak"
        suffix = 1
        while os.path.exists(backup):
            backup = p + ".legacy.%d.bak" % suffix
            suffix += 1
        try:
            shutil.copy2(p, backup)
        except OSError:
            pass
    tmp_fd, tmp = tempfile.mkstemp(prefix=".iv-passwords-", suffix=".tmp", dir=d or os.getcwd())
    try:
        with os.fdopen(tmp_fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def migrate_legacy_passwords():
    """迁移旧版明文密码库为 Windows DPAPI 保护格式；旧文件保留为备份。"""
    if not password_store_needs_migration():
        return load_passwords()
    if _is_master_vault_file():
        raise RuntimeError("检测到旧版主密码密码库，请使用主密码恢复功能。")
    passwords = _read_legacy_passwords_for_migration()
    _write_encrypted_passwords(passwords, allow_legacy=True)
    return passwords


def recover_master_vault(master_password):
    """把 2.5.1 主密码密码库一次性转换为 DPAPI 格式；旧文件备份为 .legacy.bak。"""
    p = password_lib_path()
    if not _is_master_vault_file(p):
        raise VaultCorruptError("未检测到旧版主密码密码库")
    pws = _read_vault_file(p, master_password)
    _write_encrypted_passwords(pws, allow_legacy=True)
    if load_passwords() != pws:
        raise VaultCorruptError("密码库转换校验失败")
    return pws


def load_passwords():
    p = password_lib_path()
    if not os.path.exists(p):
        return []
    try:
        with open(p, "rb") as f:
            raw = f.read()
        if not raw.startswith(_PASSWORD_STORE_MAGIC.encode("ascii")):
            # 不再把旧版明文/主密码文件当作正常密码库读取；等待用户确认迁移/恢复。
            return []
        return _decode_password_store(raw)
    except Exception:
        # 损坏/无法解密时不覆盖原文件，也不返回空列表供写入覆盖。
        return []


def save_passwords(pws):
    clean = _dedupe(pws)
    p = password_lib_path()
    if os.path.exists(p):
        with open(p, "rb") as f:
            existing = f.read()
        if existing.startswith(_PASSWORD_STORE_MAGIC.encode("ascii")):
            _decode_password_store(existing)  # refuse to overwrite an unreadable vault
        elif not password_store_needs_migration():
            raise RuntimeError("密码库格式无法识别，已停止写入以保护原数据。")
    _write_encrypted_passwords(clean)
    return clean


def add_password(pw):
    pw = (pw or "").strip()
    if not pw:
        return False
    if password_store_needs_migration():
        raise RuntimeError("检测到旧版密码库，请先打开密码库管理并确认迁移。")
    pws = load_passwords()
    if pw in pws:
        return False
    save_passwords(pws + [pw])
    return True


def remove_password(pw):
    if password_store_needs_migration():
        raise RuntimeError("检测到旧版密码库，请先打开密码库管理并确认迁移。")
    pws = load_passwords()
    if pw not in pws:
        return False
    save_passwords([x for x in pws if x != pw])
    return True


def gen_password(n_groups=4, group_len=4):
    chars = string.ascii_letters + string.digits
    return "-".join(
        "".join(secrets.choice(chars) for _ in range(group_len)) for _ in range(n_groups)
    )


# --------------------------------------------------------------------------
# 核心逻辑
# --------------------------------------------------------------------------
def collect_files(src):
    """把文件 / 文件夹（单个或路径列表）展开成归档条目；拒绝符号链接和非普通文件。"""
    if isinstance(src, (list, tuple)):
        items = []
        seen_full = set()
        used_arc = set()
        for p in src:
            if not p:
                continue
            p_norm = os.path.abspath(os.path.normpath(p))
            if p_norm in seen_full:
                continue
            seen_full.add(p_norm)
            for full, arc in _collect_files_single(p_norm):
                arc = arc.replace("\\", "/").lstrip("/")
                if not arc:
                    arc = os.path.basename(full)
                if arc in used_arc:
                    stem, ext = os.path.splitext(arc)
                    parent = os.path.basename(os.path.dirname(full)) or "item"
                    arc = "%s/%s%s" % (parent, stem, ext)
                    k = 2
                    while arc in used_arc:
                        arc = "%s/%s(%d)%s" % (parent, stem, k, ext)
                        k += 1
                used_arc.add(arc)
                items.append((full, arc))
        return items
    return _collect_files_single(src)


def _collect_files_single(src):
    src = os.path.abspath(os.path.normpath(src))
    if os.path.islink(src):
        raise ValueError("不支持把符号链接作为压缩源。")
    if os.path.isdir(src):
        base = os.path.dirname(src)
        items = []
        for dp, dns, fns in os.walk(src, followlinks=False):
            for dn in list(dns):
                full_dir = os.path.join(dp, dn)
                if os.path.islink(full_dir):
                    raise ValueError("所选文件夹包含符号链接目录：%s" % full_dir)
            for fn in sorted(fns):
                full = os.path.join(dp, fn)
                if os.path.islink(full):
                    raise ValueError("所选文件夹包含符号链接文件：%s" % full)
                try:
                    mode = os.stat(full, follow_symlinks=False).st_mode
                except OSError as e:
                    raise ValueError("无法读取源文件：%s" % e)
                if not stat.S_ISREG(mode):
                    raise ValueError("只支持普通文件：%s" % full)
                rel = os.path.relpath(full, base).replace("\\", "/")
                items.append((full, rel))
        return items
    if not os.path.isfile(src):
        raise ValueError("所选源不是可读取的普通文件。")
    return [(src, os.path.basename(src))]


def _ensure_output_not_inside_source(src, out_path):
    """避免把压缩输出写进源目录，或覆盖被压缩的源文件（支持路径列表）。"""
    if isinstance(src, (list, tuple)):
        for p in src:
            _ensure_output_not_inside_source(p, out_path)
        return
    src_abs = os.path.realpath(os.path.abspath(src))
    out_abs = os.path.realpath(os.path.abspath(out_path))
    if os.path.normcase(src_abs) == os.path.normcase(out_abs):
        raise ValueError("输出文件不能覆盖输入源文件。")
    if os.path.isdir(src_abs):
        try:
            if os.path.commonpath([src_abs, out_abs]) == src_abs:
                raise ValueError("输出文件不能放在待压缩的源文件夹内部。")
        except ValueError as e:
            if "输出文件" in str(e):
                raise


def collect_tree_paths(src):
    """收集源文件/文件夹（含各层目录）的所有路径，用于压缩前临时固定修改时间"""
    if isinstance(src, (list, tuple)):
        paths = []
        for p in src:
            if p:
                for x in collect_tree_paths(p):
                    if x not in paths:
                        paths.append(x)
        return paths
    src = os.path.normpath(src)
    paths = [src]
    if os.path.isdir(src):
        for dp, dns, fns in os.walk(src):
            dns.sort(); fns.sort()
            for d in dns:
                paths.append(os.path.join(dp, d))
            for f in fns:
                paths.append(os.path.join(dp, f))
    return paths


def snapshot_mtimes(paths):
    """记录路径的原始 atime/mtime（ns），用于压缩完成后无损恢复"""
    saved = []
    for p in paths:
        try:
            if os.path.islink(p):
                continue
            st = os.stat(p)
        except OSError:
            continue
        saved.append((p, st.st_atime_ns, st.st_mtime_ns))
    return saved


def apply_mtime_ns(saved, target_ns):
    """把记录过的路径 mtime 统一设为 target_ns（保留原 atime）"""
    for p, atime_ns, _old_mtime_ns in saved:
        try:
            os.utime(p, ns=(atime_ns, target_ns))
        except OSError:
            pass


def restore_mtimes(saved, target_ns):
    """恢复原始 atime/mtime；若压缩期间文件被其他程序改动（mtime 已不是目标值）则跳过，避免覆盖新时间"""
    for p, atime_ns, mtime_ns in reversed(saved):
        try:
            st = os.stat(p)
            if abs(st.st_mtime_ns - target_ns) <= 2_000_000:   # 2ms 容差，兼容文件系统时间精度
                os.utime(p, ns=(atime_ns, mtime_ns))
        except OSError:
            pass


def find_bandizip():
    """查找本机安装的 Bandizip 命令行工具 bz.exe（用它做 7z 压缩，多线程、速度与 Bandizip 一致）"""
    if os.name != "nt":
        return None
    cands = []
    env = os.environ.get("IV_BZ_PATH")
    if env:
        cands.append(env)
    w = shutil.which("bz")
    if w:
        cands.append(w)
    for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
                 os.environ.get("ProgramFiles(x86)"), r"C:\Program Files", r"C:\Program Files (x86)"):
        if base:
            cands.append(os.path.join(base, "Bandizip", "bz.exe"))
    # 注册表里的安装位置（不同版本键名可能不同，逐个容错尝试）
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (r"SOFTWARE\Bandisoft\Bandizip", r"SOFTWARE\WOW6432Node\Bandisoft\Bandizip"):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        for vname in ("InstallPath", "Path", "InstallDir", ""):
                            try:
                                v, _ = winreg.QueryValueEx(k, vname)
                            except OSError:
                                continue
                            if v:
                                cands.append(os.path.join(str(v), "bz.exe"))
                except OSError:
                    pass
    except Exception:
        pass
    seen = set()
    for c in cands:
        if not c:
            continue
        c = os.path.normpath(c)
        if c.lower() in seen:
            continue
        seen.add(c.lower())
        if os.path.isfile(c):
            return c
    return None


def find_system_7zip():
    """查找本机安装的 7-Zip 命令行（7z.exe / 7zz.exe）"""
    if os.name != "nt":
        return None
    cands = []
    env = os.environ.get("IV_SYS7Z_PATH")
    if env:
        cands.append(env)
    for nm in ("7z", "7zz"):
        w = shutil.which(nm)
        if w:
            cands.append(w)
    for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
                 os.environ.get("ProgramFiles(x86)"), r"C:\Program Files", r"C:\Program Files (x86)"):
        if base:
            cands.append(os.path.join(base, "7-Zip", "7z.exe"))
            cands.append(os.path.join(base, "7-Zip", "7zz.exe"))
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (r"SOFTWARE\7-Zip", r"SOFTWARE\WOW6432Node\7-Zip"):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        for vname in ("Path", "Path64", "Path32"):
                            try:
                                v, _ = winreg.QueryValueEx(k, vname)
                            except OSError:
                                continue
                            if v:
                                cands.append(os.path.join(str(v), "7z.exe"))
                                cands.append(os.path.join(str(v), "7zz.exe"))
                except OSError:
                    pass
    except Exception:
        pass
    seen = set()
    for c in cands:
        if not c:
            continue
        c = os.path.normpath(c)
        if c.lower() in seen:
            continue
        seen.add(c.lower())
        if os.path.isfile(c):
            return c
    return None


def engine_path(kind):
    """返回某个压缩/解压程序的可执行文件路径；内置兼容引擎返回 None"""
    if kind == ENGINE_BUILTIN:
        return find_builtin_7z()
    if kind == ENGINE_BANDIZIP:
        return find_bandizip()
    if kind == ENGINE_SYSTEM7Z:
        return find_system_7zip()
    return None


def engine_available(kind):
    if kind == ENGINE_INTERNAL:
        return True
    return bool(engine_path(kind))


def resolve_engine(kind):
    """把用户选择的引擎落到一个当前真正可用的引擎：
    所选程序不可用时自动退回内置 7-Zip，再不行用兼容引擎 / 其他已装程序"""
    if kind in ENGINE_ORDER and engine_available(kind):
        return kind
    for k in (ENGINE_BUILTIN, ENGINE_BANDIZIP, ENGINE_SYSTEM7Z, ENGINE_INTERNAL):
        if engine_available(k):
            if k == ENGINE_INTERNAL:
                # 只有在没有任何 7z 类工具时才直接落到兼容引擎；否则即使选了兼容引擎也尊重选择
                return ENGINE_INTERNAL
            return k
    return ENGINE_INTERNAL


def engine_display(kind):
    return T(ENGINE_LABELS.get(kind, kind))


def _header_names_hidden(arc_path, files):
    """检查 7z 是否真的头加密（文件名不以明文出现在文件开头一段里）"""
    probe = ""
    for _full, arcname in files:
        nm = os.path.basename(arcname)
        if len(nm) >= 3:
            probe = nm
            break
    if not probe:
        return True
    try:
        with open(arc_path, "rb") as f:
            head = f.read(2 * 1024 * 1024)
    except OSError:
        return False
    return (probe.encode("utf-8") not in head) and (probe.encode("utf-16-le") not in head)


def should_store(files, total):
    """智能判断要不要跳过压缩、只做加密：
    - 内容大部分是视频/图片/音频/压缩包等本身已压缩的格式时 → 直接存储（速度 ~200MB/s，跟 Bandizip 的“存储/最快”一样快）
    - 有可压缩内容（文档、文本、代码、素材工程等）且预计能明显省体积 → 正常压缩
    """
    if total < 16 * 1024 * 1024:        # 小文件压缩很快，不必省
        return False
    media = 0
    other = []
    for full, _ in files:
        try:
            sz = os.path.getsize(full)
        except OSError:
            continue
        if os.path.splitext(full)[1].lower() in ALREADY_COMPRESSED_EXT:
            media += sz
        else:
            other.append((sz, full))
    media_share = media / float(total)
    if media_share >= 0.65:
        return True
    # 抽样估算其余文件用 zlib 快速压缩能省多少
    other.sort(reverse=True)
    save = 0.0
    wsum = 0.0
    for sz, full in other[:6]:
        if sz < 4096:
            continue
        try:
            with open(full, "rb") as fh:
                data = fh.read(131072)
            comp = zlib.compress(data, 1)
        except Exception:
            continue
        if not data:
            continue
        ratio = max(0.0, min(1.0, 1.0 - len(comp) / float(len(data))))
        save += ratio * sz
        wsum += sz
    other_save = (save / wsum) if wsum else 0.0
    expected = (1.0 - media_share) * other_save       # 整体预计能省下的体积比例
    return expected < 0.12


def _run_external(args, cwd, cancel, encoding, on_token, progress, init_text=None):
    """启动外部命令行程序并实时读取输出（按 \r 或 \n 切分）。
    返回 (rc, tail_lines)；用户取消时抛 Cancelled（并已结束进程）。
    """
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if progress and init_text:
        progress(None, init_text)
    try:
        proc = subprocess.Popen(
            args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=flags, bufsize=0,
        )
    except OSError as e:
        return -1, [str(e)]

    q = queue.Queue()

    def _reader():
        buf = b""
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                while True:
                    i1 = buf.find(b"\r")
                    i2 = buf.find(b"\n")
                    idxs = [x for x in (i1, i2) if x >= 0]
                    if not idxs:
                        break
                    idx = min(idxs)
                    tok = buf[:idx]
                    buf = buf[idx + 1:]
                    if tok.strip():
                        q.put(tok.decode(encoding, "replace"))
            if buf.strip():
                q.put(buf.decode(encoding, "replace"))
        except Exception:
            pass
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    tail = []
    rc = None
    try:
        while True:
            try:
                tok = q.get(timeout=0.1)
            except queue.Empty:
                if cancel is not None and cancel.is_set():
                    break
                continue
            if tok is None:
                rc = proc.wait()
                break
            for s in tok.replace("\r", "\n").split("\n"):
                s = s.strip()
                if not s:
                    continue
                tail.append(s)
                if len(tail) > 30:
                    tail.pop(0)
                try:
                    on_token(s)
                except Exception:
                    pass
            if cancel is not None and cancel.is_set():
                break
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if rc is None:
        rc = proc.poll()
    return rc, tail


def _make_7z_verb(store, password):
    if store:
        return T("快速加密中") if password else T("快速压缩中")
    return T("压缩加密中") if password else T("压缩中")


def _parse_7zip_percent(s):
    m = re.match(r"^\s*(\d+)%\s*(.*)$", s)
    if not m:
        return None, ""
    pct = max(0, min(100, int(m.group(1))))
    detail = m.group(2).strip()
    detail = re.sub(r"^[+\-]\s*", "", detail).strip()
    return pct, detail


def _7za_make_7z(exe, src, arc_path, password, files, total, progress, cancel=None, store=False):
    """调用 7-Zip 官方命令行引擎（7za.exe / 7z.exe）创建 7z（多线程 LZMA2，可选加密并隐藏文件名）"""
    if isinstance(src, (list, tuple)):
        items = [os.path.normpath(p) for p in src if p]
        if not items:
            return False
        base = os.path.dirname(items[0]) or "."
    else:
        src = os.path.normpath(src)
        base = os.path.dirname(src) or "."
        items = [os.path.basename(src)]
    verb = _make_7z_verb(store, password)
    args = [exe, "a", "-t7z", "-mx=%d" % (0 if store else 5), "-y", "-bsp1"]
    if password:
        args += ["-p" + password, "-mhe=on"]
    args += [arc_path] + items

    def on_token(s):
        if not progress:
            return
        pct, detail = _parse_7zip_percent(s)
        if pct is None:
            return
        txt = "%s %d%%" % (verb, pct)
        if detail:
            txt += "：%s" % detail
        progress(pct / 100.0, txt)

    try:
        rc, tail = _run_external(args, base, cancel, "mbcs", on_token, progress, "%s…" % verb)
    except Cancelled:
        raise
    except Exception:
        return False
    if rc != 0 or not os.path.isfile(arc_path) or os.path.getsize(arc_path) <= 0:
        return False
    return True


def _bz_make_7z(bz, src, arc_path, password, files, total, progress, cancel=None, store=False):
    """调用 Bandizip 命令行 bz.exe 创建 7z（与 Bandizip 压缩速度一致）
    返回 True 表示成功；异常/非零退出码返回 False；用户取消时抛 Cancelled
    """
    if isinstance(src, (list, tuple)):
        # 多文件合并封装时交给内置 7-Zip 处理（Bandizip 命令行对多个输入路径支持不稳定）
        return False
    src = os.path.normpath(src)
    base = os.path.dirname(src) or "."
    item = os.path.basename(src)
    n = len(files)
    verb = _make_7z_verb(store, password)
    args = [bz, "c", "-fmt:7z", "-l:%d" % (0 if store else 5), "-y"]
    if password:
        args.append("-p:" + password)
    if os.path.isdir(src):
        args.append("-r")
    args += [arc_path, item]

    state = {"done": 0}

    def on_token(s):
        if not progress:
            return
        if not s.lower().startswith(("compressing", "creating")):
            return
        arc = s.split(":", 1)[1].strip().replace("\\", "/") if ":" in s else ""
        name = arc.rsplit("/", 1)[-1] if arc else ""
        state["done"] = min(state["done"] + 1, n)
        done = state["done"]
        progress(done / float(n), "%s (%d/%d)%s" % (verb, done, n, ("：" + name) if name else ""))

    try:
        rc, tail = _run_external(args, base, cancel, "utf-8", on_token, progress, "%s…" % verb)
    except Cancelled:
        raise
    except Exception:
        return False
    if rc != 0 or not os.path.isfile(arc_path) or os.path.getsize(arc_path) <= 0:
        return False
    return True


MIN_VOLUME_BYTES = 1024 * 1024
_VOL_SUFFIX_RE = re.compile(r"^(.*)\.(\d{3,})$")


def parse_volume_size_text(text):
    """'100MB' / '500M' / '1.5GB' / '700'（默认 MB） -> 字节数；无效返回 None"""
    s = (text or "").strip().lower().replace(" ", "")
    m = re.match(r"^(\d+(?:\.\d+)?)(b|kb|k|mb|m|gb|g)?$", s)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2) or "m"
    mul = {"b": 1, "k": 1024, "kb": 1024, "m": 1024 * 1024, "mb": 1024 * 1024,
           "g": 1024 * 1024 * 1024, "gb": 1024 * 1024 * 1024}[unit]
    b = int(val * mul)
    if b < MIN_VOLUME_BYTES:
        return None
    return b


def format_volume_size(n):
    n = int(n)
    for unit, size in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if n % size == 0:
            return "%d %s" % (n // size, unit)
    return "%d B" % n


def _volume_arg(n):
    n = int(n)
    if n % (1024 ** 3) == 0:
        return "%dg" % (n // (1024 ** 3))
    if n % (1024 ** 2) == 0:
        return "%dm" % (n // (1024 ** 2))
    if n % 1024 == 0:
        return "%dk" % (n // 1024)
    return "%db" % n


def _all_split_volume_paths(base):
    """列出所有匹配的分卷文件（即使中间有缺号），用于清理/备份。"""
    d = os.path.dirname(base) or "."
    bn = os.path.basename(base)
    pat = re.compile(r"^" + re.escape(bn) + r"\.(\d{3,})$")
    nums = {}
    try:
        for fn in os.listdir(d):
            m = pat.match(fn)
            if m:
                nums[int(m.group(1))] = os.path.join(d, fn)
    except OSError:
        return []
    return [nums[i] for i in sorted(nums)]


def split_volume_paths(base):
    """返回连续分卷；若发现缺号则返回空列表，避免误把不完整分卷当作完整集合。"""
    paths = _all_split_volume_paths(base)
    if not paths:
        return []
    nums = []
    for path in paths:
        m = _VOL_SUFFIX_RE.match(path)
        if not m:
            return []
        nums.append(int(m.group(2)))
    if nums != list(range(1, max(nums) + 1)):
        return []
    return paths


def split_volume_info(path):
    """若 path 是标准分卷（xxx.7z.001 / xxx.zip.002 …）返回分卷信息，否则 None"""
    m = _VOL_SUFFIX_RE.match(path or "")
    if not m:
        return None
    base = m.group(1)
    first = base + ".001"
    if not os.path.isfile(first):
        return None
    parts = split_volume_paths(base)
    if not parts:
        return None
    ap = os.path.abspath(path)
    if ap not in [os.path.abspath(p) for p in parts]:
        return None
    total = 0
    for p in parts:
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return {"base": base, "first": first, "parts": parts, "count": len(parts), "total_size": total}


def _remove_split_files(base):
    try:
        if os.path.isfile(base):
            os.remove(base)
    except OSError:
        pass
    for p in _all_split_volume_paths(base):
        try:
            os.remove(p)
        except OSError:
            pass


def make_split_archive(src, arc_base, fmt, password, split_size, progress=None, cancel=None,
                       engine=None, fixed_mtime=None):
    """使用内置 7-Zip 生成标准分卷：7z -> .7z.001/.7z.002…，zip -> .zip.001/.zip.002…
    arc_base 是最终分卷去后缀的基名（实际输出 arc_base.001 等）。返回 (文件数, 临时分卷列表)。"""
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    split_size = int(split_size or 0)
    if split_size <= 0:
        raise ValueError(T("分卷大小必须大于 0"))
    _remove_split_files(arc_base)
    exe = find_builtin_7z() or find_system_7zip()
    if not exe:
        raise RuntimeError(T("分卷压缩需要内置 7-Zip 引擎（7za.exe 缺失）"))
    files = collect_files(src)
    if not files:
        raise ValueError(T("所选内容里没有文件"))
    total = sum(os.path.getsize(f) for f, _ in files) or 1
    n = len(files)
    store = should_store(files, total)
    verb = _make_7z_verb(store, bool(password))
    if cancel is not None and cancel.is_set():
        raise Cancelled()

    mtime_now = (fixed_mtime == MTIME_NOW_TOKEN)
    if mtime_now:
        fixed_ts = time.time()
        fixed_dt = tuple(time.localtime(fixed_ts)[:5])
        fixed_ns = time.time_ns()
    else:
        fixed_dt = parse_fixed_datetime(fixed_mtime)
        fixed_ts = fixed_mtime_to_timestamp(fixed_dt) if fixed_dt else None
        fixed_ns = int(round(fixed_ts * 1_000_000_000)) if fixed_ts is not None else None

    if isinstance(src, (list, tuple)):
        items = [os.path.normpath(p) for p in src if p]
        cwd = os.path.dirname(items[0]) or "."
    else:
        src_norm = os.path.normpath(src)
        cwd = os.path.dirname(src_norm) or "."
        items = [os.path.basename(src_norm)]
    if fmt == "zip":
        args = [exe, "a", "-tzip", "-mx=%d" % (0 if store else 5), "-y", "-bsp1",
                "-v" + _volume_arg(split_size)]
        if password:
            args += ["-mem=AES256", "-p" + password]
    else:
        args = [exe, "a", "-t7z", "-mx=%d" % (0 if store else 5), "-y", "-bsp1",
                "-v" + _volume_arg(split_size)]
        if password:
            args += ["-p" + password, "-mhe=on"]
    args += [arc_base] + items

    def on_token(s):
        if not progress:
            return
        pct, detail = _parse_7zip_percent(s)
        if pct is None:
            return
        txt = "%s %d%%" % (verb, pct)
        if detail:
            txt += "：%s" % detail
        progress(pct / 100.0, txt)

    saved_times = None
    if fixed_dt:
        saved_times = snapshot_mtimes(collect_tree_paths(src))
        apply_mtime_ns(saved_times, fixed_ns)
    try:
        try:
            rc, tail = _run_external(args, cwd, cancel, "mbcs", on_token, progress, "%s…" % verb)
        except Cancelled:
            _remove_split_files(arc_base)
            raise
        if cancel is not None and cancel.is_set():
            _remove_split_files(arc_base)
            raise Cancelled()
        vols = split_volume_paths(arc_base)
        if rc != 0 or not vols or any((not os.path.isfile(p)) or os.path.getsize(p) <= 0 for p in vols):
            _remove_split_files(arc_base)
            lines = [x for x in (tail or []) if x.strip()][-2:]
            raise RuntimeError(T("分卷压缩失败%s") % (("：" + " / ".join(lines)) if lines else ""))
        if fmt == "7z" and password and not _header_names_hidden(vols[0], files):
            _remove_split_files(arc_base)
            raise RuntimeError(T("分卷压缩失败：文件名未能隐藏"))
        if progress:
            progress(1.0, T("分卷压缩完成"))
        return n, vols
    finally:
        if saved_times is not None:
            restore_mtimes(saved_times, fixed_ns)


def make_archive(src, arc_path, fmt, password, progress=None, cancel=None, engine=None, fixed_mtime=None):
    """把 src 打包成加密归档：fmt = '7z'（可隐藏文件名） 或 'zip'（AES-256）
    password 为空字符串时表示不加密（仅普通压缩时允许）。
    engine: 'builtin'（内置 7-Zip，默认）/ 'bandizip' / 'system7z' / 'internal'（py7zr）
    7z 会按 engine 选择压缩程序；zip 加密固定使用内置 pyzipper AES-256。
    fixed_mtime: "YYYY-MM-DD" 或 (y, m, d)；指定后归档内所有文件统一使用该修改时间；None 表示保留原时间。

    progress(frac, text)：frac 为 0~1 的归档阶段进度（None 表示不确定进度），text 为说明
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    mtime_now = (fixed_mtime == MTIME_NOW_TOKEN)
    if mtime_now:
        fixed_ts = time.time()
        fixed_dt = tuple(time.localtime(fixed_ts)[:5])
        fixed_ns = time.time_ns()
    else:
        fixed_dt = parse_fixed_datetime(fixed_mtime)
        fixed_ts = fixed_mtime_to_timestamp(fixed_dt) if fixed_dt else None
        fixed_ns = int(round(fixed_ts * 1_000_000_000)) if fixed_ts is not None else None
    zip_time = tuple(time.localtime(fixed_ts)[:6]) if mtime_now else ((fixed_dt + (0,)) if fixed_dt else None)
    files = collect_files(src)
    if not files:
        raise ValueError(T("所选内容里没有文件"))
    total = sum(os.path.getsize(f) for f, _ in files) or 1
    n = len(files)
    done = 0
    store = should_store(files, total)      # 智能跳过无效压缩（视频/图片等本来就压不动的直接只加密）
    verb = _make_7z_verb(store, bool(password))

    def clean_arc():
        try:
            os.remove(arc_path)
        except OSError:
            pass

    clean_arc()
    if fmt == "7z":
        wanted = engine or load_settings().get("compress_engine", ENGINE_BUILTIN)
        chosen = resolve_engine(wanted) if wanted in ENGINE_ORDER else ENGINE_BUILTIN
        attempts = []       # [(kind, exe)]
        if chosen == ENGINE_BUILTIN:
            exe = find_builtin_7z()
            if exe:
                attempts.append((ENGINE_BUILTIN, exe))
        elif chosen == ENGINE_BANDIZIP:
            exe = find_bandizip()
            if exe:
                attempts.append((ENGINE_BANDIZIP, exe))
            exe = find_builtin_7z()
            if exe:
                attempts.append((ENGINE_BUILTIN, exe))
        elif chosen == ENGINE_SYSTEM7Z:
            exe = find_system_7zip()
            if exe:
                attempts.append((ENGINE_SYSTEM7Z, exe))
            exe = find_builtin_7z()
            if exe:
                attempts.append((ENGINE_BUILTIN, exe))
        # ENGINE_INTERNAL：直接走下方 py7zr
        saved_times = None
        if fixed_dt and attempts:
            # 外部 7-Zip / Bandizip 没有直接修改归档条目时间的参数：
            # 压缩期间临时把源文件/目录 mtime 固定为目标时间，结束后（含失败/取消）立即恢复原时间。
            saved_times = snapshot_mtimes(collect_tree_paths(src))
            apply_mtime_ns(saved_times, fixed_ns)
        try:
            for kind, exe in attempts:
                if cancel is not None and cancel.is_set():
                    clean_arc()
                    raise Cancelled()
                try:
                    if kind == ENGINE_BANDIZIP:
                        ok = _bz_make_7z(exe, src, arc_path, password, files, total, progress,
                                         cancel=cancel, store=store)
                    else:
                        ok = _7za_make_7z(exe, src, arc_path, password, files, total, progress,
                                          cancel=cancel, store=store)
                    if ok and os.path.isfile(arc_path) and os.path.getsize(arc_path) > 0:
                        if (not password) or _header_names_hidden(arc_path, files):
                            return n
                except Cancelled:
                    clean_arc()
                    raise
                except Exception:
                    pass
                clean_arc()
        finally:
            if saved_times is not None:
                restore_mtimes(saved_times, fixed_ns)

        # 内置兼容引擎（py7zr）
        import py7zr
        single_big = (n == 1 and total > 2 * 1024 * 1024)
        if single_big and progress:
            progress(None, "%s：%s …" % (verb, os.path.basename(files[0][0])))
        zkw = {}
        if store:
            zkw["filters"] = [{"id": py7zr.FILTER_COPY}]
        if password:
            zkw["password"] = password
            zkw["header_encryption"] = True
        orig_make_file_info = None
        if fixed_dt:
            # py7zr 内部会从源文件 lstat 读取时间；压缩期间临时替换 _make_file_info，
            # 让所有归档条目使用固定修改时间（不触碰源文件时间戳）。
            try:
                from py7zr import py7zr as _py7zr_mod
                orig_make_file_info = py7zr.SevenZipFile._make_file_info

                def _make_file_info_fixed(target, arcname=None, dereference=False):
                    fi = orig_make_file_info(target, arcname, dereference)
                    ts = _py7zr_mod.ArchiveTimestamp.from_datetime(fixed_ts)
                    fi["creationtime"] = ts
                    fi["lastwritetime"] = ts
                    fi["lastaccesstime"] = ts
                    return fi

                py7zr.SevenZipFile._make_file_info = staticmethod(_make_file_info_fixed)
            except Exception:
                orig_make_file_info = None
        try:
            with py7zr.SevenZipFile(arc_path, "w", **zkw) as z:
                for i, (full, arcname) in enumerate(files, 1):
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    z.write(full, arcname=arcname)
                    done += os.path.getsize(full)
                    if progress:
                        name = os.path.basename(full)
                        if single_big:
                            progress(1.0, T("已处理 1/1：%s") % name)
                        else:
                            progress(done / total, "%s (%d/%d)：%s" % (verb, i, n, name))
        except Cancelled:
            clean_arc()
            raise
        finally:
            if orig_make_file_info is not None:
                py7zr.SevenZipFile._make_file_info = orig_make_file_info
        return n
    else:
        import pyzipper
        comp = pyzipper.ZIP_STORED if store else pyzipper.ZIP_DEFLATED
        chunk_size = 1024 * 1024 if store else 262144
        try:
            with pyzipper.AESZipFile(arc_path, "w", compression=comp) as z:
                if password:
                    z.setencryption(pyzipper.WZ_AES, nbits=256)
                    z.setpassword(password.encode("utf-8"))
                for i, (full, arcname) in enumerate(files, 1):
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    if fixed_dt:
                        zinfo = z.zipinfo_cls(arcname, date_time=zip_time)
                        zinfo.compress_type = comp
                        zinfo.external_attr = 0o600 << 16
                        target = zinfo
                    else:
                        target = arcname
                    with open(full, "rb") as fi, z.open(target, "w") as fo:
                        while True:
                            if cancel is not None and cancel.is_set():
                                raise Cancelled()
                            chunk = fi.read(chunk_size)
                            if not chunk:
                                break
                            fo.write(chunk)
                            done += len(chunk)
                            if progress:
                                progress(
                                    done / total,
                                    "%s (%d/%d)：%s" % (verb, i, n, os.path.basename(full)),
                                )
        except Cancelled:
            clean_arc()
            raise
        return n


def _publish_split_volumes(tmp_vols, out_path):
    """事务式发布分卷：先备份旧分卷，失败时回滚，成功后清理备份。"""
    parent = os.path.dirname(os.path.abspath(out_path)) or os.getcwd()
    os.makedirs(parent, exist_ok=True)
    backup_dir = tempfile.mkdtemp(prefix=".iv-vol-backup-", dir=parent)
    old_paths = [out_path] + _all_split_volume_paths(out_path)
    moved_old = []
    published = []
    keep_backup = False
    try:
        for old in old_paths:
            if os.path.exists(old):
                backup = os.path.join(backup_dir, os.path.basename(old))
                os.replace(old, backup)
                moved_old.append((backup, old))
        for i, src_vol in enumerate(tmp_vols, 1):
            dest = "%s.%03d" % (out_path, i)
            os.replace(src_vol, dest)
            published.append(dest)
    except Exception as publish_error:
        for path in reversed(published):
            try: os.remove(path)
            except OSError: pass
        restore_failed = False
        for backup, old in reversed(moved_old):
            try:
                os.replace(backup, old)
            except OSError:
                restore_failed = True
        keep_backup = restore_failed
        if restore_failed:
            raise RuntimeError("分卷发布失败，旧文件恢复未能全部完成。备份保留在：%s" % backup_dir) from publish_error
        raise
    finally:
        if not keep_backup:
            shutil.rmtree(backup_dir, ignore_errors=True)


def compress_plain(src, out_path, fmt, password, progress=None, cancel=None, engine=None, fixed_mtime=None,
                   split_size=None):
    """普通压缩（不伪装进图片）：先写临时文件，成功后再替换到目标，取消/失败不留残件。
    split_size 指定分卷大小（字节）时生成标准分卷 out_path.001、out_path.002…，out_path 本身不再生成。"""
    _ensure_output_not_inside_source(src, out_path)
    if split_size:
        parent = os.path.dirname(os.path.abspath(out_path)) or os.getcwd()
        os.makedirs(parent, exist_ok=True)
        fd, tmp_base = tempfile.mkstemp(prefix=".iv-vol-", suffix="", dir=parent)
        os.close(fd)
        os.remove(tmp_base)
        try:
            n, tmp_vols = make_split_archive(src, tmp_base, fmt, password, split_size, progress,
                                             cancel=cancel, engine=engine, fixed_mtime=fixed_mtime)
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            _publish_split_volumes(tmp_vols, out_path)
            final_vols = ["%s.%03d" % (out_path, i) for i in range(1, len(tmp_vols) + 1)]
            total_size = sum(os.path.getsize(p) for p in final_vols)
            return {"count": n, "out_size": total_size, "fmt": fmt, "encrypted": bool(password),
                    "split": True, "split_size": int(split_size), "volumes": final_vols}
        except Exception:
            _remove_split_files(tmp_base)
            raise
    parent = os.path.dirname(os.path.abspath(out_path)) or os.getcwd()
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".iv-archive-", suffix=".ivpart", dir=parent)
    os.close(fd)
    os.remove(tmp)
    try:
        n = make_archive(src, tmp, fmt, password, progress, cancel=cancel, engine=engine,
                         fixed_mtime=fixed_mtime)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        # os.replace 在同一文件系统内原子替换；失败时原目标文件仍保留。
        os.replace(tmp, out_path)
        return {"count": n, "out_size": os.path.getsize(out_path), "fmt": fmt, "encrypted": bool(password)}
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------
# 解压 / 还原
# --------------------------------------------------------------------------
def _find_sig_offset(path, sig):
    """分块查找签名位置（不把整个大文件读进内存）"""
    prev = b""
    base = 0
    overlap = len(sig) - 1
    with open(path, "rb") as f:
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                return -1
            buf = prev + chunk
            idx = buf.find(sig)
            if idx != -1:
                return base - len(prev) + idx
            base += len(chunk)
            prev = buf[-overlap:] if overlap > 0 else b""


def _zip_start_offset(path, size):
    """通过文件尾部 EOCD 计算 zip 真正起始位置（支持伪装图片前面有图片字节）"""
    import struct
    tail_len = min(size, 65557 + 22)
    with open(path, "rb") as f:
        f.seek(size - tail_len)
        tail = f.read()
    pos = len(tail)
    while True:
        i = tail.rfind(b"PK\x05\x06", 0, pos)
        if i < 0 or i + 22 > len(tail):
            return -1
        try:
            cd_size, cd_off = struct.unpack_from("<II", tail, i + 12)
        except Exception:
            return -1
        eocd_abs = size - tail_len + i
        start = eocd_abs - cd_size - cd_off
        if start >= 0:
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    head = f.read(4)
                if head in (b"PK\x03\x04", b"PK\x05\x06"):
                    return start
            except OSError:
                pass
        pos = i


def detect_archive(path):
    """检测文件里是否含压缩包，返回 {'kind','offset','embedded','size'}；识别不了返回 None。
    对标准分卷（.7z.001 / .zip.001 等）额外返回 split=True、parts、first。"""
    sv = split_volume_info(path)
    probe = sv["first"] if sv else path
    try:
        size = os.path.getsize(probe)
    except OSError:
        return None
    ext = os.path.splitext(probe)[1].lower()
    if sv:
        ext = os.path.splitext(sv["base"])[1].lower()
    deep = (not sv) and (ext in CARRIER_EXT or ext in IMG_EXT or size <= 64 * 1024 * 1024)
    if deep:
        offm = _find_sig_offset(probe, MULTI_MAGIC)
        if offm >= 0:
            return {"kind": "multi", "offset": offm, "embedded": offm > 0, "size": size}
    kind = None
    offset = -1
    try:
        with open(probe, "rb") as fh:
            head = fh.read(64)
    except OSError:
        head = b""
    if head.startswith(SEVENZ_SIG):
        kind, offset = "7z", 0
    elif head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        kind, offset = "zip", 0
    elif head.startswith(b"Rar!\x1a\x07"):
        kind, offset = "rar", 0
    elif deep:
        off7 = _find_sig_offset(probe, SEVENZ_SIG)
        if off7 >= 0:
            kind, offset = "7z", off7
    if kind is None:
        zoff = _zip_start_offset(probe, size)
        if zoff >= 0:
            kind, offset = "zip", zoff
    if kind is None and deep:
        for sig, k in ((b"Rar!\x1a\x07", "rar"), (b"\x1f\x8b\x08", "gz"),
                       (b"\xfd7zXZ\x00", "xz"), (b"BZh", "bz2")):
            o = _find_sig_offset(probe, sig)
            if o >= 0:
                kind, offset = k, o
                break
    if not kind:
        if ext == ".7z":
            kind, offset = "7z", 0
        elif ext == ".zip":
            kind, offset = "zip", 0
        elif ext == ".rar":
            kind, offset = "rar", 0
        elif ext in (".tar", ".tgz", ".gz", ".xz", ".bz2"):
            kind, offset = "other", 0
    if not kind or offset < 0:
        return None
    if sv:
        if kind == "multi":
            return None
        return {"kind": kind, "offset": 0, "embedded": False, "size": sv["total_size"],
                "split": True, "parts": sv["count"], "first": sv["first"]}
    return {"kind": kind, "offset": offset, "embedded": offset > 0, "size": size}


def _blob_kind(data):
    if data.startswith(SEVENZ_SIG):
        return "7z"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    return "bin"


def read_multi_blob_ranges(path, offset):
    """校验 IVMULTI 容器并返回 (数据偏移, 长度, 类型)，不把大文件载入内存。"""
    ranges = []
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(offset)
            if f.read(len(MULTI_MAGIC)) != MULTI_MAGIC:
                return []
            raw = f.read(4)
            if len(raw) != 4:
                return []
            count = int.from_bytes(raw, "big")
            if count < 1 or count > 64:
                return []
            for _ in range(count):
                raw = f.read(4)
                if len(raw) != 4:
                    return []
                length = int.from_bytes(raw, "big")
                start = f.tell()
                if length <= 0 or length > file_size - start:
                    return []
                sig = f.read(min(8, length))
                if sig.startswith(SEVENZ_SIG):
                    kind = "7z"
                elif sig.startswith((b"PK\x03\x04", b"PK\x05\x06")):
                    kind = "zip"
                else:
                    return []
                f.seek(start + length)
                ranges.append((start, length, kind))
            if f.tell() != file_size:
                return []
    except (OSError, OverflowError):
        return []
    return ranges


def _copy_file_range(src_path, start, length, dst_file, cancel=None):
    with open(src_path, "rb") as fi:
        fi.seek(start)
        remaining = int(length)
        while remaining:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            chunk = fi.read(min(4 * 1024 * 1024, remaining))
            if not chunk:
                raise ValueError("多包容器数据不完整。")
            dst_file.write(chunk)
            remaining -= len(chunk)


def inspect_payload(src, password=""):
    """查看文件里隐藏的归档信息（不解压到磁盘）。返回 dict：
    embedded, kind, carrier_size, payload_size, locked, entries=[(name,size)], total_size"""
    info = detect_archive(src)
    if not info:
        raise ValueError(T("没有在文件里找到可识别的压缩包（支持 7z / zip，或本软件生成的伪装图片）"))
    tmp = tempfile.mkdtemp(prefix="iv_inspect_")
    entries = []
    locked = False
    try:
        from PIL import Image  # noqa: F401
        ranges = []
        if info["kind"] == "multi":
            ranges = read_multi_blob_ranges(src, info["offset"])
            if not ranges:
                raise ValueError(T("多包容器已损坏或无法读取"))
        else:
            length = info["size"] - info["offset"]
            ranges = [(info["offset"], length, info["kind"])]
        for bi, (blob_offset, blob_length, kind) in enumerate(ranges):
            p = os.path.join(tmp, "part%d.%s" % (bi, kind if kind != "bin" else "bin"))
            with open(p, "wb") as f:
                _copy_file_range(src, blob_offset, blob_length, f)
            if kind == "zip":
                try:
                    import pyzipper
                    with pyzipper.AESZipFile(p, "r") as z:
                        for zi in z.infolist():
                            entries.append((zi.filename, int(getattr(zi, "file_size", 0) or 0)))
                except Exception:
                    locked = True
            elif kind == "7z":
                try:
                    import py7zr
                    kw = {"password": password} if password else {}
                    with py7zr.SevenZipFile(p, "r", **kw) as z:
                        for fi in z.list():
                            entries.append((fi.filename, int(getattr(fi, "uncompressed", 0) or 0)))
                except Exception:
                    locked = True
            else:
                locked = True
        carrier_size = info["offset"] if info["offset"] > 0 else info["size"]
        payload_size = info["size"] - info["offset"]
        return {
            "embedded": bool(info["offset"] > 0),
            "kind": info["kind"],
            "carrier_size": carrier_size,
            "payload_size": payload_size,
            "locked": locked,
            "entries": entries,
            "total_size": sum(s for _n, s in entries),
            "parts": len(ranges),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def remove_hidden_payload(src, out_path):
    """移除隐藏归档并另存；采用同目录临时文件，失败不损坏已有输出。"""
    info = detect_archive(src)
    if not info or info["offset"] <= 0:
        raise ValueError(T("这个文件里没有可移除的隐藏内容"))
    if os.path.normcase(os.path.realpath(os.path.abspath(src))) == os.path.normcase(os.path.realpath(os.path.abspath(out_path))):
        raise ValueError(T("移除隐藏内容需要另存为新文件，不能直接覆盖原文件"))
    parent = os.path.dirname(os.path.abspath(out_path)) or os.getcwd()
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".iv-remove-", suffix=".tmp", dir=parent)
    os.close(fd)
    try:
        remain = info["offset"]
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while remain > 0:
                chunk = fi.read(min(4 * 1024 * 1024, remain))
                if not chunk:
                    raise ValueError("载体文件不完整，未能安全移除隐藏内容。")
                fo.write(chunk)
                remain -= len(chunk)
        os.replace(tmp, out_path)
        return {"out_size": os.path.getsize(out_path), "removed_size": info["size"] - info["offset"]}
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _unique_out(path):
    if not os.path.exists(path):
        return path
    d, fn = os.path.dirname(path), os.path.basename(path)
    stem, ext = os.path.splitext(fn)
    i = 1
    while True:
        p = os.path.join(d, "%s(%d)%s" % (stem, i, ext))
        if not os.path.exists(p):
            return p
        i += 1


def rejoin_split_parts(out_dir):
    """分片提取完成后，自动把 .ivpart001+... 还原成原文件，并清理分片与清单"""
    done = []
    if not os.path.isdir(out_dir):
        return done
    # 先给 out_dir 下所有文件建立「文件名 -> 实际路径」索引，兼容分片被解到不同子目录的情况
    all_files = {}
    for root, _dns, fns in os.walk(out_dir):
        for fn in fns:
            all_files.setdefault(fn, os.path.join(root, fn))
    metas = [(root, fn) for root, _dns, fns in os.walk(out_dir) for fn in fns
             if fn.lower().endswith(".ivsplit.json")]
    for root, fn in metas:
        mp = os.path.join(root, fn)
        try:
            with open(mp, "r", encoding="utf-8") as f:
                meta = json.load(f)
            name = str(meta.get("name") or "")
            n = int(meta.get("parts") or 0)
            if not name or n < 2 or os.path.basename(name) != name or "/" in name or "\\" in name:
                continue
            try:
                _validate_archive_members([name])
            except ValueError:
                continue
            parts = [all_files.get("%s.ivpart%03d" % (name, i)) for i in range(1, n + 1)]
            if not all(p and os.path.isfile(p) for p in parts):
                continue
            target = _unique_out(os.path.join(out_dir, name))
            tmp = target + ".ivjoin"
            with open(tmp, "wb") as fo:
                for p in parts:
                    with open(p, "rb") as fi:
                        shutil.copyfileobj(fi, fo, 4 * 1024 * 1024)
            os.replace(tmp, target)
            for p in parts:
                try: os.remove(p)
                except OSError: pass
            try: os.remove(mp)
            except OSError: pass
            done.append(target)
            all_files = {}
            for r2, _d2, f2 in os.walk(out_dir):
                for x in f2:
                    all_files.setdefault(x, os.path.join(r2, x))
        except Exception:
            continue
    return done


def hide_split_many(carriers, src, out_dir, fmt, password, progress=None, cancel=None, engine=None, fixed_mtime=None):
    """把文件夹按文件分组、或把单个大文件切成多段，分别隐藏到多张载体文件里"""
    carriers = [c for c in carriers if c and os.path.isfile(c)]
    if len(carriers) < 2:
        raise ValueError(T("分片藏入至少需要 2 个载体文件"))
    if not src or not os.path.exists(src):
        raise ValueError(T("请先选择要分片隐藏的文件或文件夹"))
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="iv_split_")
    outputs = []
    try:
        base = os.path.basename(src.rstrip("\\/"))
        stem = os.path.splitext(base)[0] if os.path.isfile(src) else base
        plans = []
        if os.path.isdir(src):
            allf = collect_files(src)
            groups = [[] for _ in carriers]
            loads = [0] * len(carriers)
            for full, rel in sorted(allf, key=lambda x: os.path.getsize(x[0]), reverse=True):
                gi = min(range(len(groups)), key=lambda i: loads[i])
                groups[gi].append((full, rel)); loads[gi] += os.path.getsize(full)
            groups = [g for g in groups if g]
            if len(groups) < 2:
                raise ValueError(T("文件数量太少，无法分片；请少选几个载体"))
            for gi, grp in enumerate(groups):
                st = os.path.join(tmp, "part%03d" % gi)
                root = os.path.join(st, base)
                for full, rel in grp:
                    dest = os.path.join(root, rel.replace("/", os.sep))
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    try:
                        os.link(full, dest)
                    except OSError:
                        shutil.copy2(full, dest)
                plans.append(st)
        else:
            total = os.path.getsize(src)
            n = len(carriers)
            size = (total + n - 1) // n
            meta = {"name": base, "parts": n, "size": total}
            with open(src, "rb") as fi:
                for i in range(n):
                    st = os.path.join(tmp, "part%03d" % i)
                    os.makedirs(st)
                    remain = min(size, max(0, total - i * size))
                    part = os.path.join(st, "%s.ivpart%03d" % (base, i + 1))
                    with open(part, "wb") as fo:
                        left = remain
                        while left > 0:
                            if cancel is not None and cancel.is_set():
                                raise Cancelled()
                            chunk = fi.read(min(4 * 1024 * 1024, left))
                            if not chunk:
                                break
                            fo.write(chunk); left -= len(chunk)
                    if i == 0:
                        with open(os.path.join(st, base + ".ivsplit.json"), "w", encoding="utf-8") as mf:
                            json.dump(meta, mf, ensure_ascii=False)
                    if remain > 0:
                        plans.append(st)
            if len(plans) < 2:
                raise ValueError(T("文件太小，无法分成多片"))
        for i, st in enumerate(plans[:len(carriers)]):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            c = carriers[i]
            ext = os.path.splitext(c)[1] or ".jpg"
            out = _unique_out(os.path.join(out_dir, "%s_分片%d_加密%s" % (stem, i + 1, ext)))
            def _sub(frac, text, i=i):
                if progress:
                    if frac is None:
                        progress(None, text)
                    else:
                        progress((i + float(frac)) / len(plans), text)
            hide_file(c, st, out, fmt, password, _sub, cancel=cancel, engine=engine,
                      fixed_mtime=fixed_mtime)
            outputs.append(out)
        if progress:
            progress(1.0, T("分片加密完成"))
        return {"outputs": outputs, "parts": len(outputs)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _count_files(d):
    n = 0
    for _dp, _dn, fns in os.walk(d):
        n += len(fns)
    return n


def _list_rel_files(d):
    out = set()
    if not os.path.isdir(d):
        return out
    for dp, _dn, fns in os.walk(d):
        for fn in fns:
            out.add(os.path.relpath(os.path.join(dp, fn), d))
    return out


def _map_extract_error(text):
    low = (text or "").lower()
    if any(k in low for k in ("wrong password", "cannot open encrypted", "encrypted archive",
                              "bad password", "password required", "password is incorrect")):
        return ValueError(T("密码错误，或压缩包已损坏"))
    return None


def _external_extract(kind, exe, arc_path, out_dir, password, progress, cancel):
    """用外部命令行（7za/7z/Bandizip）解压"""
    if kind == ENGINE_BANDIZIP:
        args = [exe, "x", "-y", "-aoa", "-o:" + out_dir]
        if password:
            args.append("-p:" + password)
        args.append(arc_path)
        encoding = "utf-8"
        label = T("正在解压")
    else:
        args = [exe, "x", "-y", "-aoa", "-bsp1", "-p" + password, "-o" + out_dir, arc_path]
        encoding = "mbcs"
        label = T("正在解压")

    def on_token(s):
        if not progress:
            return
        m = re.search(r"(\d+)%", s)
        if m:
            pct = max(0, min(100, int(m.group(1))))
            detail = s[:m.start()].strip()
            txt = "%s %d%%" % (label, pct)
            if detail:
                txt += "：%s" % detail
            progress(pct / 100.0, txt)
        elif kind == ENGINE_BANDIZIP and ("extract" in s.lower() or "解压" in s):
            progress(None, "%s：%s" % (label, s[:60]))

    rc, tail = _run_external(args, None, cancel, encoding, on_token, progress, "%s…" % label)
    if rc != 0:
        text = "\n".join(tail)
        low = text.lower()
        if not password and any(k in low for k in ("wrong password", "cannot open encrypted", "encrypted archive", "password")):
            raise ValueError(T("该压缩包已加密，请输入密码"))
        verr = _map_extract_error(text)
        if verr:
            raise verr
        lines = [x for x in tail if x.strip()][-3:]
        raise RuntimeError(T("解压失败（返回码 %s）%s") % (rc, ("：" + " / ".join(lines)) if lines else ""))


def _validate_archive_members(names):
    """拒绝绝对路径、目录穿越、Windows ADS/设备名和重复归档路径。"""
    seen = set()
    reserved = {"CON", "PRN", "AUX", "NUL"}
    reserved.update("COM%d" % i for i in range(1, 10))
    reserved.update("LPT%d" % i for i in range(1, 10))
    for raw in names:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise ValueError("压缩包包含无效文件路径。")
        name = raw.replace("\\", "/")
        if name.startswith(("/", "//")) or re.match(r"^[A-Za-z]:", name):
            raise ValueError("压缩包包含绝对路径，已拒绝解压。")
        parts = [x for x in name.split("/") if x not in ("", ".")]
        if not parts or any(x == ".." for x in parts):
            raise ValueError("压缩包包含目录穿越路径，已拒绝解压。")
        for part in parts:
            if ":" in part or part.endswith((".", " ")):
                raise ValueError("压缩包包含不安全的 Windows 文件名。")
            stem = part.split(".", 1)[0].upper()
            if stem in reserved:
                raise ValueError("压缩包包含 Windows 保留设备名。")
        key = "/".join(parts).casefold()
        if key in seen:
            raise ValueError("压缩包包含重复文件路径，已拒绝解压。")
        seen.add(key)


def _preflight_archive_paths(kind, arc_path, password=""):
    """在调用外部解压器前尽可能检查归档条目路径。"""
    if kind == "zip":
        import zipfile
        with zipfile.ZipFile(arc_path, "r") as zf:
            infos = zf.infolist()
            _validate_archive_members([i.filename for i in infos])
            for info in infos:
                mode = (info.external_attr >> 16) & 0xFFFF
                if (mode & 0o170000) == 0o120000:
                    raise ValueError("压缩包包含符号链接，已拒绝解压。")
                if (mode & 0o170000) not in (0, 0o100000, 0o040000):
                    raise ValueError("压缩包包含特殊文件类型，已拒绝解压。")
    elif kind == "7z":
        import py7zr
        kw = {"password": password} if password else {}
        try:
            with py7zr.SevenZipFile(arc_path, "r", **kw) as z:
                members = z.list()
                _validate_archive_members([getattr(x, "filename", "") for x in members])
                for member in members:
                    if getattr(member, "is_symlink", False) or getattr(member, "is_junction", False):
                        raise ValueError("压缩包包含链接条目，已拒绝解压。")
        except ValueError:
            raise
        except Exception as e:
            if not password and ("password" in str(e).lower() or type(e).__name__ == "PasswordRequired"):
                raise ValueError(T("该压缩包已加密，请输入密码"))
            raise


def _commit_extracted_tree(staging_dir, out_dir):
    """安全合并临时解压结果；冲突改名，失败时回滚本次已发布的文件。"""
    published = []
    created_dirs = []
    try:
        for root, dirs, files in os.walk(staging_dir, topdown=True, followlinks=False):
            for dn in list(dirs):
                full = os.path.join(root, dn)
                if os.path.islink(full):
                    raise ValueError("解压结果包含目录链接，已停止写入。")
            rel_dir = os.path.relpath(root, staging_dir)
            target_dir = out_dir if rel_dir == "." else os.path.join(out_dir, rel_dir)
            missing = []
            probe = target_dir
            while not os.path.exists(probe):
                missing.append(probe)
                parent = os.path.dirname(probe)
                if parent == probe:
                    break
                probe = parent
            os.makedirs(target_dir, exist_ok=True)
            created_dirs.extend(reversed(missing))
            for fn in files:
                src_file = os.path.join(root, fn)
                if os.path.islink(src_file) or not os.path.isfile(src_file):
                    raise ValueError("解压结果包含链接或特殊文件，已停止写入。")
                target = _unique_out(os.path.join(target_dir, fn))
                # os.rename 不会复制半个文件；源和目标在同一文件系统内。
                os.rename(src_file, target)
                published.append(target)
    except Exception:
        for path in reversed(published):
            try:
                if os.path.isfile(path) or os.path.islink(path):
                    os.remove(path)
            except OSError:
                pass
        for path in reversed(created_dirs):
            try:
                os.rmdir(path)
            except OSError:
                pass
        raise


def _internal_extract(kind, arc_path, out_dir, password, progress, cancel):
    """用内置 Python 库解压（py7zr 解 7z / pyzipper 解 zip，兼容兜底）"""
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if kind == "7z":
        import py7zr
        if progress:
            progress(None, T("正在解压…"))
        kw = {}
        if password:
            kw["password"] = password
        try:
            with py7zr.SevenZipFile(arc_path, "r", **kw) as z:
                members = z.list()
                _validate_archive_members([getattr(x, "filename", "") for x in members])
                for member in members:
                    if getattr(member, "is_symlink", False) or getattr(member, "is_junction", False):
                        raise ValueError("压缩包包含不允许解压的链接条目。")
                z.extractall(path=out_dir)
        except (Cancelled, ValueError):
            raise
        except Exception as e:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            msg = str(e)
            if not password and ("password" in msg.lower() or type(e).__name__ == "PasswordRequired"):
                raise ValueError(T("该压缩包已加密，请输入密码"))
            if type(e).__name__ in ("PasswordRequired", "LZMAError") or "password" in msg.lower() or "crc" in msg.lower():
                raise ValueError(T("密码错误，或压缩包已损坏"))
            raise RuntimeError(T("解压失败：%s") % (msg or type(e).__name__))
        if progress:
            progress(1.0, T("解压完成"))
        return
    if kind == "zip":
        import pyzipper
        try:
            with pyzipper.AESZipFile(arc_path, "r") as z:
                infos = z.infolist()
                _validate_archive_members([i.filename for i in infos])
                if password:
                    z.setpassword(password.encode("utf-8"))
                total = sum(max(1, getattr(i, "compress_size", 0) or 1) for i in infos) or 1
                done = 0
                base_out = os.path.abspath(out_dir)
                for info in infos:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    name = info.filename.replace("\\", "/")
                    _validate_archive_members([name])
                    mode = (getattr(info, "external_attr", 0) >> 16) & 0xFFFF
                    if (mode & 0o170000) == 0o120000:
                        raise ValueError("压缩包包含符号链接，已拒绝解压。")
                    dest = os.path.abspath(os.path.join(base_out, *name.split("/")))
                    if not (dest == base_out or dest.startswith(base_out + os.sep)):
                        raise ValueError("压缩包包含越界路径，已拒绝解压。")
                    if info.is_dir() or name.endswith("/"):
                        os.makedirs(dest, exist_ok=True)
                        continue
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    try:
                        with z.open(info, "r") as fi, open(dest, "wb") as fo:
                            while True:
                                if cancel is not None and cancel.is_set():
                                    raise Cancelled()
                                chunk = fi.read(1024 * 1024)
                                if not chunk:
                                    break
                                fo.write(chunk)
                    except Cancelled:
                        raise
                    except RuntimeError as e:
                        msg = str(e)
                        if not password and "password required" in msg.lower():
                            raise ValueError(T("该压缩包已加密，请输入密码"))
                        raise ValueError(T("密码错误，或压缩包已损坏"))
                    done += max(1, getattr(info, "compress_size", 0) or 1)
                    if progress:
                        progress(min(1.0, done / total), T("正在解压：%s") % os.path.basename(name.rstrip("/")))
        except (ValueError, Cancelled):
            raise
        except Exception as e:
            msg = str(e)
            if not password and "password required" in msg.lower():
                raise ValueError(T("该压缩包已加密，请输入密码"))
            raise ValueError(T("密码错误，或压缩包已损坏（%s）") % (msg or type(e).__name__))
        return
    raise ValueError(T("内置兼容引擎只支持 7z / zip；请在设置里改用内置 7-Zip（或安装 Bandizip / 7-Zip）"))


def _extract_archive_staged(src, out_dir, password="", progress=None, cancel=None, engine=None):
    """解压归档，或从伪装图片中取出并解压。返回 {'kind','embedded','count'}"""
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if not src or not os.path.isfile(src):
        raise ValueError(T("找不到要解压的文件"))
    sv = split_volume_info(src)
    if sv:
        src = sv["first"]
    info = detect_archive(src)
    if not info:
        raise ValueError(T("没有在文件里找到可识别的压缩包（支持 7z / zip，或本软件生成的伪装图片）"))
    kind = info["kind"]
    if kind == "multi":
        ranges = read_multi_blob_ranges(src, info["offset"])
        if not ranges:
            raise ValueError(T("多包容器已损坏或无法读取"))
        tmpm = tempfile.mkdtemp(prefix="iv_multi_")
        total_count = 0
        try:
            for bi, (blob_offset, blob_length, bk) in enumerate(ranges):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                ext = ".7z" if bk == "7z" else ".zip"
                p = os.path.join(tmpm, "part%d%s" % (bi, ext))
                with open(p, "wb") as f:
                    _copy_file_range(src, blob_offset, blob_length, f, cancel)
                def _sub(frac, text, bi=bi):
                    if not progress:
                        return
                    if frac is None:
                        progress(None, text)
                    else:
                        progress((bi + float(frac)) / len(ranges), text)
                r = extract_archive(p, out_dir, password, progress=_sub, cancel=cancel, engine=engine)
                total_count += int(r.get("count", 0))
            if progress:
                progress(1.0, T("解压完成"))
            return {"kind": "multi", "embedded": True, "count": total_count}
        finally:
            shutil.rmtree(tmpm, ignore_errors=True)
    wanted = engine or load_settings().get("extract_engine", ENGINE_BUILTIN)
    if sv:
        # 标准分卷固定交给 7-Zip 命令行（内置 7za 优先）；内置兼容引擎/Bandizip 不支持多卷
        if engine_available(ENGINE_BUILTIN):
            eng = ENGINE_BUILTIN
        elif engine_available(ENGINE_SYSTEM7Z):
            eng = ENGINE_SYSTEM7Z
        else:
            raise RuntimeError(T("解压分卷需要内置 7-Zip 引擎（7za.exe 缺失）"))
    else:
        eng = resolve_engine(wanted) if wanted in ENGINE_ORDER else ENGINE_BUILTIN
    if (not sv) and eng == ENGINE_INTERNAL and kind not in ("7z", "zip"):
        # 兼容引擎解不了 rar/gz 等，若本机有外部工具则自动顶上
        for k in (ENGINE_BUILTIN, ENGINE_BANDIZIP, ENGINE_SYSTEM7Z):
            if engine_available(k):
                eng = k
                break

    if kind in ("7z", "zip") and not sv:
        # 若为伪装文件，先从载体提取归档，再对真实归档做预检。
        pass
    out_dir = os.path.abspath(out_dir)
    existed = os.path.isdir(out_dir)
    before = _list_rel_files(out_dir) if existed else set()
    os.makedirs(out_dir, exist_ok=True)

    tmpdir = None
    arc_path = src
    ok_done = False
    try:
        if info["embedded"] or info["offset"] > 0:
            if progress:
                progress(None, T("正在从文件里取出隐藏的压缩包…"))
            tmpdir = tempfile.mkdtemp(prefix="iv_ext_")
            ext = {"7z": ".7z", "zip": ".zip", "rar": ".rar"}.get(kind, ".bin")
            arc_path = os.path.join(tmpdir, "payload" + ext)
            remaining = info["size"] - info["offset"]
            done = 0
            with open(src, "rb") as fi, open(arc_path, "wb") as fo:
                fi.seek(info["offset"])
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    chunk = fi.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    fo.write(chunk)
                    done += len(chunk)
                    if progress and remaining > 0:
                        # 拷贝阶段占前 5% 进度
                        progress(done / float(remaining) * 0.05, T("正在从文件里取出隐藏的压缩包…"))
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if kind in ("7z", "zip") and not sv:
            _preflight_archive_paths(kind, arc_path, password)

        def sub_progress(frac, text):
            if not progress:
                return
            if frac is None:
                progress(None, text)
            else:
                progress(0.05 + 0.95 * frac, text)

        if eng == ENGINE_INTERNAL:
            _internal_extract(kind, arc_path, out_dir, password, sub_progress, cancel)
        else:
            exe = engine_path(eng)
            if not exe:
                raise RuntimeError(T("所选程序不可用：%s") % engine_display(eng))
            _external_extract(eng, exe, arc_path, out_dir, password, sub_progress, cancel)
        ok_done = True
        if progress:
            progress(1.0, T("解压完成"))
        try:
            rejoin_split_parts(out_dir)
        except Exception:
            pass
        after = _list_rel_files(out_dir)
        new_files = after - before
        count = len(new_files) if new_files else len(after)
        return {"kind": kind, "embedded": info["embedded"], "count": count,
                "split": bool(sv), "parts": sv["count"] if sv else 0}
    except Cancelled:
        if not existed:
            shutil.rmtree(out_dir, ignore_errors=True)
        raise
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def extract_archive(src, out_dir, password="", progress=None, cancel=None, engine=None):
    """安全解压：先解到独立临时目录，成功后再合并；绝不覆盖目标目录中的已有文件。"""
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    out_dir = os.path.abspath(out_dir)
    parent = os.path.dirname(out_dir) or os.getcwd()
    os.makedirs(parent, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".iv-extract-", dir=parent)
    try:
        result = _extract_archive_staged(src, staging, password, progress, cancel, engine)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        _commit_extracted_tree(staging, out_dir)
        return result
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def hide_file(image_path, src_path, out_path, fmt, password, progress=None, cancel=None, engine=None, fixed_mtime=None, append=False):
    """把 src_path 加密后追加到载体文件（图片 / PDF / MP4 / 音频等）末尾，写出到 out_path
    progress(frac, text)：frac 为 0~1 的总进度（None 表示不确定进度），text 为说明
    cancel: threading.Event；置位后尽快中止（压缩阶段直接结束压缩进程），并删掉写了一半的成品
    engine: 压缩程序（builtin / bandizip / system7z / internal），默认读取设置（内置 7-Zip）
    fixed_mtime: "YYYY-MM-DD" / "__NOW__" / None；指定后归档内所有文件统一使用该修改时间
    append: True 时在已有隐藏包基础上追加新归档（一图多包）
    """
    from PIL import Image

    if os.path.normcase(os.path.realpath(os.path.abspath(out_path))) == os.path.normcase(os.path.realpath(os.path.abspath(image_path))):
        raise ValueError(T("输出文件不能覆盖原载体文件，请换一个输出路径"))
    _ensure_output_not_inside_source(src_path, out_path)
    if not os.path.isfile(image_path):
        raise ValueError(T("找不到载体文件"))
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    ext_carrier = os.path.splitext(image_path)[1].lower()
    if ext_carrier in IMG_EXT:
        with Image.open(image_path) as im:
            size = im.size
            fmt_name = im.format
    else:
        size = None
        fmt_name = ext_carrier.lstrip(".").upper() or "FILE"
    multi_prefix = None
    if append:
        info = detect_archive(image_path)
        if info and info.get("offset", 0) > 0:
            prefix_len = info["offset"]
            if info["kind"] == "multi":
                old_blobs = read_multi_blob_ranges(image_path, prefix_len)
                if not old_blobs:
                    raise ValueError(T("多包容器已损坏或无法读取"))
            else:
                if info["kind"] not in ("7z", "zip"):
                    raise ValueError("追加隐藏内容目前只支持已有的 7z / ZIP 隐藏包。")
                old_blobs = [(prefix_len, os.path.getsize(image_path) - prefix_len,
                              info["kind"])]
            multi_prefix = (prefix_len, old_blobs)
        elif info:
            raise ValueError(T("这个文件本身是压缩包，请选择伪装图片作为载体"))

    out_parent = os.path.dirname(os.path.abspath(out_path)) or os.getcwd()
    os.makedirs(out_parent, exist_ok=True)
    fd, staged_out = tempfile.mkstemp(prefix=".iv-output-", suffix=".tmp", dir=out_parent)
    os.close(fd)
    try:
        tmpdir = tempfile.mkdtemp(prefix="iv_")
    except Exception:
        try: os.remove(staged_out)
        except OSError: pass
        raise
    try:
        ext = ".7z" if fmt == "7z" else ".zip"
        arc = os.path.join(tmpdir, "payload" + ext)

        def arch_progress(frac, text):
            if not progress:
                return
            if frac is None:
                progress(None, text)
            else:
                progress(frac * 0.8, text)

        count = make_archive(src_path, arc, fmt, password, arch_progress, cancel=cancel, engine=engine,
                             fixed_mtime=fixed_mtime)
        if cancel is not None and cancel.is_set():
            raise Cancelled()

        # 第二阶段：把「原载体 + 加密包」分块写出（0.8 → 1.0）
        if multi_prefix is not None:
            prefix_len, old_blobs = multi_prefix
            if len(old_blobs) >= 64:
                raise ValueError("一个载体最多保存 64 个隐藏压缩包，请先移除部分内容。")
            if os.path.getsize(arc) > 0xFFFFFFFF:
                raise ValueError("单个隐藏压缩包超过容器格式支持的大小。")
            src_size = prefix_len + len(MULTI_MAGIC) + 4 + len(arc)
            for _blob_offset, blob_length, _blob_kind_name in old_blobs:
                if blob_length > 0xFFFFFFFF:
                    raise ValueError("单个隐藏压缩包超过容器格式支持的大小。")
                src_size += 4 + blob_length
            total_out = src_size
            done = 0
            last_emit = 0.0
            def _emit(n):
                nonlocal done, last_emit
                done += n
                now = time.time()
                if progress and (done >= total_out or now - last_emit >= 0.08):
                    last_emit = now
                    progress(0.8 + 0.2 * done / max(1, total_out), T("正在追加隐藏包…"))
            with open(staged_out, "wb") as fo:
                with open(image_path, "rb") as fi:
                    rem = prefix_len
                    while rem > 0:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        chunk = fi.read(min(4 * 1024 * 1024, rem))
                        if not chunk:
                            break
                        fo.write(chunk); _emit(len(chunk)); rem -= len(chunk)
                fo.write(MULTI_MAGIC); _emit(len(MULTI_MAGIC))
                fo.write((len(old_blobs) + 1).to_bytes(4, "big")); _emit(4)
                for blob_offset, blob_length, _blob_kind_name in old_blobs:
                    fo.write(blob_length.to_bytes(4, "big")); _emit(4)
                    _copy_file_range(image_path, blob_offset, blob_length, fo, cancel)
                    _emit(blob_length)
                arc_size = os.path.getsize(arc)
                fo.write(arc_size.to_bytes(4, "big")); _emit(4)
                with open(arc, "rb") as fi:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        chunk = fi.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        fo.write(chunk); _emit(len(chunk))
            os.replace(staged_out, out_path)
            return {"count": count, "image_size": size, "image_format": fmt_name,
                    "out_size": os.path.getsize(out_path), "parts": len(old_blobs) + 1,
                    "encrypted": bool(password)}
        total_out = os.path.getsize(image_path) + os.path.getsize(arc)
        done = 0
        last_emit = 0.0
        with open(staged_out, "wb") as fo:
            for src_file in (image_path, arc):
                with open(src_file, "rb") as fi:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        chunk = fi.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        fo.write(chunk)
                        done += len(chunk)
                        now = time.time()
                        if progress and (done >= total_out or now - last_emit >= 0.08):
                            last_emit = now
                            progress(0.8 + 0.2 * done / total_out, T("正在写入输出文件…"))
        os.replace(staged_out, out_path)
        return {
            "count": count,
            "image_size": size,
            "image_format": fmt_name,
            "out_size": os.path.getsize(out_path),
            "encrypted": bool(password),
        }
    except Cancelled:
        raise
    finally:
        try:
            if os.path.exists(staged_out):
                os.remove(staged_out)
        except OSError:
            pass
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# 图形界面（PySide6）
# --------------------------------------------------------------------------
def run_gui():
    from PySide6.QtCore import Qt, QSize, QRect, QRectF, QPointF, QTimer, QObject, Signal, QEvent, QLocale, QDate, QDateTime, QTime
    from PySide6.QtGui import (
        QIcon, QPixmap, QPainter, QColor, QPen, QBrush, QPainterPath,
        QFont, QImage, QAction, QLinearGradient, QRadialGradient,
    )
    from PySide6.QtWidgets import (
        QApplication, QWidget, QFrame, QLabel, QLineEdit, QPushButton,
        QToolButton, QVBoxLayout, QHBoxLayout, QFileDialog, QMessageBox,
        QMenu, QProgressBar, QGraphicsDropShadowEffect, QSizePolicy,
        QDialog, QRadioButton, QCheckBox, QDateEdit, QDateTimeEdit, QAbstractSpinBox, QButtonGroup, QStackedWidget,
        QScrollArea, QAbstractButton, QListWidget, QListWidgetItem, QTableWidget,
        QTableWidgetItem, QHeaderView, QInputDialog, QComboBox, QSizeGrip, QAbstractItemView,
    )

    # ---- 颜色 / 字体 ----
    BG, CARD, BORDER = "#F4F6FB", "#FFFFFF", "#E6EBF4"
    BLUE, BLUE_DARK, BLUE_SOFT = "#2563EB", "#1D4ED8", "#EEF4FF"
    TEXT, MUTED, MUTED2 = "#1F2937", "#8A94A6", "#9AA5B8"
    FONT = "Microsoft YaHei UI"

    # ---- 用 QPainter 画的线性图标（无需图片资源） ----
    def make_icon(name, color=BLUE, s=18):
        dpr = 2
        pix = QPixmap(s * dpr, s * dpr)
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.scale(s / 24.0, s / 24.0)
        pen = QPen(QColor(color))
        pen.setWidthF(1.9)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        def poly(points):
            path = QPainterPath()
            path.moveTo(*points[0])
            for pt in points[1:]:
                path.lineTo(*pt)
            p.drawPath(path)

        if name == "image":
            p.drawRoundedRect(QRectF(3, 5, 18, 14), 2, 2)
            p.setBrush(QColor(color)); p.drawEllipse(QPointF(8.4, 9.6), 1.4, 1.4); p.setBrush(Qt.BrushStyle.NoBrush)
            poly([(4.8, 17.2), (9.6, 12.0), (13.0, 15.4), (16.4, 11.8), (19.6, 15.6)])
        elif name == "folder":
            path = QPainterPath()
            path.moveTo(3, 6.5); path.lineTo(9, 6.5); path.lineTo(11, 8.8); path.lineTo(21, 8.8); path.lineTo(21, 19); path.lineTo(3, 19); path.closeSubpath()
            p.drawPath(path)
        elif name == "lock":
            p.drawRoundedRect(QRectF(5, 11, 14, 9), 2, 2)
            path = QPainterPath(); path.moveTo(8, 11); path.cubicTo(8, 3.6, 16, 3.6, 16, 11); p.drawPath(path)
            p.setBrush(QColor(color)); p.drawEllipse(QPointF(12, 15), 1.3, 1.3); p.setBrush(Qt.BrushStyle.NoBrush)
        elif name == "eye":
            path = QPainterPath(); path.moveTo(2.5, 12); path.quadTo(12, 4.0, 21.5, 12); path.quadTo(12, 20.0, 2.5, 12); p.drawPath(path)
            p.drawEllipse(QPointF(12, 12), 3.1, 3.1)
        elif name == "eye_off":
            path = QPainterPath(); path.moveTo(2.5, 12); path.quadTo(12, 4.0, 21.5, 12); path.quadTo(12, 20.0, 2.5, 12); p.drawPath(path)
            p.drawEllipse(QPointF(12, 12), 3.1, 3.1)
            poly([(4, 4), (20, 20)])
        elif name == "dice":
            p.drawRoundedRect(QRectF(4, 4, 16, 16), 3, 3)
            p.setBrush(QColor(color))
            for pt in [(8.6, 8.6), (15.4, 8.6), (8.6, 15.4), (15.4, 15.4)]:
                p.drawEllipse(QPointF(*pt), 1.45, 1.45)
            p.setBrush(Qt.BrushStyle.NoBrush)
        elif name == "shield":
            path = QPainterPath()
            path.moveTo(12, 3.2); path.lineTo(19, 6.0); path.lineTo(19, 11.4)
            path.cubicTo(19, 16.2, 15.8, 19.2, 12, 20.8)
            path.cubicTo(8.2, 19.2, 5, 16.2, 5, 11.4)
            path.lineTo(5, 6.0); path.closeSubpath()
            p.drawPath(path)
            poly([(8.6, 12.1), (11.0, 14.5), (15.5, 9.7)])
        elif name == "check_circle":
            p.setPen(Qt.PenStyle.NoPen); p.setBrush(QColor(BLUE))
            p.drawEllipse(QRectF(2, 2, 20, 20))
            pen2 = QPen(QColor("white")); pen2.setWidthF(2.4); pen2.setCapStyle(Qt.PenCapStyle.RoundCap); pen2.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen2); p.setBrush(Qt.BrushStyle.NoBrush)
            poly([(7.3, 12.2), (10.8, 15.5), (16.8, 9.0)])
        elif name == "circle":
            p.drawEllipse(QPointF(12, 12), 9.2, 9.2)
        elif name == "gear":
            p.drawEllipse(QPointF(12, 12), 4.0, 4.0)
            import math
            for i in range(8):
                a = math.radians(i * 45)
                p.drawLine(QPointF(12 + 5.8 * math.cos(a), 12 + 5.8 * math.sin(a)),
                           QPointF(12 + 8.6 * math.cos(a), 12 + 8.6 * math.sin(a)))
        elif name == "refresh":
            p.drawArc(QRectF(4.5, 4.5, 15, 15), int(40 * 16), int(280 * 16))
            import math
            a = math.radians(40)
            ex, ey = 12 + 7.5 * math.cos(a), 12 - 7.5 * math.sin(a)
            poly([(ex - 3.4, ey - 0.6), (ex, ey), (ex + 0.4, ey - 3.5)])
        elif name == "stop":
            p.drawRoundedRect(QRectF(6.5, 6.5, 11, 11), 1.6, 1.6)
        elif name == "options":
            p.setBrush(QColor(color)); p.setPen(Qt.PenStyle.NoPen)
            for y in (7, 12, 17):
                p.drawEllipse(QPointF(5.2, y), 1.4, 1.4)
            pen2 = QPen(QColor(color)); pen2.setWidthF(1.9); pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen2); p.setBrush(Qt.BrushStyle.NoBrush)
            for y in (7, 12, 17):
                p.drawLine(QPointF(9, y), QPointF(20, y))
        elif name == "doc":
            path = QPainterPath()
            path.moveTo(6, 3.5); path.lineTo(14, 3.5); path.lineTo(19, 8.5); path.lineTo(19, 20.5); path.lineTo(6, 20.5); path.closeSubpath()
            p.drawPath(path)
            poly([(14, 3.5), (14, 8.5), (19, 8.5)])
        elif name == "upload":
            cloud = QPainterPath(); cloud.addEllipse(QRectF(3.2, 11.5, 11.5, 8.6))
            c2 = QPainterPath(); c2.addEllipse(QRectF(8.0, 6.8, 12.6, 12.6)); cloud = cloud.united(c2)
            c3 = QPainterPath(); c3.addEllipse(QRectF(13.2, 11.0, 8.4, 9.0)); cloud = cloud.united(c3)
            p.drawPath(cloud.simplified())
            p.drawLine(QPointF(12, 18.6), QPointF(12, 10.4))
            poly([(8.8, 13.4), (12, 10.2), (15.2, 13.4)])
        elif name == "archive":
            p.drawRoundedRect(QRectF(3.5, 4.5, 17, 15), 2, 2)
            p.drawLine(QPointF(3.5, 9), QPointF(20.5, 9))
            p.drawLine(QPointF(9.5, 4.5), QPointF(9.5, 19.5))
            p.drawLine(QPointF(12.5, 12), QPointF(17, 12))
        elif name == "plus":
            p.drawLine(QPointF(12, 5), QPointF(12, 19))
            p.drawLine(QPointF(5, 12), QPointF(19, 12))
        elif name == "trash":
            p.drawLine(QPointF(4, 7), QPointF(20, 7))
            p.drawLine(QPointF(9, 7), QPointF(10, 4.5)); p.drawLine(QPointF(10, 4.5), QPointF(14, 4.5)); p.drawLine(QPointF(14, 4.5), QPointF(15, 7))
            p.drawRoundedRect(QRectF(6.5, 7, 11, 12.5), 1.5, 1.5)
            p.drawLine(QPointF(10, 10.5), QPointF(10, 16)); p.drawLine(QPointF(14, 10.5), QPointF(14, 16))
        elif name == "chevron_down":
            poly([(6.5, 9.5), (12, 15), (17.5, 9.5)])
        elif name == "play":
            p.setBrush(QColor(color)); p.setPen(Qt.PenStyle.NoPen)
            path = QPainterPath(); path.moveTo(8, 5.5); path.lineTo(18.5, 12); path.lineTo(8, 18.5); path.closeSubpath()
            p.drawPath(path)
        elif name == "layers":
            poly([(12, 4), (20.5, 8.5), (12, 13), (3.5, 8.5), (12, 4)])
            poly([(4, 12.2), (12, 16.5), (20, 12.2)])
            poly([(4, 15.6), (12, 20), (20, 15.6)])
        elif name == "database":
            p.drawEllipse(QRectF(5, 4.5, 14, 5))
            path = QPainterPath(); path.moveTo(5, 7); path.lineTo(5, 17); path.cubicTo(5, 20.2, 19, 20.2, 19, 17); path.lineTo(19, 7); p.drawPath(path)
            p.drawArc(QRectF(5, 9.4, 14, 5), int(180 * 16), int(180 * 16))
        elif name == "clock":
            p.drawEllipse(QPointF(12, 12), 8.4, 8.4)
            poly([(12, 7.5), (12, 12), (15.3, 14.2)])
        elif name == "minimize":
            p.drawLine(QPointF(5.5, 12), QPointF(18.5, 12))
        elif name == "maximize":
            p.drawRoundedRect(QRectF(5.5, 5.5, 13, 13), 1.5, 1.5)
        elif name == "restore":
            p.drawRoundedRect(QRectF(4.5, 8, 10.5, 10.5), 1.2, 1.2)
            poly([(8, 8), (8, 5.5), (18.5, 5.5), (18.5, 16), (16, 16)])
        elif name == "close":
            poly([(6, 6), (18, 18)]); poly([(18, 6), (6, 18)])
        elif name == "check":
            poly([(5.5, 12.5), (10, 17), (18.5, 7.5)])
        elif name == "grid":
            p.drawRoundedRect(QRectF(4, 4, 6.5, 6.5), 1.3, 1.3); p.drawRoundedRect(QRectF(13.5, 4, 6.5, 6.5), 1.3, 1.3)
            p.drawRoundedRect(QRectF(4, 13.5, 6.5, 6.5), 1.3, 1.3); p.drawRoundedRect(QRectF(13.5, 13.5, 6.5, 6.5), 1.3, 1.3)
        p.end()
        return QIcon(pix)

    def shadow(w, blur=22, y=3, alpha=16):
        eff = QGraphicsDropShadowEffect(w)
        eff.setBlurRadius(blur)
        eff.setOffset(0, y)
        eff.setColor(QColor(31, 45, 80, alpha))
        w.setGraphicsEffect(eff)

    def translate_tree(root):
        """把已经建好的静态界面文字按当前语言替换（语言切换在重启后生效）"""
        if LANG == "zh_CN":
            return
        for w in root.findChildren(QLabel):
            t = w.text()
            if t in _TRANSLATIONS.get(LANG, {}):
                w.setText(T(t))
        for w in root.findChildren(QAbstractButton):
            t = w.text()
            if t in _TRANSLATIONS.get(LANG, {}):
                w.setText(T(t))
        for w in root.findChildren(QLineEdit):
            t = w.placeholderText()
            if t in _TRANSLATIONS.get(LANG, {}):
                w.setPlaceholderText(T(t))
        for w in root.findChildren(QWidget):
            t = w.toolTip()
            if t in _TRANSLATIONS.get(LANG, {}):
                w.setToolTip(T(t))

    # ---- 卡片容器 ----
    class Card(QFrame):
        def __init__(self, title, icon_name, parent=None):
            super().__init__(parent)
            self.setObjectName("card")
            shadow(self)
            lay = QVBoxLayout(self)
            lay.setContentsMargins(14, 7, 14, 9)
            lay.setSpacing(5)
            head = QHBoxLayout(); head.setSpacing(6)
            ic = QLabel(); ic.setPixmap(make_icon(icon_name, BLUE, 17).pixmap(17, 17))
            ic.setFixedSize(18, 18)
            tl = QLabel(title)
            tl.setStyleSheet("font-size:13px; font-weight:700; color:%s;" % TEXT)
            head.addWidget(ic); head.addWidget(tl); head.addStretch(1)
            lay.addLayout(head)
            self.body = QVBoxLayout(); self.body.setSpacing(6); self.body.setContentsMargins(0, 1, 0, 0)
            lay.addLayout(self.body)

    # ---- 虚线拖拽区域 ----
    class DropZone(QFrame):
        imageDropped = Signal(str)
        clicked = Signal()

        def __init__(self, title=None, sub_html=None, accept=None, parent=None):
            super().__init__(parent)
            if title is None:
                title = T("拖拽图片到此处")
            self._accept = accept          # 允许的后缀元组；None 表示任意文件
            self.setObjectName("dropZone")
            self.setAcceptDrops(True)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setMinimumHeight(86)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            lay = QVBoxLayout(self); lay.setContentsMargins(8, 4, 8, 4); lay.setSpacing(1)
            lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            ic = QLabel(); ic.setPixmap(make_icon("upload", BLUE, 32).pixmap(32, 32))
            ic.setStyleSheet("background: transparent; border: none;")
            t1 = QLabel(title); t1.setAlignment(Qt.AlignmentFlag.AlignCenter)
            t1.setStyleSheet("font-size:14px; font-weight:700; color:%s; background:transparent; border:none;" % TEXT)
            if sub_html is None:
                sub_html = '%s <span style="color:%s; font-weight:700;">%s</span>' % (T("或"), BLUE, T("点击选择"))
            t2 = QLabel(sub_html)
            t2.setTextFormat(Qt.TextFormat.RichText); t2.setAlignment(Qt.AlignmentFlag.AlignCenter)
            t2.setStyleSheet("font-size:12px; color:%s; background:transparent; border:none;" % MUTED)
            lay.addWidget(ic, 0, Qt.AlignmentFlag.AlignHCenter)
            lay.addWidget(t1); lay.addWidget(t2)

        def _ok(self, path):
            if not path or not os.path.isfile(path):
                return False
            if self._accept is None:
                return True
            return path.lower().endswith(self._accept)

        def mousePressEvent(self, e):
            if e.button() == Qt.MouseButton.LeftButton:
                self.clicked.emit()

        def dragEnterEvent(self, e):
            md = e.mimeData()
            if md.hasUrls():
                for u in md.urls():
                    if u.isLocalFile() and self._ok(u.toLocalFile()):
                        e.acceptProposedAction(); return
            e.ignore()

        def dropEvent(self, e):
            for u in e.mimeData().urls():
                if u.isLocalFile() and self._ok(u.toLocalFile()):
                    self.imageDropped.emit(u.toLocalFile()); return

    # ---- 图片预览框（随窗口宽度自适应缩放缩略图） ----
    class Preview(QFrame):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName("preview")
            self.setMinimumWidth(230)
            self.setMaximumWidth(400)
            self.setMinimumHeight(84)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self._img = None
            self._name = ""
            self._lay = QVBoxLayout(self); self._lay.setContentsMargins(10, 8, 10, 8); self._lay.setSpacing(2)
            self._lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._pix = QLabel(); self._pix.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._pix.setStyleSheet("background: transparent; border: none;")
            self._cap = QLabel(T("图片预览\n未选择图片")); self._cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._cap.setStyleSheet("font-size:12px; color:%s; background:transparent; border:none;" % MUTED2)
            self._lay.addWidget(self._pix, 0, Qt.AlignmentFlag.AlignHCenter)
            self._lay.addWidget(self._cap, 0, Qt.AlignmentFlag.AlignHCenter)

        def clear(self):
            self._img = None
            self._pix.setPixmap(QPixmap())
            self._cap.setText(T("图片预览\n未选择图片"))

        def set_image(self, path):
            ext = os.path.splitext(path)[1].lower()
            if ext not in IMG_EXT:
                self._img = None
                self._pix.setPixmap(QPixmap())
                try:
                    sz = os.path.getsize(path)
                    if sz >= 1024 * 1024:
                        size_txt = "%.1f MB" % (sz / 1048576.0)
                    elif sz >= 1024:
                        size_txt = "%.0f KB" % (sz / 1024.0)
                    else:
                        size_txt = "%d B" % sz
                    if ext in (".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm"):
                        tip = T("视频载体（不解码预览）")
                    elif ext in (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"):
                        tip = T("音频载体（不解码预览）")
                    elif ext == ".pdf":
                        tip = T("PDF 载体（不解码预览）")
                    else:
                        tip = T("非图片载体（不解码预览）")
                    self._cap.setText("%s · %s\n%s" % (os.path.basename(path)[:26], size_txt, tip))
                except OSError:
                    self._cap.setText(T("非图片载体"))
                return
            img = QImage(path)
            if img.isNull():
                self._img = None
                self._pix.setPixmap(QPixmap())
                self._cap.setText(T("图片预览\n无法加载图片"))
                return
            self._img = img
            name = os.path.basename(path)
            if len(name) > 26:
                name = name[:12] + "…" + name[-11:]
            self._name = "%s  ·  %d × %d" % (name, img.width(), img.height())
            self._apply()

        def _apply(self):
            if self._img is None:
                return
            max_w = max(120, self.width() - 24)
            cap_h = self._cap.sizeHint().height() + 4
            max_h = max(40, self.height() - cap_h - 18)
            thumb = self._img.scaled(max_w, max_h, Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
            self._pix.setPixmap(QPixmap.fromImage(thumb))
            self._cap.setText(self._name)

        def resizeEvent(self, ev):
            super().resizeEvent(ev)
            self._apply()

    # ---- 可点击的选项卡片 ----
    class ChoiceCard(QFrame):
        clicked = Signal(str)

        def __init__(self, key, title, subtitle, parent=None):
            super().__init__(parent)
            self.key = key
            self._selected = False
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setMinimumHeight(44)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            lay = QHBoxLayout(self); lay.setContentsMargins(11, 4, 11, 4); lay.setSpacing(9)
            self._ic = QLabel(); self._ic.setFixedSize(19, 19); self._ic.setStyleSheet("background:transparent; border:none;")
            tx = QVBoxLayout(); tx.setSpacing(0); tx.setContentsMargins(0, 0, 0, 0)
            self._t1 = QLabel(title); self._t1.setStyleSheet("font-size:13px; font-weight:700; color:%s; background:transparent; border:none;" % TEXT)
            self._t2 = QLabel(subtitle); self._t2.setStyleSheet("font-size:10px; color:%s; background:transparent; border:none;" % MUTED)
            tx.addWidget(self._t1); tx.addWidget(self._t2)
            lay.addWidget(self._ic); lay.addLayout(tx); lay.addStretch(1)
            self.set_selected(False)

        def set_selected(self, on):
            self._selected = on
            self._ic.setPixmap(make_icon("check_circle" if on else "circle", BLUE if on else "#C6D2E4", 20).pixmap(20, 20))
            if on:
                self.setStyleSheet("ChoiceCard { background:%s; border:1.5px solid %s; border-radius:10px; }" % (BLUE_SOFT, BLUE))
            else:
                self.setStyleSheet("ChoiceCard { background:#FFFFFF; border:1px solid %s; border-radius:10px; }"
                                   "ChoiceCard:hover { border-color:#B9CDF7; }" % BORDER)

        def mousePressEvent(self, e):
            if e.button() == Qt.MouseButton.LeftButton:
                self.clicked.emit(self.key)

    # ---- 左侧带图标的小按钮 ----
    def small_btn(text, icon_name, min_w=150):
        b = QPushButton(text)
        b.setIcon(make_icon(icon_name, BLUE, 16))
        b.setIconSize(QSize(16, 16))
        b.setObjectName("outlineBtn")
        b.setMinimumWidth(min_w); b.setFixedHeight(32)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        return b

    # ---- 设置窗口：选择压缩 / 解压程序 ----
    class RadioCard(QPushButton):
        """液态玻璃风格的单选卡片（标题 + 副标题 + 自定义单选圆点）。"""
        def __init__(self, title, subtitle, tip="", parent=None):
            super().__init__(parent)
            self._title = title
            self._subtitle = subtitle
            self.setObjectName("optCard")
            self.setCheckable(True)
            self.setFixedHeight(62)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(tip or subtitle)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        def paintEvent(self, ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            dark = CURRENT_THEME[0] == "dark"
            en = self.isEnabled()
            checked = self.isChecked()
            hover = self.underMouse() and en
            r = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
            path = QPainterPath(); path.addRoundedRect(r, 12, 12)
            if checked:
                g = QLinearGradient(r.topLeft(), r.bottomRight())
                if dark:
                    g.setColorAt(0.0, QColor(104, 118, 255, 86)); g.setColorAt(1.0, QColor(142, 104, 255, 66))
                else:
                    g.setColorAt(0.0, QColor(96, 132, 255, 40)); g.setColorAt(1.0, QColor(134, 96, 255, 34))
                p.fillPath(path, QBrush(g))
                pen = QPen(QColor("#9AA5FF" if dark else "#7C72F2"), 1.6)
            else:
                if dark:
                    fill = QColor(255, 255, 255, 24 if hover else 12)
                    pen = QPen(QColor(255, 255, 255, 58 if hover else 30), 1.2)
                else:
                    fill = QColor(255, 255, 255, 190 if hover else 130)
                    pen = QPen(QColor(214, 220, 246, 235 if hover else 170), 1.2)
                p.fillPath(path, QBrush(fill))
            p.setPen(pen); p.setBrush(Qt.BrushStyle.NoBrush); p.drawPath(path)
            # 单选圆点
            cx, cy, rr = 20.0, self.height() / 2.0, 8.0
            if checked:
                g2 = QLinearGradient(cx - rr, cy - rr, cx + rr, cy + rr)
                g2.setColorAt(0.0, QColor("#6D8CFF")); g2.setColorAt(1.0, QColor("#8B5CF6"))
                p.setPen(Qt.PenStyle.NoPen); p.setBrush(QBrush(g2))
                p.drawEllipse(QPointF(cx, cy), rr, rr)
                p.setBrush(QColor("#FFFFFF")); p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(cx, cy), 3.0, 3.0)
            else:
                ring = QColor(255, 255, 255, 46) if not en else (QColor("#6A72A2") if dark else QColor("#C3CAE6"))
                p.setPen(QPen(ring, 1.6)); p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(cx, cy), rr, rr)
            # 标题 / 副标题
            tx = 38
            avail = max(20, self.width() - tx - 10)
            if dark:
                c_title = QColor("#F0F3FF") if en else QColor("#757D9E")
                c_sub = QColor("#AAB2D5") if en else QColor("#666E8E")
            else:
                c_title = QColor("#262A4A") if en else QColor("#9AA3C0")
                c_sub = QColor("#7D84A6") if en else QColor("#B7BED4")
            f = QFont(FONT); f.setPixelSize(13); f.setBold(True)
            p.setFont(f); p.setPen(c_title)
            p.drawText(QRect(tx, 10, avail, 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       p.fontMetrics().elidedText(self._title, Qt.TextElideMode.ElideRight, avail))
            f2 = QFont(FONT); f2.setPixelSize(10); f2.setBold(False)
            p.setFont(f2); p.setPen(c_sub)
            p.drawText(QRect(tx, 32, avail, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       p.fontMetrics().elidedText(self._subtitle, Qt.TextElideMode.ElideRight, avail))
            p.end()

    class ThemeOption(QPushButton):
        """设置页的浅色 / 深色主题预览卡。"""
        def __init__(self, code, title, subtitle, parent=None):
            super().__init__(parent)
            self._code = code
            self._title = title
            self._subtitle = subtitle
            self.setObjectName("themeOpt")
            self.setCheckable(True)
            self.setFixedHeight(68)
            self.setMinimumWidth(215)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        def paintEvent(self, ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            dark_ui = CURRENT_THEME[0] == "dark"
            checked = self.isChecked()
            hover = self.underMouse()
            r = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
            path = QPainterPath(); path.addRoundedRect(r, 14, 14)
            if checked:
                g = QLinearGradient(r.topLeft(), r.bottomRight())
                if dark_ui:
                    g.setColorAt(0.0, QColor(104, 118, 255, 82)); g.setColorAt(1.0, QColor(142, 104, 255, 62))
                else:
                    g.setColorAt(0.0, QColor(92, 132, 255, 38)); g.setColorAt(1.0, QColor(134, 96, 255, 30))
                p.fillPath(path, QBrush(g))
                p.setPen(QPen(QColor("#9AA5FF" if dark_ui else "#7C72F2"), 1.7))
            else:
                p.fillPath(path, QBrush(QColor(255, 255, 255, 26 if dark_ui and hover else (12 if dark_ui else (185 if hover else 125)))))
                p.setPen(QPen(QColor(255, 255, 255, 58 if dark_ui else 220) if hover else
                              (QColor(255, 255, 255, 32) if dark_ui else QColor(214, 220, 246, 180)), 1.2))
            p.setBrush(Qt.BrushStyle.NoBrush); p.drawPath(path)
            # 左侧小预览窗
            pr = QRectF(12, 11, 76, self.height() - 22)
            pp = QPainterPath(); pp.addRoundedRect(pr, 10, 10)
            pg = QLinearGradient(pr.topLeft(), pr.bottomRight())
            if self._code == "dark":
                pg.setColorAt(0.0, QColor("#0B1022")); pg.setColorAt(0.5, QColor("#1A2350")); pg.setColorAt(1.0, QColor("#3B3F9E"))
            else:
                pg.setColorAt(0.0, QColor("#F8FBFF")); pg.setColorAt(0.5, QColor("#D9E8FF")); pg.setColorAt(1.0, QColor("#CFC6FF"))
            p.fillPath(pp, QBrush(pg))
            p.save(); p.setClipPath(pp)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 40 if self._code == "dark" else 150))
            bp = QPainterPath(); bp.addEllipse(QPointF(pr.left() + 20, pr.top() + 12), 22, 22)
            p.fillPath(bp, p.brush())
            p.setBrush(QColor(255, 255, 255, 86 if self._code == "dark" else 195))
            card = QPainterPath(); card.addRoundedRect(QRectF(pr.left() + 10, pr.top() + 12, pr.width() - 20, pr.height() - 20), 5, 5)
            p.fillPath(card, p.brush())
            p.restore()
            p.setPen(QPen(QColor(255, 255, 255, 54 if self._code == "dark" else 235), 1.0))
            p.drawPath(pp)
            # 文案
            tx = 100
            avail = max(40, self.width() - tx - 28)
            if dark_ui:
                c_title = QColor("#F0F3FF"); c_sub = QColor("#AAB2D5")
            else:
                c_title = QColor("#262A4A"); c_sub = QColor("#7D84A6")
            f = QFont(FONT); f.setPixelSize(13); f.setBold(True)
            p.setFont(f); p.setPen(c_title)
            p.drawText(QRect(tx, 12, avail, 22), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._title)
            f2 = QFont(FONT); f2.setPixelSize(10)
            p.setFont(f2); p.setPen(c_sub)
            p.drawText(QRect(tx, 35, avail, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       p.fontMetrics().elidedText(self._subtitle, Qt.TextElideMode.ElideRight, avail))
            # 右上角选中标记
            cxk, cyk = self.width() - 19.0, 19.0
            if checked:
                p.setPen(Qt.PenStyle.NoPen)
                g3 = QLinearGradient(cxk - 8, cyk - 8, cxk + 8, cyk + 8)
                g3.setColorAt(0.0, QColor("#6D8CFF")); g3.setColorAt(1.0, QColor("#8B5CF6"))
                p.setBrush(QBrush(g3)); p.drawEllipse(QPointF(cxk, cyk), 7.5, 7.5)
                pen = QPen(QColor("#FFFFFF")); pen.setWidthF(1.8); pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen); p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawLine(QPointF(cxk - 3.4, cyk), QPointF(cxk - 0.9, cyk + 2.5))
                p.drawLine(QPointF(cxk - 0.9, cyk + 2.5), QPointF(cxk + 3.6, cyk - 2.6))
            else:
                ring = QColor(255, 255, 255, 46) if dark_ui else QColor(196, 203, 230)
                p.setPen(QPen(ring, 1.4)); p.setBrush(Qt.BrushStyle.NoBrush); p.drawEllipse(QPointF(cxk, cyk), 7.0, 7.0)
            p.end()

    class SettingsDialog(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName("glassSettingsDlg")
            self.setWindowTitle(T("设置"))
            self.setModal(True)
            self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setFixedSize(760, 664)
            self._drag_pos = None
            self.cur = load_settings()
            self.avail = {
                ENGINE_BUILTIN: bool(find_builtin_7z()),
                ENGINE_BANDIZIP: bool(find_bandizip()),
                ENGINE_SYSTEM7Z: bool(find_system_7zip()),
                ENGINE_INTERNAL: True,
            }
            self.paths = {
                ENGINE_BUILTIN: find_builtin_7z(),
                ENGINE_BANDIZIP: find_bandizip(),
                ENGINE_SYSTEM7Z: find_system_7zip(),
                ENGINE_INTERNAL: "",
            }
            self.groups = {}
            self.theme_options = (("light", "浅色"), ("dark", "深色"))

            root = QVBoxLayout(self); root.setContentsMargins(16, 16, 16, 16); root.setSpacing(0)
            shell = ShellFrame(); shell._radius = 24
            sh = QGraphicsDropShadowEffect(shell)
            sh.setBlurRadius(38); sh.setOffset(0, 10); sh.setColor(QColor(20, 24, 70, 80))
            shell.setGraphicsEffect(sh)
            root.addWidget(shell)
            outer = QVBoxLayout(shell); outer.setContentsMargins(26, 18, 26, 20); outer.setSpacing(11)

            # ----- 标题栏（可拖动） -----
            head = QWidget(); head.setObjectName("settingsHead")
            head.setFixedHeight(46)
            head.installEventFilter(self)
            self._drag_area = head
            hl = QHBoxLayout(head); hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(12)
            badge = QLabel(); badge.setFixedSize(40, 40); badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setStyleSheet("background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #5F8FFF, stop:1 #8A5CF6); border-radius: 12px;")
            badge.setPixmap(make_icon("gear", "#FFFFFF", 21).pixmap(21, 21))
            hl.addWidget(badge)
            tcol = QVBoxLayout(); tcol.setContentsMargins(0, 0, 0, 0); tcol.setSpacing(1)
            ttl = QLabel(T("设置")); ttl.setStyleSheet("font-size:20px; font-weight:800; color:#262A4A; background:transparent; border:none;")
            sub = QLabel(T("调整界面外观、语言与压缩引擎")); sub.setStyleSheet("font-size:11px; color:#7D84A6; background:transparent; border:none;")
            tcol.addWidget(ttl); tcol.addWidget(sub)
            hl.addLayout(tcol); hl.addStretch(1)
            btn_close = QPushButton("×"); btn_close.setObjectName("dlgCloseBtn"); btn_close.setFixedSize(32, 32)
            btn_close.setCursor(Qt.CursorShape.PointingHandCursor); btn_close.setToolTip(T("关闭"))
            btn_close.clicked.connect(self.reject)
            hl.addWidget(btn_close)
            outer.addWidget(head)

            # ----- 界面卡片（语言 + 主题） -----
            card_ui = QFrame(); card_ui.setObjectName("settingsCard")
            ul = QVBoxLayout(card_ui); ul.setContentsMargins(18, 13, 18, 13); ul.setSpacing(9)

            lang_row = QHBoxLayout(); lang_row.setSpacing(12)
            lcol = QVBoxLayout(); lcol.setSpacing(1); lcol.setContentsMargins(0, 0, 0, 0)
            ll = QLabel(T("界面语言")); ll.setStyleSheet("font-size:13px; font-weight:700; color:#262A4A; background:transparent; border:none;")
            lt = QLabel(T("切换后重启软件生效")); lt.setStyleSheet("font-size:10.5px; color:#7D84A6; background:transparent; border:none;")
            lcol.addWidget(ll); lcol.addWidget(lt); lang_row.addLayout(lcol)
            lang_row.addStretch(1)
            seg = QFrame(); seg.setObjectName("segBar")
            sg = QHBoxLayout(seg); sg.setContentsMargins(3, 3, 3, 3); sg.setSpacing(2)
            self.lang_group = QButtonGroup(self); self.lang_group.setExclusive(True)
            cur_lang = self.cur.get("language") or LANG
            for idx, (code, native_name) in enumerate(SUPPORTED_LANGS):
                lb = QPushButton(native_name); lb.setObjectName("segBtn"); lb.setCheckable(True)
                lb.setFixedHeight(32); lb.setMinimumWidth(84); lb.setCursor(Qt.CursorShape.PointingHandCursor)
                lb.setChecked(code == cur_lang)
                self.lang_group.addButton(lb, idx); sg.addWidget(lb)
            lang_row.addWidget(seg)
            ul.addLayout(lang_row)

            div = QFrame(); div.setObjectName("divider"); div.setFixedHeight(1); ul.addWidget(div)

            theme_row = QHBoxLayout(); theme_row.setSpacing(12)
            tcol2 = QVBoxLayout(); tcol2.setSpacing(1); tcol2.setContentsMargins(0, 0, 0, 0)
            tlbl = QLabel(T("背景主题")); tlbl.setStyleSheet("font-size:13px; font-weight:700; color:#262A4A; background:transparent; border:none;")
            ttip = QLabel(T("浅色 / 深色两套液态玻璃风格")); ttip.setStyleSheet("font-size:10.5px; color:#7D84A6; background:transparent; border:none;")
            tcol2.addWidget(tlbl); tcol2.addWidget(ttip); theme_row.addLayout(tcol2)
            theme_row.addStretch(1)
            self.theme_group = QButtonGroup(self); self.theme_group.setExclusive(True)
            cur_theme = "dark" if self.cur.get("theme") == "dark" else "light"
            theme_sub = {"light": T("通透冰蓝玻璃"), "dark": T("深邃星夜玻璃")}
            for idx, (code, label) in enumerate(self.theme_options):
                tb = ThemeOption(code, T(label), theme_sub[code])
                tb.setChecked(code == cur_theme)
                self.theme_group.addButton(tb, idx)
                theme_row.addWidget(tb)
            ul.addLayout(theme_row)
            outer.addWidget(card_ui)

            # ----- 压缩 / 解压程序卡片 -----
            outer.addWidget(self._build_engine_card(
                T("压缩程序"), "compress_engine", "archive",
                T("用于 7z 压缩（图片加密、普通压缩）；zip 加密固定使用内置 AES-256，不受此项影响。")))
            outer.addWidget(self._build_engine_card(
                T("解压程序"), "extract_engine", "folder",
                T("用于解压 7z / zip 等压缩包，以及还原伪装在图片里的内容；内置兼容引擎仅支持 7z / zip。")))

            foot_note = QLabel(T("提示：如果所选的程序之后不可用（例如被卸载），软件会自动改用内置 7-Zip。"))
            foot_note.setStyleSheet("font-size:10.5px; color:#7D84A6; background:transparent; border:none;")
            outer.addWidget(foot_note)
            outer.addStretch(1)

            # ----- 底部按钮 -----
            row = QHBoxLayout(); row.setSpacing(8)
            auto_note = QLabel(T("保存后立即生效")); auto_note.setStyleSheet("font-size:10.5px; color:#8A90AC; background:transparent; border:none;")
            row.addWidget(auto_note); row.addStretch(1)
            btn_cancel = QPushButton(T("取消")); btn_cancel.setObjectName("ghostBtn")
            btn_cancel.setFixedHeight(38); btn_cancel.setMinimumWidth(92); btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_cancel.clicked.connect(self.reject)
            btn_ok = QPushButton(T("保存设置")); btn_ok.setObjectName("primaryBtn")
            btn_ok.setIcon(make_icon("check_circle", "#FFFFFF", 16)); btn_ok.setIconSize(QSize(16, 16))
            btn_ok.setFixedHeight(38); btn_ok.setMinimumWidth(132); btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_ok.clicked.connect(self._save)
            row.addWidget(btn_cancel); row.addWidget(btn_ok)
            outer.addLayout(row)
            translate_tree(self)
            theme_widget_tree(self)

        def eventFilter(self, obj, ev):
            try:
                if obj is getattr(self, "_drag_area", None):
                    et = ev.type()
                    if et == QEvent.Type.MouseButtonPress and ev.button() == Qt.MouseButton.LeftButton:
                        self._drag_pos = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
                        return True
                    if et == QEvent.Type.MouseMove and self._drag_pos is not None and (ev.buttons() & Qt.MouseButton.LeftButton):
                        self.move(ev.globalPosition().toPoint() - self._drag_pos)
                        return True
                    if et == QEvent.Type.MouseButtonRelease:
                        self._drag_pos = None
            except Exception:
                pass
            return super().eventFilter(obj, ev)

        def _short_sub(self, kind):
            if kind == ENGINE_BUILTIN:
                return T("官方 26.06 · 推荐") if self.avail[kind] else T("未找到 7za.exe")
            if kind == ENGINE_BANDIZIP:
                return T("已检测到") if self.avail[kind] else T("未检测到 · 需安装")
            if kind == ENGINE_SYSTEM7Z:
                return T("已检测到") if self.avail[kind] else T("未检测到 · 需安装")
            return T("兼容兜底 · 较慢")

        def _sub_text(self, kind):
            p = self.paths.get(kind)
            if kind == ENGINE_BUILTIN:
                return T("随软件自带，无需安装 · 支持 7z 多线程压缩与解压（官方 7-Zip 26.06 引擎）") if self.avail[kind] else T("未找到内置引擎文件 7za.exe，暂不可用")
            if kind == ENGINE_BANDIZIP:
                return (T("已检测到：%s") % p) if p else T("未检测到（需要本机安装 Bandizip）")
            if kind == ENGINE_SYSTEM7Z:
                return (T("已检测到：%s") % p) if p else T("未检测到（需要本机安装 7-Zip）")
            return T("使用 Python 库 py7zr / pyzipper 兜底，不依赖外部程序；速度较慢，仅支持 7z / zip")

        def _build_engine_card(self, title, key, icon_name, note):
            card = QFrame(); card.setObjectName("settingsCard")
            bl = QVBoxLayout(card); bl.setContentsMargins(18, 12, 18, 12); bl.setSpacing(7)
            hrow = QHBoxLayout(); hrow.setSpacing(8); hrow.setContentsMargins(0, 0, 0, 0)
            ic = QLabel(); ic.setPixmap(make_icon(icon_name, "#6C5CE7", 16).pixmap(16, 16))
            ic.setFixedSize(18, 18); ic.setStyleSheet("background:transparent; border:none;")
            tl = QLabel(title); tl.setStyleSheet("font-size:13px; font-weight:700; color:#262A4A; background:transparent; border:none;")
            hrow.addWidget(ic); hrow.addWidget(tl); hrow.addStretch(1)
            bl.addLayout(hrow)
            tip = QLabel(note); tip.setStyleSheet("font-size:10.5px; color:#7D84A6; background:transparent; border:none;")
            tip.setWordWrap(True)
            bl.addWidget(tip)
            grid = QHBoxLayout(); grid.setSpacing(8); grid.setContentsMargins(0, 1, 0, 0)
            group = QButtonGroup(self); group.setExclusive(True)
            cur = self.cur.get(key, ENGINE_BUILTIN)
            if not self.avail.get(cur, False):
                cur = ENGINE_BUILTIN if self.avail.get(ENGINE_BUILTIN, False) else ENGINE_INTERNAL
            self.groups[key] = group
            for idx, kind in enumerate(ENGINE_ORDER):
                title_k = T(ENGINE_LABELS[kind])
                rc = RadioCard(title_k, self._short_sub(kind), self._sub_text(kind))
                rc.setEnabled(bool(self.avail.get(kind, False)))
                rc.setChecked(kind == cur)
                group.addButton(rc, idx)
                grid.addWidget(rc, 1)
            bl.addLayout(grid)
            return card

        def _save(self):
            data = dict(self.cur)
            for key, group in self.groups.items():
                gid = group.checkedId()
                data[key] = ENGINE_ORDER[gid] if 0 <= gid < len(ENGINE_ORDER) else ENGINE_BUILTIN
            gid = self.lang_group.checkedId()
            if 0 <= gid < len(SUPPORTED_LANGS):
                data["language"] = SUPPORTED_LANGS[gid][0]
            else:
                data["language"] = LANG
            tid = self.theme_group.checkedId()
            data["theme"] = self.theme_options[tid][0] if 0 <= tid < len(self.theme_options) else ("dark" if self.cur.get("theme") == "dark" else "light")
            p = self.parent()
            if p is not None and hasattr(p, "settings"):
                mt_en = bool(getattr(p, "_mtime_enabled", True))
                data["mtime_enabled"] = mt_en
                data["fixed_mtime_enabled"] = mt_en
                data["fixed_mtime"] = getattr(p, "_mtime_datetime", DEFAULT_FIXED_MTIME_DATETIME)
                data["mtime_mode"] = MTIME_FIXED if mt_en else MTIME_KEEP
            save_settings(data)
            self.accept()

# ---- 密码库管理（Windows 系统保护，打开即可使用，无需主密码） ----
    class PasswordLibraryDialog(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName("settingsDlg")
            self.setWindowTitle(T("密码库管理"))
            self.setModal(True)
            self.setMinimumWidth(540)
            self.resize(560, 470)
            self.setFixedSize(560, 470)
            outer = QVBoxLayout(self); outer.setContentsMargins(20, 14, 20, 12); outer.setSpacing(8)
            ttl = QLabel(T("密码库管理")); ttl.setStyleSheet("font-size:17px; font-weight:800; color:%s;" % TEXT)
            sub = QLabel(T("密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护；旧版密码库需经确认后迁移。"))
            sub.setWordWrap(True)
            sub.setStyleSheet("font-size:11px; color:%s;" % MUTED)
            outer.addWidget(ttl); outer.addWidget(sub)

            add_row = QHBoxLayout(); add_row.setSpacing(8)
            self.inp = QLineEdit()
            self.inp.setPlaceholderText(T("输入要添加的密码"))
            self.inp.setFixedHeight(34)
            self.inp.setStyleSheet("QLineEdit { border:1px solid #DDE5F0; border-radius:8px; padding:6px 10px; font-size:13px; background:#FFFFFF; color:%s; } QLineEdit:focus { border-color:#7FA6F8; }" % TEXT)
            self.btn_add = small_btn(T("添加"), "dice", 92); self.btn_add.setFixedHeight(34)
            self.btn_add.clicked.connect(self._add)
            self.inp.returnPressed.connect(self._add)
            add_row.addWidget(self.inp, 1); add_row.addWidget(self.btn_add)
            outer.addLayout(add_row)
            self.msg = QLabel(""); self.msg.setStyleSheet("font-size:11px; color:%s; background:transparent;" % MUTED)
            outer.addWidget(self.msg)

            self.scroll = QScrollArea(); self.scroll.setWidgetResizable(True)
            self.scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.scroll.setStyleSheet("QScrollArea{background:transparent;border:none;} QScrollArea > QWidget > QWidget{background:transparent;}")
            self.scroll.viewport().setStyleSheet("background:transparent;")
            self.list_body = QWidget(); self.list_body.setObjectName("pwListBody")
            self.list_body.setStyleSheet("QWidget#pwListBody{background:transparent;}")
            self.list_lay = QVBoxLayout(self.list_body); self.list_lay.setContentsMargins(0, 0, 4, 0); self.list_lay.setSpacing(6)
            self.scroll.setWidget(self.list_body)
            outer.addWidget(self.scroll, 1)

            row = QHBoxLayout(); row.addStretch(1)
            btn_ok = QPushButton(T("完成")); btn_ok.setObjectName("primaryBtn")
            btn_ok.setIcon(make_icon("check_circle", "#FFFFFF", 16)); btn_ok.setIconSize(QSize(16, 16))
            btn_ok.setFixedHeight(36); btn_ok.setMinimumWidth(112)
            btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_ok.clicked.connect(self.accept)
            row.addWidget(btn_ok)
            outer.addLayout(row)

            if _is_master_vault_file():
                while _is_master_vault_file():
                    pw, ok = QInputDialog.getText(
                        self, T("恢复旧版密码库"),
                        T("检测到旧版主密码密码库。输入原主密码即可转换为免主密码格式（旧文件会备份）；点取消将备份旧文件并新建空密码库。"),
                        QLineEdit.EchoMode.Password)
                    if not ok:
                        try:
                            p = password_lib_path()
                            backup = p + ".master.bak"
                            suffix = 1
                            while os.path.exists(backup):
                                backup = p + ".master.%d.bak" % suffix
                                suffix += 1
                            os.replace(p, backup)
                        except OSError as exc:
                            QMessageBox.warning(self, T("恢复失败"), T("备份旧密码库失败：%s") % exc)
                        break
                    try:
                        got = recover_master_vault(pw)
                        QMessageBox.information(
                            self, T("恢复完成"),
                            T("已恢复 %d 条密码，后续无需再输入主密码。") % len(got))
                        break
                    except VaultWrongPassword:
                        QMessageBox.warning(self, T("主密码错误"), T("主密码错误，请重试。"))
                    except Exception as exc:
                        QMessageBox.warning(self, T("恢复失败"), str(exc))
                        break
            elif password_store_needs_migration():
                answer = QMessageBox.question(
                    self, T("迁移旧版密码库"),
                    T("检测到旧版明文密码库。是否现在迁移为 Windows 系统保护格式？\n\n迁移成功后，旧文件会保留为备份。"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if answer == QMessageBox.StandardButton.Yes:
                    try:
                        migrated = migrate_legacy_passwords()
                        QMessageBox.information(self, T("迁移完成"),
                            T("已迁移 %d 条密码。旧文件仍保留，请确认新密码库可正常使用后再自行处理旧文件。") % len(migrated))
                    except Exception as exc:
                        QMessageBox.critical(self, T("迁移失败"),
                            T("迁移未完成，旧文件未删除。错误信息：\n%s") % exc)
            self._refresh()

        def _refresh(self):
            while self.list_lay.count():
                it = self.list_lay.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.deleteLater()
            pws = load_passwords()
            if not pws:
                empty = QLabel(T("（密码库为空）")); empty.setStyleSheet("font-size:12px; color:%s; padding:14px 0;" % MUTED)
                empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.list_lay.addWidget(empty)
            for pw in pws:
                rowf = QFrame(); rowf.setObjectName("pwRow")
                rowf.setStyleSheet("QFrame#pwRow { background:#F8FAFD; border:1px solid #E9EEF6; border-radius:8px; }")
                rl = QHBoxLayout(rowf); rl.setContentsMargins(12, 5, 8, 5); rl.setSpacing(6)
                lab = QLabel("•" * min(len(pw), 24)); lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                lab.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % TEXT)
                bshow = QPushButton(T("显示")); bshow.setObjectName("linkBtn"); bshow.setFixedHeight(26)
                bshow.setCursor(Qt.CursorShape.PointingHandCursor)
                bshow.clicked.connect(lambda checked=False, x=pw, l=lab, b=bshow: self._toggle_password(x, l, b))
                bcopy = QPushButton(T("复制")); bcopy.setObjectName("linkBtn"); bcopy.setFixedHeight(26)
                bcopy.setCursor(Qt.CursorShape.PointingHandCursor)
                bcopy.clicked.connect(lambda checked=False, x=pw: self._copy(x))
                bdel = QPushButton(T("删除")); bdel.setObjectName("linkBtn"); bdel.setFixedHeight(26)
                bdel.setStyleSheet("QPushButton#linkBtn { background:transparent; border:none; color:#EF4444; font-size:12px; padding:2px 8px; } QPushButton#linkBtn:hover { background:#FEF2F2; border-radius:6px; }")
                bdel.setCursor(Qt.CursorShape.PointingHandCursor)
                bdel.clicked.connect(lambda checked=False, x=pw: self._delete(x))
                rl.addWidget(lab, 1); rl.addWidget(bshow); rl.addWidget(bcopy); rl.addWidget(bdel)
                self.list_lay.addWidget(rowf)
            self.list_lay.addStretch(1)
            theme_widget_tree(self.list_body)

        def _toggle_password(self, pw, label, button):
            visible = button.text() == T("显示")
            label.setText(pw if visible else ("•" * min(len(pw), 24)))
            button.setText(T("隐藏") if visible else T("显示"))

        def _copy(self, pw):
            cb = QApplication.clipboard()
            cb.setText(pw)
            self.msg.setText(T("已复制到剪贴板（30 秒后自动清除）"))
            def _clear():
                try:
                    if QApplication.clipboard().text() == pw:
                        QApplication.clipboard().clear()
                except Exception:
                    pass
            QTimer.singleShot(30000, _clear)

        def _add(self):
            pw = self.inp.text().strip()
            if not pw:
                return
            try:
                if add_password(pw):
                    self.inp.clear(); self.msg.setText(T("已添加到密码库"))
                else:
                    self.msg.setText(T("该密码已在密码库中"))
            except Exception as exc:
                self.msg.setText(T("保存失败：%s") % exc)
            self._refresh()

        def _delete(self, pw):
            ans = QMessageBox.question(
                self, T("删除密码"), T("确定删除该密码？删除后无法恢复。"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                return
            try:
                if remove_password(pw):
                    self.msg.setText(T("已从密码库删除"))
            except Exception as exc:
                self.msg.setText(T("删除失败：%s") % exc)
            self._refresh()

    # ---- 首次启动：选择界面语言 ----
    class LanguageDialog(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName("settingsDlg")
            self.setModal(True)
            self.setWindowTitle("Choose Language · 选择语言 · 選擇語言")
            self.setFixedSize(480, 372)
            self.selected_lang = "zh_CN"
            outer = QVBoxLayout(self); outer.setContentsMargins(26, 22, 26, 20); outer.setSpacing(10)
            ttl = QLabel("Choose Language")
            ttl.setStyleSheet("font-size:19px; font-weight:800; color:%s;" % TEXT)
            sub = QLabel("Select your language · 选择界面语言 · 選擇介面語言\nYou can change this later in Settings · 之后可在设置中更改")
            sub.setStyleSheet("font-size:11.5px; color:%s;" % MUTED)
            outer.addWidget(ttl); outer.addWidget(sub)
            outer.addSpacing(4)

            sysname = ""
            try:
                sysname = QLocale.system().name()
            except Exception:
                pass
            if sysname.startswith(("zh_TW", "zh_HK", "zh_MO")):
                default_lang = "zh_TW"
            elif sysname.startswith("zh"):
                default_lang = "zh_CN"
            else:
                default_lang = "en"
            self.selected_lang = default_lang

            self.group = QButtonGroup(self); self.group.setExclusive(True)
            descs = {
                "zh_CN": "简体中文 · Simplified Chinese",
                "zh_TW": "繁體中文 · Traditional Chinese",
                "en": "English",
            }
            for idx, (code, native_name) in enumerate(SUPPORTED_LANGS):
                rb = QRadioButton(native_name)
                rb.setObjectName("radio")
                rb.setStyleSheet("QRadioButton#radio { font-size:15px; font-weight:600; spacing:10px; padding:8px 4px; }")
                rb.setCursor(Qt.CursorShape.PointingHandCursor)
                rb.setChecked(code == default_lang)
                self.group.addButton(rb, idx)
                outer.addWidget(rb)
            outer.addStretch(1)
            row = QHBoxLayout(); row.addStretch(1)
            btn_ok = QPushButton("继续  Continue")
            btn_ok.setObjectName("primaryBtn")
            btn_ok.setFixedHeight(38); btn_ok.setMinimumWidth(170)
            btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_ok.clicked.connect(self._ok)
            row.addWidget(btn_ok)
            outer.addLayout(row)

        def _ok(self):
            gid = self.group.checkedId()
            if 0 <= gid < len(SUPPORTED_LANGS):
                self.selected_lang = SUPPORTED_LANGS[gid][0]
            self.accept()

    # ---- 目标界面组件（圆角渐变壳层 / 自定义顶栏 / 载体缩略图 / 勾选框） ----
    class ShellFrame(QFrame):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName("appShell")
            self._radius = 20
            self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        def set_window_mode(self, maximized):
            self._radius = 0 if maximized else 20
            self.update()

        def paintEvent(self, ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            rad = float(self._radius)
            path = QPainterPath()
            path.addRoundedRect(r, rad, rad)
            theme = normalize_theme(CURRENT_THEME[0])
            sh = THEME_SHELL[theme]
            w, h = float(self.width()), float(self.height())
            g = QLinearGradient(0, 0, w, h)
            g.setColorAt(0.0, QColor(sh["g0"]))
            g.setColorAt(0.48, QColor(sh["g1"]))
            g.setColorAt(1.0, QColor(sh["g2"]))
            p.fillPath(path, QBrush(g))
            p.save()
            p.setClipPath(path)
            # 液态玻璃流动色团（多组径向渐变叠加）
            for (bx, by, br), col, alpha in sh["blobs"]:
                rg = QRadialGradient(QPointF(w * bx, h * by), max(w, h) * br)
                rg.setColorAt(0.0, QColor(col[0], col[1], col[2], alpha))
                rg.setColorAt(0.55, QColor(col[0], col[1], col[2], int(alpha * 0.32)))
                rg.setColorAt(1.0, QColor(col[0], col[1], col[2], 0))
                p.fillRect(self.rect(), QBrush(rg))
            # 斜向玻璃高光带（多层内缩叠加，形成柔和羽化边缘）
            n_band = 14
            layer_a = max(1, int(sh["band"] * 1.4 / n_band))
            for bi in range(n_band):
                t = (n_band - 1 - bi) / float(n_band - 1)
                hw0 = w * 0.21 * t
                hw1 = w * 0.36 * t
                cx0, cx1 = w * 0.21, w * 0.49
                band = QPainterPath()
                band.moveTo(cx0 - hw0, 0)
                band.lineTo(cx0 + hw0, 0)
                band.lineTo(cx1 + hw1, h)
                band.lineTo(cx1 - hw1, h)
                band.closeSubpath()
                p.fillPath(band, QColor(255, 255, 255, layer_a))
            # 右上角流动液态玻璃丝带（仅装饰右上角，避免大面积硬边）
            al = sh["wave_alpha"]
            for y0, amp, ai, lw in ((h * 0.012, 22.0, al[0], 20.0),
                                    (h * 0.070, 30.0, al[1], 28.0),
                                    (h * 0.135, 18.0, al[2], 16.0)):
                wp = QPainterPath()
                wp.moveTo(w + 30, y0 - 46)
                wp.cubicTo(w * 0.88, y0 - amp, w * 0.80, y0 + amp * 0.7, w * 0.86, y0 + amp * 1.7)
                wp.cubicTo(w * 0.93, y0 + amp * 2.6, w * 0.78, y0 + amp * 3.4, w * 0.62, y0 + amp * 3.8)
                pen = QPen(QColor(*sh["wave"], ai), lw)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(wp)
            # 左侧淡光晕
            rg2 = QRadialGradient(QPointF(w * 0.08, h * 0.72), w * 0.36)
            rg2.setColorAt(0.0, QColor(*sh["left"], sh["left_alpha"]))
            rg2.setColorAt(1.0, QColor(*sh["left"], 0))
            p.fillRect(self.rect(), QBrush(rg2))
            # 底部反光
            rg3 = QRadialGradient(QPointF(w * 0.50, h * 1.06), w * 0.55)
            rg3.setColorAt(0.0, QColor(255, 255, 255, 34 if theme == "dark" else 60))
            rg3.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.fillRect(self.rect(), QBrush(rg3))
            p.restore()
            # 内高光描边（玻璃边缘）
            p.setBrush(Qt.BrushStyle.NoBrush)
            top_pen = QPen(QColor(*sh["top"]), 1.2)
            p.setPen(top_pen)
            arc_path = QPainterPath()
            arc_path.addRoundedRect(r.adjusted(0.6, 0.6, -0.6, -0.6), rad, rad)
            p.drawPath(arc_path)
            p.setPen(QPen(QColor(*sh["border"]), 1.0))
            p.drawRoundedRect(r, rad, rad)
            p.end()

    class ClickFrame(QFrame):
        clicked = Signal()

        def mouseReleaseEvent(self, ev):
            if ev.button() == Qt.MouseButton.LeftButton and self.rect().contains(ev.position().toPoint()):
                self.clicked.emit()
            super().mouseReleaseEvent(ev)

    class CarrierThumb(QFrame):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._img = None
            self.setFixedSize(88, 48)
            self.setObjectName("thumbFrame")
            self.setStyleSheet("QFrame#thumbFrame { background: #ECEFFF; border: 1px solid #E1E5FB; border-radius: 9px; }")

        def clear(self):
            self._img = None
            self.update()

        def set_image(self, path):
            img = QImage(path) if path else QImage()
            self._img = None if img.isNull() else img
            self.update()

        def paintEvent(self, ev):
            super().paintEvent(ev)
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            path = QPainterPath(); path.addRoundedRect(r, 9, 9)
            p.save(); p.setClipPath(path)
            if self._img is not None and not self._img.isNull():
                scaled = self._img.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                          Qt.TransformationMode.SmoothTransformation)
                x = (self.width() - scaled.width()) // 2
                y = (self.height() - scaled.height()) // 2
                p.drawImage(x, y, scaled)
            else:
                dark = CURRENT_THEME[0] == "dark"
                p.fillRect(self.rect(), QColor("#2D3260" if dark else "#ECEFFF"))
                make_icon("image", "#B9C0FF" if dark else "#8E95CF", 22).paint(p, self.rect(), Qt.AlignmentFlag.AlignCenter)
            p.restore()
            p.end()

    class NavButton(QToolButton):
        def __init__(self, text, icon_name, parent=None):
            super().__init__(parent)
            self.setText(text)
            self.setObjectName("navBtn")
            self._icon_name = icon_name
            self.setCheckable(True)
            self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            self.setIcon(make_icon(icon_name, "#C9CEFF" if CURRENT_THEME[0] == "dark" else "#4B4FA8", 22))
            self.setIconSize(QSize(22, 22))
            self.setFixedSize(100, 64)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setAutoExclusive(False)

        def paintEvent(self, ev):
            super().paintEvent(ev)
            if self.isChecked():
                p = QPainter(self)
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#9C8CFF" if CURRENT_THEME[0] == "dark" else "#6C5CE7"))
                uw = 34
                p.drawRoundedRect(QRectF((self.width() - uw) / 2.0, self.height() - 7.0, uw, 3.0), 1.5, 1.5)
                p.end()

    class SoftCombo(QComboBox):
        def paintEvent(self, ev):
            super().paintEvent(ev)
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            r = QRect(self.width() - 30, (self.height() - 14) // 2, 14, 14)
            make_icon("chevron_down", "#B3BBDF" if CURRENT_THEME[0] == "dark" else "#6F769A", 14).paint(p, r, Qt.AlignmentFlag.AlignCenter)
            p.end()

    class MCheckBox(QCheckBox):
        def paintEvent(self, ev):
            super().paintEvent(ev)
            if self.isChecked():
                p = QPainter(self)
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                pen = QPen(QColor("#FFFFFF")); pen.setWidthF(2.0)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap); pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                p.setPen(pen); p.setBrush(Qt.BrushStyle.NoBrush)
                cy = self.height() / 2.0
                p.drawLine(QPointF(5.2, cy), QPointF(8.1, cy + 3.0))
                p.drawLine(QPointF(8.1, cy + 3.0), QPointF(13.4, cy - 3.2))
                p.end()

    # ---- 主窗口 ----
    class MainWindow(QWidget):
        # (result, error, out_path, mode)
        work_done = Signal(object, object, str, str)

        def __init__(self):
            super().__init__()
            self.setWindowTitle(T(APP_TITLE))
            self.setObjectName("root")
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            scr = QApplication.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else None
            if avail is not None:
                w = min(1220, max(1000, int(avail.width() * 0.84)))
                h = min(760, max(690, int(avail.height() * 0.86)))
            else:
                w, h = 1180, 720
            self.resize(w, h)
            self.setMinimumSize(1000, 690)
            if avail is not None:
                self.move(avail.center().x() - w // 2, avail.center().y() - h // 2)
            self.setAcceptDrops(True)

            self.settings = load_settings()
            self.mode = "hide"
            self._mtime_enabled = bool(self.settings.get("mtime_enabled", self.settings.get("fixed_mtime_enabled", True)))
            self._mtime_datetime = self.settings.get("fixed_mtime", DEFAULT_FIXED_MTIME_DATETIME)
            if not parse_fixed_datetime(self._mtime_datetime):
                self._mtime_datetime = DEFAULT_FIXED_MTIME_DATETIME
            self._mtime_datetime = "%04d-%02d-%02d %02d:%02d" % parse_fixed_datetime(self._mtime_datetime)
            self._mtime_date = self._mtime_datetime[:10]
            self._mtime_mode = MTIME_FIXED if self._mtime_enabled else MTIME_KEEP
            # 图片加密页状态
            self._hide_items = []
            self.image_path = ""
            self.src_path = ""
            self._auto_out = ""
            self._custom_out = ""
            self.fmt = "7z"
            self._append_mode = False
            self._pw_visible = False
            self._last_output = ""
            # 普通压缩页状态
            self._c_items = []
            self.c_src = ""
            self.c_fmt = "7z"
            self._c_auto_out = ""
            self._c_custom_out = ""
            self._c_pw_visible = False
            self._split_bytes = 0          # 0 = 不分卷；否则为每个分卷字节数
            self._split_presets = [0, 100 * 1024 ** 2, 500 * 1024 ** 2, 1024 ** 3, 2 * 1024 ** 3]
            # 解压页状态
            self.x_src = ""
            self.x_info = None
            self._x_auto_dir = ""
            self._x_custom_dir = ""
            self._x_pw_visible = False
            # 任务状态
            self._busy = False
            self._state_key = "idle"
            self._cancel = None
            self._t0 = 0.0
            self._elapsed = 0.0
            self._q = queue.Queue()
            self.work_done.connect(self._done)

# ===== 无边框圆角窗口壳层 =====
            outer = QVBoxLayout(self)
            outer.setContentsMargins(10, 10, 10, 10)
            outer.setSpacing(0)
            self._outer = outer
            self.shell = ShellFrame()
            self._shell_shadow = QGraphicsDropShadowEffect(self.shell)
            self._shell_shadow.setBlurRadius(34)
            self._shell_shadow.setOffset(0, 7)
            self._shell_shadow.setColor(QColor(46, 50, 112, 72))
            self.shell.setGraphicsEffect(self._shell_shadow)
            outer.addWidget(self.shell)
            shell_l = QVBoxLayout(self.shell)
            shell_l.setContentsMargins(0, 0, 0, 0)
            shell_l.setSpacing(0)

            # ----- 顶栏：品牌 + 5 项导航 + 窗口控制 -----
            header = QWidget()
            header.setObjectName("headerBar")
            header.setFixedHeight(76)
            header.installEventFilter(self)
            self.header_bar = header
            hl = QHBoxLayout(header)
            hl.setContentsMargins(22, 8, 14, 4)
            hl.setSpacing(8)

            brand = QWidget()
            brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            bl = QHBoxLayout(brand)
            bl.setContentsMargins(0, 0, 0, 0)
            bl.setSpacing(11)
            brand_icon = QLabel()
            brand_icon.setFixedSize(42, 42)
            bp = QPixmap(84, 84)
            bp.setDevicePixelRatio(2)
            bp.fill(Qt.GlobalColor.transparent)
            pp = QPainter(bp)
            pp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            bg_grad = QLinearGradient(0, 0, 42, 42)
            bg_grad.setColorAt(0.0, QColor("#6D7CFF"))
            bg_grad.setColorAt(1.0, QColor("#7C52E8"))
            pp.setPen(Qt.PenStyle.NoPen)
            pp.setBrush(QBrush(bg_grad))
            pp.drawRoundedRect(QRectF(1, 1, 40, 40), 11, 11)
            pp.end()
            brand_icon.setPixmap(bp)
            brand_lock = QLabel(brand_icon)
            brand_lock.setPixmap(make_icon("lock", "#FFFFFF", 24).pixmap(24, 24))
            brand_lock.setStyleSheet("background: transparent; border: none;")
            brand_lock.setAlignment(Qt.AlignmentFlag.AlignCenter)
            brand_lock.setGeometry(9, 9, 24, 24)
            brand_lock.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            bl.addWidget(brand_icon)
            brand_name = QLabel("FilePack")
            brand_name.setStyleSheet('font-family: "Microsoft YaHei UI"; font-size: 27px; font-weight: 800; color: #25284E; background: transparent; border: none;')
            bl.addWidget(brand_name)
            hl.addWidget(brand)
            hl.addStretch(1)

            nav_l = QHBoxLayout()
            nav_l.setSpacing(5)
            self.tab_btns = {}
            for key, label, icon_name in (("hide", T("隐藏文件"), "shield"),
                                          ("compress", T("压缩加密"), "layers"),
                                          ("extract", T("解压文件"), "folder")):
                nb = NavButton(label, icon_name)
                nb.clicked.connect(lambda checked=False, k=key: self.switch_mode(k))
                self.tab_btns[key] = nb
                nav_l.addWidget(nb)
            self.btn_nav_lib = NavButton(T("密码库"), "database")
            self.btn_nav_lib.clicked.connect(self.edit_lib)
            self.btn_nav_settings = NavButton(T("设置"), "gear")
            self.btn_nav_settings.clicked.connect(self.open_settings)
            nav_l.addWidget(self.btn_nav_lib)
            nav_l.addWidget(self.btn_nav_settings)
            hl.addLayout(nav_l)
            hl.addStretch(1)

            ctrl = QHBoxLayout()
            ctrl.setSpacing(2)

            def _win_btn(icon_name, tip, obj_name="winBtn"):
                b = QPushButton()
                b.setObjectName(obj_name)
                b.setIcon(make_icon(icon_name, "#666C92", 14))
                b.setIconSize(QSize(14, 14))
                b.setFixedSize(34, 30)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setToolTip(tip)
                return b

            self.btn_min = _win_btn("minimize", T("最小化"))
            self.btn_max = _win_btn("maximize", T("最大化 / 还原"))
            self.btn_close = _win_btn("close", T("关闭"), "winCloseBtn")
            self.btn_min.clicked.connect(self.showMinimized)
            self.btn_max.clicked.connect(self._toggle_max)
            self.btn_close.clicked.connect(self.close)
            ctrl.addWidget(self.btn_min)
            ctrl.addWidget(self.btn_max)
            ctrl.addWidget(self.btn_close)
            hl.addLayout(ctrl)

            content = QWidget()
            content.setObjectName("contentArea")
            content.setStyleSheet("QWidget#contentArea{background:transparent;}")
            cl = QVBoxLayout(content)
            cl.setContentsMargins(22, 4, 22, 12)
            cl.setSpacing(9)
            self.stack = QStackedWidget()
            self.stack.setStyleSheet("QStackedWidget{background:transparent;}")
            cl.addWidget(self.stack, 1)
            shell_l.addWidget(header)
            shell_l.addWidget(content, 1)

            # ----- 复用的小组件 -----
            def make_panel(title, icon_name=None, title_icon_color="#6C5CE7"):
                fr = QFrame()
                fr.setObjectName("panelCard")
                lay = QVBoxLayout(fr)
                lay.setContentsMargins(16, 11, 16, 12)
                lay.setSpacing(8)
                head = None
                if title is not None:
                    head = QHBoxLayout()
                    head.setSpacing(8)
                    if icon_name:
                        ic = QLabel()
                        ic.setPixmap(make_icon(icon_name, title_icon_color, 18).pixmap(18, 18))
                        ic.setFixedSize(20, 20)
                        ic.setStyleSheet("background:transparent; border:none;")
                        head.addWidget(ic)
                    tl = QLabel(title)
                    tl.setStyleSheet("font-size:15px; font-weight:700; color:#262A4A; background:transparent; border:none;")
                    head.addWidget(tl)
                    head.addStretch(1)
                    lay.addLayout(head)
                fr._lay = lay
                fr._head = head
                return fr

            def header_btn(text, icon_name=None):
                b = QPushButton(text)
                b.setObjectName("ghostBtn")
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setFixedHeight(32)
                if icon_name:
                    b.setIcon(make_icon(icon_name, "#5A5F8A", 14))
                    b.setIconSize(QSize(14, 14))
                return b

            def make_more_btn(tip):
                b = QToolButton()
                b.setObjectName("moreBtn")
                b.setText(T("更多"))
                b.setIcon(make_icon("chevron_down", "#6D7398", 12))
                b.setIconSize(QSize(12, 12))
                b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                b.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setFixedHeight(32)
                b.setToolTip(tip)
                return b

            def make_add_btn(add_files_cb, add_folder_cb, tip):
                b = QToolButton()
                b.setObjectName("addBtn")
                b.setText(T("添加"))
                b.setIcon(make_icon("plus", "#C9CEFF" if CURRENT_THEME[0] == "dark" else "#5A5F8A", 14))
                b.setIconSize(QSize(14, 14))
                b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                b.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setFixedHeight(32)
                b.setToolTip(tip)
                m = QMenu(b)
                m.setStyleSheet(menu_qss())
                a1 = m.addAction(T("选择文件（可框选多个）"))
                a1.triggered.connect(add_files_cb)
                a2 = m.addAction(T("选择文件夹"))
                a2.triggered.connect(add_folder_cb)
                b.setMenu(m)
                b._menu = m
                return b

            def make_col_card(title, icon_name, color="#6C5CE7", min_h=116, max_h=124):
                fr = QFrame()
                fr.setObjectName("panelCard")
                fr.setMinimumHeight(min_h)
                fr.setMaximumHeight(max_h)
                lay = QVBoxLayout(fr)
                lay.setContentsMargins(16, 10, 16, 10)
                lay.setSpacing(6)
                hh = QHBoxLayout()
                hh.setSpacing(7)
                ic = QLabel()
                ic.setPixmap(make_icon(icon_name, color, 16).pixmap(16, 16))
                ic.setFixedSize(18, 18)
                ic.setStyleSheet("background:transparent; border:none;")
                tl = QLabel(title)
                tl.setStyleSheet("font-size:14px; font-weight:700; color:#262A4A; background:transparent; border:none;")
                hh.addWidget(ic)
                hh.addWidget(tl)
                hh.addStretch(1)
                lay.addLayout(hh)
                fr._lay = lay
                return fr

            def style_source_box(frame):
                frame.setObjectName("sourceBox")
                frame.setFixedHeight(62)
                frame.setCursor(Qt.CursorShape.PointingHandCursor)
                lay = QHBoxLayout(frame)
                lay.setContentsMargins(12, 8, 14, 8)
                lay.setSpacing(12)
                return lay

            self.btn_append = QAction(T("一图多包：追加到已有伪装文件"), self)
            self.btn_append.setCheckable(True)
            self.btn_append.toggled.connect(self._on_append_toggled)
            self.btn_append.setToolTip(T("勾选后，把新内容追加到已含隐藏包的载体文件里，原隐藏包保留不变"))

            # ============ 页 1：隐藏文件（主界面设计稿） ============
            page_h = QWidget()
            ph = QVBoxLayout(page_h)
            ph.setContentsMargins(0, 0, 0, 0)
            ph.setSpacing(10)

            card_files = make_panel(T("待隐藏的文件"), "folder")
            self.btn_add_hide = make_add_btn(self.add_hide_files, self.add_hide_folder, T("添加文件或文件夹（选择文件时可框选多个）"))
            self.btn_add_files = self.btn_add_hide
            self.btn_clear_hide = header_btn(T("清空"), "trash")
            self.btn_clear_hide.clicked.connect(self.clear_hide_items)
            self.btn_more_hide = make_more_btn(T("批量队列 / 一图多包 / 分片藏入多张图等更多功能"))
            self.btn_more_hide.setMenu(self._make_more_menu(include_append=True))
            for w in (self.btn_add_hide, self.btn_clear_hide, self.btn_more_hide):
                card_files._head.addWidget(w)

            self.tbl_hide = QTableWidget(0, 4)
            self.tbl_hide.setObjectName("fileTable")
            self.tbl_hide.setHorizontalHeaderLabels([T("名称"), T("大小"), T("类型"), ""])
            self.tbl_hide.verticalHeader().setVisible(False)
            self.tbl_hide.verticalHeader().setDefaultSectionSize(38)
            self.tbl_hide.setShowGrid(False)
            self.tbl_hide.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            self.tbl_hide.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
            self.tbl_hide.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.tbl_hide.setMinimumHeight(148)
            hh = self.tbl_hide.horizontalHeader()
            hh.setFixedHeight(32)
            hh.setHighlightSections(False)
            hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
            hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
            hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
            self.tbl_hide.setColumnWidth(1, 112)
            self.tbl_hide.setColumnWidth(2, 108)
            self.tbl_hide.setColumnWidth(3, 40)
            self.tbl_hide.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            card_files._lay.addWidget(self.tbl_hide, 1)
            ph.addWidget(card_files, 1)

            self.carrier_box = ClickFrame()
            self.carrier_box.clicked.connect(self.choose_image)
            cb = style_source_box(self.carrier_box)
            self.preview = CarrierThumb()
            cb.addWidget(self.preview)
            ctxt = QVBoxLayout()
            ctxt.setContentsMargins(0, 0, 0, 0)
            ctxt.setSpacing(1)
            self.lbl_carrier_name = QLabel(T("选择载体文件"))
            self.lbl_carrier_name.setStyleSheet("font-size:14px; font-weight:700; color:#262A4A; background:transparent; border:none;")
            self.lbl_carrier_info = QLabel(T("支持图片、视频、PPT、PDF 等多种格式"))
            self.lbl_carrier_info.setStyleSheet("font-size:12px; color:#7D84A6; background:transparent; border:none;")
            ctxt.addWidget(self.lbl_carrier_name)
            ctxt.addWidget(self.lbl_carrier_info)
            cb.addLayout(ctxt)
            cb.addStretch(1)
            chev = QLabel()
            chev.setPixmap(make_icon("chevron_down", "#8C93B8", 16).pixmap(16, 16))
            chev.setStyleSheet("background:transparent; border:none;")
            cb.addWidget(chev)
            ph.addWidget(self.carrier_box)

            cards_h = QHBoxLayout()
            cards_h.setSpacing(12)

            c_pw = make_col_card(T("加密密码"), "lock")
            rowpw = QHBoxLayout()
            rowpw.setSpacing(8)
            self.pw_edit = QLineEdit()
            self.pw_edit.setObjectName("pwEdit")
            self.pw_edit.setPlaceholderText(T("密码（可留空）"))
            self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.pw_edit.setFixedHeight(36)
            self.pw_edit.setClearButtonEnabled(False)
            self.dice_act = self.pw_edit.addAction(make_icon("dice", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.dice_act.setToolTip(T("随机生成密码"))
            self.dice_act.triggered.connect(self.fill_pw)
            self.eye_act = self.pw_edit.addAction(make_icon("eye", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.eye_act.setToolTip(T("显示 / 隐藏密码"))
            self.eye_act.triggered.connect(self.toggle_pw)
            self.btn_lib = QPushButton(T("从密码库选择"))
            self.btn_lib.setObjectName("outlineBtn")
            self.btn_lib.setIcon(make_icon("database", "#5B5BE8", 14))
            self.btn_lib.setIconSize(QSize(14, 14))
            self.btn_lib.setFixedHeight(36)
            self.btn_lib.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_lib.clicked.connect(self.show_pw_menu)
            rowpw.addWidget(self.pw_edit, 1)
            rowpw.addWidget(self.btn_lib)
            c_pw._lay.addLayout(rowpw)
            cards_h.addWidget(c_pw, 11)

            c_mt = make_col_card(T("修改时间"), "clock")
            self.chk_mtime_hide = MCheckBox(T("设置文件修改时间"))
            self.chk_mtime_hide.setObjectName("mtimeCheck")
            self.chk_mtime_hide.setCursor(Qt.CursorShape.PointingHandCursor)
            self.dt_hide = self._make_datetime_edit("hide")
            self.chk_mtime_hide.setChecked(self._mtime_enabled)
            self.dt_hide.blockSignals(True)
            self._set_mtime_widget_ui(self.dt_hide, self._mtime_enabled)
            self.dt_hide.blockSignals(False)
            self.chk_mtime_hide.toggled.connect(lambda on: self._on_mtime_toggled(on, "hide"))
            self.dt_hide.dateTimeChanged.connect(lambda dt: self._on_mtime_datetime_changed(dt, "hide"))
            c_mt._lay.addWidget(self.chk_mtime_hide)
            c_mt._lay.addWidget(self.dt_hide)
            cards_h.addWidget(c_mt, 10)

            c_opt = make_col_card(T("压缩与加密"), "shield", color="#1F9D6B")
            rowopt = QHBoxLayout()
            rowopt.setSpacing(8)
            shield_g = QLabel()
            shield_g.setPixmap(make_icon("shield", "#1F9D6B", 20).pixmap(20, 20))
            shield_g.setStyleSheet("background:transparent; border:none;")
            shield_g.setFixedSize(22, 22)
            self.combo_fmt = SoftCombo()
            self.combo_fmt.setObjectName("fmtCombo")
            self.combo_fmt.setFixedHeight(36)
            self.combo_fmt.addItem(T("高压缩 + AES-256 加密"), "7z")
            self.combo_fmt.addItem(T("ZIP 通用 + AES-256 加密"), "zip")
            self.combo_fmt.currentIndexChanged.connect(self._on_fmt_combo_changed)
            rowopt.addWidget(shield_g)
            rowopt.addWidget(self.combo_fmt, 1)
            c_opt._lay.addLayout(rowopt)
            self.lbl_h_engine = QLabel("")
            self.lbl_h_engine.setStyleSheet("font-size:10px; color:#8A90AC; background:transparent; border:none;")
            c_opt._lay.addWidget(self.lbl_h_engine)
            cards_h.addWidget(c_opt, 9)
            ph.addLayout(cards_h)
            self.stack.addWidget(page_h)

            # ============ 页 2：压缩加密 ============
            page_c = QWidget()
            pc = QVBoxLayout(page_c)
            pc.setContentsMargins(0, 0, 0, 0)
            pc.setSpacing(10)

            card_c = make_panel(T("待压缩的文件"), "archive")
            self.btn_add_c = make_add_btn(self.choose_c_files, self.choose_c_folder, T("添加文件或文件夹（选择文件时可框选多个）"))
            self.btn_c_add_files = self.btn_add_c
            self.btn_c_clear = header_btn(T("清空"), "trash")
            self.btn_c_clear.clicked.connect(self.clear_c_source)
            self.btn_vol = QToolButton()
            self.btn_vol.setObjectName("moreBtn")
            self.btn_vol.setText(T("分卷：不分卷"))
            self.btn_vol.setIcon(make_icon("layers", "#6D7398", 13))
            self.btn_vol.setIconSize(QSize(13, 13))
            self.btn_vol.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            self.btn_vol.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            self.btn_vol.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_vol.setFixedHeight(32)
            self.btn_vol.setToolTip(T("分卷压缩（次级入口）：将压缩包拆成多个固定大小的分卷"))
            self._build_vol_menu()
            self.btn_more_c = make_more_btn(T("批量队列 / 分片藏入多张图等更多功能"))
            self.btn_more_c.setMenu(self._make_more_menu(include_append=False))
            for w in (self.btn_add_c, self.btn_c_clear, self.btn_vol, self.btn_more_c):
                card_c._head.addWidget(w)

            self.tbl_c = QTableWidget(0, 4)
            self.tbl_c.setObjectName("fileTable")
            self.tbl_c.setHorizontalHeaderLabels([T("名称"), T("大小"), T("类型"), ""])
            self.tbl_c.verticalHeader().setVisible(False)
            self.tbl_c.verticalHeader().setDefaultSectionSize(38)
            self.tbl_c.setShowGrid(False)
            self.tbl_c.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            self.tbl_c.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
            self.tbl_c.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.tbl_c.setMinimumHeight(102)
            hh_c = self.tbl_c.horizontalHeader()
            hh_c.setFixedHeight(32)
            hh_c.setHighlightSections(False)
            hh_c.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            hh_c.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
            hh_c.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
            hh_c.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
            self.tbl_c.setColumnWidth(1, 112)
            self.tbl_c.setColumnWidth(2, 108)
            self.tbl_c.setColumnWidth(3, 40)
            self.tbl_c.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            card_c._lay.addWidget(self.tbl_c, 1)
            self.lbl_vol_hint = QLabel("")
            self.lbl_vol_hint.setStyleSheet("font-size:11px; color:#8A90AC; background:transparent; border:none;")
            card_c._lay.addWidget(self.lbl_vol_hint)
            card_c.setMinimumHeight(166)
            pc.addWidget(card_c, 1)

            cards_c = QHBoxLayout()
            cards_c.setSpacing(12)

            c_cpw = make_col_card(T("密码（可选）"), "lock")
            rowcpw = QHBoxLayout()
            rowcpw.setSpacing(8)
            self.c_pw_edit = QLineEdit()
            self.c_pw_edit.setObjectName("pwEdit")
            self.c_pw_edit.setPlaceholderText(T("密码（可留空）"))
            self.c_pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.c_pw_edit.setFixedHeight(36)
            self.c_dice_act = self.c_pw_edit.addAction(make_icon("dice", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.c_dice_act.setToolTip(T("随机生成密码"))
            self.c_dice_act.triggered.connect(self.fill_c_pw)
            self.c_eye_act = self.c_pw_edit.addAction(make_icon("eye", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.c_eye_act.triggered.connect(self.toggle_c_pw)
            self.btn_c_lib = QPushButton(T("从密码库选择"))
            self.btn_c_lib.setObjectName("outlineBtn")
            self.btn_c_lib.setIcon(make_icon("database", "#5B5BE8", 14))
            self.btn_c_lib.setIconSize(QSize(14, 14))
            self.btn_c_lib.setFixedHeight(36)
            self.btn_c_lib.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_c_lib.clicked.connect(lambda: self._password_menu(self.c_pw_edit, self.btn_c_lib))
            rowcpw.addWidget(self.c_pw_edit, 1)
            rowcpw.addWidget(self.btn_c_lib)
            c_cpw._lay.addLayout(rowcpw)
            cards_c.addWidget(c_cpw, 11)

            c_cmt = make_col_card(T("修改时间"), "clock")
            self.chk_mtime_c = MCheckBox(T("设置文件修改时间"))
            self.chk_mtime_c.setObjectName("mtimeCheck")
            self.chk_mtime_c.setCursor(Qt.CursorShape.PointingHandCursor)
            self.dt_c = self._make_datetime_edit("compress")
            self.chk_mtime_c.setChecked(self._mtime_enabled)
            self.dt_c.blockSignals(True)
            self._set_mtime_widget_ui(self.dt_c, self._mtime_enabled)
            self.dt_c.blockSignals(False)
            self.chk_mtime_c.toggled.connect(lambda on: self._on_mtime_toggled(on, "compress"))
            self.dt_c.dateTimeChanged.connect(lambda dt: self._on_mtime_datetime_changed(dt, "compress"))
            c_cmt._lay.addWidget(self.chk_mtime_c)
            c_cmt._lay.addWidget(self.dt_c)
            cards_c.addWidget(c_cmt, 10)

            c_copt = make_col_card(T("压缩与加密"), "shield", color="#1F9D6B")
            rowo = QHBoxLayout()
            rowo.setSpacing(8)
            sg2 = QLabel()
            sg2.setPixmap(make_icon("shield", "#1F9D6B", 20).pixmap(20, 20))
            sg2.setStyleSheet("background:transparent; border:none;")
            sg2.setFixedSize(22, 22)
            self.combo_c_fmt = SoftCombo()
            self.combo_c_fmt.setObjectName("fmtCombo")
            self.combo_c_fmt.setFixedHeight(36)
            self.combo_c_fmt.addItem(T("高压缩 + AES-256 加密"), "7z")
            self.combo_c_fmt.addItem(T("ZIP 通用 + AES-256 加密"), "zip")
            self.combo_c_fmt.currentIndexChanged.connect(self._on_cfmt_combo_changed)
            rowo.addWidget(sg2)
            rowo.addWidget(self.combo_c_fmt, 1)
            c_copt._lay.addLayout(rowo)
            self.lbl_c_engine = QLabel("")
            self.lbl_c_engine.setStyleSheet("font-size:10px; color:#8A90AC; background:transparent; border:none;")
            c_copt._lay.addWidget(self.lbl_c_engine)
            cards_c.addWidget(c_copt, 9)
            pc.addLayout(cards_c)
            self.stack.addWidget(page_c)

            # ============ 页 3：解压文件 ============
            page_x = QWidget()
            px = QVBoxLayout(page_x)
            px.setContentsMargins(0, 0, 0, 0)
            px.setSpacing(10)

            card_x = make_panel(T("选择压缩包或伪装图片"), "archive")
            self.btn_view_hidden = header_btn(T("查看隐藏内容"), "eye")
            self.btn_view_hidden.clicked.connect(self.view_hidden_content)
            self.btn_remove_hidden = header_btn(T("移除隐藏内容"), "trash")
            self.btn_remove_hidden.clicked.connect(self.remove_hidden_content)
            self.btn_more_x = make_more_btn(T("批量队列 / 分片藏入多张图等更多功能"))
            self.btn_more_x.setMenu(self._make_more_menu(include_append=False))
            for w in (self.btn_view_hidden, self.btn_remove_hidden, self.btn_more_x):
                card_x._head.addWidget(w)

            self.x_source_box = ClickFrame()
            self.x_source_box.clicked.connect(self.choose_extract_file)
            cxs = style_source_box(self.x_source_box)
            x_icon_wrap = QLabel()
            x_icon_wrap.setFixedSize(44, 40)
            x_icon_wrap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            x_icon_wrap.setStyleSheet("background:#EEF0FF; border-radius:9px;")
            self._xb_icon = QLabel(x_icon_wrap)
            self._xb_icon.setPixmap(make_icon("doc", "#7A80C8", 18).pixmap(18, 18))
            self._xb_icon.setStyleSheet("background:transparent; border:none;")
            self._xb_icon.setGeometry(12, 10, 20, 20)
            self._xb_icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            cxs.addWidget(x_icon_wrap)
            self.lbl_x_src = QLabel(T("尚未选择文件（支持 7z / zip 等，自动识别伪装图片）"))
            self.lbl_x_src.setStyleSheet("font-size:13px; color:#7D84A6; background:transparent; border:none;")
            self.lbl_x_src.setWordWrap(False)
            cxs.addWidget(self.lbl_x_src, 1)
            chev_x = QLabel()
            chev_x.setPixmap(make_icon("chevron_down", "#8C93B8", 16).pixmap(16, 16))
            chev_x.setStyleSheet("background:transparent; border:none;")
            cxs.addWidget(chev_x)
            card_x._lay.addWidget(self.x_source_box)
            card_x.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            px.addWidget(card_x, 0)
            px.addStretch(1)

            cards_x = QHBoxLayout()
            cards_x.setSpacing(12)
            c_xpw = make_col_card(T("解压密码"), "lock")
            rowxpw = QHBoxLayout()
            rowxpw.setSpacing(8)
            self.x_pw_edit = QLineEdit()
            self.x_pw_edit.setObjectName("pwEdit")
            self.x_pw_edit.setPlaceholderText(T("输入密码（可留空）"))
            self.x_pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.x_pw_edit.setFixedHeight(36)
            self.x_eye_act = self.x_pw_edit.addAction(make_icon("eye", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.x_eye_act.triggered.connect(self.toggle_x_pw)
            self.btn_x_lib = QPushButton(T("从密码库选择"))
            self.btn_x_lib.setObjectName("outlineBtn")
            self.btn_x_lib.setIcon(make_icon("database", "#5B5BE8", 14))
            self.btn_x_lib.setIconSize(QSize(14, 14))
            self.btn_x_lib.setFixedHeight(36)
            self.btn_x_lib.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_x_lib.clicked.connect(lambda: self._password_menu(self.x_pw_edit, self.btn_x_lib))
            rowxpw.addWidget(self.x_pw_edit, 1)
            rowxpw.addWidget(self.btn_x_lib)
            c_xpw._lay.addLayout(rowxpw)
            cards_x.addWidget(c_xpw, 11)

            c_xinfo = make_col_card(T("识别与解压"), "folder", min_h=116, max_h=124)
            self.lbl_x_engine = QLabel("")
            self.lbl_x_engine.setStyleSheet("font-size:11px; color:#7D84A6; background:transparent; border:none;")
            self.lbl_x_engine.setWordWrap(True)
            xdesc = QLabel(T("自动识别伪装图片、7z / ZIP 压缩包与 .001 分卷包"))
            xdesc.setStyleSheet("font-size:12px; color:#7D84A6; background:transparent; border:none;")
            xdesc.setWordWrap(True)
            c_xinfo._lay.addWidget(xdesc)
            c_xinfo._lay.addWidget(self.lbl_x_engine)
            cards_x.addWidget(c_xinfo, 9)
            px.addLayout(cards_x)
            self.stack.addWidget(page_x)

            # ===== 进度行 =====
            rowp = QHBoxLayout()
            rowp.setContentsMargins(4, 0, 4, 0)
            rowp.setSpacing(10)
            self.lbl_pct = QLabel("0%")
            self.lbl_pct.setFixedWidth(36)
            self.lbl_pct.setStyleSheet("font-size:11px; font-weight:700; color:#5B5BE8; background:transparent;")
            self.pb = QProgressBar()
            self.pb.setRange(0, 100)
            self.pb.setValue(0)
            self.pb.setTextVisible(False)
            self.pb.setFixedHeight(6)
            self.lbl_state = QLabel(T("就绪"))
            self.lbl_state.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.lbl_state.setStyleSheet("font-size:11px; color:#7D84A6; background:transparent;")
            self.lbl_time = QLabel(T("用时 –"))
            self.lbl_time.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.lbl_time.setStyleSheet("font-size:11.5px; color:#7D84A6; background:transparent;")
            rowp.addWidget(self.lbl_pct)
            rowp.addWidget(self.pb, 1)
            rowp.addWidget(self.lbl_time)
            rowp.addWidget(self.lbl_state)
            cl.addLayout(rowp)

            # ===== 底部：输出位置 + 开始封装 =====
            out_bar = QFrame()
            out_bar.setObjectName("outBar")
            ob = QHBoxLayout(out_bar)
            ob.setContentsMargins(14, 8, 10, 8)
            ob.setSpacing(10)
            out_icon_box = QLabel()
            out_icon_box.setFixedSize(34, 34)
            out_icon_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
            out_icon_box.setStyleSheet("background:#EEF0FF; border-radius:9px;")
            out_icon_box.setPixmap(make_icon("folder", "#5B5BE8", 17).pixmap(17, 17))
            self._out_icon = out_icon_box
            self.out_lbl = QLabel(T("输出位置"))
            self.out_lbl.setStyleSheet("font-size:13px; font-weight:700; color:#2C3050; background:transparent; border:none;")
            self.out_lbl.setMinimumWidth(56)
            self.out_edit = QLineEdit()
            self.out_edit.setObjectName("outEdit")
            self.out_edit.setReadOnly(True)
            self.out_edit.setFixedHeight(38)
            self.out_edit.setPlaceholderText(T("选择载体文件和隐藏内容后自动生成"))
            self.out_edit.installEventFilter(self)
            self.out_edit.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.out_edit.customContextMenuRequested.connect(self.show_out_menu)
            self.btn_out = QPushButton(T("选择文件夹"))
            self.btn_out.setObjectName("outlineBtn")
            self.btn_out.setIcon(make_icon("folder", "#5B5BE8", 14))
            self.btn_out.setIconSize(QSize(14, 14))
            self.btn_out.setFixedHeight(38)
            self.btn_out.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_out.setToolTip(T("选择输出保存到哪个文件夹、叫什么名字"))
            self.btn_out.clicked.connect(self._out_clicked)
            self.btn_open_out = QToolButton()
            self.btn_open_out.setObjectName("iconBtn")
            self.btn_open_out.setIcon(make_icon("folder", "#5B5BE8", 17))
            self.btn_open_out.setIconSize(QSize(17, 17))
            self.btn_open_out.setFixedSize(38, 38)
            self.btn_open_out.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_open_out.setToolTip(T("打开上次输出的文件所在文件夹"))
            self.btn_open_out.setEnabled(False)
            self.btn_open_out.clicked.connect(self.open_last_output)
            self.btn_go = QPushButton(T("开始封装"))
            self.btn_go.setObjectName("primaryBtn")
            self.btn_go.setIcon(make_icon("play", "#FFFFFF", 15))
            self.btn_go.setIconSize(QSize(15, 15))
            self.btn_go.setFixedHeight(46)
            self.btn_go.setMinimumWidth(190)
            self.btn_go.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_go.clicked.connect(self.on_go)
            ob.addWidget(out_icon_box)
            ob.addWidget(self.out_lbl)
            ob.addWidget(self.out_edit, 1)
            ob.addWidget(self.btn_out)
            ob.addWidget(self.btn_open_out)
            ob.addWidget(self.btn_go)
            cl.addWidget(out_bar)

            # 右下角拖拽缩放
            self._grip = QSizeGrip(self)
            self._grip.setFixedSize(16, 16)
            self._grip.setStyleSheet("background:transparent;")
            self._grip.raise_()

            self.timer = QTimer(self)
            self.timer.timeout.connect(self._poll)
            self.timer.start(60)
            self.refresh_engine_labels()
            self._refresh_hide_table()
            self._update_vol_ui()
            self._refresh_mode_ui()
            self._apply_window_state()
            translate_tree(self)

        # ---------- 引擎提示 ----------
        def _engine_note(self, key):
            raw = self.settings.get(key, ENGINE_BUILTIN)
            eff = resolve_engine(raw)
            if eff == raw:
                return T(ENGINE_LABELS.get(eff, eff))
            return T("%s（所选「%s」不可用，已自动改用「%s」）") % (
                T(ENGINE_LABELS.get(eff, eff)), T(ENGINE_LABELS.get(raw, raw)), T(ENGINE_LABELS.get(eff, eff)))

        def refresh_engine_labels(self):
            self.lbl_h_engine.setText(T("压缩程序：%s · 可在顶部「设置」更改") % self._engine_note("compress_engine"))
            self.lbl_c_engine.setText(T("压缩程序：%s · 可在顶部「设置」更改") % self._engine_note("compress_engine"))
            self.lbl_x_engine.setText(T("解压程序：%s · 可在顶部「设置」更改") % self._engine_note("extract_engine"))

        # ---------- 模式切换 ----------
        def switch_mode(self, key):
            if key == self.mode:
                self.tab_btns[key].setChecked(True)
                return
            if self._busy:
                self.tab_btns[key].setChecked(False)
                self.tab_btns[self.mode].setChecked(True)
                return
            self.mode = key
            for k, b in self.tab_btns.items():
                b.setChecked(k == key)
            self.stack.setCurrentIndex({"hide": 0, "compress": 1, "extract": 2}[key])
            self.pb.setRange(0, 100); self.pb.setValue(0)
            self.lbl_pct.setText("0%"); self.lbl_time.setText(T("用时 –")); self.lbl_state.setText(T("就绪"))
            self._state_key = "idle"
            self._sync_fmt_combos()
            self._refresh_mode_ui()

        def _refresh_mode_ui(self):
            for k, b in self.tab_btns.items():
                b.setChecked(k == self.mode)
            if self.mode == "hide":
                self.out_lbl.setText(T("输出位置"))
                self.out_edit.setPlaceholderText(T("选择载体文件和隐藏内容后自动生成"))
                self.out_edit.setText(self._custom_out or self._auto_out)
                self.btn_out.setText(T("选择文件夹"))
            elif self.mode == "compress":
                self.out_lbl.setText(T("输出位置"))
                self.out_edit.setPlaceholderText(T("选择要压缩的内容后自动生成"))
                self.out_edit.setText(self._c_custom_out or self._c_auto_out)
                self.btn_out.setText(T("选择文件夹"))
            else:
                self.out_lbl.setText(T("解压到"))
                self.out_edit.setPlaceholderText(T("选择压缩包或伪装图片后自动生成"))
                self.out_edit.setText(self._x_custom_dir or self._x_auto_dir)
                self.btn_out.setText(T("选择文件夹"))
            self.out_edit.setCursorPosition(0)
            self._set_busy_ui(False)

# ---------- 次级入口菜单 / 窗口控制 ----------
        def _make_more_menu(self, include_append=False):
            m = QMenu(self)
            m.setStyleSheet(menu_qss())
            a = m.addAction(make_icon("layers", "#5B5BE8", 15), T("批量队列…"))
            a.triggered.connect(lambda: self.open_queue())
            if include_append:
                m.addAction(self.btn_append)
            a2 = m.addAction(make_icon("grid", "#5B5BE8", 15), T("分片藏入多张图…"))
            a2.triggered.connect(self.open_split_dialog)
            a3 = m.addAction(make_icon("clock", "#5B5BE8", 15), T("最近任务记录…"))
            a3.triggered.connect(self.show_recent_dialog)
            m.addSeparator()
            a4 = m.addAction(make_icon("gear", "#5B5BE8", 15), T("设置与引擎…"))
            a4.triggered.connect(self.open_settings)
            a5 = m.addAction(make_icon("shield", "#5B5BE8", 15), T("关于 FilePack"))
            a5.triggered.connect(self.about)
            return m

        def _build_vol_menu(self):
            m = QMenu(self)
            m.setStyleSheet(menu_qss())
            self.vol_actions = {}
            for v, lab in ((0, T("不分卷")), (100 * 1024 ** 2, "100 MB"), (500 * 1024 ** 2, "500 MB"),
                           (1024 ** 3, "1 GB"), (2 * 1024 ** 3, "2 GB"), (-1, T("自定义…"))):
                act = QAction(lab, self)
                act.setCheckable(True)
                act.triggered.connect(lambda checked=False, val=v: self._on_vol_click(val))
                m.addAction(act)
                self.vol_actions[v] = act
            self.btn_vol.setMenu(m)
            return m

        def _toggle_max(self):
            if self.isMaximized():
                self.showNormal()
            else:
                self.showMaximized()

        def _apply_window_state(self):
            if not hasattr(self, "shell"):
                return
            maximized = bool(self.isMaximized())
            self._outer.setContentsMargins(0, 0, 0, 0) if maximized else self._outer.setContentsMargins(10, 10, 10, 10)
            self.shell.set_window_mode(maximized)
            try:
                if maximized:
                    self.shell.setGraphicsEffect(None)
                else:
                    self.shell.setGraphicsEffect(self._shell_shadow)
            except Exception:
                pass
            try:
                self.btn_max.setIcon(make_icon("restore" if maximized else "maximize", "#666C92", 14))
                self._grip.setVisible(not maximized)
            except Exception:
                pass

        def changeEvent(self, ev):
            try:
                if ev.type() == QEvent.Type.WindowStateChange:
                    self._apply_window_state()
            except Exception:
                pass
            super().changeEvent(ev)

        # ---------- 修改时间（勾选=使用指定的修改时间；不勾=使用当前时间；勾选状态记忆） ----------
        def _make_datetime_edit(self, key):
            de = QDateTimeEdit()
            de.setObjectName("mtimeDate")
            de.setCalendarPopup(True)
            de.setDisplayFormat("yyyy/MM/dd HH:mm")
            de.setDateTimeRange(QDateTime(QDate(ZIP_MIN_YEAR, 1, 1), QTime(0, 0)),
                                QDateTime(QDate(ZIP_MAX_YEAR, 12, 31), QTime(23, 59)))
            de.setFixedHeight(34)
            de.setCursor(Qt.CursorShape.PointingHandCursor)
            de.setToolTip(T("勾选后使用这里指定的修改时间（默认 2099-01-01 00:00，可自行修改）；不勾选则使用当前时间。支持 1980-01-01 至 2107-12-31。"))
            return de

        def _set_mtime_widget_ui(self, de, enabled):
            if de is None:
                return
            de.blockSignals(True)
            if enabled:
                dt = parse_fixed_datetime(self._mtime_datetime) or parse_fixed_datetime(DEFAULT_FIXED_MTIME_DATETIME)
                de.setDateTime(QDateTime(QDate(dt[0], dt[1], dt[2]), QTime(dt[3], dt[4])))
                de.setEnabled(True)
            else:
                now = QDateTime.currentDateTime()
                de.setDateTime(now)
                de.setEnabled(False)
            de.blockSignals(False)

        def _refresh_mtime_widgets(self):
            for key in ("hide", "c"):
                chk = getattr(self, "chk_mtime_" + key, None)
                de = getattr(self, "dt_" + key, None)
                if chk is not None:
                    chk.blockSignals(True); chk.setChecked(bool(self._mtime_enabled)); chk.blockSignals(False)
                self._set_mtime_widget_ui(de, self._mtime_enabled)

        def _on_mtime_toggled(self, on, src=None):
            self._mtime_enabled = bool(on)
            self._mtime_mode = MTIME_FIXED if self._mtime_enabled else MTIME_KEEP
            self._refresh_mtime_widgets()
            self._persist_mtime_settings()

        def _on_mtime_datetime_changed(self, dt, src=None):
            if not self._mtime_enabled:
                return
            qd = dt if hasattr(dt, "date") else self.sender().dateTime()
            self._mtime_datetime = "%04d-%02d-%02d %02d:%02d" % (
                qd.date().year(), qd.date().month(), qd.date().day(), qd.time().hour(), qd.time().minute())
            self._mtime_date = self._mtime_datetime[:10]
            for k in ("hide", "c"):
                de = getattr(self, "dt_" + k, None)
                if de is not None and de is not self.sender():
                    de.blockSignals(True)
                    de.setDateTime(QDateTime(QDate(qd.date().year(), qd.date().month(), qd.date().day()),
                                             QTime(qd.time().hour(), qd.time().minute())))
                    de.blockSignals(False)
            self._persist_mtime_settings()

        def _apply_mtime_settings_to_ui(self):
            self.settings = load_settings()
            self._mtime_enabled = bool(self.settings.get("mtime_enabled", self.settings.get("fixed_mtime_enabled", True)))
            v = self.settings.get("fixed_mtime", DEFAULT_FIXED_MTIME_DATETIME)
            dt = parse_fixed_datetime(v) or parse_fixed_datetime(DEFAULT_FIXED_MTIME_DATETIME)
            self._mtime_datetime = "%04d-%02d-%02d %02d:%02d" % dt
            self._mtime_date = self._mtime_datetime[:10]
            self._mtime_mode = MTIME_FIXED if self._mtime_enabled else MTIME_KEEP
            self._refresh_mtime_widgets()

        def _persist_mtime_settings(self):
            enabled = bool(self._mtime_enabled)
            self.settings["mtime_enabled"] = enabled
            self.settings["fixed_mtime_enabled"] = enabled
            self.settings["mtime_mode"] = MTIME_FIXED if enabled else MTIME_KEEP
            self.settings["fixed_mtime"] = self._mtime_datetime
            try:
                save_settings(self.settings)
            except Exception:
                pass

        def _current_fixed_mtime(self):
            if not self._mtime_enabled:
                return MTIME_NOW_TOKEN
            dt = parse_fixed_datetime(self._mtime_datetime)
            if not dt:
                return MTIME_NOW_TOKEN
            return "%04d-%02d-%02d %02d:%02d" % dt

        def _on_fmt_combo_changed(self, idx):
            key = self.combo_fmt.itemData(idx) or "7z"
            self.select_fmt(key)

        def _on_cfmt_combo_changed(self, idx):
            key = self.combo_c_fmt.itemData(idx) or "7z"
            self.select_c_fmt(key)

        def _sync_fmt_combos(self):
            for combo, val in ((getattr(self, "combo_fmt", None), self.fmt),
                               (getattr(self, "combo_c_fmt", None), self.c_fmt)):
                if combo is None:
                    continue
                combo.blockSignals(True)
                for i in range(combo.count()):
                    if combo.itemData(i) == val:
                        combo.setCurrentIndex(i); break
                combo.blockSignals(False)

        def open_settings(self):
            dlg = SettingsDialog(self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.settings = load_settings()
                apply_theme(self.settings.get("theme", "light"))
                self._apply_mtime_settings_to_ui()
                self.refresh_engine_labels()
                self.lbl_state.setText(T("设置已保存"))
                if self.settings.get("language") and self.settings.get("language") != LANG:
                    QMessageBox.information(self, T("提示"), T("语言设置已保存，重启软件后生效。"))

# ---------- 密码库菜单 ----------
        def _password_menu(self, edit, btn):
            m = QMenu(self)
            m.setStyleSheet(menu_qss())
            pws = load_passwords()
            if pws:
                for index, pw in enumerate(pws, 1):
                    act = m.addAction(T("密码 %d（••••••）") % index)
                    act.triggered.connect(lambda checked=False, p=pw, e=edit: e.setText(p))
            else:
                a = m.addAction(T("（密码库为空）")); a.setEnabled(False)
            m.addSeparator()
            cur = edit.text().strip()
            if cur:
                a1 = m.addAction(T("＋ 把当前密码存入密码库"))
                a1.triggered.connect(lambda checked=False, e=edit: self._save_pw_from(e))
            a2 = m.addAction(T("密码库管理…")); a2.triggered.connect(self.edit_lib)
            m.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

        def show_pw_menu(self):
            self._password_menu(self.pw_edit, self.btn_lib)

        def _save_pw_from(self, edit):
            pw = edit.text().strip()
            if not pw:
                return
            try:
                added = add_password(pw)
                self.lbl_state.setText(T("已存入密码库") if added else T("该密码已在密码库中"))
            except Exception as exc:
                self.lbl_state.setText(T("保存失败，请先迁移旧密码库：%s") % exc)

        def save_pw(self):
            self._save_pw_from(self.pw_edit)

        def edit_lib(self):
            dlg = PasswordLibraryDialog(self)
            dlg.exec()

        def about(self):
            QMessageBox.information(self, T("关于"), T("FilePack · 文件加密封装\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护。"))

        # ---------- 图片 / 文件选择（图片加密页） ----------
        # ---------- 图片 / 文件选择（图片加密页） ----------
        def choose_image(self):
            p, _ = QFileDialog.getOpenFileName(self, T("选择载体文件（图片 / PDF / 视频 / 音频）"), "",
                                               T("载体文件 (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff *.pdf *.mp4 *.mov *.mkv *.avi *.webm *.mp3 *.wav *.flac *.m4a *.aac *.ogg);;所有文件 (*.*)"))
            if p:
                self.set_image(p)

        def _on_append_toggled(self, on):
            self._append_mode = bool(on)
            if self.image_path:
                self._custom_out = ""
                self.update_output()

        def set_image(self, path):
            self.image_path = path or ""
            if not self.image_path:
                try:
                    self.preview.clear()
                    self.lbl_carrier_name.setText(T("选择载体文件"))
                    self.lbl_carrier_info.setText(T("支持图片、视频、PPT、PDF 等多种格式"))
                    self.carrier_box.setToolTip("")
                except Exception:
                    pass
                self._custom_out = ""
                self.update_output()
                return
            try:
                info = detect_archive(path)
                if info and info.get("offset", 0) > 0 and not self._append_mode:
                    self.btn_append.blockSignals(True); self.btn_append.setChecked(True); self.btn_append.blockSignals(False)
                    self._append_mode = True
            except Exception:
                pass
            self.preview.set_image(path)
            try:
                name = os.path.basename(path)
                disp = name if len(name) <= 30 else (name[:17] + "…" + name[-10:])
                try:
                    info_txt = "%s · %s" % (fmt_size(os.path.getsize(path)), T("点击可更换载体"))
                except OSError:
                    info_txt = T("点击可更换载体")
                self.lbl_carrier_name.setText(disp)
                self.lbl_carrier_name.setToolTip(path)
                self.lbl_carrier_info.setText(info_txt)
                self.carrier_box.setToolTip(path)
            except Exception:
                pass
            self._custom_out = ""
            self.update_output()

        def choose_file(self):
            p, _ = QFileDialog.getOpenFileName(self, T("选择要隐藏的文件"))
            if p:
                self.set_source(p)

        def choose_folder(self):
            p = QFileDialog.getExistingDirectory(self, T("选择要隐藏的文件夹"))
            if p:
                self.set_source(p)

        # ---------- 待隐藏文件列表（支持多文件 / 多文件夹合并封装） ----------
        def _hide_items_exist(self):
            return bool(self._hide_items) and all(os.path.exists(p) for p in self._hide_items)

        def _sync_src_path(self):
            n = len(self._hide_items)
            self.src_path = self._hide_items[0] if n == 1 else (list(self._hide_items) if n > 1 else "")

        def _file_type_label(self, path):
            if os.path.isdir(path):
                return T("文件夹")
            ext = os.path.splitext(path)[1].lower()
            if ext in IMG_EXT:
                return T("图片文件")
            if ext in (".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm"):
                return T("视频文件")
            if ext in (".ppt", ".pptx", ".pps", ".ppsx", ".dps"):
                return T("PPT文件")
            if ext == ".pdf":
                return T("PDF文件")
            if ext in (".7z", ".zip", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2"):
                return T("压缩包")
            if ext in (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"):
                return T("音频文件")
            return T("文件")

        def _file_type_icon(self, path):
            if os.path.isdir(path):
                return "folder", "#7A80C8"
            ext = os.path.splitext(path)[1].lower()
            if ext in IMG_EXT:
                return "image", "#5B8DEF"
            if ext in (".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm"):
                return "play", "#E07A5F"
            if ext in (".ppt", ".pptx", ".pps", ".ppsx", ".dps"):
                return "doc", "#E58B4B"
            if ext == ".pdf":
                return "doc", "#D95757"
            if ext in (".7z", ".zip", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2"):
                return "archive", "#7C63D9"
            if ext in (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"):
                return "play", "#4CAF8A"
            return "doc", "#7A80C8"

        def _size_of_item(self, path):
            try:
                if os.path.isdir(path):
                    files = collect_files(path)
                    return sum(os.path.getsize(f) for f, _ in files)
                return os.path.getsize(path)
            except Exception:
                return 0

        def _refresh_hide_table(self):
            tbl = getattr(self, "tbl_hide", None)
            if tbl is None:
                return
            tbl.clearSpans()
            n = len(self._hide_items)
            if n == 0:
                tbl.setRowCount(1)
                it = QTableWidgetItem(T("还没有添加文件，点击右上角「添加」选择文件或文件夹"))
                it.setFlags(Qt.ItemFlag.NoItemFlags)
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                it.setForeground(QColor(theme_muted_color()))
                fnt = it.font(); fnt.setPointSize(10); it.setFont(fnt)
                tbl.setItem(0, 0, it)
                tbl.setSpan(0, 0, 1, 4)
                tbl.setRowHeight(0, 46)
                for c in (1, 2, 3):
                    tbl.setItem(0, c, QTableWidgetItem(""))
                return
            tbl.setRowCount(n)
            for r, path in enumerate(self._hide_items):
                base = os.path.basename(path.rstrip("\\/")) or path
                icon_name, icon_color = self._file_type_icon(path)
                name_item = QTableWidgetItem(make_icon(icon_name, icon_color, 16), base)
                name_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                name_item.setToolTip(path)
                size_txt = fmt_size(self._size_of_item(path))
                size_item = QTableWidgetItem(size_txt)
                size_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                size_item.setForeground(QColor(theme_muted_color()))
                type_item = QTableWidgetItem(self._file_type_label(path))
                type_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                type_item.setForeground(QColor(theme_muted_color()))
                tbl.setItem(r, 0, name_item)
                tbl.setItem(r, 1, size_item)
                tbl.setItem(r, 2, type_item)
                rm = QToolButton()
                rm.setObjectName("rowRemoveBtn")
                rm.setText("×")
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.setFixedSize(26, 26)
                rm.setToolTip(T("从列表中移除"))
                rm.clicked.connect(lambda checked=False, p=path: self._remove_hide_item(p))
                wrap = QWidget()
                wl = QHBoxLayout(wrap)
                wl.setContentsMargins(0, 0, 0, 0)
                wl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                wl.addWidget(rm)
                wrap.setStyleSheet("background:transparent;")
                tbl.setCellWidget(r, 3, wrap)
                tbl.setRowHeight(r, 38)

        def _append_hide_items(self, paths):
            changed = False
            for p in paths or []:
                if not p:
                    continue
                p_norm = os.path.abspath(os.path.normpath(p))
                if not os.path.exists(p_norm):
                    continue
                if p_norm not in self._hide_items:
                    self._hide_items.append(p_norm)
                    changed = True
            if changed:
                self._custom_out = ""
                self._sync_src_path()
                self._refresh_hide_table()
                self.update_output()
            return changed

        def _remove_hide_item(self, path):
            if path in self._hide_items:
                self._hide_items.remove(path)
                self._custom_out = ""
                self._sync_src_path()
                self._refresh_hide_table()
                self.update_output()

        def add_hide_files(self):
            paths, _ = QFileDialog.getOpenFileNames(self, T("添加要隐藏的文件"))
            if paths:
                self._append_hide_items(paths)

        def add_hide_folder(self):
            p = QFileDialog.getExistingDirectory(self, T("添加要隐藏的文件夹"))
            if p:
                self._append_hide_items([p])

        def clear_hide_items(self):
            self._hide_items = []
            self.src_path = ""
            self._custom_out = ""
            self._auto_out = ""
            self._refresh_hide_table()
            self.update_output()

        def set_source(self, path):
            if not path:
                self._hide_items = []
                self._sync_src_path()
                self._refresh_hide_table()
                self.update_output()
                return
            if isinstance(path, (list, tuple)):
                self._hide_items = []
                self._append_hide_items(list(path))
            else:
                self._hide_items = []
                self._append_hide_items([path])

        def _remembered_dir(self):
            d = self.settings.get("last_output_dir", "")
            return d if isinstance(d, str) and os.path.isdir(d) else ""

        def _remember_output_dir(self, path):
            if not path:
                return
            d = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
            if d and os.path.isdir(d) and d != self.settings.get("last_output_dir"):
                self.settings["last_output_dir"] = d
                try:
                    save_settings(self.settings)
                except Exception:
                    pass

        def _hide_out_path(self, d, stem, ext, prefix=""):
            base_name = prefix if prefix else (stem + "_加密")
            out = os.path.join(d, base_name + ext)
            i = 1
            while os.path.exists(out):
                out = os.path.join(d, "%s(%d)%s" % (base_name, i, ext))
                i += 1
            return out

        def _hide_out_stem(self):
            items = list(self._hide_items)
            if not items:
                if isinstance(self.src_path, str) and self.src_path:
                    items = [self.src_path]
                elif isinstance(self.src_path, (list, tuple)):
                    items = list(self.src_path)
            if not items:
                return ""
            first = items[0].rstrip("\\/")
            base = os.path.basename(first)
            stem = os.path.splitext(base)[0] if os.path.isfile(first) else base
            if len(items) > 1:
                stem = T("%s_等%d项") % (stem, len(items))
            return stem

        def update_output(self):
            if not self.image_path or not (self._hide_items or self.src_path):
                self._auto_out = ""
                if self.mode == "hide":
                    self.out_edit.setText(self._custom_out or "")
                    self.out_edit.setCursorPosition(0)
                return
            d = self._remembered_dir() or os.path.dirname(self.image_path)
            stem = self._hide_out_stem()
            if not stem:
                return
            ext = os.path.splitext(self.image_path)[1] or ".jpg"
            cstem = os.path.splitext(os.path.basename(self.image_path))[0]
            if self._append_mode:
                out = self._hide_out_path(d, cstem, ext, prefix=cstem + "_追加加密")
            else:
                out = self._hide_out_path(d, stem, ext)
            self._auto_out = out
            if self.mode == "hide":
                self.out_edit.setText(self._custom_out or out)
                self.out_edit.setCursorPosition(0)

        # ---------- 输出位置选择（图片加密页） ----------
        def _default_out_for(self):
            if not (self.image_path and (self._hide_items or self.src_path)):
                return ""
            d = self._remembered_dir() or os.path.dirname(self.image_path)
            stem = self._hide_out_stem()
            if not stem:
                return ""
            ext = os.path.splitext(self.image_path)[1] or ".jpg"
            cstem = os.path.splitext(os.path.basename(self.image_path))[0]
            if self._append_mode:
                return self._hide_out_path(d, cstem, ext, prefix=cstem + "_追加加密")
            return self._hide_out_path(d, stem, ext)

        def choose_output(self):
            if not (self.image_path and os.path.isfile(self.image_path)):
                QMessageBox.warning(self, T("提示"), T("请先选择载体图片")); return
            if not self._hide_items_exist():
                QMessageBox.warning(self, T("提示"), T("请先选择要隐藏的文件或文件夹")); return
            cur = self.out_edit.text().strip() or self._default_out_for()
            ext = os.path.splitext(self.image_path)[1] or ".jpg"
            flt = T("图片文件 (*%s);;所有文件 (*.*)") % ext
            p, _ = QFileDialog.getSaveFileName(self, T("选择输出位置"), cur, flt)
            if not p:
                return
            p = os.path.normpath(p)
            if not os.path.splitext(p)[1]:
                p += ext
            if os.path.abspath(p) == os.path.abspath(self.image_path):
                QMessageBox.warning(self, T("提示"), T("输出不能覆盖原载体图片，请换个文件名或位置")); return
            self._custom_out = p
            self._remember_output_dir(p)
            self.out_edit.setText(p)
            self.out_edit.setCursorPosition(0)

        def reset_output(self):
            self._custom_out = ""
            self.update_output()
            self.out_edit.setCursorPosition(0)

        # ---------- 普通压缩页 ----------
        def _refresh_c_table(self):
            tbl = getattr(self, "tbl_c", None)
            if tbl is None:
                return
            tbl.clearSpans()
            n = len(self._c_items)
            if n == 0:
                tbl.setRowCount(1)
                it = QTableWidgetItem(T("还没有添加文件，点击右上角「添加」选择文件或文件夹"))
                it.setFlags(Qt.ItemFlag.NoItemFlags)
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                it.setForeground(QColor(theme_muted_color()))
                fnt = it.font(); fnt.setPointSize(10); it.setFont(fnt)
                tbl.setItem(0, 0, it)
                tbl.setSpan(0, 0, 1, 4)
                tbl.setRowHeight(0, 46)
                for c in (1, 2, 3):
                    tbl.setItem(0, c, QTableWidgetItem(""))
                return
            tbl.setRowCount(n)
            for r, path in enumerate(self._c_items):
                base = os.path.basename(path.rstrip("\\/")) or path
                icon_name, icon_color = self._file_type_icon(path)
                name_item = QTableWidgetItem(make_icon(icon_name, "#B9C0FF" if CURRENT_THEME[0] == "dark" else icon_color, 16), base)
                name_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                name_item.setToolTip(path)
                size_txt = fmt_size(self._size_of_item(path))
                size_item = QTableWidgetItem(size_txt)
                size_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                size_item.setForeground(QColor(theme_muted_color()))
                type_item = QTableWidgetItem(self._file_type_label(path))
                type_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                type_item.setForeground(QColor(theme_muted_color()))
                tbl.setItem(r, 0, name_item)
                tbl.setItem(r, 1, size_item)
                tbl.setItem(r, 2, type_item)
                rm = QToolButton()
                rm.setObjectName("rowRemoveBtn")
                rm.setText("×")
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.setFixedSize(26, 26)
                rm.setToolTip(T("从列表中移除"))
                rm.clicked.connect(lambda checked=False, p=path: self._remove_c_item(p))
                wrap = QWidget()
                wl = QHBoxLayout(wrap)
                wl.setContentsMargins(0, 0, 0, 0)
                wl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                wl.addWidget(rm)
                wrap.setStyleSheet("background:transparent;")
                tbl.setCellWidget(r, 3, wrap)
                tbl.setRowHeight(r, 38)

        def _sync_c_src(self):
            if len(self._c_items) == 1:
                self.c_src = self._c_items[0]
            elif self._c_items:
                self.c_src = list(self._c_items)
            else:
                self.c_src = ""

        def _append_c_items(self, paths):
            changed = False
            existing = {os.path.normcase(os.path.abspath(p)) for p in self._c_items}
            for p in paths or []:
                if not p:
                    continue
                p_norm = os.path.abspath(os.path.normpath(p))
                if not os.path.exists(p_norm):
                    continue
                key = os.path.normcase(p_norm)
                if key not in existing:
                    existing.add(key)
                    self._c_items.append(p_norm)
                    changed = True
            if changed:
                self._c_custom_out = ""
                self._sync_c_src()
                self._refresh_c_table()
                self.update_c_output()
            return changed

        def _remove_c_item(self, path):
            if path in self._c_items:
                self._c_items.remove(path)
                self._c_custom_out = ""
                self._sync_c_src()
                self._refresh_c_table()
                self.update_c_output()

        def choose_c_files(self):
            paths, _ = QFileDialog.getOpenFileNames(self, T("选择要压缩的文件"))
            if paths:
                self._append_c_items(paths)

        def choose_c_folder(self):
            p = QFileDialog.getExistingDirectory(self, T("选择要压缩的文件夹"))
            if p:
                self._append_c_items([p])

        def clear_c_source(self):
            self._c_items = []
            self.c_src = ""
            self._c_auto_out = ""
            self._c_custom_out = ""
            self._refresh_c_table()
            if self.mode == "compress":
                self.out_edit.setText("")
                self.out_edit.setCursorPosition(0)

        def set_c_source(self, path):
            if not path:
                self.clear_c_source()
                return
            raw = list(path) if isinstance(path, (list, tuple)) else [path]
            self._c_items = []
            seen = set()
            for p in raw:
                if not p:
                    continue
                pn = os.path.abspath(os.path.normpath(p))
                if os.path.exists(pn):
                    key = os.path.normcase(pn)
                    if key not in seen:
                        seen.add(key)
                        self._c_items.append(pn)
            self._c_custom_out = ""
            self._sync_c_src()
            self._refresh_c_table()
            self.update_c_output()

        def _c_out_stem(self):
            items = list(self._c_items)
            if not items:
                if isinstance(self.c_src, (list, tuple)):
                    items = list(self.c_src)
                elif isinstance(self.c_src, str) and self.c_src:
                    items = [self.c_src]
            if not items:
                return ""
            first = items[0].rstrip("\\/")
            base = os.path.basename(first)
            stem = os.path.splitext(base)[0] if os.path.isfile(first) else base
            if len(items) > 1:
                stem = T("%s_等%d项") % (stem, len(items))
            return stem

        def _c_first_source(self):
            if self._c_items:
                return self._c_items[0]
            if isinstance(self.c_src, (list, tuple)) and self.c_src:
                return self.c_src[0]
            return self.c_src if isinstance(self.c_src, str) else ""

        def _default_c_out(self):
            first = self._c_first_source()
            stem = self._c_out_stem()
            if not first or not stem:
                return ""
            src = first.rstrip("\\/")
            d = self._remembered_dir() or os.path.dirname(src) or "."
            ext = ".7z" if self.c_fmt == "7z" else ".zip"
            return os.path.join(d, stem + ext)

        def update_c_output(self):
            first = self._c_first_source()
            stem = self._c_out_stem()
            if not first or not stem:
                self._c_auto_out = ""
                if self.mode == "compress":
                    self.out_edit.setText(self._c_custom_out or "")
                    self.out_edit.setCursorPosition(0)
                return
            src = first.rstrip("\\/")
            d = self._remembered_dir() or os.path.dirname(src) or "."
            ext = ".7z" if self.c_fmt == "7z" else ".zip"
            out = os.path.join(d, stem + ext)
            i = 1
            while os.path.exists(out) or split_volume_paths(out):
                out = os.path.join(d, "%s(%d)%s" % (stem, i, ext))
                i += 1
            self._c_auto_out = out
            if self.mode == "compress":
                self.out_edit.setText(self._c_custom_out or out)
                self.out_edit.setCursorPosition(0)

        def choose_c_output(self):
            if not (self._c_items and all(os.path.exists(p) for p in self._c_items)):
                QMessageBox.warning(self, T("提示"), T("请先选择要压缩的文件或文件夹")); return
            cur = self.out_edit.text().strip() or self._default_c_out()
            ext = ".7z" if self.c_fmt == "7z" else ".zip"
            flt = T("7z 压缩包 (*.7z);;所有文件 (*.*)") if self.c_fmt == "7z" else T("zip 压缩包 (*.zip);;所有文件 (*.*)")
            p, _ = QFileDialog.getSaveFileName(self, T("选择压缩包保存位置"), cur, flt)
            if not p:
                return
            p = os.path.normpath(p)
            if not os.path.splitext(p)[1]:
                p += ext
            for item in self._c_items:
                if os.path.isfile(item) and os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(item)):
                    QMessageBox.warning(self, T("提示"), T("输出不能覆盖要压缩的源文件，请换个文件名或位置")); return
                if os.path.isdir(item):
                    try:
                        if os.path.commonpath([os.path.abspath(p), os.path.abspath(item)]) == os.path.abspath(item):
                            QMessageBox.warning(self, T("提示"), T("输出位置不能放在要压缩的文件夹里面，请换到外面")); return
                    except ValueError:
                        pass
            self._c_custom_out = p
            self._remember_output_dir(p)
            self.out_edit.setText(p)
            self.out_edit.setCursorPosition(0)

        def reset_c_output(self):
            self._c_custom_out = ""
            self.update_c_output()
            self.out_edit.setCursorPosition(0)

        def _update_vol_ui(self):
            cur = int(getattr(self, "_split_bytes", 0) or 0)
            presets = [v for v in self._split_presets if v > 0]
            acts = getattr(self, "vol_actions", None)
            if acts:
                for v, act in acts.items():
                    act.blockSignals(True)
                    if v == -1:
                        custom = cur > 0 and cur not in presets
                        act.setChecked(custom)
                        act.setText((T("自定义（%s）") % format_volume_size(cur)) if custom else T("自定义…"))
                    else:
                        act.setChecked(v == cur)
                    act.blockSignals(False)
            btn = getattr(self, "btn_vol", None)
            if btn is not None:
                btn.setText((T("分卷：%s") % format_volume_size(cur)) if cur > 0 else T("分卷：不分卷"))
            hint = getattr(self, "lbl_vol_hint", None)
            if hint is not None:
                if cur > 0:
                    hint.setText(T("将生成 .001、.002… 分卷 · 固定使用内置 7-Zip · 解压时选 .001"))
                else:
                    hint.setText("")

        def _on_vol_click(self, val):
            if val == -1:
                cur = int(getattr(self, "_split_bytes", 0) or 0)
                default_txt = format_volume_size(cur) if cur > 0 else "100 MB"
                txt, ok = QInputDialog.getText(self, T("自定义分卷大小"),
                                               T("输入每个分卷的大小（例如 50MB、700MB、1.5GB）："),
                                               text=default_txt)
                if not ok:
                    self._update_vol_ui(); return
                b = parse_volume_size_text(txt)
                if not b:
                    QMessageBox.warning(self, T("提示"), T("分卷大小格式不正确，请输入类似 100MB、700MB、1.5GB 的值（最小 1MB）。"))
                    self._update_vol_ui(); return
                self._split_bytes = b
            else:
                self._split_bytes = int(val)
            self._update_vol_ui()
            if not self._c_custom_out:
                self.update_c_output()

        def select_c_fmt(self, key):
            if self.c_fmt == key:
                self._sync_fmt_combos()
                return
            self.c_fmt = key
            self._sync_fmt_combos()
            self._c_custom_out = ""
            self.update_c_output()

        # ---------- 解压页 ----------
        def choose_extract_file(self):
            p, _ = QFileDialog.getOpenFileName(
                self, T("选择要解压的文件"), "",
                T("压缩包或图片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.001 *.002 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有文件 (*.*)"))
            if p:
                self.set_extract_source(p)

        def set_extract_source(self, path):
            self.x_src = path
            self._x_custom_dir = ""
            name = os.path.basename(path)
            try:
                info = detect_archive(path)
            except Exception:
                info = None
            self.x_info = info
            if info:
                kl = {"7z": "7z", "zip": "zip", "rar": "rar", "gz": "gz", "xz": "xz", "bz2": "bz2", "multi": T("多包容器")}.get(info["kind"], T("压缩包"))
                if info.get("split"):
                    desc = T("分卷压缩包 · %s · 共 %d 卷 · %s") % (kl, info.get("parts", 0), fmt_size(info["size"]))
                    icon = "archive"
                elif info["embedded"]:
                    desc = T("伪装文件 · 内含 %s · %s") % (kl, fmt_size(info["size"]))
                    icon = "image"
                else:
                    desc = T("%s 压缩包 · %s") % (kl, fmt_size(info["size"]))
                    icon = "archive"
                color = "#EEF1FF" if CURRENT_THEME[0] == "dark" else TEXT
            else:
                desc = T("未识别到压缩包（支持 7z / zip 等）")
                icon = "doc"
                color = "#F5B85C" if CURRENT_THEME[0] == "dark" else "#D97706"
            shown = name if len(name) <= 26 else (name[:12] + "…" + name[-11:])
            self._xb_icon.setPixmap(make_icon(icon, ("#8AA9FF" if CURRENT_THEME[0] == "dark" else BLUE) if info else color, 16).pixmap(16, 16))
            self.lbl_x_src.setText("%s  ·  %s" % (shown, desc))
            self.lbl_x_src.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % color)

            d = self._remembered_dir() or os.path.dirname(os.path.abspath(path)) or "."
            if info and info.get("split"):
                stem = os.path.splitext(os.path.splitext(os.path.basename(info.get("first") or name))[0])[0]
            else:
                stem = os.path.splitext(name)[0]
            stem = re.sub(r"_(加密|追加加密)(\(\d+\))?$", "", stem) or stem
            base = os.path.join(d, stem + "_解压")
            out = base; i = 1
            while os.path.exists(out):
                out = "%s(%d)" % (base, i); i += 1
            self._x_auto_dir = out
            if self.mode == "extract":
                self.out_edit.setText(self._x_custom_dir or out)
                self.out_edit.setCursorPosition(0)

        def choose_x_folder(self):
            if not (self.x_src and os.path.isfile(self.x_src)):
                QMessageBox.warning(self, T("提示"), T("请先选择要解压的压缩包或伪装图片")); return
            cur = (self.out_edit.text().strip() or self._x_auto_dir)
            start = cur if os.path.isdir(cur) else os.path.dirname(cur)
            if not os.path.isdir(start):
                start = os.path.dirname(self.x_src) or ""
            p = QFileDialog.getExistingDirectory(self, T("选择解压到的文件夹"), start)
            if not p:
                return
            self._x_custom_dir = os.path.normpath(p)
            self._remember_output_dir(self._x_custom_dir)
            self.out_edit.setText(self._x_custom_dir)
            self.out_edit.setCursorPosition(0)

        def reset_x_output(self):
            self._x_custom_dir = ""
            if self.mode == "extract":
                self.out_edit.setText(self._x_auto_dir)
                self.out_edit.setCursorPosition(0)

        # ---------- 输出框交互 ----------
        def _out_clicked(self):
            if self.mode == "hide":
                self.choose_output()
            elif self.mode == "compress":
                self.choose_c_output()
            else:
                self.choose_x_folder()

        def show_out_menu(self, pos):
            m = QMenu(self)
            m.setStyleSheet(menu_qss())
            if self.mode == "extract":
                a1 = m.addAction(T("更改解压位置…"))
                a2 = m.addAction(T("恢复默认解压文件夹"))
                a2.setEnabled(bool(self._x_custom_dir))
                act = m.exec(self.out_edit.mapToGlobal(pos))
                if act is a1:
                    self.choose_x_folder()
                elif act is a2:
                    self.reset_x_output()
            else:
                a1 = m.addAction(T("更改保存位置…"))
                a2 = m.addAction(T("恢复默认命名"))
                has_custom = bool(self._custom_out if self.mode == "hide" else self._c_custom_out)
                a2.setEnabled(has_custom)
                act = m.exec(self.out_edit.mapToGlobal(pos))
                if act is a1:
                    self.choose_output() if self.mode == "hide" else self.choose_c_output()
                elif act is a2:
                    self.reset_output() if self.mode == "hide" else self.reset_c_output()

        def eventFilter(self, obj, ev):
            oe = getattr(self, "out_edit", None)
            if oe is not None and obj is oe and ev.type() == QEvent.Type.MouseButtonRelease and ev.button() == Qt.MouseButton.LeftButton:
                r = self.out_edit.rect()
                if r.contains(ev.position().toPoint()):
                    self._out_clicked()
                    return True
            if obj is getattr(self, "header_bar", None):
                et = ev.type()
                if et == QEvent.Type.MouseButtonPress and ev.button() == Qt.MouseButton.LeftButton:
                    if ev.position().y() <= 64 and not self.isMaximized():
                        self._drag_offset = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
                    return False
                elif et == QEvent.Type.MouseMove and getattr(self, "_drag_offset", None) is not None:
                    if ev.buttons() & Qt.MouseButton.LeftButton:
                        if not self.isMaximized():
                            self.move(ev.globalPosition().toPoint() - self._drag_offset)
                        return True
                elif et == QEvent.Type.MouseButtonRelease:
                    self._drag_offset = None
                elif et == QEvent.Type.MouseButtonDblClick and ev.button() == Qt.MouseButton.LeftButton:
                    if ev.position().y() <= 64:
                        self._toggle_max()
                        return True
            return super().eventFilter(obj, ev)

        # ---------- 密码 ----------
        def toggle_pw(self):
            self._pw_visible = not self._pw_visible
            self.pw_edit.setEchoMode(QLineEdit.EchoMode.Normal if self._pw_visible else QLineEdit.EchoMode.Password)
            self.eye_act.setIcon(make_icon("eye_off" if self._pw_visible else "eye", "#7C8798", 17))

        def fill_pw(self):
            self.pw_edit.setText(gen_password())

        def toggle_c_pw(self):
            self._c_pw_visible = not self._c_pw_visible
            self.c_pw_edit.setEchoMode(QLineEdit.EchoMode.Normal if self._c_pw_visible else QLineEdit.EchoMode.Password)
            self.c_eye_act.setIcon(make_icon("eye_off" if self._c_pw_visible else "eye", "#7C8798", 17))

        def fill_c_pw(self):
            self.c_pw_edit.setText(gen_password())

        def toggle_x_pw(self):
            self._x_pw_visible = not self._x_pw_visible
            self.x_pw_edit.setEchoMode(QLineEdit.EchoMode.Normal if self._x_pw_visible else QLineEdit.EchoMode.Password)
            self.x_eye_act.setIcon(make_icon("eye_off" if self._x_pw_visible else "eye", "#7C8798", 17))

        # ---------- 格式（图片加密页） ----------
        def select_fmt(self, key):
            self.fmt = key
            self._sync_fmt_combos()

        # ---------- 进度 ----------
        def _poll(self):
            if self._busy and self._t0:
                self.lbl_time.setText(T("用时 %.1f 秒") % (time.time() - self._t0))
            cancelling = self._cancel is not None and self._cancel.is_set()
            try:
                while True:
                    kind, frac, text = self._q.get_nowait()
                    if kind != "p" or not self._busy or cancelling:
                        continue
                    self.lbl_state.setText(text or "")
                    if frac is None:
                        if self.pb.maximum() != 0:
                            self.pb.setRange(0, 0)
                        self.lbl_pct.setText("…")
                    else:
                        if self.pb.maximum() == 0:
                            self.pb.setRange(0, 100)
                        pct = max(0.0, min(1.0, float(frac))) * 100.0
                        self.pb.setValue(int(round(pct)))
                        self.lbl_pct.setText("%d%%" % int(round(pct)))
            except queue.Empty:
                pass

        # ---------- 按钮状态 / 取消 ----------
        def _set_busy_ui(self, busy):
            self._busy = busy
            b = self.btn_go
            if busy:
                b.setObjectName("dangerBtn")
                b.setText(T("取消"))
                b.setIcon(make_icon("stop", "#FFFFFF", 15)); b.setIconSize(QSize(15, 15))
                b.setToolTip(T("点击立即取消（也可按 Esc）"))
            else:
                b.setObjectName("primaryBtn")
                if self.mode == "hide":
                    b.setText(T("开始封装"))
                elif self.mode == "compress":
                    b.setText(T("开始压缩"))
                else:
                    b.setText(T("开始解压"))
                b.setIcon(make_icon("play", "#FFFFFF", 15))
                b.setIconSize(QSize(15, 15))
                b.setToolTip("")
            b.setEnabled(True)
            b.style().unpolish(b); b.style().polish(b); b.update()
            try:
                self.btn_queue.setEnabled(not busy)
            except Exception:
                pass
            try:
                self.btn_open_out.setEnabled(bool((not busy) and self._last_output and os.path.exists(self._last_output)))
            except Exception:
                pass
            try:
                self.btn_append.setEnabled(not busy)
            except Exception:
                pass

        def on_go(self):
            if self._busy:
                self.cancel_work()
            elif self.mode == "hide":
                self.do_hide()
            elif self.mode == "compress":
                self.do_compress()
            else:
                self.do_extract()

        def cancel_work(self):
            if not self._busy or self._cancel is None or self._cancel.is_set():
                return
            self._cancel.set()
            self.btn_go.setEnabled(False); self.btn_go.setText(T("正在取消…"))
            self.lbl_state.setText(T("正在取消…"))

        def keyPressEvent(self, e):
            if e.key() == Qt.Key.Key_Escape and self._busy:
                self.cancel_work(); e.accept(); return
            super().keyPressEvent(e)

        def _begin_task(self):
            self._cancel = threading.Event()
            self._t0 = time.time()
            self._elapsed = 0.0
            self.lbl_time.setText(T("用时 0.0 秒"))
            self._set_busy_ui(True)
            self.pb.setRange(0, 100); self.pb.setValue(0)
            self.lbl_pct.setText("0%"); self.lbl_state.setText(T("准备中…"))
            self._state_key = "busy"
            return self._cancel

        def _on_progress(self, frac, text):
            self._q.put(("p", frac, text))

        # ---------- 生成：图片加密 ----------
        def do_hide(self):
            if self._busy:
                return
            img, out = self.image_path, self.out_edit.text().strip()
            if self._hide_items and len(self._hide_items) == 1:
                src = self._hide_items[0]
            elif self._hide_items:
                src = list(self._hide_items)
            else:
                src = self.src_path
            pw = self.pw_edit.text()
            fmt = self.fmt
            if not (img and os.path.isfile(img)):
                QMessageBox.warning(self, T("提示"), T("请先选择载体图片")); return
            if not self._hide_items_exist():
                QMessageBox.warning(self, T("提示"), T("请选择要隐藏的文件或文件夹")); return
            if not out:
                QMessageBox.warning(self, T("提示"), T("请先选好图片和要隐藏的内容")); return
            if os.path.abspath(out) == os.path.abspath(img):
                QMessageBox.warning(self, T("提示"), T("输出不能覆盖原载体图片，请换个文件名或位置")); return
            if not os.path.isdir(os.path.dirname(os.path.abspath(out))):
                QMessageBox.warning(self, T("提示"), T("输出位置所在的文件夹不存在，请重新选择输出位置")); return
            if os.path.exists(out) and out != self._auto_out:
                r = QMessageBox.question(self, T("文件已存在"), T("输出位置已有一个同名文件：\n%s\n\n是否覆盖它？") % out)
                if r != QMessageBox.StandardButton.Yes:
                    return
            # 密码可留空：留空时静默按不加密处理（仅伪装 / 普通压缩）

            cancel_ev = self._begin_task()
            engine = self.settings.get("compress_engine", ENGINE_BUILTIN)
            fixed_mtime = self._current_fixed_mtime()

            def worker():
                try:
                    res = hide_file(img, src, out, fmt, pw, self._on_progress, cancel=cancel_ev, engine=engine,
                                    fixed_mtime=fixed_mtime, append=self._append_mode)
                except Cancelled:
                    self.work_done.emit(None, "__cancelled__", out, "hide")
                except Exception as e:  # noqa
                    self.work_done.emit(None, str(e), out, "hide")
                else:
                    self.work_done.emit(res, None, out, "hide")

            threading.Thread(target=worker, daemon=True).start()

        # ---------- 生成：普通压缩 ----------
        def do_compress(self):
            if self._busy:
                return
            src, out = self.c_src, self.out_edit.text().strip()
            pw = self.c_pw_edit.text()
            fmt = self.c_fmt
            items = list(self._c_items)
            if not items:
                if isinstance(src, (list, tuple)):
                    items = list(src)
                elif isinstance(src, str) and src:
                    items = [src]
            if not items or any(not os.path.exists(p) for p in items):
                QMessageBox.warning(self, T("提示"), T("请选择要压缩的文件或文件夹")); return
            if not out:
                QMessageBox.warning(self, T("提示"), T("请先选择要压缩的内容")); return
            for item in items:
                if os.path.isfile(item) and os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(item)):
                    QMessageBox.warning(self, T("提示"), T("输出不能覆盖要压缩的源文件，请换个文件名或位置")); return
                if os.path.isdir(item):
                    try:
                        if os.path.commonpath([os.path.abspath(out), os.path.abspath(item)]) == os.path.abspath(item):
                            QMessageBox.warning(self, T("提示"), T("输出位置不能放在要压缩的文件夹里面，请换到外面")); return
                    except ValueError:
                        pass
            if not os.path.isdir(os.path.dirname(os.path.abspath(out))):
                QMessageBox.warning(self, T("提示"), T("输出位置所在的文件夹不存在，请重新选择输出位置")); return
            existing_vols = split_volume_paths(out)
            if (os.path.exists(out) or existing_vols) and out != self._c_auto_out:
                if existing_vols and not os.path.exists(out):
                    r = QMessageBox.question(self, T("文件已存在"), T("输出位置已存在同名分卷：\n%s.001 …\n\n是否覆盖它？") % out)
                else:
                    r = QMessageBox.question(self, T("文件已存在"), T("输出位置已有一个同名文件：\n%s\n\n是否覆盖它？") % out)
                if r != QMessageBox.StandardButton.Yes:
                    return
            # 密码可留空：留空时静默按不加密处理（仅普通压缩）；不再限制密码长度
            if len(items) == 1:
                src = items[0]
            else:
                src = items

            cancel_ev = self._begin_task()
            engine = self.settings.get("compress_engine", ENGINE_BUILTIN)
            fixed_mtime = self._current_fixed_mtime()
            split_size = int(self._split_bytes) if getattr(self, "_split_bytes", 0) else None

            def worker():
                try:
                    res = compress_plain(src, out, fmt, pw, self._on_progress, cancel=cancel_ev, engine=engine,
                                         fixed_mtime=fixed_mtime, split_size=split_size)
                except Cancelled:
                    self.work_done.emit(None, "__cancelled__", out, "compress")
                except Exception as e:  # noqa
                    self.work_done.emit(None, str(e), out, "compress")
                else:
                    self.work_done.emit(res, None, out, "compress")

            threading.Thread(target=worker, daemon=True).start()

        # ---------- 生成：解压 / 还原 ----------
        def do_extract(self):
            if self._busy:
                return
            src, out = self.x_src, self.out_edit.text().strip()
            pw = self.x_pw_edit.text()
            if not (src and os.path.isfile(src)):
                QMessageBox.warning(self, T("提示"), T("请先选择要解压的压缩包或伪装图片")); return
            if not out:
                QMessageBox.warning(self, T("提示"), T("请先选择解压到的文件夹")); return
            if os.path.exists(out) and not os.path.isdir(out):
                QMessageBox.warning(self, T("提示"), T("解压位置是一个已存在的文件，请选择一个文件夹")); return
            if self.x_info is None:
                try:
                    self.x_info = detect_archive(src)
                except Exception:
                    self.x_info = None
            if self.x_info is None:
                QMessageBox.warning(self, T("提示"), T("这个文件里没有识别到压缩包（支持 7z / zip，或本软件生成的伪装图片）")); return
            if os.path.isdir(out) and os.listdir(out):
                r = QMessageBox.question(self, T("文件夹已有内容"), T("目标文件夹里已有文件：\n%s\n\n解压时遇到同名文件会自动另存为新文件，不会覆盖原文件。是否继续？") % out)
                if r != QMessageBox.StandardButton.Yes:
                    return

            cancel_ev = self._begin_task()
            engine = self.settings.get("extract_engine", ENGINE_BUILTIN)

            def worker():
                try:
                    res = extract_archive(src, out, pw, self._on_progress, cancel=cancel_ev, engine=engine)
                except Cancelled:
                    self.work_done.emit(None, "__cancelled__", out, "extract")
                except Exception as e:  # noqa
                    self.work_done.emit(None, str(e), out, "extract")
                else:
                    self.work_done.emit(res, None, out, "extract")

            threading.Thread(target=worker, daemon=True).start()

        def _done(self, r, err, out, mode):
            if mode != self.mode:
                # 任务无法中途切页，这里只做兜底
                self.mode = mode
            if self._t0:
                self._elapsed = time.time() - self._t0
            self._set_busy_ui(False)
            if self.pb.maximum() == 0:
                self.pb.setRange(0, 100)
            self.lbl_time.setText(T("用时 %.1f 秒") % self._elapsed)
            if err == "__cancelled__":
                self._state_key = "cancelled"
                self.lbl_state.setText(T("已取消")); self.lbl_pct.setText("0%"); self.pb.setValue(0)
                if mode == "hide":
                    self.update_output()
                return
            if err is not None:
                self._state_key = "failed"
                self.lbl_state.setText(T("失败")); self.lbl_pct.setText("0%"); self.pb.setValue(0)
                QMessageBox.critical(self, T("失败"), str(err))
                return
            self.pb.setValue(100); self.lbl_pct.setText("100%"); self.lbl_state.setText(T("完成 ✓"))
            self._state_key = "done"
            if mode == "hide":
                fmt = self.fmt
                if r.get("encrypted", True):
                    msg = (T("完成！%d 个文件已加密藏进图片\n\n用时：%.1f 秒\n输出：%s（%.1f KB）\n\n")
                           + T("还原方法：在「解压」页选择这张图片并输入密码；或改后缀 .%s 后交给 Bandizip / 7-Zip / WinRAR 解压")) % (
                        r["count"], self._elapsed, out, r["out_size"] / 1024.0, fmt)
                else:
                    msg = (T("完成！%d 个文件已隐藏进图片（未加密）\n\n用时：%.1f 秒\n输出：%s（%.1f KB）\n\n")
                           + T("还原方法：在「解压」页选择这张图片；或改后缀 .%s 后交给 Bandizip / 7-Zip / WinRAR 解压")) % (
                        r["count"], self._elapsed, out, r["out_size"] / 1024.0, fmt)
                QMessageBox.information(self, T("完成"), msg)
                self.update_output()
            elif mode == "compress":
                if r.get("split"):
                    vols = r.get("volumes") or []
                    if len(vols) > 1:
                        vol_desc = "%s ~ %s" % (os.path.basename(vols[0]), os.path.basename(vols[-1]))
                    elif vols:
                        vol_desc = os.path.basename(vols[0])
                    else:
                        vol_desc = os.path.basename(out) + ".001"
                    msg = T("分卷压缩完成！共 %d 个文件\n\n用时：%.1f 秒\n分卷：%d 个（共 %s）\n输出：%s\n加密：%s\n\n解压时在「解压」页选择 .001 分卷即可自动合并解压") % (
                        r["count"], self._elapsed, len(vols), fmt_size(r["out_size"]), vol_desc,
                        T("已加密") if r.get("encrypted") else T("未加密"))
                else:
                    msg = (T("压缩完成！共 %d 个文件\n\n用时：%.1f 秒\n输出：%s（%s）\n加密：%s\n\n")
                           + T("可在「解压」页选择该压缩包直接解压")) % (
                        r["count"], self._elapsed, out, fmt_size(r["out_size"]),
                        T("已加密") if r.get("encrypted") else T("未加密"))
                QMessageBox.information(self, T("完成"), msg)
                self.update_c_output()
            else:
                if r.get("embedded"):
                    src_label = T("伪装图片（已从图片中还原）")
                elif r.get("split"):
                    src_label = T("分卷压缩包（共 %d 卷）") % r.get("parts", 0)
                else:
                    src_label = T("压缩包")
                msg = T("解压完成！共 %d 个文件\n\n用时：%.1f 秒\n解压到：%s\n来源：%s") % (
                    r.get("count", 0), self._elapsed, out, src_label)
                QMessageBox.information(self, T("完成"), msg)
            self.lbl_state.setText(T("完成 ✓"))
            actual_out = out
            if mode == "compress" and r.get("split") and r.get("volumes"):
                actual_out = r["volumes"][0]
            self._last_output = actual_out
            try:
                self.btn_open_out.setEnabled(True)
            except Exception:
                pass
            self._remember_output_dir(actual_out)
            if mode == "compress" and r.get("split"):
                detail = "%s · 分卷 %d 个 · %s 个文件" % (self.c_fmt, len(r.get("volumes", [])), r.get("count", 0))
            elif mode == "compress":
                detail = "%s · %s 个文件" % (self.c_fmt, r.get("count", 0))
            elif mode == "hide":
                detail = "%s · %s 个文件" % (self.fmt, r.get("count", 0))
            else:
                detail = "解压 · %s 个文件" % r.get("count", 0)
            self._add_recent(mode, actual_out, detail)

        def cs_fmt(self):
            return self.c_fmt

        def _add_recent(self, mode, out, detail):
            try:
                rt = list(self.settings.get("recent_tasks") or [])
                rt.insert(0, {
                    "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "mode": mode, "detail": detail, "out": out, "ok": True,
                })
                self.settings["recent_tasks"] = rt[:10]
                save_settings(self.settings)
            except Exception:
                pass

        def open_path_in_explorer(self, path):
            if not path:
                return
            if os.path.isfile(path):
                target = os.path.dirname(path)
            elif os.path.isdir(path):
                target = path
            elif split_volume_paths(path):
                target = os.path.dirname(os.path.abspath(path))
            else:
                QMessageBox.warning(self, T("提示"), T("输出位置不存在或已被移动")); return
            try:
                if os.name == "nt":
                    os.startfile(target)  # noqa
                else:
                    subprocess.Popen(["xdg-open", target])
            except Exception as e:
                QMessageBox.warning(self, T("提示"), str(e))

        def open_last_output(self):
            p = self._last_output
            if not p or not os.path.exists(p):
                rt = self.settings.get("recent_tasks") or []
                p = rt[0].get("out", "") if rt else ""
            self.open_path_in_explorer(p)

        def _record_batch_results(self, results):
            for mode, out, detail in results:
                self._add_recent(mode, out, detail)
                self._remember_output_dir(out)
                self._last_output = out
                try:
                    self.btn_open_out.setEnabled(True)
                except Exception:
                    pass

        def show_recent_dialog(self):
            dlg = RecentDialog(self)
            dlg.exec()
            self.settings = load_settings()

        def open_queue(self, paths=None):
            try:
                dlg = BatchQueueDialog(self)
                if paths:
                    dlg.enqueue_paths(paths)
                dlg.exec()
            except Exception as e:
                QMessageBox.warning(self, T("提示"), str(e))
            self.settings = load_settings()
            self._refresh_mode_ui()

        def open_split_dialog(self):
            try:
                dlg = SplitDialog(self)
                dlg.exec()
            except Exception as e:
                QMessageBox.warning(self, T("提示"), str(e))
            self.settings = load_settings()
            self._refresh_mode_ui()

        # ---------- 查看 / 移除隐藏内容 ----------
        def view_hidden_content(self):
            src = self.x_src
            if not (src and os.path.isfile(src)):
                QMessageBox.warning(self, T("提示"), T("请先选择伪装文件")); return
            try:
                info = inspect_payload(src, self.x_pw_edit.text().strip())
            except Exception as e:
                QMessageBox.warning(self, T("提示"), str(e)); return
            if not info["embedded"]:
                QMessageBox.information(self, T("隐藏内容"), T("这个文件本身是压缩包，没有附加隐藏内容。\n大小：%s") % fmt_size(info["payload_size"]))
                return
            lines = [T("文件类型：%s") % info["kind"],
                     T("载体部分：%s") % fmt_size(info["carrier_size"]),
                     T("隐藏占用：%s") % fmt_size(info["payload_size"])]
            if info.get("parts", 1) > 1:
                lines.append(T("内含归档：%d 个") % info["parts"])
            if info["locked"]:
                lines.append(T("内容已加密（输入密码后可显示内部文件名）。"))
            elif info["entries"]:
                lines.append(T("内部文件：%d 个，共 %s") % (len(info["entries"]), fmt_size(info["total_size"])))
                lines.append("")
                for nm, sz in info["entries"][:30]:
                    lines.append("  %s    %s" % (nm, fmt_size(sz)))
                if len(info["entries"]) > 30:
                    lines.append(T("  … 还有 %d 个") % (len(info["entries"]) - 30))
            else:
                lines.append(T("未读取到内部文件列表（可能已加密）。"))
            QMessageBox.information(self, T("隐藏内容"), "\n".join(lines))

        def remove_hidden_content(self):
            src = self.x_src
            if not (src and os.path.isfile(src)):
                QMessageBox.warning(self, T("提示"), T("请先选择伪装文件")); return
            info = detect_archive(src)
            if not info or info.get("offset", 0) <= 0:
                QMessageBox.warning(self, T("提示"), T("这个文件里没有可移除的隐藏内容")); return
            stem, ext = os.path.splitext(os.path.basename(src))
            stem = re.sub(r"_(加密|追加加密)(\(\d+\))?$", "", stem) or stem
            d = os.path.dirname(src)
            default = os.path.join(d, stem + "_已移除隐藏" + ext)
            p, _ = QFileDialog.getSaveFileName(self, T("另存为普通文件"), default,
                                               T("所有文件 (*.*)"))
            if not p:
                return
            p = os.path.normpath(p)
            if not os.path.splitext(p)[1]:
                p += ext
            try:
                r = remove_hidden_payload(src, p)
            except Exception as e:
                QMessageBox.critical(self, T("失败"), str(e)); return
            self._remember_output_dir(p)
            self._last_output = p
            self.btn_open_out.setEnabled(True)
            self._add_recent("extract", p, "移除隐藏内容")
            QMessageBox.information(self, T("完成"), T("已移除隐藏内容：%s\n输出：%s") % (fmt_size(r["removed_size"]), p))

        # ---------- 主窗口拖放：多文件自动进入批量队列 ----------
        def dragEnterEvent(self, e):
            md = e.mimeData()
            if md.hasUrls() and any(u.isLocalFile() for u in md.urls()):
                e.acceptProposedAction()
            else:
                e.ignore()

        def dropEvent(self, e):
            paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
            if not paths:
                return
            e.acceptProposedAction()
            if len(paths) > 1:
                if self.mode == "hide":
                    carriers = [p for p in paths if os.path.isfile(p) and os.path.splitext(p)[1].lower() in CARRIER_EXT]
                    rest = [p for p in paths if p not in carriers]
                    if carriers and not self.image_path:
                        self.set_image(carriers[0])
                    if rest:
                        self._append_hide_items(rest)
                    elif carriers and self.image_path != carriers[0]:
                        self.set_image(carriers[0])
                else:
                    self.open_queue(paths)
            else:
                self._route_dropped_path(paths[0])

        def _route_dropped_path(self, path):
            if os.path.isdir(path):
                if self.mode == "hide":
                    self._append_hide_items([path])
                else:
                    if self.mode != "compress":
                        self.switch_mode("compress")
                    self.set_c_source(path)
                return
            ext = os.path.splitext(path)[1].lower()
            try:
                info = detect_archive(path)
            except Exception:
                info = None
            archive_ext = (".7z", ".zip", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2")
            if self.mode == "hide":
                if ext in CARRIER_EXT and not (info and info.get("embedded") and not self.image_path):
                    if os.path.isfile(path) and (os.path.splitext(path)[1].lower() in IMG_EXT or os.path.splitext(path)[1].lower() in CARRIER_EXT):
                        self.set_image(path)
                    else:
                        self._append_hide_items([path])
                elif info and (info.get("embedded") or info.get("split")):
                    self.set_image(path) if info.get("embedded") else self._append_hide_items([path])
                else:
                    self._append_hide_items([path])
                return
            if info and (info.get("embedded") or info.get("split") or ext in archive_ext):
                if self.mode != "extract":
                    self.switch_mode("extract")
                self.set_extract_source(path)
                return
            if self.mode == "compress":
                self.set_c_source(path)
            else:
                self.set_extract_source(path)

    class MultiDrop(QFrame):
        pathsDropped = Signal(list)

        def __init__(self, text, parent=None):
            super().__init__(parent)
            self.setObjectName("dropZone")
            self.setAcceptDrops(True)
            self.setMinimumHeight(56)
            lay = QVBoxLayout(self); lay.setContentsMargins(8, 4, 8, 4)
            lab = QLabel(text); lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lab.setStyleSheet("font-size:12.5px; color:#5B6B82; background:transparent; border:none;")
            lay.addWidget(lab)

        def dragEnterEvent(self, e):
            if e.mimeData().hasUrls():
                e.acceptProposedAction()
            else:
                e.ignore()

        def dropEvent(self, e):
            paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
            if paths:
                e.acceptProposedAction(); self.pathsDropped.emit(paths)

    class RecentDialog(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.p = parent
            self.setObjectName("settingsDlg"); self.setWindowTitle(T("最近任务记录"))
            self.setModal(True); self.resize(760, 460)
            outer = QVBoxLayout(self); outer.setContentsMargins(18, 14, 18, 12); outer.setSpacing(8)
            ttl = QLabel(T("最近任务记录")); ttl.setStyleSheet("font-size:16px; font-weight:800; color:%s;" % TEXT)
            outer.addWidget(ttl)
            self.list = QListWidget()
            self.list.setStyleSheet("QListWidget{border:1px solid #DDE5F0; border-radius:8px; background:#FFFFFF; font-size:12px; color:#1F2937;} QListWidget::item{padding:7px 8px; border-bottom:1px solid #EEF2F8;}")
            self.records = list(parent.settings.get("recent_tasks") or []) if parent else []
            mode_label = {"hide": T("图片加密"), "compress": T("压缩"), "extract": T("解压")}
            for rec in self.records:
                text = "%s  ·  %s  ·  %s\n%s" % (rec.get("time", ""), mode_label.get(rec.get("mode", ""), rec.get("mode", "")), rec.get("detail", ""), rec.get("out", ""))
                it = QListWidgetItem(text); it.setData(Qt.ItemDataRole.UserRole, rec.get("out", ""))
                self.list.addItem(it)
            if not self.records:
                self.list.addItem(QListWidgetItem(T("暂无记录")))
            self.list.itemDoubleClicked.connect(self._open_item)
            outer.addWidget(self.list, 1)
            row = QHBoxLayout()
            b_open = small_btn(T("打开所选位置"), "folder", 140); b_open.clicked.connect(self._open_selected)
            b_clear = small_btn(T("清空记录"), "circle", 110); b_clear.clicked.connect(self._clear)
            b_close = QPushButton(T("关闭")); b_close.setObjectName("primaryBtn"); b_close.setFixedHeight(34); b_close.clicked.connect(self.accept)
            row.addWidget(b_open); row.addWidget(b_clear); row.addStretch(1); row.addWidget(b_close)
            outer.addLayout(row)

        def _open_item(self, item):
            p = item.data(Qt.ItemDataRole.UserRole)
            if p and self.p:
                self.p.open_path_in_explorer(p)

        def _open_selected(self):
            it = self.list.currentItem()
            if it:
                self._open_item(it)

        def _clear(self):
            if self.p:
                self.p.settings["recent_tasks"] = []
                try: save_settings(self.p.settings)
                except Exception: pass
            self.records = []; self.list.clear(); self.list.addItem(QListWidgetItem(T("暂无记录")))

    class BatchQueueDialog(QDialog):
        progress_sig = Signal(int, str)
        finished_sig = Signal(object)

        def __init__(self, parent=None):
            super().__init__(parent)
            self.p = parent
            self.tasks = []
            self._used = set()
            self._running = False
            self._cancel = None
            self.setObjectName("settingsDlg"); self.setWindowTitle(T("批量任务队列"))
            self.resize(920, 590); self.setAcceptDrops(True)
            outer = QVBoxLayout(self); outer.setContentsMargins(16, 12, 16, 12); outer.setSpacing(8)
            ttl = QLabel(T("批量任务队列")); ttl.setStyleSheet("font-size:17px; font-weight:800; color:%s;" % TEXT)
            sub = QLabel(T("一次拖入多张图片、多个文件或多个文件夹，自动识别载体 / 隐藏内容 / 压缩包并排队处理；单个任务失败会自动跳过。"))
            sub.setStyleSheet("font-size:11.5px; color:%s;" % MUTED); sub.setWordWrap(True)
            outer.addWidget(ttl); outer.addWidget(sub)
            self.drop = MultiDrop(T("把多个文件 / 文件夹拖到这里，自动识别并加入队列"))
            self.drop.pathsDropped.connect(self.enqueue_paths)
            outer.addWidget(self.drop)
            rowt = QHBoxLayout(); rowt.setSpacing(8)
            b_af = small_btn(T("添加文件"), "doc", 110); b_af.clicked.connect(self._choose_files)
            b_ad = small_btn(T("添加文件夹"), "folder", 120); b_ad.clicked.connect(self._choose_folder)
            b_cl = small_btn(T("清空列表"), "circle", 110); b_cl.clicked.connect(self._clear)
            self.lbl_sum = QLabel(T("队列为空")); self.lbl_sum.setStyleSheet("font-size:11.5px; color:%s;" % MUTED)
            rowt.addWidget(b_af); rowt.addWidget(b_ad); rowt.addWidget(b_cl); rowt.addStretch(1); rowt.addWidget(self.lbl_sum)
            outer.addLayout(rowt)
            self.tbl = QTableWidget(0, 4)
            self.tbl.setHorizontalHeaderLabels([T("类型"), T("来源"), T("输出"), T("状态")])
            self.tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.tbl.setWordWrap(False)
            self.tbl.setTextElideMode(Qt.TextElideMode.ElideMiddle)
            self.tbl.verticalHeader().setVisible(False)
            self.tbl.verticalHeader().setDefaultSectionSize(34)
            self.tbl.setAcceptDrops(False); self.tbl.viewport().setAcceptDrops(False)
            hh = self.tbl.horizontalHeader()
            hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
            hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
            self.tbl.setColumnWidth(1, 230)
            self.tbl.setColumnWidth(3, 96)
            self.tbl.cellDoubleClicked.connect(self._open_row_output)
            outer.addWidget(self.tbl, 1)
            rowb = QHBoxLayout(); rowb.setSpacing(8)
            self.btn_open_res = small_btn(T("打开所选输出位置"), "folder", 160); self.btn_open_res.setEnabled(False)
            self.btn_open_res.clicked.connect(self._open_selected_out)
            self.lbl_msg = QLabel(""); self.lbl_msg.setStyleSheet("font-size:11.5px; color:%s;" % MUTED)
            self.btn_cancel = small_btn(T("取消队列"), "stop", 112); self.btn_cancel.setEnabled(False); self.btn_cancel.clicked.connect(self._cancel_queue)
            self.btn_start = QPushButton(T("开始队列")); self.btn_start.setObjectName("primaryBtn")
            self.btn_start.setIcon(make_icon("shield", "#FFFFFF", 17)); self.btn_start.setIconSize(QSize(17, 17))
            self.btn_start.setFixedHeight(36); self.btn_start.setMinimumWidth(136); self.btn_start.clicked.connect(self._start)
            b_close = small_btn(T("关闭"), "circle", 86); b_close.clicked.connect(self._close)
            rowb.addWidget(self.btn_open_res); rowb.addWidget(self.lbl_msg, 1); rowb.addWidget(self.btn_cancel); rowb.addWidget(self.btn_start); rowb.addWidget(b_close)
            outer.addLayout(rowb)
            self.progress_sig.connect(self._on_progress)
            self.finished_sig.connect(self._on_finished)

        def dragEnterEvent(self, e):
            if e.mimeData().hasUrls():
                e.acceptProposedAction()
            else:
                e.ignore()

        def dropEvent(self, e):
            paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
            if paths:
                e.acceptProposedAction(); self.enqueue_paths(paths)

        def _choose_files(self):
            paths, _ = QFileDialog.getOpenFileNames(self, T("选择多个文件"), "", T("所有文件 (*.*)"))
            if paths:
                self.enqueue_paths(paths)

        def _choose_folder(self):
            p = QFileDialog.getExistingDirectory(self, T("选择文件夹"))
            if p:
                self.enqueue_paths([p])

        def _clear(self):
            if self._running:
                return
            self.tasks = []; self._used = set(); self.tbl.setRowCount(0)
            self.btn_open_res.setEnabled(False); self.lbl_msg.setText(""); self._update_sum()

        def _unique_path(self, path):
            base, ext = os.path.splitext(path)
            if not os.path.exists(path) and not split_volume_paths(path) and path not in self._used:
                self._used.add(path); return path
            i = 1
            while True:
                p = "%s(%d)%s" % (base, i, ext)
                if not os.path.exists(p) and not split_volume_paths(p) and p not in self._used:
                    self._used.add(p); return p
                i += 1

        def _add_task(self, task):
            task["row"] = len(self.tasks)
            task["status"] = "等待"
            self.tasks.append(task)
            r = self.tbl.rowCount(); self.tbl.insertRow(r)
            tl = {"hide": T("图片加密"), "compress": T("压缩"), "extract": T("解压")}[task["kind"]]
            src_show = os.path.basename(task["src"].rstrip("\\/"))
            if task.get("carrier"):
                src_show += "  ←  " + os.path.basename(task["carrier"])
            for c, val in enumerate((tl, src_show, task["out"], T("等待"))):
                it = QTableWidgetItem(val); it.setToolTip(task["out"] if c == 2 else val)
                self.tbl.setItem(r, c, it)
            self._update_sum()

        def _update_sum(self):
            n = len(self.tasks)
            done = sum(1 for t in self.tasks if t.get("status") == "完成 ✓")
            self.lbl_sum.setText(T("共 %d 个任务 · 已完成 %d 个") % (n, done) if n else T("队列为空"))

        def enqueue_paths(self, paths):
            if self._running:
                return
            paths = [p for p in paths if p and os.path.exists(p)]
            if not paths or self.p is None:
                return
            fmt_h = self.p.fmt; pw_h = self.p.pw_edit.text().strip()
            fmt_c = self.p.c_fmt; pw_c = self.p.c_pw_edit.text().strip()
            pw_x = self.p.x_pw_edit.text().strip() or pw_h
            fixed = self.p._current_fixed_mtime()
            engine = self.p.settings.get("compress_engine", ENGINE_BUILTIN)
            out_dir = self.p._remembered_dir()
            archives, carriers, contents = [], [], []
            for p in paths:
                if os.path.isdir(p):
                    contents.append(p); continue
                ext = os.path.splitext(p)[1].lower()
                try: info = detect_archive(p)
                except Exception: info = None
                if info and (info.get("embedded") or info.get("split") or ext in (".7z", ".zip", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2")):
                    archives.append((p, info))
                elif ext in CARRIER_EXT and info is None:
                    carriers.append(p)
                else:
                    contents.append(p)
            skipped = 0
            for a, ainfo in archives:
                an = os.path.basename(a)
                if ainfo and ainfo.get("split"):
                    stem = os.path.splitext(os.path.splitext(an)[0])[0]
                else:
                    stem = os.path.splitext(an)[0]
                stem = re.sub(r"_(加密|追加加密)(\(\d+\))?$", "", stem) or stem
                od = out_dir or os.path.dirname(a) or "."
                out = self._unique_path(os.path.join(od, stem + "_解压"))
                self._add_task({"kind": "extract", "src": a, "carrier": "", "out": out, "fmt": "", "pw": pw_x,
                                "fixed": None, "engine": None})
            compress_items = []
            if carriers:
                if not contents:
                    compress_items.extend(carriers)
                else:
                    # 密码留空同样可以伪装隐藏（不加密，仅伪装）
                    if len(carriers) == 1:
                        pairs = [(carriers[0], c) for c in contents]
                    elif len(carriers) == len(contents):
                        pairs = list(zip(carriers, contents))
                    else:
                        pairs = [(carriers[0], c) for c in contents]
                        compress_items.extend(carriers[1:])
                    for car, con in pairs:
                        ext = os.path.splitext(car)[1] or ".jpg"
                        base = os.path.basename(con.rstrip("\\/"))
                        stem = os.path.splitext(base)[0] if os.path.isfile(con) else base
                        od = out_dir or os.path.dirname(car) or "."
                        out = self._unique_path(os.path.join(od, stem + "_加密" + ext))
                        self._add_task({"kind": "hide", "src": con, "carrier": car, "out": out,
                                        "fmt": fmt_h, "pw": pw_h, "fixed": fixed, "engine": engine})
                    contents = []
            else:
                compress_items.extend(contents)
            ext_c = ".7z" if fmt_c == "7z" else ".zip"
            for it in compress_items:
                base = os.path.basename(it.rstrip("\\/"))
                stem = os.path.splitext(base)[0] if os.path.isfile(it) else base
                od = out_dir or (os.path.dirname(it) if os.path.isfile(it) else os.path.dirname(it.rstrip("\\/"))) or "."
                out = self._unique_path(os.path.join(od, stem + ext_c))
                self._add_task({"kind": "compress", "src": it, "carrier": "", "out": out, "fmt": fmt_c,
                                "pw": pw_c, "fixed": fixed, "engine": engine})
            if skipped:
                self.lbl_msg.setText(T("有 %d 个图片加密任务因未填写主界面密码而跳过；压缩任务已加入。") % skipped)
            else:
                self.lbl_msg.setText(T("已加入 %d 个任务") % len(paths))

        def _start(self):
            pending = [t for t in self.tasks if t.get("status") != "完成 ✓"]
            if not pending:
                QMessageBox.information(self, T("提示"), T("没有待处理的任务")); return
            self._running = True
            self._cancel = threading.Event()
            self.btn_start.setEnabled(False); self.btn_cancel.setEnabled(True); self.btn_open_res.setEnabled(False)
            self.lbl_msg.setText(T("队列处理中…"))
            for t in pending:
                t["status"] = "等待"
                self.prog_emit_row(t["row"], T("等待"))
            th = threading.Thread(target=self._run_tasks, args=(pending,), daemon=True)
            th.start()

        def prog_emit_row(self, row, text):
            it = self.tbl.item(row, 3)
            if it is not None:
                it.setText(text)

        def _run_tasks(self, tasks):
            results = []
            cancelled = False
            for t in tasks:
                if self._cancel is not None and self._cancel.is_set():
                    cancelled = True; break
                row = t["row"]
                self.progress_sig.emit(row, T("处理中…"))
                def cb(frac, text, row=row):
                    if self._cancel is not None and self._cancel.is_set():
                        return
                    if frac is None:
                        self.progress_sig.emit(row, T("处理中…"))
                    else:
                        self.progress_sig.emit(row, "%s %d%%" % (T("处理中"), int(float(frac) * 100)))
                try:
                    if t["kind"] == "hide":
                        r = hide_file(t["carrier"], t["src"], t["out"], t["fmt"], t["pw"], cb,
                                      cancel=self._cancel, engine=t["engine"], fixed_mtime=t["fixed"])
                    elif t["kind"] == "compress":
                        r = compress_plain(t["src"], t["out"], t["fmt"], t["pw"], cb,
                                           cancel=self._cancel, engine=t["engine"], fixed_mtime=t["fixed"])
                    else:
                        r = extract_archive(t["src"], t["out"], t["pw"], cb, cancel=self._cancel)
                except Cancelled:
                    self.progress_sig.emit(row, T("已取消")); cancelled = True; break
                except Exception as e:
                    self.progress_sig.emit(row, T("失败：%s") % str(e)[:90]); continue
                self.progress_sig.emit(row, T("完成 ✓"))
                detail = ("%s · %s 个文件" % (t.get("fmt", ""), r.get("count", 0))).strip(" ·")
                results.append((t["kind"], t["out"], detail))
            self.finished_sig.emit([results, cancelled])

        def _on_progress(self, row, text):
            self.prog_emit_row(row, text)
            t = self.tasks[row] if 0 <= row < len(self.tasks) else None
            if t is not None and text == T("完成 ✓"):
                t["status"] = "完成 ✓"
            self._update_sum()

        def _cancel_queue(self):
            if self._running and self._cancel is not None:
                self._cancel.set(); self.lbl_msg.setText(T("正在取消队列…"))

        def _on_finished(self, payload):
            results, cancelled = payload
            self._running = False; self._cancel = None
            self.btn_start.setEnabled(True); self.btn_cancel.setEnabled(False)
            self._update_sum()
            try:
                for r in results:
                    if self.p is not None:
                        self.p._add_recent(r[0], r[1], r[2])
                        self.p._remember_output_dir(r[1])
                if results and self.p is not None:
                    self.p._last_output = results[-1][1]
                    self.p.btn_open_out.setEnabled(True)
            except Exception:
                pass
            failed = sum(1 for t in self.tasks if str(self.tbl.item(t["row"], 3).text()).startswith(T("失败")))
            self.lbl_msg.setText(T("队列%s：成功 %d 个，失败 %d 个") % (T("已取消") if cancelled else T("完成"), len(results), failed))
            self.btn_open_res.setEnabled(bool(results))
            QMessageBox.information(self, T("批量队列"), self.lbl_msg.text())

        def _selected_out(self):
            r = self.tbl.currentRow()
            return self.tasks[r]["out"] if 0 <= r < len(self.tasks) else ""

        def _open_selected_out(self):
            p = self._selected_out()
            if not p:
                QMessageBox.warning(self, T("提示"), T("请先在列表里选择一个任务")); return
            if self.p:
                self.p.open_path_in_explorer(p)

        def _open_row_output(self, row, _col):
            if 0 <= row < len(self.tasks) and self.p:
                self.p.open_path_in_explorer(self.tasks[row]["out"])

        def _close(self):
            if self._running:
                QMessageBox.information(self, T("提示"), T("队列正在处理中，请先取消或等待完成。")) ; return
            self.accept()

        def closeEvent(self, e):
            if self._running:
                e.ignore(); return
            super().closeEvent(e)

    class SplitDialog(QDialog):
        finished_sig = Signal(dict)

        def __init__(self, parent=None):
            super().__init__(parent)
            self.p = parent
            self.src = ""
            self.carriers = []
            self.out_dir = ""; self._running = False; self._cancel = None; self._q = queue.Queue()
            self.setObjectName("settingsDlg"); self.setWindowTitle(T("分片藏入多张图"))
            self.resize(680, 390); self.setAcceptDrops(True)
            outer = QVBoxLayout(self); outer.setContentsMargins(18, 14, 18, 12); outer.setSpacing(8)
            ttl = QLabel(T("分片藏入多张图")); ttl.setStyleSheet("font-size:17px; font-weight:800; color:%s;" % TEXT)
            sub = QLabel(T("把一个大文件夹按文件分组，或把单个大文件切成多段，分别隐藏到多张载体文件里；解压全部图片后会自动还原。"))
            sub.setWordWrap(True); sub.setStyleSheet("font-size:11.5px; color:%s;" % MUTED)
            outer.addWidget(ttl); outer.addWidget(sub)
            r1 = QHBoxLayout(); self.lbl_src = QLabel(T("尚未选择要分片的文件或文件夹"))
            self.lbl_src.setStyleSheet("font-size:12px; color:%s;" % TEXT)
            b_sf = small_btn(T("选择大文件"), "doc", 116); b_sf.clicked.connect(self._pick_file)
            b_sd = small_btn(T("选择文件夹"), "folder", 116); b_sd.clicked.connect(self._pick_dir)
            r1.addWidget(self.lbl_src, 1); r1.addWidget(b_sf); r1.addWidget(b_sd); outer.addLayout(r1)
            r2 = QHBoxLayout(); self.lbl_car = QLabel(T("尚未选择载体文件（至少 2 个）"))
            self.lbl_car.setStyleSheet("font-size:12px; color:%s;" % TEXT)
            b_mc = small_btn(T("选择多张载体文件"), "image", 150); b_mc.clicked.connect(self._pick_carriers)
            r2.addWidget(self.lbl_car, 1); r2.addWidget(b_mc); outer.addLayout(r2)
            r3 = QHBoxLayout(); self.lbl_out = QLabel(T("输出目录：默认使用上次输出目录 / 第一张载体所在目录"))
            self.lbl_out.setStyleSheet("font-size:12px; color:%s;" % TEXT)
            b_od = small_btn(T("选择输出目录"), "folder", 128); b_od.clicked.connect(self._pick_out)
            r3.addWidget(self.lbl_out, 1); r3.addWidget(b_od); outer.addLayout(r3)
            r4 = QHBoxLayout(); lab_pw = QLabel(T("密码：")); lab_pw.setStyleSheet("font-size:12px; color:%s;" % TEXT)
            self.pw_edit = QLineEdit(); self.pw_edit.setObjectName("pwEdit"); self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.pw_edit.setFixedHeight(32); self.pw_edit.setPlaceholderText(T("密码（可留空）"))
            if parent is not None:
                self.pw_edit.setText(parent.pw_edit.text())
            r4.addWidget(lab_pw); r4.addWidget(self.pw_edit, 1); outer.addLayout(r4)
            self.pb = QProgressBar(); self.pb.setRange(0, 100); self.pb.setTextVisible(False); outer.addWidget(self.pb)
            self.lbl_msg = QLabel(""); self.lbl_msg.setStyleSheet("font-size:11.5px; color:%s;" % MUTED); outer.addWidget(self.lbl_msg)
            rb = QHBoxLayout(); b_open = small_btn(T("打开输出目录"), "folder", 120); b_open.clicked.connect(self._open_out)
            self.btn_start = QPushButton(T("开始分片加密")); self.btn_start.setObjectName("primaryBtn")
            self.btn_start.setFixedHeight(36); self.btn_start.clicked.connect(self._start)
            b_close = small_btn(T("关闭"), "circle", 86); b_close.clicked.connect(self._close)
            rb.addWidget(b_open); rb.addStretch(1); rb.addWidget(self.btn_start); rb.addWidget(b_close); outer.addLayout(rb)
            self.timer = QTimer(self); self.timer.timeout.connect(self._poll); self.timer.start(80)

        def _pick_file(self):
            p, _ = QFileDialog.getOpenFileName(self, T("选择要分片的大文件"))
            if p:
                self.src = p; self.lbl_src.setText(T("要分片文件：%s") % os.path.basename(p)); self.out_dir = self.out_dir or (self.p._remembered_dir() if self.p else "")

        def _pick_dir(self):
            p = QFileDialog.getExistingDirectory(self, T("选择要分片的文件夹"))
            if p:
                self.src = p; self.lbl_src.setText(T("要分片文件夹：%s") % os.path.basename(p.rstrip("\\/")))

        def _pick_carriers(self):
            flt = T("载体文件 (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff *.pdf *.mp4 *.mov *.mkv *.avi *.webm *.mp3 *.wav *.flac *.m4a *.aac *.ogg);;所有文件 (*.*)")
            paths, _ = QFileDialog.getOpenFileNames(self, T("选择多张载体文件（至少 2 个）"), "", flt)
            if paths:
                self.carriers = paths
                self.lbl_car.setText(T("已选择 %d 个载体文件") % len(paths))
                if not self.out_dir and self.p:
                    self.out_dir = self.p._remembered_dir() or os.path.dirname(paths[0])

        def _pick_out(self):
            d = QFileDialog.getExistingDirectory(self, T("选择输出目录"), self.out_dir or (self.p._remembered_dir() if self.p else ""))
            if d:
                self.out_dir = os.path.normpath(d); self.lbl_out.setText(T("输出目录：%s") % d)

        def _start(self):
            if self._running:
                return
            if not self.src:
                QMessageBox.warning(self, T("提示"), T("请先选择要分片的文件或文件夹")); return
            if len(self.carriers) < 2:
                QMessageBox.warning(self, T("提示"), T("请至少选择 2 个载体文件")); return
            pw = self.pw_edit.text().strip()
            if not self.out_dir:
                self.out_dir = (self.p._remembered_dir() if self.p else "") or os.path.dirname(self.carriers[0])
            fmt = self.p.fmt if self.p else "7z"
            fixed = self.p._current_fixed_mtime() if self.p else None
            engine = self.p.settings.get("compress_engine", ENGINE_BUILTIN) if self.p else ENGINE_BUILTIN
            self._running = True; self._cancel = threading.Event(); self.btn_start.setEnabled(False)
            self._enc_for_msg = bool(pw)
            self.lbl_msg.setText(T("正在分片加密…") if self._enc_for_msg else T("正在分片隐藏…"))
            def worker():
                try:
                    r = hide_split_many(self.carriers, self.src, self.out_dir, fmt, pw, self._on_progress,
                                        cancel=self._cancel, engine=engine, fixed_mtime=fixed)
                except Cancelled:
                    self._q.put(("cancel", None)); return
                except Exception as e:
                    self._q.put(("err", str(e))); return
                self._q.put(("done", r))
            threading.Thread(target=worker, daemon=True).start()

        def _on_progress(self, frac, text):
            self._q.put(("prog", frac))
            self._q.put(("text", text))

        def _poll(self):
            try:
                while True:
                    kind, val = self._q.get_nowait()
                    if kind == "prog":
                        if val is None:
                            self.pb.setRange(0, 0)
                        else:
                            if self.pb.maximum() == 0: self.pb.setRange(0, 100)
                            self.pb.setValue(int(float(val) * 100))
                    elif kind == "text":
                        self.lbl_msg.setText(str(val))
                    elif kind in ("done", "err", "cancel"):
                        self._running = False; self.btn_start.setEnabled(True)
                        if kind == "done":
                            self.pb.setRange(0, 100); self.pb.setValue(100)
                            outs = val.get("outputs", [])
                            if getattr(self, "_enc_for_msg", True):
                                self.lbl_msg.setText(T("分片加密完成：共 %d 个输出文件") % len(outs))
                            else:
                                self.lbl_msg.setText(T("分片隐藏完成：共 %d 个输出文件") % len(outs))
                            if self.p:
                                for o in outs:
                                    self.p._add_recent("hide", o, "分片加密")
                                self.p._last_output = outs[-1] if outs else self.out_dir
                                self.p.btn_open_out.setEnabled(True)
                                self.p._remember_output_dir(self.out_dir)
                            if getattr(self, "_enc_for_msg", True):
                                QMessageBox.information(self, T("完成"), T("分片加密完成！共 %d 个文件：\n%s") % (len(outs), "\n".join(outs[:8])))
                            else:
                                QMessageBox.information(self, T("完成"), T("分片隐藏完成！共 %d 个文件（未加密）：\n%s") % (len(outs), "\n".join(outs[:8])))
                        elif kind == "err":
                            QMessageBox.critical(self, T("失败"), str(val))
                        else:
                            self.pb.setRange(0, 100); self.pb.setValue(0); self.lbl_msg.setText(T("已取消"))
            except queue.Empty:
                pass

        def _open_out(self):
            d = self.out_dir or (self.p._remembered_dir() if self.p else "")
            if d and self.p:
                self.p.open_path_in_explorer(d)

        def _close(self):
            if self._running:
                if self._cancel is not None:
                    self._cancel.set()
                QMessageBox.information(self, T("提示"), T("正在取消，请稍候…")); return
            self.accept()

    def fmt_size(n):
        if n >= 1024 * 1024:
            return "%.1f MB" % (n / 1048576.0)
        if n >= 1024:
            return "%.0f KB" % (n / 1024.0)
        return "%d B" % n

    QSS = """
    * { font-family: "Microsoft YaHei UI"; }
    QWidget#root { background: transparent; }
    QDialog#settingsDlg { background: #F4F6FB; color: #1F2937; }
    QFrame#card { background: #FFFFFF; border: 1px solid #E6EBF4; border-radius: 12px; }
    QFrame#dropZone { background: #FFFFFF; border: 1.5px dashed #C6D2E5; border-radius: 10px; }
    QFrame#dropZone:hover { background: #FAFCFF; border-color: #8FB0F7; }
    QFrame#preview { background: #F7F9FC; border: 1px solid #EDF1F8; border-radius: 10px; }
    QFrame#fileBar { background: #F8FAFD; border: 1px solid #E9EEF6; border-radius: 8px; }
    QPushButton#outlineBtn { background: #FFFFFF; border: 1px solid #B9CDF7; border-radius: 8px;
                             color: #2563EB; font-size: 13px; padding: 6px 14px; }
    QPushButton#outlineBtn:hover { background: #F3F8FF; }
    QPushButton#outlineBtn:pressed { background: #E6F0FF; }
    QPushButton#linkBtn { background: transparent; border: none; color: #2563EB; font-size: 13px; padding: 6px 10px; }
    QPushButton#linkBtn:hover { background: #EEF4FF; border-radius: 8px; }
    QPushButton#tabBtn { background: transparent; border: 1px solid transparent; border-radius: 8px;
                         color: #5B6B82; font-size: 13px; font-weight: 600; padding: 5px 14px; }
    QPushButton#tabBtn:hover { background: #E9EFFA; color: #2563EB; }
    QPushButton#tabBtn:checked { background: #FFFFFF; border: 1px solid #C9DBFB; color: #2563EB; font-weight: 700; }
    QLineEdit#pwEdit { border: 1px solid #DDE5F0; border-radius: 8px; padding: 7px 8px; font-size: 13px;
                       background: #FFFFFF; color: #1F2937; }
    QLineEdit#pwEdit:focus { border-color: #7FA6F8; }
    QLineEdit#outEdit { border: 1px solid #DDE5F0; border-radius: 8px; padding: 6px 10px; font-size: 12px;
                        color: #263247; background: #FFFFFF; }
    QLineEdit#outEdit:hover { border-color: #9BB8F5; background: #FBFDFF; }
    QProgressBar { background-color: #DEE6F2; border: none; border-radius: 3px; min-height: 7px; max-height: 7px; }
    QProgressBar::chunk { background-color: #2563EB; border-radius: 4px; }
    QPushButton#primaryBtn { background: #2563EB; color: #FFFFFF; border: none; border-radius: 8px;
                             font-size: 14px; font-weight: 700; padding: 8px 22px; }
    QPushButton#primaryBtn:hover { background: #1D4ED8; }
    QPushButton#primaryBtn:pressed { background: #1E40AF; }
    QPushButton#primaryBtn:disabled { background: #9DB8F5; }
    QPushButton#dangerBtn { background: #EF4444; color: #FFFFFF; border: none; border-radius: 8px;
                            font-size: 14px; font-weight: 700; padding: 8px 22px; }
    QPushButton#dangerBtn:hover { background: #DC2626; }
    QPushButton#dangerBtn:pressed { background: #B91C1C; }
    QPushButton#dangerBtn:disabled { background: #F1A9A9; }
    QToolButton#iconBtn { background: transparent; border: none; border-radius: 6px; padding: 4px; }
    QToolButton#iconBtn:hover { background: #E8EDF6; }
    QLabel#subLbl { background: transparent; border: none; }
    QRadioButton#radio { font-size: 13px; font-weight: 600; color: #1F2937; spacing: 8px; background: transparent; border: none; }
    QRadioButton#radio:disabled { color: #9AA5B8; }
    QRadioButton#radio::indicator { width: 14px; height: 14px; border-radius: 8px; border: 1.5px solid #C6D2E4; background: #FFFFFF; }
    QRadioButton#radio::indicator:hover { border-color: #8FB0F7; }
    QRadioButton#radio::indicator:checked { border: 4px solid #2563EB; background: #FFFFFF; }
    QRadioButton#radio::indicator:disabled { border-color: #DFE6F0; background: #F3F5F9; }
    QRadioButton#radio::indicator:checked:disabled { border: 4px solid #B9CDF7; background: #FFFFFF; }
    QPushButton#mtimeMode { background: #FFFFFF; border: 1px solid #DDE5F0; border-radius: 7px; color: #5B6B82;
                            font-size: 11.5px; padding: 2px 8px; }
    QPushButton#mtimeMode:hover { border-color: #9BB8F5; color: #2563EB; }
    QPushButton#mtimeMode:checked { background: #EEF4FF; border-color: #9BB8F5; color: #2563EB; font-weight: 700; }
    QPushButton#volBtn { background: #FFFFFF; border: 1px solid #DDE5F0; border-radius: 7px; color: #5B6B82;
                         font-size: 11.5px; padding: 2px 8px; }
    QPushButton#volBtn:hover { border-color: #9BB8F5; color: #2563EB; }
    QPushButton#volBtn:checked { background: #EEF4FF; border-color: #9BB8F5; color: #2563EB; font-weight: 700; }
    QPushButton#appendBtn { background: #FFFFFF; border: 1px solid #DDE5F0; border-radius: 7px; color: #5B6B82;
                            font-size: 11.5px; padding: 2px 10px; }
    QPushButton#appendBtn:hover { border-color: #9BB8F5; color: #2563EB; }
    QPushButton#appendBtn:checked { background: #EEF4FF; border-color: #9BB8F5; color: #2563EB; font-weight: 700; }
    QPushButton#mtimePreset { background: transparent; border: none; color: #2563EB; font-size: 11px; padding: 2px 4px; }
    QPushButton#mtimePreset:hover { background: #EEF4FF; border-radius: 6px; }
    QPushButton#mtimePreset:disabled { color: #B7C2D4; }
    QDateEdit#mtimeDate { border: 1px solid #DDE5F0; border-radius: 7px; padding: 4px 8px; font-size: 12.5px;
                          color: #1F2937; background: #FFFFFF; }
    QDateEdit#mtimeDate:hover { border-color: #9BB8F5; }
    QDateEdit#mtimeDate:focus { border-color: #7FA6F8; }
    QDateEdit#mtimeDate:disabled { color: #9AA5B8; background: #F3F5F9; }
    QDateEdit#mtimeDate::drop-down { border: none; width: 20px; }
    QTableWidget { background: #FFFFFF; color: #1F2937; border: 1px solid #DDE5F0; border-radius: 8px;
                   gridline-color: #EEF2F8; font-size: 12px; selection-background-color: #EEF4FF; selection-color: #1F2937; }
    QTableWidget::item { padding: 6px 8px; }
    QHeaderView::section { background: #F4F7FC; color: #5B6B82; border: none; border-bottom: 1px solid #DDE5F0;
                           padding: 6px 8px; font-size: 11.5px; font-weight: 700; }
    QTableCornerButton::section { background: #F4F7FC; border: none; }
    QListWidget { background: #FFFFFF; color: #1F2937; }
    QToolTip { background: #1F2937; color: #FFFFFF; border: none; padding: 4px 8px; font-size: 12px; }
    QScrollBar:vertical { background: transparent; width: 9px; margin: 2px 2px 2px 0; }
    QScrollBar::handle:vertical { background: #C9D3E2; border-radius: 3px; min-height: 30px; }
    QScrollBar::handle:vertical:hover { background: #AEBACE; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; background: none; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }

    /* ===== FilePack 2.7 目标界面样式 ===== */
    QWidget#headerBar { background: transparent; }
    QFrame#panelCard { background: rgba(255, 255, 255, 0.74); border: 1px solid rgba(255, 255, 255, 0.94); border-radius: 16px; }
    QFrame#panelCard QLabel { background: transparent; }
    QFrame#sourceBox, ClickFrame#sourceBox { background: rgba(255, 255, 255, 0.78); border: 1px solid rgba(255, 255, 255, 0.96); border-radius: 15px; }
    QFrame#sourceBox:hover, ClickFrame#sourceBox:hover { background: #FFFFFF; border: 1px solid #C9CEF5; }
    QFrame#outBar { background: rgba(255, 255, 255, 0.82); border: 1px solid rgba(255, 255, 255, 0.96); border-radius: 18px; }
    QToolButton#navBtn { background: transparent; border: none; border-radius: 14px; color: #5B6080; font-size: 12.5px; font-weight: 600; padding: 6px 4px 8px 4px; }
    QToolButton#navBtn:hover { background: rgba(108, 92, 231, 0.08); color: #4D43D9; }
    QToolButton#navBtn:checked { background: rgba(108, 92, 231, 0.13); color: #5345E0; font-weight: 700; }
    QPushButton#winBtn, QPushButton#winCloseBtn { background: transparent; border: none; border-radius: 8px; }
    QPushButton#winBtn:hover { background: rgba(80, 85, 130, 0.10); }
    QPushButton#winCloseBtn:hover { background: #E5484D; }
    QPushButton#ghostBtn { background: rgba(255, 255, 255, 0.78); border: 1px solid #E1E5F6; border-radius: 10px;
                           color: #4C5273; font-size: 12.5px; font-weight: 600; padding: 5px 11px; }
    QPushButton#ghostBtn:hover { background: #F4F5FF; border-color: #C5CBF5; color: #5046E5; }
    QPushButton#ghostBtn:pressed { background: #E9EBFF; }
    QToolButton#moreBtn { background: transparent; border: none; border-radius: 9px; color: #6F769A; font-size: 12px; padding: 4px 8px; }
    QToolButton#moreBtn:hover { background: rgba(108, 92, 231, 0.09); color: #5046E5; }
    QToolButton#moreBtn::menu-indicator { image: none; width: 0; }
    QPushButton#outlineBtn { background: #FFFFFF; border: 1px solid #D9DCF7; border-radius: 10px; color: #5348D8;
                             font-size: 12.5px; font-weight: 600; padding: 5px 11px; }
    QPushButton#outlineBtn:hover { background: #F4F4FF; border-color: #BFC4FA; }
    QPushButton#outlineBtn:pressed { background: #EAEBFF; }
    QPushButton#primaryBtn { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #4D8CFF, stop:0.5 #6376FF, stop:1 #7B56F2);
                             color: #FFFFFF; border: none; border-radius: 14px; font-size: 15px; font-weight: 800; padding: 8px 24px; }
    QPushButton#primaryBtn:hover { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #5C98FF, stop:0.5 #7082FF, stop:1 #8864FF); }
    QPushButton#primaryBtn:pressed { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #3F79EE, stop:0.5 #5464E8, stop:1 #6A47DC); }
    QPushButton#primaryBtn:disabled { background: #AEB8EE; color: #F4F5FF; }
    QPushButton#dangerBtn { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #F26464, stop:1 #E5484D);
                            color: #FFFFFF; border: none; border-radius: 14px; font-size: 15px; font-weight: 800; padding: 8px 24px; }
    QPushButton#dangerBtn:hover { background: #E5484D; }
    QPushButton#dangerBtn:pressed { background: #CC383D; }
    QPushButton#dangerBtn:disabled { background: #F0B1B3; }
    QLineEdit#pwEdit { border: 1px solid #DDE1F2; border-radius: 10px; padding: 6px 10px; font-size: 12.5px;
                       background: #FBFBFE; color: #262A4A; }
    QLineEdit#pwEdit:focus { border-color: #8484F2; background: #FFFFFF; }
    QLineEdit#outEdit { border: 1px solid #E0E4F4; border-radius: 11px; padding: 6px 12px; font-size: 12.5px;
                        color: #2B3050; background: #FBFBFE; }
    QLineEdit#outEdit:hover { border-color: #A9B2F6; background: #FFFFFF; }
    QComboBox#fmtCombo { background: #FBFBFE; border: 1px solid #DDE1F2; border-radius: 10px; padding: 4px 10px;
                         font-size: 12.5px; color: #262A4A; }
    QComboBox#fmtCombo:hover { border-color: #AEB6F5; }
    QComboBox#fmtCombo:focus { border-color: #8484F2; }
    QComboBox#fmtCombo::drop-down { border: none; width: 30px; }
    QComboBox#fmtCombo::down-arrow { image: none; width: 0; height: 0; }
    QComboBox#fmtCombo QAbstractItemView { background: #FFFFFF; border: 1px solid #DDE1F2; selection-background-color: #EEF0FF;
                                           selection-color: #262A4A; color: #262A4A; outline: none; padding: 4px; }
    QDateTimeEdit#mtimeDate { border: 1px solid #DDE1F2; border-radius: 10px; padding: 4px 10px; font-size: 12.5px;
                              color: #262A4A; background: #FBFBFE; }
    QDateTimeEdit#mtimeDate:hover { border-color: #AEB6F5; }
    QDateTimeEdit#mtimeDate:focus { border-color: #8484F2; }
    QDateTimeEdit#mtimeDate:disabled { color: #9AA3C0; background: #F1F3FA; border-color: #E6E9F4; }
    QDateTimeEdit#mtimeDate::drop-down { border: none; width: 24px; }
    QCheckBox#mtimeCheck { font-size: 12.5px; color: #3B4160; spacing: 8px; background: transparent; border: none; }
    QCheckBox#mtimeCheck::indicator { width: 18px; height: 18px; border-radius: 5px; border: 1.5px solid #C8CEE8; background: #FFFFFF; }
    QCheckBox#mtimeCheck::indicator:hover { border-color: #8F92F2; }
    QCheckBox#mtimeCheck::indicator:checked { border: 1.5px solid #5B5BE8; background: #5B5BE8; }
    QTableWidget#fileTable { background: transparent; border: none; gridline-color: transparent; font-size: 13px;
                             color: #2A2F4F; selection-background-color: transparent; selection-color: #2A2F4F; outline: none; }
    QTableWidget#fileTable::item { padding: 4px 6px; border: none; border-bottom: 1px solid #F0F2FA; }
    QTableWidget#fileTable QHeaderView::section { background: transparent; border: none; border-bottom: 1px solid #ECEEF8;
                                                   color: #8B91AF; font-size: 11.5px; font-weight: 600; padding: 4px 8px; }
    QTableWidget#fileTable QTableCornerButton::section { background: transparent; border: none; }
    QToolButton#rowRemoveBtn { background: transparent; border: none; border-radius: 6px; color: #9AA0BE; font-size: 16px; }
    QToolButton#rowRemoveBtn:hover { background: #FDECEC; color: #E5484D; }
    QProgressBar { background-color: #DFE3F6; border: none; border-radius: 3px; min-height: 6px; max-height: 6px; }
    QProgressBar::chunk { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4D8CFF, stop:1 #7B56F2); border-radius: 3px; }

    /* ===== FilePack 2.8 液态玻璃 / 新版设置 ===== */
    QToolButton#addBtn { background: rgba(255, 255, 255, 0.78); border: 1px solid #E1E5F6; border-radius: 10px;
                         color: #4C5273; font-size: 12.5px; font-weight: 600; padding: 5px 11px; }
    QToolButton#addBtn:hover { background: #F4F5FF; border-color: #C5CBF5; color: #5046E5; }
    QToolButton#addBtn:pressed { background: #E9EBFF; }
    QToolButton#addBtn::menu-indicator { image: none; width: 0; }
    QDialog#glassSettingsDlg { background: transparent; }
    QFrame#settingsCard { background: rgba(255, 255, 255, 0.62); border: 1px solid rgba(255, 255, 255, 0.90); border-radius: 16px; }
    QFrame#settingsCard QLabel { background: transparent; }
    QFrame#segBar { background: rgba(236, 241, 255, 0.72); border: 1px solid rgba(255, 255, 255, 0.94); border-radius: 11px; }
    QPushButton#segBtn { background: transparent; border: 1px solid transparent; border-radius: 8px; color: #5B6080;
                         font-size: 12px; font-weight: 600; padding: 4px 14px; }
    QPushButton#segBtn:hover { color: #4D43D9; background: rgba(108, 92, 231, 0.06); }
    QPushButton#segBtn:checked { background: #FFFFFF; color: #5345E0; font-weight: 700; border: 1px solid rgba(255, 255, 255, 0.95); }
    QPushButton#dlgCloseBtn { background: rgba(255, 255, 255, 0.45); border: 1px solid rgba(255, 255, 255, 0.78); border-radius: 10px;
                              color: #5B6080; font-size: 16px; font-weight: 700; padding: 0; }
    QPushButton#dlgCloseBtn:hover { background: #E5484D; border-color: #E5484D; color: #FFFFFF; }
    QFrame#divider { background: rgba(200, 208, 235, 0.55); border: none; border-radius: 0.5px; }
    QPushButton#optCard, QPushButton#themeOpt { background: transparent; border: none; padding: 0; }
    """
    # ===== 2.8.0 主题：浅色 / 深色 液态玻璃 =====
    # 浅色 -> 深色 颜色映射（同时用于全局 QSS 与控件内联样式，反向可还原）
    _THEME_TOKEN_PAIRS = (
        # 蓝紫主色 / 高亮
        ("#2563EB", "#7C9DFF"), ("#1D4ED8", "#6B8FFF"), ("#1E40AF", "#5A7AE8"),
        ("#9DB8F5", "#4A5E9E"), ("#8FB0F7", "#7C9DFF"), ("#9BB8F5", "#6D86D8"),
        ("#7FA6F8", "#8AA9FF"), ("#8484F2", "#9E9EFF"), ("#5B5BE8", "#9C9BFF"),
        ("#4D43D9", "#C4BEFF"), ("#5345E0", "#C9C2FF"), ("#5046E5", "#C9C2FF"),
        ("#5348D8", "#B8B2FF"), ("#6C5CE7", "#A99BFF"), ("#7B56F2", "#8D6BFF"),
        ("#6376FF", "#6F82FF"), ("#4D8CFF", "#5B9BFF"), ("#5C98FF", "#6AA6FF"),
        ("#7082FF", "#7C8FFF"), ("#8864FF", "#9A78FF"), ("#3F79EE", "#4A86F5"),
        ("#5464E8", "#5E6EF0"), ("#6A47DC", "#7653E8"), ("#AEB8EE", "#3D4A7D"),
        ("#EEF0FF", "#2F3460"), ("#E9EBFF", "#353A6A"), ("#C9CEF5", "#595FA0"),
        ("#C5CBF5", "#595FA0"), ("#BFC4FA", "#6A70C4"), ("#A9B2F6", "#666DC0"),
        ("#AEB6F5", "#666DC0"), ("#EAEBFF", "#343966"), ("#D9DCF7", "#4B5287"),
        ("#E1E5F6", "#3B4168"), ("#E1E5FB", "#3B4168"), ("#DDE1F2", "#3A4064"),
        ("#E0E4F4", "#3A4064"), ("#ECEEF8", "#343A5E"), ("#F0F2FA", "#303553"),
        ("#E8EDF6", "#353A58"), ("#ECEEF5", "#343A5E"), ("#DEE6F2", "#3A4064"),
        ("#DFE3F6", "#3A4064"), ("#F3F5F9", "#2E3350"), ("#F1F3FA", "#2E3350"),
        ("#F4F7FC", "#2A2E4A"), ("#F7F9FC", "#252942"), ("#F8FAFD", "#252942"),
        ("#FAFCFF", "#262A45"), ("#FBFBFE", "#262A45"), ("#FBFDFF", "#262A45"),
        ("#F3F8FF", "#262A45"), ("#E6F0FF", "#2E3358"), ("#EEF4FF", "#2F3562"),
        ("#E9EFFA", "#2F3562"), ("#E9EEF6", "#33385A"), ("#EDF1F8", "#323755"),
        ("#EEF2F8", "#303553"), ("#F4F6FB", "#1B1F33"), ("#E6EBF4", "#3A4064"),
        ("#E2E8F2", "#3C4268"), ("#E8EDF5", "#3C4268"), ("#DDE5F0", "#3A4064"),
        ("#C6D2E5", "#59618C"), ("#C6D2E4", "#59618C"), ("#C9D3E2", "#5A618F"),
        ("#AEBACE", "#6A719A"), ("#B7C2D4", "#6A719A"), ("#DFE6F0", "#3C4268"),
        ("#C8CEE8", "#59618C"), ("#C9DBFB", "#59618C"), ("#B9CDF7", "#59618C"),
        ("#F4F5FF", "#DDE2FF"), ("#FEF2F2", "#472A31"), ("#FDECEC", "#472A31"),
        # 文字
        ("#1F2937", "#EEF1FF"), ("#262A4A", "#EEF1FF"), ("#263247", "#E9EDFF"),
        ("#2A2F4F", "#E9EDFF"), ("#2B3050", "#E9EDFF"), ("#2C3050", "#E9EDFF"),
        ("#3B4160", "#D6DCF8"), ("#4C5273", "#D0D6F4"), ("#5A5F8A", "#C0C6E8"),
        ("#5B6080", "#C0C6E8"), ("#5B6B82", "#BCC3E2"), ("#4B4FA8", "#C7CCFF"),
        ("#6F769A", "#B4BCDE"), ("#6D7398", "#AEB6D8"), ("#7D84A6", "#AAB2D5"),
        ("#7A80C8", "#BEC4FF"), ("#8A90AC", "#9CA4CA"), ("#8A94A6", "#A0A8CC"),
        ("#8B91AF", "#9CA4CA"), ("#8C93B8", "#A0A8CC"), ("#9AA0BE", "#8E96BC"),
        ("#9AA3C0", "#8E96BC"), ("#9AA5B8", "#8E96BC"), ("#7C8798", "#A8B1D2"),
        ("#8E95CF", "#A8B0EE"), ("#25284E", "#F2F4FF"), ("#1F9D6B", "#4FD1A1"),
        # 红 / 危险
        ("#E5484D", "#FF7B7F"), ("#EF4444", "#FF8589"), ("#DC2626", "#FF6B70"),
        ("#B91C1C", "#E0555A"), ("#F1A9A9", "#6A343A"), ("#F26464", "#FF7B7F"),
        ("#CC383D", "#D94B51"), ("#F0B1B3", "#6A343A"),
    )
    _L2D_MAP = {k.upper(): v for k, v in _THEME_TOKEN_PAIRS}
    _D2L_MAP = {v.upper(): k for k, v in _THEME_TOKEN_PAIRS}
    _L2D_RE = re.compile("|".join(re.escape(k) for k in sorted(_L2D_MAP, key=len, reverse=True)), re.IGNORECASE)
    _D2L_RE = re.compile("|".join(re.escape(k) for k in sorted(_D2L_MAP, key=len, reverse=True)), re.IGNORECASE)

    def recolor_qss(qss, target):
        """把一段浅色 QSS 转成深色（或把深色转回浅色），供全局样式与内联样式使用。"""
        if not qss:
            return qss
        if target == "dark":
            qss = _L2D_RE.sub(lambda m: _L2D_MAP[m.group(0).upper()], qss)
            qss = re.sub(r"(background(?:-color)?\s*:\s*)#FFFFFF\b", r"\1#242843", qss, flags=re.IGNORECASE)
            qss = re.sub(r"rgba\(\s*255\s*,\s*255\s*,\s*255\s*,\s*([0-9.]+)\s*\)",
                         lambda m: "rgba(24, 30, 58, %s)" % m.group(1), qss)
            return qss
        qss = _D2L_RE.sub(lambda m: _D2L_MAP[m.group(0).upper()], qss)
        qss = re.sub(r"(background(?:-color)?\s*:\s*)#242843\b", r"\1#FFFFFF", qss, flags=re.IGNORECASE)
        qss = re.sub(r"rgba\(\s*24\s*,\s*30\s*,\s*58\s*,\s*([0-9.]+)\s*\)",
                     lambda m: "rgba(255, 255, 255, %s)" % m.group(1), qss)
        return qss

    DARK_GLASS_QSS = """
    QFrame#panelCard { background: rgba(30, 36, 68, 0.66); border: 1px solid rgba(255, 255, 255, 0.16); border-radius: 16px; }
    QFrame#sourceBox, ClickFrame#sourceBox { background: rgba(25, 30, 58, 0.68); border: 1px solid rgba(255, 255, 255, 0.15); }
    QFrame#sourceBox:hover, ClickFrame#sourceBox:hover { background: rgba(38, 45, 82, 0.82); border: 1px solid rgba(156, 170, 255, 0.55); }
    QFrame#outBar { background: rgba(24, 29, 56, 0.76); border: 1px solid rgba(255, 255, 255, 0.16); border-radius: 18px; }
    QToolButton#navBtn { color: #C3C9E8; }
    QToolButton#navBtn:hover { background: rgba(150, 162, 255, 0.14); color: #E4E7FF; }
    QToolButton#navBtn:checked { background: rgba(140, 152, 255, 0.22); color: #FFFFFF; }
    QPushButton#winBtn:hover { background: rgba(255, 255, 255, 0.10); }
    QPushButton#ghostBtn, QToolButton#addBtn { background: rgba(255, 255, 255, 0.08); border: 1px solid rgba(255, 255, 255, 0.16);
                                               color: #D5DAF6; }
    QPushButton#ghostBtn:hover, QToolButton#addBtn:hover { background: rgba(140, 152, 255, 0.22);
                                                           border-color: rgba(160, 172, 255, 0.55); color: #FFFFFF; }
    QPushButton#ghostBtn:pressed, QToolButton#addBtn:pressed { background: rgba(120, 132, 240, 0.30); }
    QToolButton#moreBtn { color: #B4BCDE; }
    QToolButton#moreBtn:hover { background: rgba(150, 162, 255, 0.14); color: #FFFFFF; }
    QPushButton#outlineBtn { background: rgba(255, 255, 255, 0.07); border: 1px solid rgba(160, 170, 255, 0.35); color: #C7C4FF; }
    QPushButton#outlineBtn:hover { background: rgba(140, 152, 255, 0.20); border-color: rgba(180, 190, 255, 0.65); }
    QPushButton#outlineBtn:pressed { background: rgba(120, 132, 240, 0.28); }
    QLineEdit#pwEdit, QLineEdit#outEdit, QComboBox#fmtCombo, QDateTimeEdit#mtimeDate {
        background: rgba(18, 23, 46, 0.72); border: 1px solid rgba(255, 255, 255, 0.15); color: #EDF0FF; }
    QLineEdit#pwEdit:focus, QLineEdit#outEdit:hover, QComboBox#fmtCombo:focus, QDateTimeEdit#mtimeDate:focus {
        background: rgba(26, 32, 60, 0.88); border-color: rgba(158, 168, 255, 0.75); }
    QComboBox#fmtCombo QAbstractItemView { background: #1E2340; border: 1px solid rgba(255, 255, 255, 0.16);
                                           selection-background-color: rgba(120, 132, 240, 0.35); color: #EEF1FF; }
    QFrame#settingsCard { background: rgba(28, 34, 64, 0.58); border: 1px solid rgba(255, 255, 255, 0.16); border-radius: 16px; }
    QFrame#segBar { background: rgba(14, 18, 38, 0.62); border: 1px solid rgba(255, 255, 255, 0.12); border-radius: 11px; }
    QPushButton#segBtn { color: #B8C0E4; background: transparent; border: 1px solid transparent; }
    QPushButton#segBtn:hover { color: #E6E9FF; background: rgba(150, 162, 255, 0.10); }
    QPushButton#segBtn:checked { background: rgba(118, 134, 255, 0.30); color: #FFFFFF; border: 1px solid rgba(166, 178, 255, 0.55); }
    QPushButton#dlgCloseBtn { background: rgba(255, 255, 255, 0.07); border: 1px solid rgba(255, 255, 255, 0.14); color: #D5DAFA; }
    QFrame#divider { background: rgba(255, 255, 255, 0.12); }
    QTableWidget#fileTable { color: #E4E8FF; selection-color: #E4E8FF; }
    QTableWidget#fileTable::item { border-bottom: 1px solid rgba(255, 255, 255, 0.07); }
    QTableWidget#fileTable QHeaderView::section { border-bottom: 1px solid rgba(255, 255, 255, 0.10); color: #9CA4CA; }
    QToolButton#rowRemoveBtn:hover { background: rgba(229, 72, 77, 0.22); color: #FF8A8E; }
    QCheckBox#mtimeCheck::indicator { background: rgba(18, 23, 46, 0.8); border-color: rgba(255, 255, 255, 0.24); }
    QCheckBox#mtimeCheck::indicator:checked { border-color: #8B82FF; background: #7C6CF5; }
    QRadioButton#radio::indicator { background: rgba(18, 23, 46, 0.8); border-color: rgba(255, 255, 255, 0.24); }
    QRadioButton#radio::indicator:checked { border: 4px solid #8C90FF; background: #E9ECFF; }
    QRadioButton#radio::indicator:disabled { border-color: rgba(255, 255, 255, 0.10); background: rgba(18, 23, 46, 0.4); }
    QRadioButton#radio::indicator:checked:disabled { border: 4px solid #4A5E9E; background: #A6ADCF; }
    QToolTip { background: #232842; color: #EEF1FF; border: 1px solid rgba(255, 255, 255, 0.14); }
    """
    CURRENT_THEME = ["light"]
    THEME_SHELL = {
        "light": {"g0": "#F7FAFF", "g1": "#EDF1FF", "g2": "#E7E4FF",
                  "blobs": [((0.08, 0.12, 0.42), (120, 190, 255), 105),
                            ((0.92, 0.10, 0.46), (152, 128, 255), 94),
                            ((0.78, 0.90, 0.40), (255, 170, 224), 68),
                            ((0.18, 0.86, 0.34), (120, 224, 220), 58)],
                  "wave": (122, 137, 255), "wave_alpha": (34, 26, 18),
                  "left": (196, 188, 255), "left_alpha": 54,
                  "band": 64, "border": (255, 255, 255, 235), "top": (255, 255, 255, 235)},
        "dark": {"g0": "#0C1124", "g1": "#141A35", "g2": "#171334",
                 "blobs": [((0.06, 0.10, 0.44), (64, 96, 255), 120),
                           ((0.94, 0.08, 0.46), (150, 88, 255), 118),
                           ((0.80, 0.92, 0.46), (38, 172, 214), 86),
                           ((0.16, 0.88, 0.36), (120, 84, 236), 76)],
                 "wave": (118, 138, 255), "wave_alpha": (48, 38, 26),
                 "left": (92, 104, 255), "left_alpha": 70,
                 "band": 28, "border": (255, 255, 255, 52), "top": (255, 255, 255, 70)},
    }

    def normalize_theme(theme_key):
        return "dark" if theme_key == "dark" else "light"

    def theme_muted_color():
        return "#8E96BC" if CURRENT_THEME[0] == "dark" else "#7D84A6"

    def theme_stylesheet(theme_key):
        theme_key = normalize_theme(theme_key)
        CURRENT_THEME[0] = theme_key
        if theme_key == "dark":
            return recolor_qss(QSS, "dark") + DARK_GLASS_QSS
        return QSS

    def menu_qss():
        return recolor_qss(MENU_QSS, CURRENT_THEME[0]) if CURRENT_THEME[0] == "dark" else MENU_QSS

    def theme_widget_tree(root, target=None):
        if root is None:
            return
        target = normalize_theme(CURRENT_THEME[0] if target is None else target)
        widgets = []
        try:
            widgets.append(root)
            widgets.extend(root.findChildren(QWidget))
        except Exception:
            pass
        for w in widgets:
            try:
                qss = w.styleSheet()
                if qss:
                    nq = recolor_qss(qss, target)
                    if nq != qss:
                        w.setStyleSheet(nq)
                w.update()
            except Exception:
                pass

    def apply_theme(theme_key):
        theme_key = normalize_theme(theme_key)
        app_obj = QApplication.instance()
        if app_obj is None:
            return
        app_obj.setStyleSheet(theme_stylesheet(theme_key))
        dark = theme_key == "dark"
        for w in app_obj.allWidgets():
            try:
                qss = w.styleSheet()
                if qss:
                    nq = recolor_qss(qss, theme_key)
                    if nq != qss:
                        w.setStyleSheet(nq)
                if isinstance(w, ShellFrame):
                    w.update()
                if isinstance(w, NavButton):
                    w.setIcon(make_icon(getattr(w, "_icon_name", "shield"), "#C9CEFF" if dark else "#4B4FA8", 22))
                    w.update()
                sh = getattr(w, "_shell_shadow", None)
                if sh is not None:
                    try:
                        sh.setColor(QColor(0, 0, 0, 135) if dark else QColor(46, 50, 112, 72))
                    except Exception:
                        pass
                bmin = getattr(w, "btn_min", None)
                if isinstance(bmin, QPushButton) and bmin.objectName() == "winBtn":
                    bmin.setIcon(make_icon("minimize", "#C5CBF0" if dark else "#666C92", 14))
                bclose = getattr(w, "btn_close", None)
                if isinstance(bclose, QPushButton) and bclose.objectName() == "winCloseBtn":
                    bclose.setIcon(make_icon("close", "#C5CBF0" if dark else "#666C92", 14))
                bmax = getattr(w, "btn_max", None)
                if isinstance(bmax, QPushButton) and bmax.objectName() == "winBtn":
                    bmax.setIcon(make_icon("restore" if w.isMaximized() else "maximize", "#C5CBF0" if dark else "#666C92", 14))
                if hasattr(w, "_shell_shadow") and hasattr(w, "shell"):
                    w.shell.update()
                if hasattr(w, "_refresh_hide_table"):
                    try: w._refresh_hide_table()
                    except Exception: pass
                if hasattr(w, "_refresh_c_table"):
                    try: w._refresh_c_table()
                    except Exception: pass
                w.update()
            except Exception:
                pass

    class _ThemeShowWatcher(QObject):
        def eventFilter(self, obj, ev):
            try:
                if ev.type() == QEvent.Type.Show and isinstance(obj, QWidget) and obj.isWindow():
                    theme_widget_tree(obj)
            except Exception:
                pass
            return False

    MENU_QSS = """
    QMenu { background: #FFFFFF; border: 1px solid #E2E8F2; border-radius: 8px; padding: 6px; font-family: "Microsoft YaHei UI"; }
    QMenu::item { padding: 7px 22px 7px 12px; border-radius: 5px; color: #1F2937; font-size: 12.5px; }
    QMenu::item:selected { background: #EEF4FF; color: #2563EB; }
    QMenu::separator { height: 1px; background: #E8EDF5; margin: 5px 8px; }
    """

    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except Exception:
        pass
    app = QApplication.instance() or QApplication(sys.argv)
    fnt = QFont()
    fnt.setFamilies([FONT, "Microsoft YaHei", "Segoe UI", "Arial"])
    fnt.setPointSize(10)
    app.setFont(fnt)
    try:
        icon_file = resource_path(os.path.join("assets", "FilePack.ico"))
        if os.path.exists(icon_file):
            app.setWindowIcon(QIcon(icon_file))
    except Exception:
        pass
    app.setStyleSheet(theme_stylesheet(load_settings().get("theme", "light")))
    try:
        _theme_watcher = _ThemeShowWatcher(app)
        app.installEventFilter(_theme_watcher)
        app._theme_watcher = _theme_watcher
    except Exception:
        pass

    # ---- 首次启动：弹窗选择语言（选择后保存，之后启动不再询问） ----
    bootstrap_settings = load_settings()
    chosen_lang = os.environ.get("IV_LANG", "")
    if chosen_lang not in [k for k, _ in SUPPORTED_LANGS]:
        chosen_lang = bootstrap_settings.get("language", "")
    auto_mode = any(os.environ.get(k) for k in (
        "IV_AUTOTEST_OUT", "IV_AUTOTEST_COMPRESS_OUT", "IV_AUTOTEST_EXTRACT_SRC",
        "IV_GUI_SELFTEST", "IV_SETTINGS_SHOT"))
    if chosen_lang not in [k for k, _ in SUPPORTED_LANGS]:
        if os.environ.get("IV_SKIP_LANG_DIALOG") == "1" or auto_mode:
            chosen_lang = "zh_CN"
        else:
            ld = LanguageDialog()
            ld.exec()
            chosen_lang = ld.selected_lang
        bootstrap_settings["language"] = chosen_lang
        try:
            save_settings(bootstrap_settings)
        except Exception:
            pass
    set_language(chosen_lang)

    shot_lang = os.environ.get("IV_LANG_SHOT", "")
    if shot_lang:
        ld = LanguageDialog()
        ld.show(); app.processEvents()
        ld.grab().save(shot_lang)
        return

    win = MainWindow()
    apply_theme(load_settings().get("theme", "light"))

    demo_img = os.environ.get("IV_DEMO_IMAGE", "")
    demo_src = os.environ.get("IV_DEMO_SRC", "")
    demo_pw = os.environ.get("IV_DEMO_PW", "")
    if demo_img and os.path.exists(demo_img):
        win.set_image(demo_img)
    if demo_src and os.path.exists(demo_src):
        win.set_source(demo_src)
        win.set_c_source(demo_src)
    demo_items = os.environ.get("IV_DEMO_ITEMS", "")
    if demo_items:
        _demo_paths = [x for x in demo_items.split(os.pathsep) if x and os.path.exists(x)]
        if _demo_paths:
            win.clear_hide_items()
            win._append_hide_items(_demo_paths)
    if demo_pw:
        win.pw_edit.setText(demo_pw)
    demo_csrc = os.environ.get("IV_DEMO_C_SRC", "")
    if demo_csrc and os.path.exists(demo_csrc):
        win.set_c_source(demo_csrc)
    demo_citems = os.environ.get("IV_DEMO_C_ITEMS", "")
    if demo_citems:
        _demo_cpaths = [x for x in demo_citems.split(os.pathsep) if x and os.path.exists(x)]
        if _demo_cpaths:
            win.clear_c_source()
            win._append_c_items(_demo_cpaths)
    demo_xsrc = os.environ.get("IV_DEMO_X_SRC", "")
    if demo_xsrc and os.path.exists(demo_xsrc):
        win.set_extract_source(demo_xsrc)
    if demo_pw:
        win.x_pw_edit.setText(demo_pw)
    prog = os.environ.get("IV_DEMO_PROGRESS", "")
    if prog.isdigit():
        win.pb.setValue(int(prog)); win.lbl_pct.setText("%s%%" % prog)
        win.lbl_state.setText(T("压缩加密中 (2/4)：DM_20261221005332_002.jpg"))
    demo_split_mb = os.environ.get("IV_DEMO_SPLIT_MB", "")
    if demo_split_mb:
        try:
            win._split_bytes = int(float(demo_split_mb) * 1024 * 1024)
            win._update_vol_ui()
        except Exception:
            pass
    demo_out = os.environ.get("IV_DEMO_OUT", "")
    if demo_out:
        if win.mode == "extract":
            win._x_custom_dir = demo_out
        else:
            win._custom_out = demo_out
        win.out_edit.setText(demo_out); win.out_edit.setCursorPosition(0)
    page = os.environ.get("IV_GUI_PAGE", "")
    if page in ("hide", "compress", "extract"):
        win.switch_mode(page)
    if os.environ.get("IV_DEMO_RUNNING") == "1":
        win._cancel = threading.Event()
        win._t0 = time.time() - 3.4
        win._set_busy_ui(True)
    sz = os.environ.get("IV_GUI_SIZE", "")
    if "x" in sz:
        try:
            ww, hh = sz.lower().split("x")
            win.resize(int(ww), int(hh))
        except Exception:
            pass

    win.show()
    app.processEvents()

    switch_shot = os.environ.get("IV_THEME_SWITCH_SHOT", "")
    if switch_shot:
        target = "light" if CURRENT_THEME[0] == "dark" else "dark"
        win.settings["theme"] = target
        save_settings(dict(win.settings))
        apply_theme(target)
        for _ in range(3):
            app.processEvents()
        win.grab().save(switch_shot)
        try:
            with open(switch_shot + ".txt", "w", encoding="utf-8") as f:
                f.write("theme=%s|saved=%s" % (CURRENT_THEME[0], load_settings().get("theme")))
        except OSError:
            pass
        return

    vtest = os.environ.get("IV_PW_GUI_TEST", "")
    if vtest:
        res = {}
        _q = QMessageBox.question
        _info = QMessageBox.information
        _warn = QMessageBox.warning
        _crit = QMessageBox.critical
        try:
            import base64
            import hashlib
            os.makedirs(vtest, exist_ok=True)
            QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
            QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
            QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
            QMessageBox.critical = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)

            # 1) 全新密码库：打开即用，无需任何主密码
            fresh = os.path.join(vtest, "fresh.json")
            os.environ["IV_PASSWORD_LIB"] = fresh
            res["fresh_needs_mig"] = password_store_needs_migration()
            res["fresh_load_empty"] = load_passwords() == []
            res["fresh_add_ok"] = add_password("Test-Pass-1234") and add_password("中文密码-456")
            res["fresh_dup_false"] = add_password("Test-Pass-1234") is False
            raw = open(fresh, "rb").read()
            res["fresh_dpapi_magic"] = raw.startswith(b"IVDPAPI1:")
            res["fresh_no_plaintext"] = (b"Test-Pass-1234" not in raw and "中文密码-456".encode("utf-8") not in raw)
            pd = PasswordLibraryDialog(win); pd.show(); app.processEvents()
            pd.grab().save(os.path.join(vtest, "pw_dialog.png"))
            res["dialog_loads"] = load_passwords() == ["Test-Pass-1234", "中文密码-456"]
            pd._copy("Test-Pass-1234")
            res["copy_clipboard_ok"] = (QApplication.clipboard().text() == "Test-Pass-1234" and
                                        "30" in pd.msg.text())
            QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
            pd._delete("Test-Pass-1234")
            res["delete_no_keeps"] = "Test-Pass-1234" in load_passwords()
            QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
            pd._delete("Test-Pass-1234")
            res["delete_yes_removes"] = "Test-Pass-1234" not in load_passwords()
            pd.inp.setText("Added-Via-Dialog-789"); pd._add()
            res["dialog_add_ok"] = "Added-Via-Dialog-789" in load_passwords()
            pd.close()
            res["raw_has_no_added_plain"] = b"Added-Via-Dialog-789" not in open(fresh, "rb").read()

            # 2) 主界面一键存入 / 管理窗口直接打开
            os.environ["IV_PASSWORD_LIB"] = fresh
            win.pw_edit.setText("Main-Entry-Pass-001"); win.save_pw()
            res["main_save_ok"] = "Main-Entry-Pass-001" in load_passwords()
            def _close_lib():
                w = QApplication.activeModalWidget()
                if isinstance(w, PasswordLibraryDialog):
                    w.close()
            QTimer.singleShot(150, _close_lib)
            win.edit_lib()
            res["edit_lib_no_prompt"] = True

            # 3) 旧版明文 JSON 迁移
            legacy = os.path.join(vtest, "legacy.json")
            with open(legacy, "w", encoding="utf-8") as f:
                json.dump({"passwords": ["legacy-one", "legacy-two"]}, f)
            os.environ["IV_PASSWORD_LIB"] = legacy
            res["legacy_needs_mig"] = password_store_needs_migration()
            pd2 = PasswordLibraryDialog(win); pd2.close()
            res["legacy_migrated"] = (load_passwords() == ["legacy-one", "legacy-two"] and
                                      open(legacy, "rb").read().startswith(b"IVDPAPI1:"))
            res["legacy_needs_after"] = password_store_needs_migration()
            res["legacy_backup_exists"] = os.path.exists(legacy + ".legacy.bak")

            # 4) 2.5.1 主密码密码库一次性恢复
            from Cryptodome.Cipher import AES
            mv = os.path.join(vtest, "master_vault.json")
            master = "Master-Pass-2026"
            salt = b"0123456789abcdef"; nonce = b"0123456789ab"
            key = hashlib.pbkdf2_hmac("sha256", master.encode("utf-8"), salt, 600000, dklen=32)
            c = AES.new(key, AES.MODE_GCM, nonce=nonce); c.update(b"ImageVaultVault:v2")
            ct, tag = c.encrypt_and_digest(json.dumps({"version": 2, "passwords": ["master-one", "master-two"]},
                                                      ensure_ascii=False).encode("utf-8"))
            with open(mv, "w", encoding="utf-8") as f:
                json.dump({"format": "ImageVaultVault", "version": 2, "kdf": "pbkdf2-sha256",
                           "iterations": 600000,
                           "salt": base64.b64encode(salt).decode(), "nonce": base64.b64encode(nonce).decode(),
                           "ciphertext": base64.b64encode(ct + tag).decode()}, f)
            os.environ["IV_PASSWORD_LIB"] = mv
            res["master_needs_mig"] = password_store_needs_migration()
            res["master_detected"] = _is_master_vault_file()
            prompts = iter([("wrong", True), (master, True)])
            _gettext = QInputDialog.getText
            try:
                QInputDialog.getText = staticmethod(lambda *a, **k: next(prompts))
                pd3 = PasswordLibraryDialog(win); pd3.close()
            finally:
                QInputDialog.getText = _gettext
            res["master_recovered"] = (load_passwords() == ["master-one", "master-two"] and
                                       open(mv, "rb").read().startswith(b"IVDPAPI1:"))
            res["master_backup_exists"] = os.path.exists(mv + ".legacy.bak")
            res["master_needs_after"] = password_store_needs_migration()

            # 5) 选项 2.5.1 主密码库取消恢复 -> 备份旧文件并新建空库
            mv2 = os.path.join(vtest, "master_vault_cancel.json")
            shutil.copy2(mv + ".legacy.bak", mv2)
            os.environ["IV_PASSWORD_LIB"] = mv2
            _gettext2 = QInputDialog.getText
            try:
                QInputDialog.getText = staticmethod(lambda *a, **k: ("", False))
                pd4 = PasswordLibraryDialog(win); pd4.close()
            finally:
                QInputDialog.getText = _gettext2
            res["cancel_backs_up_old"] = os.path.exists(mv2 + ".master.bak")
            res["cancel_can_add_new"] = add_password("after-cancel-pass") and load_passwords() == ["after-cancel-pass"]
        except Exception as exc:
            res["error"] = "%s: %s" % (type(exc).__name__, exc)
        finally:
            QMessageBox.question = _q
            QMessageBox.information = _info
            QMessageBox.warning = _warn
            QMessageBox.critical = _crit
        try:
            with open(os.path.join(vtest, "gui_result.json"), "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
        return

    shot_pw = os.environ.get("IV_PW_SHOT", "")
    if shot_pw:
        pwd = PasswordLibraryDialog(win)
        pwd.show(); app.processEvents()
        pwd.grab().save(shot_pw)
        pwd.close()
        return

    shot_settings = os.environ.get("IV_SETTINGS_SHOT", "")
    if shot_settings:
        dlg = SettingsDialog(win)
        dlg.show()
        app.processEvents()
        dlg.grab().save(shot_settings)
        try:
            with open(shot_settings + ".txt", "w", encoding="utf-8") as f:
                f.write("settings_ok %dx%d" % (dlg.width(), dlg.height()))
        except OSError:
            pass
        dlg.close()
        return

    shot_queue = os.environ.get("IV_QUEUE_SHOT", "")
    if shot_queue:
        dlg = BatchQueueDialog(win)
        demo_paths = os.environ.get("IV_QUEUE_PATHS", "")
        if demo_paths:
            dlg.enqueue_paths([p for p in demo_paths.split("|") if p and os.path.exists(p)])
        dlg.show(); app.processEvents()
        dlg.grab().save(shot_queue)
        dlg.close(); return

    shot_recent = os.environ.get("IV_RECENT_SHOT", "")
    if shot_recent:
        dlg = RecentDialog(win); dlg.show(); app.processEvents()
        dlg.grab().save(shot_recent); dlg.close(); return

    shot_split = os.environ.get("IV_SPLIT_SHOT", "")
    if shot_split:
        dlg = SplitDialog(win); dlg.show(); app.processEvents()
        dlg.grab().save(shot_split); dlg.close(); return

    qauto = os.environ.get("IV_QUEUE_AUTOTEST", "")
    if qauto:
        _MB = QMessageBox
        _MB.information = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.warning = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.critical = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.question = staticmethod(lambda *a, **k: _MB.StandardButton.Yes)
        od = os.environ.get("IV_AUTO_OUT_DIR", "")
        if od:
            os.makedirs(od, exist_ok=True)
            win.settings["last_output_dir"] = od
        pw0 = os.environ.get("IV_AUTOTEST_PW", "")
        if pw0:
            win.pw_edit.setText(pw0); win.c_pw_edit.setText(pw0); win.x_pw_edit.setText(pw0)
        dlg = BatchQueueDialog(win)
        dlg.enqueue_paths([p for p in os.environ.get("IV_QUEUE_PATHS", "").split("|") if p and os.path.exists(p)])
        dlg.show()
        def _qfin(payload):
            results, cancelled = payload
            def _save():
                try:
                    with open(qauto, "w", encoding="utf-8") as f:
                        json.dump({"ok": len(results), "cancelled": bool(cancelled),
                                   "outputs": [r[1] for r in results],
                                   "statuses": [str(dlg.tbl.item(i, 3).text()) for i in range(dlg.tbl.rowCount())]},
                                  f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
                app.quit()
            QTimer.singleShot(120, _save)
        dlg.finished_sig.connect(_qfin)
        QTimer.singleShot(150, dlg._start)
        app.exec()
        return

    sauto = os.environ.get("IV_SPLIT_AUTOTEST", "")
    if sauto:
        _MB = QMessageBox
        _MB.information = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.warning = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.critical = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        od = os.environ.get("IV_AUTO_OUT_DIR", "")
        dlg = SplitDialog(win)
        dlg.src = os.environ.get("IV_SPLIT_SRC", "")
        dlg.carriers = [p for p in os.environ.get("IV_SPLIT_CARRIERS", "").split("|") if p and os.path.exists(p)]
        dlg.out_dir = od
        dlg.pw_edit.setText(os.environ.get("IV_AUTOTEST_PW", ""))
        dlg.show()
        QTimer.singleShot(150, dlg._start)
        def _swatch():
            if not dlg._running:
                try:
                    with open(sauto, "w", encoding="utf-8") as f:
                        json.dump({"msg": dlg.lbl_msg.text(), "pct": dlg.pb.value(),
                                   "outs": sorted(os.listdir(od)) if os.path.isdir(od) else []},
                                  f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
                app.quit()
        sw = QTimer(dlg); sw.timeout.connect(_swatch); sw.start(200)
        app.exec()
        return

    def _mock_msgboxes():
        _MB = QMessageBox
        _MB.information = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.warning = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.critical = staticmethod(lambda *a, **k: _MB.StandardButton.Ok)
        _MB.question = staticmethod(lambda *a, **k: _MB.StandardButton.Yes)

    def _watch_state(state_file):
        def _watch():
            if not win._busy and win._state_key in ("done", "failed", "cancelled"):
                try:
                    with open(state_file, "w", encoding="utf-8") as f:
                        f.write(win.lbl_state.text() + "|busy=%s|pct=%d|time=%s" % (win._busy, win.pb.value(), win.lbl_time.text()))
                except OSError:
                    pass
                app.quit()
        wt = QTimer(win); wt.timeout.connect(_watch); wt.start(120)
        return wt

    run_out = os.environ.get("IV_AUTOTEST_OUT", "")
    ac_out = os.environ.get("IV_AUTOTEST_COMPRESS_OUT", "")
    ax_src = os.environ.get("IV_AUTOTEST_EXTRACT_SRC", "")
    if run_out or ac_out or ax_src:
        _mock_msgboxes()
        cancel_ms = os.environ.get("IV_AUTOTEST_CANCEL_MS", "")

        def _wire_cancel():
            if cancel_ms.isdigit():
                QTimer.singleShot(int(cancel_ms), win.cancel_work)

        if run_out:
            def _auto_hide():
                win._custom_out = run_out
                win.out_edit.setText(run_out)
                win.do_hide()
            QTimer.singleShot(200, _auto_hide)
            _watch_state(run_out + ".state.txt")
        if ac_out:
            def _auto_compress():
                win.switch_mode("compress")
                src = os.environ.get("IV_AUTOTEST_COMPRESS_SRC", "") or win.c_src
                if src:
                    win.set_c_source(src)
                win._c_custom_out = ac_out
                win.out_edit.setText(ac_out)
                if os.environ.get("IV_AUTOTEST_PW"):
                    win.c_pw_edit.setText(os.environ.get("IV_AUTOTEST_PW"))
                    win.x_pw_edit.setText(os.environ.get("IV_AUTOTEST_PW"))
                split_mb = os.environ.get("IV_AUTOTEST_SPLIT_MB", "")
                if split_mb:
                    try:
                        win._split_bytes = int(float(split_mb) * 1024 * 1024)
                        win._update_vol_ui()
                    except Exception:
                        pass
                win.do_compress()
            QTimer.singleShot(200, _auto_compress)
            _watch_state(ac_out + ".state.txt")
        if ax_src:
            ax_dir = os.environ.get("IV_AUTOTEST_EXTRACT_DIR", "")
            def _auto_extract():
                win.switch_mode("extract")
                win.set_extract_source(ax_src)
                if ax_dir:
                    win._x_custom_dir = ax_dir
                    win.out_edit.setText(ax_dir)
                if os.environ.get("IV_AUTOTEST_PW"):
                    win.x_pw_edit.setText(os.environ.get("IV_AUTOTEST_PW"))
                win.do_extract()
            QTimer.singleShot(200, _auto_extract)
            _watch_state((ax_dir or ax_src) + ".state.txt")
        _wire_cancel()

    shot = os.environ.get("IV_GUI_SELFTEST")
    if shot:
        for _ in range(3):
            app.processEvents()
        win.grab().save(shot)
        try:
            with open(shot + ".txt", "w", encoding="utf-8") as f:
                f.write("gui_ok %dx%d" % (win.width(), win.height()))
        except OSError:
            pass
        return
    sys.exit(app.exec())


# --------------------------------------------------------------------------
# 自测（验证核心：7z / zip 加密隐藏 → 解密还原一致，错密码被拒，图片仍可打开）
# --------------------------------------------------------------------------
def selftest(out_file):
    import json
    from PIL import Image

    res = {}
    tmp = tempfile.mkdtemp(prefix="iv_selftest_")
    try:
        img_path = os.path.join(tmp, "cover.jpg")
        Image.new("RGB", (640, 360), (90, 140, 200)).save(img_path, "JPEG")
        src_dir = os.path.join(tmp, "资料夹")
        os.makedirs(src_dir)
        for i in range(3):
            with open(os.path.join(src_dir, "f%d.txt" % i), "w", encoding="utf-8") as f:
                f.write("hello %d " % i * 50)
        pw = "Test-Pass-1234"
        src_files = {}
        for dp, _dn, fns in os.walk(src_dir):
            for fn in fns:
                full = os.path.join(dp, fn)
                src_files[os.path.relpath(full, src_dir)] = open(full, "rb").read()

        def check_tree(extract_dir):
            got = {}
            for dp, _dn, fns in os.walk(extract_dir):
                for fn in fns:
                    full = os.path.join(dp, fn)
                    got[os.path.relpath(full, extract_dir).replace("\\", "/")] = open(full, "rb").read()
            # 归档内路径可能带顶层文件夹名，按「源文件名」比对内容
            got_by_name = {}
            for k, v in got.items():
                got_by_name[os.path.basename(k)] = v
            ok = True
            for rel, data in src_files.items():
                b = os.path.basename(rel)
                if got_by_name.get(b) != data:
                    ok = False
            return ok, len(got)

        for fmt in ("7z", "zip"):
            out = os.path.join(tmp, "out_%s.jpg" % fmt)
            r = hide_file(img_path, src_dir, out, fmt, pw, engine=ENGINE_BUILTIN)
            # 1) 用内置 7-Zip 从伪装图片还原并解压
            extract_dir = os.path.join(tmp, "ext_" + fmt)
            rr = extract_archive(out, extract_dir, pw, engine=ENGINE_BUILTIN)
            ok, _cnt = check_tree(extract_dir)
            # 2) 错误密码必须被拒绝
            wrong_ok = False
            try:
                extract_archive(out, os.path.join(tmp, "wrong_" + fmt), "wrong-password", engine=ENGINE_BUILTIN)
            except Exception:
                wrong_ok = True
            # 3) 图片仍可正常打开
            with Image.open(out) as im:
                pic_ok = im.size == (640, 360)
            # 4) 普通压缩（带密码）+ 解压还原
            plain_arc = os.path.join(tmp, "plain_%s.%s" % (fmt, fmt))
            compress_plain(src_dir, plain_arc, fmt, pw, engine=ENGINE_BUILTIN)
            plain_dir = os.path.join(tmp, "plain_ex_" + fmt)
            extract_archive(plain_arc, plain_dir, pw, engine=ENGINE_BUILTIN)
            plain_ok, _pc = check_tree(plain_dir)
            # 5) 普通压缩（无密码）
            plain2 = os.path.join(tmp, "plain_nopw_%s.%s" % (fmt, fmt))
            compress_plain(src_dir, plain2, fmt, "", engine=ENGINE_BUILTIN)
            plain2_dir = os.path.join(tmp, "plain2_ex_" + fmt)
            extract_archive(plain2, plain2_dir, "", engine=ENGINE_BUILTIN)
            plain2_ok, _p2c = check_tree(plain2_dir)
            # 5b) 固定修改时间：归档内文件解压后统一为默认 2099-01-01，且源文件时间戳不被改动
            src_mtimes = {full: os.stat(full).st_mtime_ns for full, _ in collect_files(src_dir)}
            plain_mt = os.path.join(tmp, "plain_mtime_%s.%s" % (fmt, fmt))
            compress_plain(src_dir, plain_mt, fmt, pw, engine=ENGINE_BUILTIN,
                           fixed_mtime=DEFAULT_FIXED_MTIME_DATE)
            plain_mt_dir = os.path.join(tmp, "plain_mtime_ex_" + fmt)
            extract_archive(plain_mt, plain_mt_dir, pw, engine=ENGINE_BUILTIN)
            mt_ok, _mc = check_tree(plain_mt_dir)
            for dp, _dn, fns in os.walk(plain_mt_dir):
                for fn in fns:
                    full = os.path.join(dp, fn)
                    if datetime.datetime.fromtimestamp(os.path.getmtime(full)).date() != datetime.date(2099, 1, 1):
                        mt_ok = False
            for full, ns in src_mtimes.items():
                if os.stat(full).st_mtime_ns != ns:
                    mt_ok = False
            # 6) 内置兼容引擎兜底（py7zr / pyzipper）
            compat_dir = os.path.join(tmp, "compat_" + fmt)
            extract_archive(out, compat_dir, pw, engine=ENGINE_INTERNAL)
            compat_ok, _cc = check_tree(compat_dir)
            # 7) 7z 文件名隐藏校验
            hidden_ok = True
            if fmt == "7z":
                hidden_ok = _header_names_hidden(plain_arc, collect_files(src_dir))
            res[fmt] = {
                "count": r["count"],
                "files": len(src_files),
                "content_match": bool(ok and plain_ok and plain2_ok and compat_ok),
                "fixed_mtime": bool(mt_ok),
                "wrong_pw_rejected": wrong_ok,
                "picture_ok": pic_ok,
                "header_hidden": bool(hidden_ok),
                "extract_count": rr.get("count", 0),
            }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    return res



# ---- 内置翻译表（简体中文为原文；繁體中文由 OpenCC 生成，英文人工校对） ----
_TRANSLATIONS["en"] = {
    '压缩加密中': 'Encrypting',
    '压缩中': 'Compressing',
    '快速加密中': 'Fast encrypting',
    '快速压缩中': 'Fast compressing',
    '正在解压': 'Extracting',
    '正在解压…': 'Extracting…',
    '正在解压：%s': 'Extracting: %s',
    '正在从文件里取出隐藏的压缩包…': 'Extracting hidden archive from file…',
    '正在写入输出图片…': 'Writing output image…',
    '解压完成': 'Extraction complete',
    '已处理 1/1：%s': 'Processed 1/1: %s',
    '所选内容里没有文件': 'No files in the selected content.',
    '密码错误，或压缩包已损坏': 'Wrong password, or the archive is corrupted.',
    '密码错误，或压缩包已损坏（%s）': 'Wrong password, or the archive is corrupted (%s)',
    '该压缩包已加密，请输入密码': 'This archive is encrypted. Please enter the password.',
    '找不到要解压的文件': 'File to extract not found.',
    '没有在文件里找到可识别的压缩包（支持 7z / zip，或本软件生成的伪装图片）': 'No recognizable archive found in this file (supports 7z / zip or disguised images created by this app).',
    '输出文件不能覆盖原图，请换一个输出路径': 'Output cannot overwrite the cover image. Choose another output path.',
    '内置兼容引擎只支持 7z / zip；请在设置里改用内置 7-Zip（或安装 Bandizip / 7-Zip）': 'The compatibility engine only supports 7z / zip. Switch to Built-in 7-Zip in Settings (or install Bandizip / 7-Zip).',
    '解压失败（返回码 %s）%s': 'Extraction failed (exit code %s)%s',
    '解压失败：%s': 'Extraction failed: %s',
    '所选程序不可用：%s': 'Selected program unavailable: %s',
    '使用 Python 库 py7zr / pyzipper 兜底，不依赖外部程序；速度较慢，仅支持 7z / zip': 'Python fallback using py7zr / pyzipper; no external program needed. Slower; supports 7z / zip only.',
    '图片伪装加密工具': 'Image Disguise Encryption',
    '图片伪装加密工具 · ImageVault\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护。': 'Image Disguise Encryption · ImageVault\n\nCompress and encrypt files, then append them to the end of an image — the image still opens normally. Also supports plain 7z / zip compression and extraction.\nChoose compression / extraction programs in ⚙ Settings (top right); defaults to Built-in 7-Zip.\nThe password library is stored in the current Windows user data folder and protected by Windows.',
    '加密藏图 · 7z 压缩 · 解压还原，全部本地完成': 'Hide in images · 7z compression · Extraction — all completed locally',
    '设置（压缩 / 解压程序）· 密码库': 'Settings (compress / extract engines) · Password library',
    '图片加密': 'Image Encrypt',
    '压缩': 'Compress',
    '解压': 'Extract',
    '载体图片': 'Cover Image',
    '隐藏内容': 'Content to Hide',
    '选择文件': 'Choose File',
    '选择文件夹': 'Choose Folder',
    '尚未选择文件': 'No file selected yet',
    '密码': 'Password',
    '输入密码': 'Enter password',
    '随机生成': 'Generate',
    '密码库': 'Password Library',
    '选项': 'Options',
    '7z · 推荐（隐藏文件名）': '7z · Recommended (hide filenames)',
    '更高的安全性，隐藏文件名称': 'Stronger security; filenames are hidden',
    'zip · 通用': 'zip · Universal',
    '更好的兼容性，文件名可见': 'Better compatibility; filenames visible',
    '要压缩的内容': 'Content to Compress',
    '压缩选项': 'Compression Options',
    '7z · 推荐（可隐藏文件名）': '7z · Recommended (hide filenames)',
    '压缩率高，支持加密并隐藏文件名称': 'High ratio; supports encryption and hidden filenames',
    '兼容性最好，Windows 自带解压即可打开': 'Best compatibility; opens with Windows built-in unzip',
    '密码（可选）': 'Password (optional)',
    '设置密码（可留空，留空则不加密）': 'Set password (leave empty for no encryption)',
    '选择压缩包或伪装图片': 'Select Archive or Disguised Image',
    '拖拽压缩包 / 伪装图片到此处': 'Drag archive / disguised image here',
    '或': 'or',
    '点击选择': 'Click to choose',
    '拖拽图片到此处': 'Drag an image here',
    '图片预览\n未选择图片': 'Image preview\nNo image selected',
    '图片预览\n无法加载图片': 'Image preview\nUnable to load image',
    '尚未选择文件（支持 7z / zip 等，自动识别伪装图片）': 'No file selected (7z / zip supported; auto-detects disguised images)',
    '输入密码（无密码可留空）': 'Enter password (leave empty if none)',
    '就绪': 'Ready',
    '用时 –': 'Time –',
    '输出路径:': 'Output:',
    '解压到:': 'Extract to:',
    '选择载体图片和隐藏内容后自动生成': 'Generated automatically after choosing a cover image and content',
    '选择要压缩的内容后自动生成': 'Generated automatically after choosing content to compress',
    '选择压缩包或伪装图片后自动生成': 'Generated automatically after choosing an archive or disguised image',
    '开始加密': 'Encrypt',
    '开始压缩': 'Compress',
    '开始解压': 'Extract',
    '选择位置…': 'Choose Location…',
    '选择文件夹…': 'Choose Folder…',
    '选择输出保存到哪个文件夹、叫什么名字': 'Choose the output folder and file name',
    '设置已保存': 'Settings saved',
    '压缩程序：%s · 可在右上角 ⚙ 设置更改（zip 加密固定使用内置 AES）': 'Compressor: %s · change in ⚙ Settings (zip always uses built-in AES)',
    '压缩程序：%s · 可在右上角 ⚙ 设置更改（zip 固定使用内置 AES）': 'Compressor: %s · change in ⚙ Settings (zip always uses built-in AES)',
    '解压程序：%s · 可在右上角 ⚙ 设置更改': 'Extractor: %s · change in ⚙ Settings',
    '%s（所选「%s」不可用，已自动改用「%s」）': '%s (selected "%s" unavailable; using "%s" instead)',
    '设置（压缩 / 解压程序）…': 'Settings (Compression / Extraction)…',
    '密码库管理…': 'Password Library…',
    '关于': 'About',
    '语言设置已保存，重启软件后生效。': 'Language saved. Restart the app to apply.',
    '（密码库为空）': '(Password library is empty)',
    '＋ 把当前密码存入密码库': '＋ Save current password to library',
    '已存入密码库': 'Saved to password library',
    '该密码已在密码库中': 'Password is already in the library',
    '提示': 'Notice',
    '文件已存在': 'File Exists',
    '密码太短': 'Password Too Short',
    '输出位置已有一个同名文件：\n%s\n\n是否覆盖它？': 'A file with the same name already exists:\n%s\n\nOverwrite it?',
    '密码少于 8 位，安全性很弱。\n仍要继续吗？': 'Password is shorter than 8 characters and weak.\nContinue anyway?',
    '完成 ✓': 'Done ✓',
    '完成': 'Done',
    '失败': 'Failed',
    '已取消': 'Cancelled',
    '正在取消…': 'Cancelling…',
    '用时 0.0 秒': 'Time 0.0 s',
    '用时 %.1f 秒': 'Time %.1f s',
    '准备中…': 'Preparing…',
    '点击立即取消（也可按 Esc）': 'Click to cancel now (or press Esc)',
    '完成！%d 个文件已加密藏进图片\n\n用时：%.1f 秒\n输出：%s（%.1f KB）\n\n': 'Done! %d file(s) encrypted and hidden in the image\n\nTime: %.1f s\nOutput: %s (%.1f KB)\n\n',
    '还原方法：在「解压」页选择这张图片并输入密码；或改后缀 .%s 后交给 Bandizip / 7-Zip / WinRAR 解压': 'To restore: choose this image in the Extract tab and enter the password; or change the extension to .%s and open it with Bandizip / 7-Zip / WinRAR.',
    '压缩完成！共 %d 个文件\n\n用时：%.1f 秒\n输出：%s（%s）\n加密：%s\n\n': 'Compressed %d file(s)\n\nTime: %.1f s\nOutput: %s (%s)\nEncrypted: %s\n\n',
    '可在「解压」页选择该压缩包直接解压': 'Select this archive in the Extract tab to extract it.',
    '已加密': 'Yes',
    '未加密': 'No',
    '解压完成！共 %d 个文件\n\n用时：%.1f 秒\n解压到：%s\n来源：%s': 'Extracted %d file(s)\n\nTime: %.1f s\nExtracted to: %s\nSource: %s',
    '伪装图片（已从图片中还原）': 'Disguised image (restored from image)',
    '压缩包': 'archive',
    '压缩加密中 (2/4)：DM_20261221005332_002.jpg': 'Encrypting (2/4): DM_20261221005332_002.jpg',
    '请先选择载体图片': 'Please choose a cover image first.',
    '请选择要隐藏的文件或文件夹': 'Please choose a file or folder to hide.',
    '请先选择要隐藏的文件或文件夹': 'Please choose a file or folder to hide first.',
    '请先选好图片和要隐藏的内容': 'Please choose both an image and the content to hide.',
    '输出不能覆盖原载体图片，请换个文件名或位置': 'Output cannot overwrite the cover image. Choose another name or location.',
    '输出位置所在的文件夹不存在，请重新选择输出位置': 'The output folder does not exist. Please choose another output location.',
    '请输入密码（或点「密码库」选一个）': 'Please enter a password (or choose one from Password Library).',
    '请选择要压缩的文件或文件夹': 'Please choose a file or folder to compress.',
    '请先选择要压缩的文件或文件夹': 'Please choose a file or folder to compress first.',
    '请先选择要压缩的内容': 'Please choose content to compress first.',
    '输出不能覆盖要压缩的源文件，请换个文件名或位置': 'Output cannot overwrite the source file. Choose another name or location.',
    '输出位置不能放在要压缩的文件夹里面，请换到外面': 'Output cannot be inside the folder being compressed. Choose a location outside it.',
    '请先选择解压到的文件夹': 'Please choose where to extract first.',
    '解压位置是一个已存在的文件，请选择一个文件夹': 'The extraction path is an existing file. Please choose a folder.',
    '这个文件里没有识别到压缩包（支持 7z / zip，或本软件生成的伪装图片）': 'No recognizable archive found in this file (supports 7z / zip or disguised images created by this app).',
    '文件夹已有内容': 'Folder Not Empty',
    '目标文件夹里已有文件：\n%s\n\n继续解压会用同名文件覆盖它们，是否继续？': 'The destination folder already contains files:\n%s\n\nContinuing will overwrite files with the same name. Continue?',
    '请先选择要解压的压缩包或伪装图片': 'Please choose an archive or disguised image to extract first.',
    '更改解压位置…': 'Change Extraction Location…',
    '恢复默认解压文件夹': 'Reset Default Extraction Folder',
    '更改保存位置…': 'Change Save Location…',
    '恢复默认命名': 'Reset Default Name',
    '%d 个文件  ·  %s': '%d files  ·  %s',
    '伪装图片 · 内含 %s · %s': 'Disguised image · contains %s · %s',
    '%s 压缩包 · %s': '%s archive · %s',
    '未识别到压缩包（支持 7z / zip 等）': 'No archive detected (supports 7z / zip, etc.)',
    '选择载体图片': 'Choose Cover Image',
    '图片文件 (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff);;所有文件 (*.*)': 'Image Files (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff);;All Files (*.*)',
    '图片文件 (*%s);;所有文件 (*.*)': 'Image Files (*%s);;All Files (*.*)',
    '选择要隐藏的文件': 'Choose File to Hide',
    '选择要隐藏的文件夹': 'Choose Folder to Hide',
    '选择输出位置': 'Choose Output Location',
    '选择要压缩的文件': 'Choose File to Compress',
    '选择要压缩的文件夹': 'Choose Folder to Compress',
    '7z 压缩包 (*.7z);;所有文件 (*.*)': '7z Archive (*.7z);;All Files (*.*)',
    'zip 压缩包 (*.zip);;所有文件 (*.*)': 'zip Archive (*.zip);;All Files (*.*)',
    '选择压缩包保存位置': 'Choose Archive Save Location',
    '选择要解压的文件': 'Choose File to Extract',
    '压缩包或图片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有文件 (*.*)': 'Archives or Images (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;All Files (*.*)',
    '选择解压到的文件夹': 'Choose Extraction Folder',
    '设置': 'Settings',
    '选择压缩、解压时调用的程序。默认使用随软件内置的 7-Zip，无需安装任何解压软件。': 'Choose the programs used for compression and extraction. Defaults to the bundled 7-Zip — no extra software needed.',
    '界面语言': 'Language',
    '（切换后重启软件生效）': '(Restart to apply)',
    '压缩程序': 'Compressor',
    '用于 7z 压缩（图片加密、普通压缩）。zip 加密固定使用内置 AES-256 引擎，不受此项影响。': 'Used for 7z compression (image encryption and plain compression). zip encryption always uses the built-in AES-256 engine.',
    '解压程序': 'Extractor',
    '用于解压 7z / zip 等压缩包，以及还原伪装在图片里的内容。内置兼容引擎仅支持 7z / zip。': 'Used to extract 7z / zip archives and restore content hidden in disguised images. The compatibility engine supports 7z / zip only.',
    '提示：如果所选的程序之后不可用（例如被卸载），软件会自动改用内置 7-Zip。': 'Tip: if the selected program later becomes unavailable (e.g. uninstalled), the app falls back to Built-in 7-Zip automatically.',
    '取消': 'Cancel',
    '保存设置': 'Save Settings',
    '随软件自带，无需安装 · 支持 7z 多线程压缩与解压（官方 7-Zip 26.06 引擎）': 'Bundled, no installation needed · multi-threaded 7z compression and extraction (official 7-Zip 26.06 engine)',
    '未找到内置引擎文件 7za.exe，暂不可用': 'Bundled engine 7za.exe not found; unavailable',
    '已检测到：%s': 'Detected: %s',
    '未检测到（需要本机安装 Bandizip）': 'Not detected (requires Bandizip installed)',
    '未检测到（需要本机安装 7-Zip）': 'Not detected (requires 7-Zip installed)',
    '（推荐 · 默认）': ' (Recommended · Default)',
    '内置 7-Zip': 'Built-in 7-Zip',
    'Bandizip': 'Bandizip',
    '系统 7-Zip': 'System 7-Zip',
    '内置兼容引擎': 'Built-in Compatibility Engine',
    '密码库管理': 'Password Library',
    '密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护；旧版密码库需经确认后迁移。': "The password library is stored in the current Windows user data folder and protected by Windows. Legacy libraries require confirmation before migration.",
    '输入要添加的密码': 'Enter a password to add',
    '添加': 'Add',
    '已复制到剪贴板': 'Copied to clipboard',
    '已添加到密码库': 'Added to password library',
    '已从密码库删除': 'Removed from password library',
    '复制': 'Copy',
    '删除': 'Delete',
}

_TRANSLATIONS["zh_TW"] = {
    '压缩加密中': '壓縮加密中',
    '压缩中': '壓縮中',
    '快速加密中': '快速加密中',
    '快速压缩中': '快速壓縮中',
    '正在解压': '正在解壓',
    '正在解压…': '正在解壓…',
    '正在解压：%s': '正在解壓：%s',
    '正在从文件里取出隐藏的压缩包…': '正在從檔案裡取出隱藏的壓縮包…',
    '正在写入输出图片…': '正在寫入輸出圖片…',
    '解压完成': '解壓完成',
    '已处理 1/1：%s': '已處理 1/1：%s',
    '所选内容里没有文件': '所選內容裡沒有檔案',
    '密码错误，或压缩包已损坏': '密碼錯誤，或壓縮包已損壞',
    '密码错误，或压缩包已损坏（%s）': '密碼錯誤，或壓縮包已損壞（%s）',
    '该压缩包已加密，请输入密码': '該壓縮包已加密，請輸入密碼',
    '找不到要解压的文件': '找不到要解壓的檔案',
    '没有在文件里找到可识别的压缩包（支持 7z / zip，或本软件生成的伪装图片）': '沒有在檔案裡找到可識別的壓縮包（支援 7z / zip，或本軟體生成的偽裝圖片）',
    '输出文件不能覆盖原图，请换一个输出路径': '輸出檔案不能覆蓋原圖，請換一個輸出路徑',
    '内置兼容引擎只支持 7z / zip；请在设置里改用内置 7-Zip（或安装 Bandizip / 7-Zip）': '內建相容引擎只支援 7z / zip；請在設定裡改用內建 7-Zip（或安裝 Bandizip / 7-Zip）',
    '解压失败（返回码 %s）%s': '解壓失敗（返回碼 %s）%s',
    '解压失败：%s': '解壓失敗：%s',
    '所选程序不可用：%s': '所選程式不可用：%s',
    '使用 Python 库 py7zr / pyzipper 兜底，不依赖外部程序；速度较慢，仅支持 7z / zip': '使用 Python 庫 py7zr / pyzipper 兜底，不依賴外部程式；速度較慢，僅支援 7z / zip',
    '图片伪装加密工具': '圖片偽裝加密工具',
    '图片伪装加密工具 · ImageVault\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护。': '圖片偽裝加密工具 · ImageVault\n\n把檔案壓縮加密後追加到圖片末尾，圖片仍可正常開啟；也支援普通 7z / zip 壓縮和解壓還原。\n壓縮 / 解壓程式可在右上角 ⚙ 設定中選擇，預設使用內建 7-Zip。\n密碼庫儲存在目前 Windows 使用者的資料目錄，並由 Windows 系統保護。',
    '加密藏图 · 7z 压缩 · 解压还原，全部本地完成': '加密藏圖 · 7z 壓縮 · 解壓還原，全部本地完成',
    '设置（压缩 / 解压程序）· 密码库': '設定（壓縮 / 解壓程式）· 密碼庫',
    '图片加密': '圖片加密',
    '压缩': '壓縮',
    '解压': '解壓',
    '载体图片': '載體圖片',
    '隐藏内容': '隱藏內容',
    '选择文件': '選擇檔案',
    '选择文件夹': '選擇資料夾',
    '尚未选择文件': '尚未選擇檔案',
    '密码': '密碼',
    '输入密码': '輸入密碼',
    '随机生成': '隨機生成',
    '密码库': '密碼庫',
    '选项': '選項',
    '7z · 推荐（隐藏文件名）': '7z · 推薦（隱藏檔名）',
    '更高的安全性，隐藏文件名称': '更高的安全性，隱藏檔名稱',
    'zip · 通用': 'zip · 通用',
    '更好的兼容性，文件名可见': '更好的相容性，檔名可見',
    '要压缩的内容': '要壓縮的內容',
    '压缩选项': '壓縮選項',
    '7z · 推荐（可隐藏文件名）': '7z · 推薦（可隱藏檔名）',
    '压缩率高，支持加密并隐藏文件名称': '壓縮率高，支援加密並隱藏檔名稱',
    '兼容性最好，Windows 自带解压即可打开': '相容性最好，Windows 自帶解壓即可開啟',
    '密码（可选）': '密碼（可選）',
    '设置密码（可留空，留空则不加密）': '設定密碼（可留空，留空則不加密）',
    '选择压缩包或伪装图片': '選擇壓縮包或偽裝圖片',
    '拖拽压缩包 / 伪装图片到此处': '拖拽壓縮包 / 偽裝圖片到此處',
    '或': '或',
    '点击选择': '點選選擇',
    '拖拽图片到此处': '拖拽圖片到此處',
    '图片预览\n未选择图片': '圖片預覽\n未選擇圖片',
    '图片预览\n无法加载图片': '圖片預覽\n無法載入圖片',
    '尚未选择文件（支持 7z / zip 等，自动识别伪装图片）': '尚未選擇檔案（支援 7z / zip 等，自動識別偽裝圖片）',
    '输入密码（无密码可留空）': '輸入密碼（無密碼可留空）',
    '就绪': '就緒',
    '用时 –': '用時 –',
    '输出路径:': '輸出路徑:',
    '解压到:': '解壓到:',
    '选择载体图片和隐藏内容后自动生成': '選擇載體圖片和隱藏內容後自動生成',
    '选择要压缩的内容后自动生成': '選擇要壓縮的內容後自動生成',
    '选择压缩包或伪装图片后自动生成': '選擇壓縮包或偽裝圖片後自動生成',
    '开始加密': '開始加密',
    '开始压缩': '開始壓縮',
    '开始解压': '開始解壓',
    '选择位置…': '選擇位置…',
    '选择文件夹…': '選擇資料夾…',
    '选择输出保存到哪个文件夹、叫什么名字': '選擇輸出儲存到哪個資料夾、叫什麼名字',
    '设置已保存': '設定已儲存',
    '压缩程序：%s · 可在右上角 ⚙ 设置更改（zip 加密固定使用内置 AES）': '壓縮程式：%s · 可在右上角 ⚙ 設定更改（zip 加密固定使用內建 AES）',
    '压缩程序：%s · 可在右上角 ⚙ 设置更改（zip 固定使用内置 AES）': '壓縮程式：%s · 可在右上角 ⚙ 設定更改（zip 固定使用內建 AES）',
    '解压程序：%s · 可在右上角 ⚙ 设置更改': '解壓程式：%s · 可在右上角 ⚙ 設定更改',
    '%s（所选「%s」不可用，已自动改用「%s」）': '%s（所選「%s」不可用，已自動改用「%s」）',
    '设置（压缩 / 解压程序）…': '設定（壓縮 / 解壓程式）…',
    '密码库管理…': '密碼庫管理…',
    '关于': '關於',
    '语言设置已保存，重启软件后生效。': '語言設定已儲存，重啟軟體後生效。',
    '（密码库为空）': '（密碼庫為空）',
    '＋ 把当前密码存入密码库': '＋ 把當前密碼存入密碼庫',
    '已存入密码库': '已存入密碼庫',
    '该密码已在密码库中': '該密碼已在密碼庫中',
    '提示': '提示',
    '文件已存在': '檔案已存在',
    '密码太短': '密碼太短',
    '输出位置已有一个同名文件：\n%s\n\n是否覆盖它？': '輸出位置已有一個同名檔案：\n%s\n\n是否覆蓋它？',
    '密码少于 8 位，安全性很弱。\n仍要继续吗？': '密碼少於 8 位，安全性很弱。\n仍要繼續嗎？',
    '完成 ✓': '完成 ✓',
    '完成': '完成',
    '失败': '失敗',
    '已取消': '已取消',
    '正在取消…': '正在取消…',
    '用时 0.0 秒': '用時 0.0 秒',
    '用时 %.1f 秒': '用時 %.1f 秒',
    '准备中…': '準備中…',
    '点击立即取消（也可按 Esc）': '點選立即取消（也可按 Esc）',
    '完成！%d 个文件已加密藏进图片\n\n用时：%.1f 秒\n输出：%s（%.1f KB）\n\n': '完成！%d 個檔案已加密藏進圖片\n\n用時：%.1f 秒\n輸出：%s（%.1f KB）\n\n',
    '还原方法：在「解压」页选择这张图片并输入密码；或改后缀 .%s 后交给 Bandizip / 7-Zip / WinRAR 解压': '還原方法：在「解壓」頁選擇這張圖片並輸入密碼；或改字尾 .%s 後交給 Bandizip / 7-Zip / WinRAR 解壓',
    '压缩完成！共 %d 个文件\n\n用时：%.1f 秒\n输出：%s（%s）\n加密：%s\n\n': '壓縮完成！共 %d 個檔案\n\n用時：%.1f 秒\n輸出：%s（%s）\n加密：%s\n\n',
    '可在「解压」页选择该压缩包直接解压': '可在「解壓」頁選擇該壓縮包直接解壓',
    '已加密': '已加密',
    '未加密': '未加密',
    '解压完成！共 %d 个文件\n\n用时：%.1f 秒\n解压到：%s\n来源：%s': '解壓完成！共 %d 個檔案\n\n用時：%.1f 秒\n解壓到：%s\n來源：%s',
    '伪装图片（已从图片中还原）': '偽裝圖片（已從圖片中還原）',
    '压缩包': '壓縮包',
    '压缩加密中 (2/4)：DM_20261221005332_002.jpg': '壓縮加密中 (2/4)：DM_20261221005332_002.jpg',
    '请先选择载体图片': '請先選擇載體圖片',
    '请选择要隐藏的文件或文件夹': '請選擇要隱藏的檔案或資料夾',
    '请先选择要隐藏的文件或文件夹': '請先選擇要隱藏的檔案或資料夾',
    '请先选好图片和要隐藏的内容': '請先選好圖片和要隱藏的內容',
    '输出不能覆盖原载体图片，请换个文件名或位置': '輸出不能覆蓋原載體圖片，請換個檔名或位置',
    '输出位置所在的文件夹不存在，请重新选择输出位置': '輸出位置所在的資料夾不存在，請重新選擇輸出位置',
    '请输入密码（或点「密码库」选一个）': '請輸入密碼（或點「密碼庫」選一個）',
    '请选择要压缩的文件或文件夹': '請選擇要壓縮的檔案或資料夾',
    '请先选择要压缩的文件或文件夹': '請先選擇要壓縮的檔案或資料夾',
    '请先选择要压缩的内容': '請先選擇要壓縮的內容',
    '输出不能覆盖要压缩的源文件，请换个文件名或位置': '輸出不能覆蓋要壓縮的原始檔，請換個檔名或位置',
    '输出位置不能放在要压缩的文件夹里面，请换到外面': '輸出位置不能放在要壓縮的資料夾裡面，請換到外面',
    '请先选择解压到的文件夹': '請先選擇解壓到的資料夾',
    '解压位置是一个已存在的文件，请选择一个文件夹': '解壓位置是一個已存在的檔案，請選擇一個資料夾',
    '这个文件里没有识别到压缩包（支持 7z / zip，或本软件生成的伪装图片）': '這個檔案裡沒有識別到壓縮包（支援 7z / zip，或本軟體生成的偽裝圖片）',
    '文件夹已有内容': '資料夾已有內容',
    '目标文件夹里已有文件：\n%s\n\n继续解压会用同名文件覆盖它们，是否继续？': '目標資料夾裡已有檔案：\n%s\n\n繼續解壓會用同名檔案覆蓋它們，是否繼續？',
    '请先选择要解压的压缩包或伪装图片': '請先選擇要解壓的壓縮包或偽裝圖片',
    '更改解压位置…': '更改解壓位置…',
    '恢复默认解压文件夹': '恢復預設解壓資料夾',
    '更改保存位置…': '更改儲存位置…',
    '恢复默认命名': '恢復預設命名',
    '%d 个文件  ·  %s': '%d 個檔案  ·  %s',
    '伪装图片 · 内含 %s · %s': '偽裝圖片 · 內含 %s · %s',
    '%s 压缩包 · %s': '%s 壓縮包 · %s',
    '未识别到压缩包（支持 7z / zip 等）': '未識別到壓縮包（支援 7z / zip 等）',
    '选择载体图片': '選擇載體圖片',
    '图片文件 (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff);;所有文件 (*.*)': '圖片檔案 (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff);;所有檔案 (*.*)',
    '图片文件 (*%s);;所有文件 (*.*)': '圖片檔案 (*%s);;所有檔案 (*.*)',
    '选择要隐藏的文件': '選擇要隱藏的檔案',
    '选择要隐藏的文件夹': '選擇要隱藏的資料夾',
    '选择输出位置': '選擇輸出位置',
    '选择要压缩的文件': '選擇要壓縮的檔案',
    '选择要压缩的文件夹': '選擇要壓縮的資料夾',
    '7z 压缩包 (*.7z);;所有文件 (*.*)': '7z 壓縮包 (*.7z);;所有檔案 (*.*)',
    'zip 压缩包 (*.zip);;所有文件 (*.*)': 'zip 壓縮包 (*.zip);;所有檔案 (*.*)',
    '选择压缩包保存位置': '選擇壓縮包儲存位置',
    '选择要解压的文件': '選擇要解壓的檔案',
    '压缩包或图片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有文件 (*.*)': '壓縮包或圖片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有檔案 (*.*)',
    '选择解压到的文件夹': '選擇解壓到的資料夾',
    '设置': '設定',
    '选择压缩、解压时调用的程序。默认使用随软件内置的 7-Zip，无需安装任何解压软件。': '選擇壓縮、解壓時呼叫的程式。預設使用隨軟體內建的 7-Zip，無需安裝任何解壓軟體。',
    '界面语言': '介面語言',
    '（切换后重启软件生效）': '（切換後重啟軟體生效）',
    '压缩程序': '壓縮程式',
    '用于 7z 压缩（图片加密、普通压缩）。zip 加密固定使用内置 AES-256 引擎，不受此项影响。': '用於 7z 壓縮（圖片加密、普通壓縮）。zip 加密固定使用內建 AES-256 引擎，不受此項影響。',
    '解压程序': '解壓程式',
    '用于解压 7z / zip 等压缩包，以及还原伪装在图片里的内容。内置兼容引擎仅支持 7z / zip。': '用於解壓 7z / zip 等壓縮包，以及還原偽裝在圖片裡的內容。內建相容引擎僅支援 7z / zip。',
    '提示：如果所选的程序之后不可用（例如被卸载），软件会自动改用内置 7-Zip。': '提示：如果所選的程式之後不可用（例如被解除安裝），軟體會自動改用內建 7-Zip。',
    '取消': '取消',
    '保存设置': '儲存設定',
    '随软件自带，无需安装 · 支持 7z 多线程压缩与解压（官方 7-Zip 26.06 引擎）': '隨軟體自帶，無需安裝 · 支援 7z 多執行緒壓縮與解壓（官方 7-Zip 26.06 引擎）',
    '未找到内置引擎文件 7za.exe，暂不可用': '未找到內建引擎檔案 7za.exe，暫不可用',
    '已检测到：%s': '已檢測到：%s',
    '未检测到（需要本机安装 Bandizip）': '未檢測到（需要本機安裝 Bandizip）',
    '未检测到（需要本机安装 7-Zip）': '未檢測到（需要本機安裝 7-Zip）',
    '（推荐 · 默认）': '（推薦 · 預設）',
    '内置 7-Zip': '內建 7-Zip',
    'Bandizip': 'Bandizip',
    '系统 7-Zip': '系統 7-Zip',
    '内置兼容引擎': '內建相容引擎',
    '密码库管理': '密碼庫管理',
    '密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护；旧版密码库需经确认后迁移。': '密碼庫儲存在目前 Windows 使用者的資料目錄，並由 Windows 系統保護；舊版密碼庫需經確認後遷移。',
    '输入要添加的密码': '輸入要新增的密碼',
    '添加': '新增',
    '已复制到剪贴板': '已複製到剪貼簿',
    '已添加到密码库': '已新增到密碼庫',
    '已从密码库删除': '已從密碼庫刪除',
    '复制': '複製',
    '删除': '刪除',
}

_TRANSLATIONS["en"].update({
    '统一修改文件时间为': 'Set file modified time to',
    '压缩包内文件；解压后显示该日期': 'Files inside archive; extracted files show this date',
    '勾选后，压缩包内所有文件统一使用指定日期；取消勾选则保留原文件修改时间。': 'When checked, all files inside the archive use the specified date. Uncheck to keep original file modification times.',
    '默认 2099-01-01，可自行修改固定日期（支持 1980-01-01 至 2107-12-31）。': 'Default: 2099-01-01. You can change the fixed date (supported range: 1980-01-01 to 2107-12-31).',
})
_TRANSLATIONS["zh_TW"].update({
    '统一修改文件时间为': '統一修改檔案時間為',
    '压缩包内文件；解压后显示该日期': '壓縮包內檔案；解壓後顯示該日期',
    '勾选后，压缩包内所有文件统一使用指定日期；取消勾选则保留原文件修改时间。': '勾選後，壓縮包內所有檔案統一使用指定日期；取消勾選則保留原檔案修改時間。',
    '默认 2099-01-01，可自行修改固定日期（支持 1980-01-01 至 2107-12-31）。': '預設 2099-01-01，可自行修改固定日期（支援 1980-01-01 至 2107-12-31）。',
})

_TRANSLATIONS["en"].update({
    "批量队列": "Batch Queue",
    "批量任务队列": "Batch Task Queue",
    "最近任务记录…": "Recent Tasks…",
    "最近任务记录": "Recent Tasks",
    "分片藏入多张图…": "Split into Multiple Covers…",
    "分片藏入多张图": "Split into Multiple Covers",
    "打开文件夹": "Open Folder",
    "查看隐藏内容": "View Hidden Content",
    "移除隐藏内容": "Remove Hidden Content",
    "一图多包：追加到已有伪装文件": "Multi-pack: append to existing disguised file",
    "未勾选时生成新的伪装文件": "Unchecked: create a new disguised file",
    "勾选后，把新内容追加到已含隐藏包的载体文件里，原隐藏包保留不变": "When checked, new content is appended to a carrier that already contains hidden packs; existing packs are kept unchanged.",
    "载体文件（图片 / PDF / 视频 / 音频）": "Carrier File (Image / PDF / Video / Audio)",
    "拖拽载体文件到此处（图片 / PDF / 视频 / 音频）": "Drag carrier file here (Image / PDF / Video / Audio)",
    "选择载体文件（图片 / PDF / 视频 / 音频）": "Choose Carrier File (Image / PDF / Video / Audio)",
    "载体文件 (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff *.pdf *.mp4 *.mov *.mkv *.avi *.webm *.mp3 *.wav *.flac *.m4a *.aac *.ogg);;所有文件 (*.*)": "Carrier Files (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff *.pdf *.mp4 *.mov *.mkv *.avi *.webm *.mp3 *.wav *.flac *.m4a *.aac *.ogg);;All Files (*.*)",
    "修改时间": "Modified time",
    "保留原时间": "Keep original",
    "固定日期": "Fixed date",
    "当前时间": "Current time",
    "默认 2099-01-01，可自行修改固定日期（支持 1980-01-01 至 2107-12-31）。": "Default: 2099-01-01. You can change the fixed date (supported range: 1980-01-01 to 2107-12-31).",
    "伪装文件 · 内含 %s · %s": "Disguised file · contains %s · %s",
    "多包容器": "Multi-pack container",
    "伪装文件": "Disguised file",
    "隐藏内容": "Hidden Content",
    "请先选择伪装文件": "Please choose a disguised file first.",
    "这个文件本身是压缩包，没有附加隐藏内容。\n大小：%s": "This file is a regular archive with no appended hidden content.\nSize: %s",
    "文件类型：%s": "File type: %s",
    "载体部分：%s": "Carrier size: %s",
    "隐藏占用：%s": "Hidden payload: %s",
    "内含归档：%d 个": "Embedded archives: %d",
    "内容已加密（输入密码后可显示内部文件名）。": "Content is encrypted (enter the password to display internal filenames).",
    "内部文件：%d 个，共 %s": "%d internal file(s), %s total",
    "  … 还有 %d 个": "  … and %d more",
    "未读取到内部文件列表（可能已加密）。": "Could not read the internal file list (it may be encrypted).",
    "这个文件里没有可移除的隐藏内容": "This file has no removable hidden content.",
    "另存为普通文件": "Save as Normal File",
    "已移除隐藏内容：%s\n输出：%s": "Hidden content removed: %s\nOutput: %s",
    "输出位置不存在或已被移动": "The output location does not exist or was moved.",
    "请先在列表里选择一个任务": "Please select a task in the list first.",
    "暂无记录": "No records yet",
    "打开所选位置": "Open Selected Location",
    "清空记录": "Clear Records",
    "关闭": "Close",
    "一次拖入多张图片、多个文件或多个文件夹，自动识别载体 / 隐藏内容 / 压缩包并排队处理；单个任务失败会自动跳过。": "Drop multiple images, files, or folders at once; the app detects carriers / hidden payloads / archives and queues them. Failed tasks are skipped automatically.",
    "把多个文件 / 文件夹拖到这里，自动识别并加入队列": "Drag multiple files / folders here to detect and add them to the queue",
    "添加文件": "Add Files",
    "添加文件夹": "Add Folder",
    "清空列表": "Clear List",
    "队列为空": "Queue is empty",
    "类型": "Type",
    "来源": "Source",
    "输出": "Output",
    "状态": "Status",
    "打开所选输出位置": "Open Selected Output",
    "取消队列": "Cancel Queue",
    "开始队列": "Start Queue",
    "共 %d 个任务 · 已完成 %d 个": "%d task(s) · %d done",
    "等待": "Waiting",
    "处理中…": "Processing…",
    "处理中": "Processing",
    "失败：%s": "Failed: %s",
    "有 %d 个图片加密任务因未填写主界面密码而跳过；压缩任务已加入。": "%d hide task(s) were skipped because the main window password is empty; compression tasks were added.",
    "已加入 %d 个任务": "Added %d task(s)",
    "没有待处理的任务": "No pending tasks.",
    "队列处理中…": "Processing queue…",
    "正在取消队列…": "Cancelling queue…",
    "队列%s：成功 %d 个，失败 %d 个": "Queue %s: %d succeeded, %d failed",
    "队列正在处理中，请先取消或等待完成。": "The queue is running. Please cancel or wait for it to finish.",
    "选择多个文件": "Choose Multiple Files",
    "上传": "Upload",
    "把一个大文件夹按文件分组，或把单个大文件切成多段，分别隐藏到多张载体文件里；解压全部图片后会自动还原。": "Split a large folder by file groups, or split a large file into chunks, and hide each part in a separate carrier; extracting all parts restores the original automatically.",
    "尚未选择要分片的文件或文件夹": "No file or folder selected to split",
    "选择大文件": "Choose Large File",
    "尚未选择载体文件（至少 2 个）": "No carrier files selected (at least 2)",
    "选择多张载体文件": "Choose Carrier Files",
    "输出目录：默认使用上次输出目录 / 第一张载体所在目录": "Output folder: defaults to the last output folder / folder of the first carrier",
    "选择输出目录": "Choose Output Folder",
    "密码：": "Password:",
    "输入密码（必填）": "Enter password (required)",
    "打开输出目录": "Open Output Folder",
    "开始分片加密": "Start Split Encryption",
    "选择要分片的大文件": "Choose a Large File to Split",
    "要分片文件：%s": "File to split: %s",
    "选择要分片的文件夹": "Choose a Folder to Split",
    "要分片文件夹：%s": "Folder to split: %s",
    "选择多张载体文件（至少 2 个）": "Choose at least 2 carrier files",
    "已选择 %d 个载体文件": "%d carrier file(s) selected",
    "请先选择要分片的文件或文件夹": "Please choose a file or folder to split first.",
    "请至少选择 2 个载体文件": "Please choose at least 2 carrier files.",
    "请输入密码": "Please enter a password.",
    "正在分片加密…": "Splitting and encrypting…",
    "分片加密完成：共 %d 个输出文件": "Split encryption complete: %d output file(s)",
    "分片加密完成！共 %d 个文件：\n%s": "Split encryption complete! %d file(s):\n%s",
    "分片加密完成": "Split encryption complete",
    "正在取消，请稍候…": "Cancelling, please wait…",
    "分片加密": "Split encryption",
    "正在追加隐藏包…": "Appending hidden pack…",
    "分片藏入至少需要 2 个载体文件": "Splitting requires at least 2 carrier files.",
    "请先选择要分片隐藏的文件或文件夹": "Please choose a file or folder to split and hide first.",
    "文件数量太少，无法分片；请少选几个载体": "Too few files to split; choose fewer carriers.",
    "文件太小，无法分成多片": "The file is too small to split into multiple parts.",
    "输出文件不能覆盖原载体文件，请换一个输出路径": "Output cannot overwrite the original carrier file. Choose another output path.",
    "找不到载体文件": "Carrier file not found.",
    "这个文件本身是压缩包，请选择伪装图片作为载体": "This file itself is an archive. Please choose a disguised image as the carrier.",
    "移除隐藏内容需要另存为新文件，不能直接覆盖原文件": "Removing hidden content requires saving as a new file; it cannot overwrite the original.",
})
_TRANSLATIONS["zh_TW"].update({
    "批量队列": "批次佇列",
    "批量任务队列": "批次任務佇列",
    "最近任务记录…": "最近任務記錄…",
    "最近任务记录": "最近任務記錄",
    "分片藏入多张图…": "分片藏入多張圖…",
    "分片藏入多张图": "分片藏入多張圖",
    "打开文件夹": "開啟資料夾",
    "查看隐藏内容": "查看隱藏內容",
    "移除隐藏内容": "移除隱藏內容",
    "一图多包：追加到已有伪装文件": "一圖多包：追加到已有偽裝檔案",
    "未勾选时生成新的伪装文件": "未勾選時產生新的偽裝檔案",
    "勾选后，把新内容追加到已含隐藏包的载体文件里，原隐藏包保留不变": "勾選後，把新內容追加到已含隱藏包的載體檔案裡，原隱藏包保留不變",
    "载体文件（图片 / PDF / 视频 / 音频）": "載體檔案（圖片 / PDF / 影片 / 音訊）",
    "拖拽载体文件到此处（图片 / PDF / 视频 / 音频）": "拖曳載體檔案到此處（圖片 / PDF / 影片 / 音訊）",
    "选择载体文件（图片 / PDF / 视频 / 音频）": "選擇載體檔案（圖片 / PDF / 影片 / 音訊）",
    "修改时间": "修改時間",
    "保留原时间": "保留原時間",
    "固定日期": "固定日期",
    "当前时间": "目前時間",
    "伪装文件 · 内含 %s · %s": "偽裝檔案 · 內含 %s · %s",
    "多包容器": "多包容器",
    "伪装文件": "偽裝檔案",
    "隐藏内容": "隱藏內容",
    "请先选择伪装文件": "請先選擇偽裝檔案",
    "另存为普通文件": "另存為一般檔案",
    "暂无记录": "暫無記錄",
    "打开所选位置": "開啟所選位置",
    "清空记录": "清空記錄",
    "关闭": "關閉",
    "添加文件": "新增檔案",
    "添加文件夹": "新增資料夾",
    "清空列表": "清空列表",
    "队列为空": "佇列為空",
    "类型": "類型",
    "来源": "來源",
    "输出": "輸出",
    "状态": "狀態",
    "打开所选输出位置": "開啟所選輸出位置",
    "取消队列": "取消佇列",
    "开始队列": "開始佇列",
    "共 %d 个任务 · 已完成 %d 个": "共 %d 個任務 · 已完成 %d 個",
    "等待": "等待",
    "处理中…": "處理中…",
    "处理中": "處理中",
    "失败：%s": "失敗：%s",
    "没有待处理的任务": "沒有待處理的任務",
    "队列处理中…": "佇列處理中…",
    "正在取消队列…": "正在取消佇列…",
    "队列%s：成功 %d 个，失败 %d 个": "佇列%s：成功 %d 個，失敗 %d 個",
    "选择多个文件": "選擇多個檔案",
    "尚未选择要分片的文件或文件夹": "尚未選擇要分片的檔案或資料夾",
    "选择大文件": "選擇大檔案",
    "尚未选择载体文件（至少 2 个）": "尚未選擇載體檔案（至少 2 個）",
    "选择多张载体文件": "選擇多張載體檔案",
    "选择输出目录": "選擇輸出目錄",
    "密码：": "密碼：",
    "输入密码（必填）": "輸入密碼（必填）",
    "打开输出目录": "開啟輸出目錄",
    "开始分片加密": "開始分片加密",
    "选择要分片的大文件": "選擇要分片的大檔案",
    "要分片文件：%s": "要分片檔案：%s",
    "选择要分片的文件夹": "選擇要分片的資料夾",
    "要分片文件夹：%s": "要分片資料夾：%s",
    "已选择 %d 个载体文件": "已選擇 %d 個載體檔案",
    "请先选择要分片的文件或文件夹": "請先選擇要分片的檔案或資料夾",
    "请至少选择 2 个载体文件": "請至少選擇 2 個載體檔案",
    "请输入密码": "請輸入密碼",
    "正在分片加密…": "正在分片加密…",
    "分片加密完成": "分片加密完成",
    "正在取消，请稍候…": "正在取消，請稍候…",
    "分片加密": "分片加密",
    "正在追加隐藏包…": "正在追加隱藏包…",
    "分片藏入至少需要 2 个载体文件": "分片藏入至少需要 2 個載體檔案",
    "文件太小，无法分成多片": "檔案太小，無法分成多片",
    "输出文件不能覆盖原载体文件，请换一个输出路径": "輸出檔案不能覆蓋原載體檔案，請換一個輸出路徑",
    "找不到载体文件": "找不到載體檔案",
    "这个文件本身是压缩包，请选择伪装图片作为载体": "這個檔案本身是壓縮包，請選擇偽裝圖片作為載體",
    "移除隐藏内容需要另存为新文件，不能直接覆盖原文件": "移除隱藏內容需要另存為新檔案，不能直接覆蓋原檔案",
})

_TRANSLATIONS["en"].update({
    "分卷大小": "Split size",
    "不分卷": "No split",
    "自定义…": "Custom…",
    "自定义（%s）": "Custom (%s)",
    "将生成 .001、.002… 分卷 · 固定使用内置 7-Zip · 解压时选 .001": "Creates .001, .002… volumes · always uses Built-in 7-Zip · select .001 to extract",
    "自定义分卷大小": "Custom Split Size",
    "输入每个分卷的大小（例如 50MB、700MB、1.5GB）：": "Enter the size of each volume (e.g. 50MB, 700MB, 1.5GB):",
    "分卷大小格式不正确，请输入类似 100MB、700MB、1.5GB 的值（最小 1MB）。": "Invalid split size. Enter a value like 100MB, 700MB, or 1.5GB (minimum 1MB).",
    "分卷大小必须大于 0": "Split size must be greater than 0.",
    "分卷压缩需要内置 7-Zip 引擎（7za.exe 缺失）": "Split compression requires the Built-in 7-Zip engine (7za.exe is missing).",
    "分卷解压需要内置 7-Zip 引擎（7za.exe 缺失）": "Extracting split volumes requires the Built-in 7-Zip engine (7za.exe is missing).",
    "分卷压缩失败%s": "Split compression failed%s",
    "分卷压缩失败：文件名未能隐藏": "Split compression failed: filenames were not hidden.",
    "分卷压缩完成": "Split compression complete",
    "输出位置已存在同名分卷：\n%s.001 …\n\n是否覆盖它？": "Split volumes with the same name already exist:\n%s.001 …\n\nOverwrite them?",
    "分卷压缩完成！共 %d 个文件\n\n用时：%.1f 秒\n分卷：%d 个（共 %s）\n输出：%s\n加密：%s\n\n解压时在「解压」页选择 .001 分卷即可自动合并解压": "Split compression complete! %d file(s)\n\nTime: %.1f s\nVolumes: %d (total %s)\nOutput: %s\nEncrypted: %s\n\nSelect the .001 volume in the Extract tab to extract automatically.",
    "分卷压缩包（共 %d 卷）": "Split archive (%d volumes)",
    "分卷压缩包 · %s · 共 %d 卷 · %s": "Split archive · %s · %d volumes · %s",
    "压缩包或图片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.001 *.002 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有文件 (*.*)": "Archives or Images (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.001 *.002 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;All Files (*.*)",
    "视频载体（不解码预览）": "Video carrier (no preview)",
    "音频载体（不解码预览）": "Audio carrier (no preview)",
    "PDF 载体（不解码预览）": "PDF carrier (no preview)",
    "非图片载体（不解码预览）": "Non-image carrier (no preview)",
})
_TRANSLATIONS["zh_TW"].update({
    "分卷大小": "分卷大小",
    "不分卷": "不分卷",
    "自定义…": "自訂…",
    "自定义（%s）": "自訂（%s）",
    "将生成 .001、.002… 分卷 · 固定使用内置 7-Zip · 解压时选 .001": "將產生 .001、.002… 分卷 · 固定使用內建 7-Zip · 解壓時選 .001",
    "自定义分卷大小": "自訂分卷大小",
    "输入每个分卷的大小（例如 50MB、700MB、1.5GB）：": "輸入每個分卷的大小（例如 50MB、700MB、1.5GB）：",
    "分卷大小格式不正确，请输入类似 100MB、700MB、1.5GB 的值（最小 1MB）。": "分卷大小格式不正確，請輸入類似 100MB、700MB、1.5GB 的值（最小 1MB）。",
    "分卷大小必须大于 0": "分卷大小必須大於 0",
    "分卷压缩需要内置 7-Zip 引擎（7za.exe 缺失）": "分卷壓縮需要內建 7-Zip 引擎（7za.exe 缺失）",
    "分卷解压需要内置 7-Zip 引擎（7za.exe 缺失）": "分卷解壓需要內建 7-Zip 引擎（7za.exe 缺失）",
    "分卷压缩失败%s": "分卷壓縮失敗%s",
    "分卷压缩失败：文件名未能隐藏": "分卷壓縮失敗：檔名未能隱藏",
    "分卷压缩完成": "分卷壓縮完成",
    "输出位置已存在同名分卷：\n%s.001 …\n\n是否覆盖它？": "輸出位置已存在同名分卷：\n%s.001 …\n\n是否覆蓋它？",
    "分卷压缩完成！共 %d 个文件\n\n用时：%.1f 秒\n分卷：%d 个（共 %s）\n输出：%s\n加密：%s\n\n解压时在「解压」页选择 .001 分卷即可自动合并解压": "分卷壓縮完成！共 %d 個檔案\n\n用時：%.1f 秒\n分卷：%d 個（共 %s）\n輸出：%s\n加密：%s\n\n解壓時在「解壓」頁選擇 .001 分卷即可自動合併解壓",
    "分卷压缩包（共 %d 卷）": "分卷壓縮包（共 %d 卷）",
    "分卷压缩包 · %s · 共 %d 卷 · %s": "分卷壓縮包 · %s · 共 %d 卷 · %s",
    "压缩包或图片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.001 *.002 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有文件 (*.*)": "壓縮包或圖片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.001 *.002 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有檔案 (*.*)",
    "视频载体（不解码预览）": "影片載體（不解碼預覽）",
    "音频载体（不解码预览）": "音訊載體（不解碼預覽）",
    "PDF 载体（不解码预览）": "PDF 載體（不解碼預覽）",
    "非图片载体（不解码预览）": "非圖片載體（不解碼預覽）",
})

_TRANSLATIONS["en"].update({
    "设置密码库主密码": "Set Password Library Master Password",
    "迁移旧版密码库": "Migrate Legacy Password Library",
    "密码库将使用主密码加密保存。主密码不会保存在任何文件中。": "The password library will be encrypted with your master password. The master password is never stored in any file.",
    "检测到旧版密码库。请设置主密码，并选择要导入的旧密码；迁移完成后旧明文文件会被删除。": "A legacy password library was detected. Set a master password and choose which old passwords to import. The old plaintext file will be deleted after migration.",
    "旧版密码列表（只勾选属于你的密码，旧版公开默认密码不要导入）：": "Legacy password list (select only passwords that belong to you; do not import old public default passwords):",
    "全选": "Select all",
    "密码 %d": "Password %d",
    "显示": "Show",
    "隐藏": "Hide",
    "主密码（至少 8 个字符）": "Master password (at least 8 characters)",
    "再次输入主密码": "Re-enter master password",
    "显示主密码": "Show master password",
    "密码强度：弱": "Password strength: Weak",
    "密码强度：%s": "Password strength: %s",
    "强": "Strong",
    "中": "Medium",
    "弱": "Weak",
    "请牢记主密码：忘记后无法找回，密码库将无法解密。": "Remember your master password: if you forget it, it cannot be recovered and the library cannot be decrypted.",
    "创建密码库": "Create Password Library",
    "迁移并加密": "Migrate & Encrypt",
    "主密码至少需要 8 个字符": "Master password must be at least 8 characters.",
    "两次输入的主密码不一致": "The master passwords do not match.",
    "解锁密码库": "Unlock Password Library",
    "输入主密码以查看和使用已保存的密码。": "Enter your master password to view and use saved passwords.",
    "主密码": "Master password",
    "解锁": "Unlock",
    "请输入主密码": "Please enter the master password.",
    "主密码错误或密码库已损坏": "Incorrect master password or the password library is corrupted.",
    "密码库文件损坏或格式无效：%s": "Password library file is corrupted or invalid: %s",
    "解锁失败：%s": "Unlock failed: %s",
    "密码库使用主密码加密保存在本机用户数据目录；关闭管理窗口后自动锁定，主密码不会保存在任何文件中。": "The password library is encrypted with your master password and stored in the local user data folder. It locks automatically when you close the manager; the master password is never saved to a file.",
    "密码库已锁定，请重新打开。": "The password library is locked. Please reopen it.",
    "已复制到剪贴板（30 秒后自动清除）": "Copied to clipboard (cleared automatically after 30 seconds)",
    "保存失败：%s": "Save failed: %s",
    "删除密码": "Delete Password",
    "确定删除该密码？删除后无法恢复。": "Delete this password? This cannot be undone.",
    "删除失败：%s": "Delete failed: %s",
    "密码 %d（••••••）": "Password %d (••••••)",
    "锁定密码库": "Lock Password Library",
    "密码库已锁定": "Password library locked",
    "迁移完成": "Migration Complete",
    "已迁移 %d 条密码，并使用主密码加密保存。旧明文文件已删除。": "Migrated %d password(s) and encrypted them with your master password. Old plaintext files were deleted.",
    "密码库错误": "Password Library Error",
    "操作失败：%s": "Operation failed: %s",
    "图片伪装加密工具 · ImageVault\n\n加密：没有密码无法读取内容（7z / zip 使用 AES-256）。\n伪装：成品仍可像正常图片 / 视频 / PDF 一样打开，但文件大小会变化。\n隐藏：增加发现隐藏数据的难度，不承诺绝对隐身或无法检测。\n\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库使用主密码加密保存在本机，关闭管理窗口后自动锁定；忘记主密码将无法恢复。": "Image Disguise Encryption · ImageVault\n\nEncryption: without the password, the contents cannot be read (7z / zip use AES-256).\nDisguise: the output still opens like a normal image / video / PDF, but its file size changes.\nHiding: makes hidden data harder to notice; it does not promise absolute invisibility or undetectability.\n\nChoose compression / extraction programs in ⚙ Settings (top right); defaults to Built-in 7-Zip.\nThe password library is encrypted with your master password on this PC and locks when the manager closes; a forgotten master password cannot be recovered.",
})
_TRANSLATIONS["zh_TW"].update({
    "设置密码库主密码": "設定密碼庫主密碼",
    "迁移旧版密码库": "遷移舊版密碼庫",
    "密码库将使用主密码加密保存。主密码不会保存在任何文件中。": "密碼庫將使用主密碼加密儲存。主密碼不會儲存在任何檔案中。",
    "检测到旧版密码库。请设置主密码，并选择要导入的旧密码；迁移完成后旧明文文件会被删除。": "偵測到舊版密碼庫。請設定主密碼，並選擇要匯入的舊密碼；遷移完成後舊明文檔案會被刪除。",
    "旧版密码列表（只勾选属于你的密码，旧版公开默认密码不要导入）：": "舊版密碼清單（只勾選屬於你的密碼，舊版公開預設密碼不要匯入）：",
    "全选": "全選",
    "密码 %d": "密碼 %d",
    "显示": "顯示",
    "隐藏": "隱藏",
    "主密码（至少 8 个字符）": "主密碼（至少 8 個字元）",
    "再次输入主密码": "再次輸入主密碼",
    "显示主密码": "顯示主密碼",
    "密码强度：弱": "密碼強度：弱",
    "密码强度：%s": "密碼強度：%s",
    "强": "強",
    "中": "中",
    "弱": "弱",
    "请牢记主密码：忘记后无法找回，密码库将无法解密。": "請牢記主密碼：忘記後無法找回，密碼庫將無法解密。",
    "创建密码库": "建立密碼庫",
    "迁移并加密": "遷移並加密",
    "主密码至少需要 8 个字符": "主密碼至少需要 8 個字元",
    "两次输入的主密码不一致": "兩次輸入的主密碼不一致",
    "解锁密码库": "解鎖密碼庫",
    "输入主密码以查看和使用已保存的密码。": "輸入主密碼以檢視和使用已儲存的密碼。",
    "主密码": "主密碼",
    "解锁": "解鎖",
    "请输入主密码": "請輸入主密碼",
    "主密码错误或密码库已损坏": "主密碼錯誤或密碼庫已損壞",
    "密码库文件损坏或格式无效：%s": "密碼庫檔案損壞或格式無效：%s",
    "解锁失败：%s": "解鎖失敗：%s",
    "密码库使用主密码加密保存在本机用户数据目录；关闭管理窗口后自动锁定，主密码不会保存在任何文件中。": "密碼庫使用主密碼加密儲存在本機使用者資料目錄；關閉管理視窗後自動鎖定，主密碼不會儲存在任何檔案中。",
    "密码库已锁定，请重新打开。": "密碼庫已鎖定，請重新開啟。",
    "已复制到剪贴板（30 秒后自动清除）": "已複製到剪貼簿（30 秒後自動清除）",
    "保存失败：%s": "儲存失敗：%s",
    "删除密码": "刪除密碼",
    "确定删除该密码？删除后无法恢复。": "確定刪除此密碼？刪除後無法復原。",
    "删除失败：%s": "刪除失敗：%s",
    "密码 %d（••••••）": "密碼 %d（••••••）",
    "锁定密码库": "鎖定密碼庫",
    "密码库已锁定": "密碼庫已鎖定",
    "迁移完成": "遷移完成",
    "已迁移 %d 条密码，并使用主密码加密保存。旧明文文件已删除。": "已遷移 %d 條密碼，並使用主密碼加密儲存。舊明文檔案已刪除。",
    "密码库错误": "密碼庫錯誤",
    "操作失败：%s": "操作失敗：%s",
    "图片伪装加密工具 · ImageVault\n\n加密：没有密码无法读取内容（7z / zip 使用 AES-256）。\n伪装：成品仍可像正常图片 / 视频 / PDF 一样打开，但文件大小会变化。\n隐藏：增加发现隐藏数据的难度，不承诺绝对隐身或无法检测。\n\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库使用主密码加密保存在本机，关闭管理窗口后自动锁定；忘记主密码将无法恢复。": "圖片偽裝加密工具 · ImageVault\n\n加密：沒有密碼無法讀取內容（7z / zip 使用 AES-256）。\n偽裝：成品仍可像正常圖片 / 影片 / PDF 一樣開啟，但檔案大小會變化。\n隱藏：增加發現隱藏資料的難度，不承諾絕對隱身或無法偵測。\n\n壓縮 / 解壓程式可在右上角 ⚙ 設定中選擇，預設使用內建 7-Zip。\n密碼庫使用主密碼加密儲存在本機，關閉管理視窗後自動鎖定；忘記主密碼將無法復原。",
})
_TRANSLATIONS["en"].update({
    "恢复旧版密码库": "Recover Legacy Password Library",
    "检测到旧版主密码密码库。输入原主密码即可转换为免主密码格式（旧文件会备份）；点取消将备份旧文件并新建空密码库。": "A legacy master-password library was detected. Enter the old master password to convert it to the no-master-password format (the old file is backed up). Click Cancel to back up the old file and start an empty library.",
    "已恢复 %d 条密码，后续无需再输入主密码。": "Recovered %d password(s). No master password is needed from now on.",
    "主密码错误": "Incorrect Master Password",
    "主密码错误，请重试。": "Incorrect master password. Please try again.",
    "恢复完成": "Recovery Complete",
    "恢复失败": "Recovery Failed",
    "备份旧密码库失败：%s": "Failed to back up the old password library: %s",
    "检测到旧版明文密码库。是否现在迁移为 Windows 系统保护格式？\n\n迁移成功后，旧文件会保留为备份。": "A legacy plaintext password library was detected. Migrate it to the Windows-protected format now?\n\nThe old file will be kept as a backup after migration.",
    "迁移完成": "Migration Complete",
    "已迁移 %d 条密码。旧文件仍保留，请确认新密码库可正常使用后再自行处理旧文件。": "Migrated %d password(s). The old file is kept as a backup; remove it yourself after confirming the new library works.",
    "迁移失败": "Migration Failed",
    "迁移未完成，旧文件未删除。错误信息：\n%s": "Migration did not complete and the old file was not deleted. Error:\n%s",
    "保存失败，请先迁移旧密码库：%s": "Save failed. Please migrate the legacy library first: %s",
    "图片伪装加密工具 · ImageVault\n\n加密：没有密码无法读取内容（7z / zip 使用 AES-256）。\n伪装：成品仍可像正常图片 / 视频 / PDF 一样打开，但文件大小会变化。\n隐藏：增加发现隐藏数据的难度，不承诺绝对隐身或无法检测。\n\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护。": "Image Disguise Encryption · ImageVault\n\nEncryption: without the password, the contents cannot be read (7z / zip use AES-256).\nDisguise: the output still opens like a normal image / video / PDF, but its file size changes.\nHiding: makes hidden data harder to notice; it does not promise absolute invisibility or undetectability.\n\nChoose compression / extraction programs in ⚙ Settings (top right); defaults to Built-in 7-Zip.\nThe password library is stored in the current Windows user data folder and protected by Windows.",
})
_TRANSLATIONS["zh_TW"].update({
    "恢复旧版密码库": "復原舊版密碼庫",
    "检测到旧版主密码密码库。输入原主密码即可转换为免主密码格式（旧文件会备份）；点取消将备份旧文件并新建空密码库。": "偵測到舊版主密碼密碼庫。輸入原主密碼即可轉換為免主密碼格式（舊檔案會備份）；按取消將備份舊檔案並建立空密碼庫。",
    "已恢复 %d 条密码，后续无需再输入主密码。": "已復原 %d 條密碼，後續無需再輸入主密碼。",
    "主密码错误": "主密碼錯誤",
    "主密码错误，请重试。": "主密碼錯誤，請重試。",
    "恢复完成": "復原完成",
    "恢复失败": "復原失敗",
    "备份旧密码库失败：%s": "備份舊密碼庫失敗：%s",
    "检测到旧版明文密码库。是否现在迁移为 Windows 系统保护格式？\n\n迁移成功后，旧文件会保留为备份。": "偵測到舊版明文密碼庫。是否現在遷移為 Windows 系統保護格式？\n\n遷移成功後，舊檔案會保留為備份。",
    "迁移完成": "遷移完成",
    "已迁移 %d 条密码。旧文件仍保留，请确认新密码库可正常使用后再自行处理旧文件。": "已遷移 %d 條密碼。舊檔案會保留為備份，請確認新密碼庫可正常使用後再自行處理舊檔案。",
    "迁移失败": "遷移失敗",
    "迁移未完成，旧文件未删除。错误信息：\n%s": "遷移未完成，舊檔案未刪除。錯誤訊息：\n%s",
    "保存失败，请先迁移旧密码库：%s": "儲存失敗，請先遷移舊密碼庫：%s",
    "图片伪装加密工具 · ImageVault\n\n加密：没有密码无法读取内容（7z / zip 使用 AES-256）。\n伪装：成品仍可像正常图片 / 视频 / PDF 一样打开，但文件大小会变化。\n隐藏：增加发现隐藏数据的难度，不承诺绝对隐身或无法检测。\n\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护。": "圖片偽裝加密工具 · ImageVault\n\n加密：沒有密碼無法讀取內容（7z / zip 使用 AES-256）。\n偽裝：成品仍可像正常圖片 / 影片 / PDF 一樣開啟，但檔案大小會變化。\n隱藏：增加發現隱藏資料的難度，不承諾絕對隱身或無法偵測。\n\n壓縮 / 解壓程式可在右上角 ⚙ 設定中選擇，預設使用內建 7-Zip。\n密碼庫儲存在目前 Windows 使用者的資料目錄，並由 Windows 系統保護。",
})

_TRANSLATIONS["en"].update({
    "FilePack · 文件加密封装\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护。": "FilePack · File encryption & disguise\n\nCompress and encrypt files, then append them to the end of an image — the image still opens normally. Also supports plain 7z / zip compression and extraction.\nChoose compression / extraction programs in ⚙ Settings (top right); defaults to Built-in 7-Zip.\nThe password library is stored in the current Windows user data folder and protected by Windows.",
    "隐藏文件": "Hide Files",
    "压缩加密": "Compress & Encrypt",
    "解压文件": "Extract Files",
    "设置与密码库": "Settings & password library",
    "一次加入多个文件 / 文件夹，自动排队处理": "Add multiple files / folders at once and process them in a queue",
    "背景主题": "Theme",
    "选择压缩、解压时调用的程序。默认使用随软件内置的 7-Zip，无需安装任何解压软件。": "Choose compression / extraction programs. Defaults to bundled 7-Zip — no extra software needed.",
    "用于 7z 压缩（图片加密、普通压缩）。zip 加密固定使用内置 AES-256 引擎，不受此项影响。": "Used for 7z compression. zip encryption always uses built-in AES-256.",
    "用于解压 7z / zip 等压缩包，以及还原伪装在图片里的内容。内置兼容引擎仅支持 7z / zip。": "Used for 7z / zip extraction and hidden image content. Compatibility engine supports 7z / zip only.",
    "提示：如果所选的程序之后不可用（例如被卸载），软件会自动改用内置 7-Zip。": "Tip: if the selected program is unavailable (e.g. uninstalled), Built-in 7-Zip is used automatically.",
    "薰衣草紫": "Lavender",
    "清透蓝": "Sky Blue",
    "薄荷绿": "Mint Green",
    "暖桃色": "Warm Peach",
    "雾灰": "Mist Gray",
})
_TRANSLATIONS["zh_TW"].update({
    "FilePack · 文件加密封装\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库保存在当前 Windows 用户的数据目录，并由 Windows 系统保护。": "FilePack · 檔案加密封裝\n\n把檔案壓縮加密後追加到圖片末尾，圖片仍可正常開啟；也支援普通 7z / zip 壓縮和解壓還原。\n壓縮 / 解壓程式可在右上角 ⚙ 設定中選擇，預設使用內建 7-Zip。\n密碼庫儲存在目前 Windows 使用者的資料目錄，並由 Windows 系統保護。",
    "隐藏文件": "隱藏檔案",
    "压缩加密": "壓縮加密",
    "解压文件": "解壓檔案",
    "设置与密码库": "設定與密碼庫",
    "一次加入多个文件 / 文件夹，自动排队处理": "一次加入多個檔案 / 資料夾，自動排隊處理",
    "背景主题": "背景主題",
    "薰衣草紫": "薰衣草紫",
    "清透蓝": "清透藍",
    "薄荷绿": "薄荷綠",
    "暖桃色": "暖桃色",
    "雾灰": "霧灰",
})

_TRANSLATIONS["en"].update({
    "隐藏文件": "Hide Files",
    "压缩加密": "Compress",
    "解压文件": "Extract",
    "密码库": "Vault",
    "设置": "Settings",
    "待隐藏的文件": "Files to Hide",
    "待压缩的文件": "Files to Compress",
    "添加文件": "Add Files",
    "添加文件夹": "Add Folder",
    "清空": "Clear",
    "更多": "More",
    "名称": "Name",
    "大小": "Size",
    "类型": "Type",
    "还没有添加文件，点击右上角「添加文件」或「添加文件夹」开始": "No files yet. Click “Add Files” or “Add Folder” above to start.",
    "选择载体文件": "Choose Carrier File",
    "支持图片、视频、PPT、PDF 等多种格式": "Supports images, videos, PPT, PDF and more",
    "点击可更换载体": "Click to change carrier",
    "加密密码": "Encryption Password",
    "请输入密码": "Enter password",
    "从密码库选择": "Choose from Vault",
    "修改时间": "Modified Time",
    "设置文件修改时间": "Set file modified time",
    "压缩与加密": "Compression & Encryption",
    "高压缩 + AES-256 加密": "High compression + AES-256",
    "ZIP 通用 + AES-256 加密": "ZIP compatible + AES-256",
    "压缩程序：%s · 可在顶部「设置」更改": "Engine: %s · change in Settings",
    "解压程序：%s · 可在顶部「设置」更改": "Engine: %s · change in Settings",
    "输出位置": "Output Location",
    "解压到": "Extract To",
    "选择文件夹": "Choose Folder",
    "选择载体文件和隐藏内容后自动生成": "Auto-generated after choosing carrier and files",
    "选择要压缩的内容后自动生成": "Auto-generated after choosing content",
    "选择压缩包或伪装图片后自动生成": "Auto-generated after choosing a file",
    "开始封装": "Start Packing",
    "开始压缩": "Start Compress",
    "开始解压": "Start Extract",
    "用时 –": "Time –",
    "就绪": "Ready",
    "文件夹": "Folder",
    "图片文件": "Image",
    "视频文件": "Video",
    "PPT文件": "PPT",
    "PDF文件": "PDF",
    "压缩包": "Archive",
    "音频文件": "Audio",
    "文件": "File",
    "从列表中移除": "Remove from list",
    "分卷：不分卷": "Split: None",
    "分卷：%s": "Split: %s",
    "分卷压缩（次级入口）：将压缩包拆成多个固定大小的分卷": "Split archive into fixed-size volumes",
    "密码（可选）": "Password (optional)",
    "设置密码（可留空，留空则不加密）": "Password (optional; blank = no encryption)",
    "选择要压缩的文件": "Choose files to compress",
    "选择要压缩的文件夹": "Choose a folder to compress",
    "尚未选择文件（支持 7z / zip 等，自动识别伪装图片）": "No file chosen (supports 7z / zip; detects disguised images)",
    "选择压缩包或伪装图片": "Choose Archive or Disguised Image",
    "查看隐藏内容": "View Hidden",
    "移除隐藏内容": "Remove Hidden",
    "解压密码": "Extraction Password",
    "识别与解压": "Detection & Extraction",
    "自动识别伪装图片、7z / ZIP 压缩包与 .001 分卷包": "Auto-detects disguised images, 7z / ZIP archives and .001 volumes",
    "批量队列…": "Batch Queue…",
    "一图多包：追加到已有伪装文件": "Multi-payload: append to disguised file",
    "分片藏入多张图…": "Split Across Images…",
    "最近任务记录…": "Recent Tasks…",
    "设置与引擎…": "Settings & Engines…",
    "关于 FilePack": "About FilePack",
    "最小化": "Minimize",
    "最大化 / 还原": "Maximize / Restore",
    "关闭": "Close",
    "显示 / 隐藏密码": "Show / hide password",
    "随机生成密码": "Generate random password",
    "可以一次选择多个文件": "Select multiple files at once",
    "勾选后，把新内容追加到已含隐藏包的载体文件里，原隐藏包保留不变": "Appends new content to a carrier that already holds hidden archives; existing payloads are kept",
    "勾选后使用这里指定的修改时间（默认 2099-01-01 00:00，可自行修改）；不勾选则使用当前时间。支持 1980-01-01 至 2107-12-31。": "When checked, uses the specified modified time (default 2099-01-01 00:00, editable). When unchecked, uses the current time. Supports 1980-01-01 to 2107-12-31.",
    "将生成 .001、.002… 分卷 · 固定使用内置 7-Zip · 解压时选 .001": "Creates .001, .002… volumes · always uses built-in 7-Zip · choose .001 to extract",
    "%d 个文件  ·  %s": "%d files · %s",
    "设置密码（可留空）": "Password (optional)",
    "输入密码（可留空）": "Password (optional)",
    "密码（可留空）": "Password (opt.)",
})
_TRANSLATIONS["zh_TW"].update({
    "隐藏文件": "隱藏檔案",
    "压缩加密": "壓縮加密",
    "解压文件": "解壓檔案",
    "密码库": "密碼庫",
    "设置": "設定",
    "待隐藏的文件": "待隱藏檔案",
    "待压缩的文件": "待壓縮檔案",
    "添加文件": "新增檔案",
    "添加文件夹": "新增資料夾",
    "清空": "清空",
    "更多": "更多",
    "名称": "名稱",
    "大小": "大小",
    "类型": "類型",
    "还没有添加文件，点击右上角「添加文件」或「添加文件夹」开始": "尚未新增檔案，點擊右上角「新增檔案」或「新增資料夾」開始",
    "选择载体文件": "選擇載體檔案",
    "支持图片、视频、PPT、PDF 等多种格式": "支援圖片、影片、PPT、PDF 等多種格式",
    "点击可更换载体": "點擊可更換載體",
    "加密密码": "加密密碼",
    "请输入密码": "請輸入密碼",
    "从密码库选择": "從密碼庫選擇",
    "修改时间": "修改時間",
    "设置文件修改时间": "設定檔案修改時間",
    "压缩与加密": "壓縮與加密",
    "高压缩 + AES-256 加密": "高壓縮 + AES-256 加密",
    "ZIP 通用 + AES-256 加密": "ZIP 通用 + AES-256 加密",
    "压缩程序：%s · 可在顶部「设置」更改": "壓縮程式：%s · 可在頂部「設定」更改",
    "解压程序：%s · 可在顶部「设置」更改": "解壓程式：%s · 可在頂部「設定」更改",
    "输出位置": "輸出路徑",
    "解压到": "解壓到",
    "选择文件夹": "選擇資料夾",
    "选择载体文件和隐藏内容后自动生成": "選擇載體檔案和隱藏內容後自動產生",
    "选择要压缩的内容后自动生成": "選擇要壓縮的內容後自動產生",
    "选择压缩包或伪装图片后自动生成": "選擇壓縮包或偽裝圖片後自動產生",
    "开始封装": "開始封裝",
    "开始压缩": "開始壓縮",
    "开始解压": "開始解壓",
    "用时 –": "用時 –",
    "就绪": "就緒",
    "文件夹": "資料夾",
    "图片文件": "圖片檔案",
    "视频文件": "影片檔案",
    "PPT文件": "PPT檔案",
    "PDF文件": "PDF檔案",
    "压缩包": "壓縮包",
    "音频文件": "音訊檔案",
    "文件": "檔案",
    "从列表中移除": "從清單中移除",
    "分卷：不分卷": "分卷：不分卷",
    "分卷：%s": "分卷：%s",
    "分卷压缩（次级入口）：将压缩包拆成多个固定大小的分卷": "分卷壓縮：將壓縮包拆成多個固定大小的分卷",
    "密码（可选）": "密碼（可選）",
    "设置密码（可留空，留空则不加密）": "設定密碼（可留空，留空則不加密）",
    "选择要压缩的文件": "選擇要壓縮的檔案",
    "选择要压缩的文件夹": "選擇要壓縮的資料夾",
    "尚未选择文件（支持 7z / zip 等，自动识别伪装图片）": "尚未選擇檔案（支援 7z / zip 等，自動識別偽裝圖片）",
    "选择压缩包或伪装图片": "選擇壓縮包或偽裝圖片",
    "查看隐藏内容": "查看隱藏內容",
    "移除隐藏内容": "移除隱藏內容",
    "解压密码": "解壓密碼",
    "识别与解压": "識別與解壓",
    "自动识别伪装图片、7z / ZIP 压缩包与 .001 分卷包": "自動識別偽裝圖片、7z / ZIP 壓縮包與 .001 分卷包",
    "批量队列…": "批次佇列…",
    "一图多包：追加到已有伪装文件": "一圖多包：追加到已有偽裝檔案",
    "分片藏入多张图…": "分片藏入多張圖…",
    "最近任务记录…": "最近任務記錄…",
    "设置与引擎…": "設定與引擎…",
    "关于 FilePack": "關於 FilePack",
    "最小化": "最小化",
    "最大化 / 还原": "最大化 / 還原",
    "关闭": "關閉",
    "显示 / 隐藏密码": "顯示 / 隱藏密碼",
    "随机生成密码": "隨機產生密碼",
    "可以一次选择多个文件": "可以一次選擇多個檔案",
    "勾选后，把新内容追加到已含隐藏包的载体文件里，原隐藏包保留不变": "勾選後，把新內容追加到已含隱藏包的載體檔案裡，原隱藏包保留不變",
    "勾选后使用这里指定的修改时间（默认 2099-01-01 00:00，可自行修改）；不勾选则使用当前时间。支持 1980-01-01 至 2107-12-31。": "勾選後使用這裡指定的修改時間（預設 2099-01-01 00:00，可自行修改）；不勾選則使用目前時間。支援 1980-01-01 至 2107-12-31。",
    "将生成 .001、.002… 分卷 · 固定使用内置 7-Zip · 解压时选 .001": "將產生 .001、.002… 分卷 · 固定使用內建 7-Zip · 解壓時選 .001",
    "%d 个文件  ·  %s": "%d 個檔案 · %s",
    "设置密码（可留空）": "設定密碼（可留空）",
    "输入密码（可留空）": "輸入密碼（可留空）",
    "密码（可留空）": "密碼（可留空）",
})

_TRANSLATIONS["en"].update({
    "选择文件（可框选多个）": "Select Files (multi-select)",
    "添加文件或文件夹（选择文件时可框选多个）": "Add files or a folder (multi-select supported)",
    "还没有添加文件，点击右上角「添加」选择文件或文件夹": "No files yet. Click “Add” at the top right to choose files or a folder.",
    "%s_等%d项": "%s_and_%d_items",
    "调整界面外观、语言与压缩引擎": "Adjust appearance, language and compression engines",
    "浅色": "Light",
    "深色": "Dark",
    "浅色 / 深色两套液态玻璃风格": "Light / Dark liquid glass styles",
    "通透冰蓝玻璃": "Clear ice-blue glass",
    "深邃星夜玻璃": "Deep starry-night glass",
    "切换后重启软件生效": "Restart the app to apply",
    "保存后立即生效": "Applied immediately after saving",
    "（推荐）": " (Recommended)",
    "官方 26.06 · 推荐": "Official 26.06 · Recommended",
    "未找到 7za.exe": "7za.exe not found",
    "已检测到": "Detected",
    "未检测到 · 需安装": "Not found · Install required",
    "兼容兜底 · 较慢": "Fallback · Slower",
    "用于 7z 压缩（图片加密、普通压缩）；zip 加密固定使用内置 AES-256，不受此项影响。": "Used for 7z compression (image hiding and normal compression). ZIP encryption always uses the built-in AES-256 engine.",
    "用于解压 7z / zip 等压缩包，以及还原伪装在图片里的内容；内置兼容引擎仅支持 7z / zip。": "Used to extract 7z / zip archives and restore content hidden in images. The compatibility engine supports 7z / zip only.",
    "完成！%d 个文件已隐藏进图片（未加密）\n\n用时：%.1f 秒\n输出：%s（%.1f KB）\n\n": "Done! %d file(s) hidden in the image (not encrypted)\n\nTime: %.1f s\nOutput: %s (%.1f KB)\n\n",
    "还原方法：在「解压」页选择这张图片；或改后缀 .%s 后交给 Bandizip / 7-Zip / WinRAR 解压": "To restore: select this image in the Extract tab; or rename the extension to .%s and extract it with Bandizip / 7-Zip / WinRAR.",
    "正在分片隐藏…": "Splitting and hiding…",
    "分片隐藏完成：共 %d 个输出文件": "Split hiding complete: %d output file(s)",
    "分片隐藏完成！共 %d 个文件（未加密）：\n%s": "Split hiding complete! %d file(s) (not encrypted):\n%s",
    "内置兼容引擎": "Built-in Compat",
    "官方 26.06 · 推荐": "Official 26.06",
    "未检测到 · 需安装": "Not installed",
    "通透冰蓝玻璃": "Ice-blue glass",
    "深邃星夜玻璃": "Starry glass",
    "未找到 7za.exe": "7za.exe missing",
})
_TRANSLATIONS["zh_TW"].update({
    "选择文件（可框选多个）": "選擇檔案（可多選）",
    "添加文件或文件夹（选择文件时可框选多个）": "新增檔案或資料夾（選擇檔案時可多選）",
    "还没有添加文件，点击右上角「添加」选择文件或文件夹": "尚未新增檔案，點擊右上角「新增」選擇檔案或資料夾",
    "%s_等%d项": "%s_等%d項",
    "调整界面外观、语言与压缩引擎": "調整介面外觀、語言與壓縮引擎",
    "浅色": "淺色",
    "深色": "深色",
    "浅色 / 深色两套液态玻璃风格": "淺色 / 深色兩套液態玻璃風格",
    "通透冰蓝玻璃": "通透冰藍玻璃",
    "深邃星夜玻璃": "深邃星夜玻璃",
    "切换后重启软件生效": "切換後重啟軟體生效",
    "保存后立即生效": "儲存後立即生效",
    "（推荐）": "（推薦）",
    "官方 26.06 · 推荐": "官方 26.06 · 推薦",
    "未找到 7za.exe": "未找到 7za.exe",
    "已检测到": "已檢測到",
    "未检测到 · 需安装": "未檢測到 · 需安裝",
    "兼容兜底 · 较慢": "相容兜底 · 較慢",
    "用于 7z 压缩（图片加密、普通压缩）；zip 加密固定使用内置 AES-256，不受此项影响。": "用於 7z 壓縮（圖片加密、普通壓縮）；zip 加密固定使用內建 AES-256，不受此項影響。",
    "用于解压 7z / zip 等压缩包，以及还原伪装在图片里的内容；内置兼容引擎仅支持 7z / zip。": "用於解壓 7z / zip 等壓縮包，以及還原偽裝在圖片裡的內容；內建相容引擎僅支援 7z / zip。",
    "完成！%d 个文件已隐藏进图片（未加密）\n\n用时：%.1f 秒\n输出：%s（%.1f KB）\n\n": "完成！%d 個檔案已隱藏進圖片（未加密）\n\n用時：%.1f 秒\n輸出：%s（%.1f KB）\n\n",
    "还原方法：在「解压」页选择这张图片；或改后缀 .%s 后交给 Bandizip / 7-Zip / WinRAR 解压": "還原方法：在「解壓」頁選擇這張圖片；或改後綴 .%s 後交給 Bandizip / 7-Zip / WinRAR 解壓",
    "正在分片隐藏…": "正在分片隱藏…",
    "分片隐藏完成：共 %d 个输出文件": "分片隱藏完成：共 %d 個輸出檔案",
    "分片隐藏完成！共 %d 个文件（未加密）：\n%s": "分片隱藏完成！共 %d 個檔案（未加密）：\n%s",
})

if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        r = selftest(sys.argv[2])
        print(r)
        allok = all(all(v[k] for k in ("content_match", "wrong_pw_rejected", "picture_ok", "header_hidden", "fixed_mtime"))
                    for v in r.values())
        sys.exit(0 if allok else 1)
    run_gui()