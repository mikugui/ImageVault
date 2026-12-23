# -*- coding: utf-8 -*-
"""
图片伪装加密工具（ImageVault）· PySide6 版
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

APP_TITLE = "图片伪装加密工具"
APP_VERSION = "2.1"

# 支持的语言：简体中文 / 繁體中文 / English
SUPPORTED_LANGS = (("zh_CN", "简体中文"), ("zh_TW", "繁體中文"), ("en", "English"))
LANG = "zh_CN"
_TRANSLATIONS = {}          # 由文件末尾的翻译表填充

# 内置默认密码库（不再在桌面生成 密码库.txt；自行添加的密码保存在用户数据目录）
BUILTIN_PASSWORDS = ["Ok4yu-7mQ2-zK9p", "himengzhan.vip"]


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
DEFAULT_SETTINGS = {"compress_engine": ENGINE_BUILTIN, "extract_engine": ENGINE_BUILTIN, "language": ""}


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
            break
    return data


def save_settings(data):
    clean = dict(DEFAULT_SETTINGS)
    for k in ("compress_engine", "extract_engine"):
        v = data.get(k)
        if v in ENGINE_ORDER:
            clean[k] = v
    v = data.get("language")
    clean["language"] = v if v in [x for x, _ in SUPPORTED_LANGS] else ""
    p = settings_path()
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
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


def load_passwords():
    p = password_lib_path()
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                raw = raw.get("passwords", [])
            if isinstance(raw, list):
                return _dedupe([str(x) for x in raw])
        except Exception:
            pass
        # 兼容测试时传入的纯文本密码文件
        try:
            with open(p, "r", encoding="utf-8") as f:
                return _dedupe([ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")])
        except OSError:
            pass
    # 首次运行：内置密码库 + 导入旧版 密码库.txt（若存在）
    return _dedupe(list(BUILTIN_PASSWORDS) + _read_legacy_password_txt())


def save_passwords(pws):
    clean = _dedupe(pws)
    p = password_lib_path()
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"passwords": clean}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return clean


def add_password(pw):
    pw = (pw or "").strip()
    if not pw:
        return False
    pws = load_passwords()
    if pw in pws:
        return False
    save_passwords(pws + [pw])
    return True


def remove_password(pw):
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
    """把 文件 / 文件夹 展开成 [(绝对路径, 归档内名字), ...]"""
    src = os.path.normpath(src)
    if os.path.isdir(src):
        base = os.path.dirname(src)
        items = []
        for dp, _dns, fns in os.walk(src):
            for fn in sorted(fns):
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, base).replace("\\", "/")
                items.append((full, rel))
        return items
    return [(src, os.path.basename(src))]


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
    src = os.path.normpath(src)
    base = os.path.dirname(src) or "."
    item = os.path.basename(src)
    verb = _make_7z_verb(store, password)
    args = [exe, "a", "-t7z", "-mx=%d" % (0 if store else 5), "-y", "-bsp1"]
    if password:
        args += ["-p" + password, "-mhe=on"]
    args += [arc_path, item]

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


def make_archive(src, arc_path, fmt, password, progress=None, cancel=None, engine=None):
    """把 src 打包成加密归档：fmt = '7z'（可隐藏文件名） 或 'zip'（AES-256）
    password 为空字符串时表示不加密（仅普通压缩时允许）。
    engine: 'builtin'（内置 7-Zip，默认）/ 'bandizip' / 'system7z' / 'internal'（py7zr）
    7z 会按 engine 选择压缩程序；zip 加密固定使用内置 pyzipper AES-256。

    progress(frac, text)：frac 为 0~1 的归档阶段进度（None 表示不确定进度），text 为说明
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled()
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
                    with open(full, "rb") as fi, z.open(arcname, "w") as fo:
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


def compress_plain(src, out_path, fmt, password, progress=None, cancel=None, engine=None):
    """普通压缩（不伪装进图片）：先写临时文件，成功后再替换到目标，取消/失败不留残件"""
    tmp = out_path + ".ivpart"
    try:
        n = make_archive(src, tmp, fmt, password, progress, cancel=cancel, engine=engine)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass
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
    """检测文件里是否含压缩包，返回 {'kind','offset','embedded','size'}；识别不了返回 None"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    kind = None
    offset = -1
    ext = os.path.splitext(path)[1].lower()
    # 图片可能藏着压缩包，需要扫描；普通大文件只看开头/尾部，避免卡住界面
    deep = ext in IMG_EXT or size <= 64 * 1024 * 1024
    try:
        with open(path, "rb") as fh:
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
        off7 = _find_sig_offset(path, SEVENZ_SIG)
        if off7 >= 0:
            kind, offset = "7z", off7
    if kind is None:
        zoff = _zip_start_offset(path, size)
        if zoff >= 0:
            kind, offset = "zip", zoff
    if kind is None and deep:
        for sig, k in ((b"Rar!\x1a\x07", "rar"), (b"\x1f\x8b\x08", "gz"),
                       (b"\xfd7zXZ\x00", "xz"), (b"BZh", "bz2")):
            o = _find_sig_offset(path, sig)
            if o >= 0:
                kind, offset = k, o
                break
    if not kind:
        ext = os.path.splitext(path)[1].lower()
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
    return {"kind": kind, "offset": offset, "embedded": offset > 0, "size": size}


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
                z.extractall(path=out_dir)
        except Cancelled:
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
                if password:
                    z.setpassword(password.encode("utf-8"))
                total = sum(max(1, getattr(i, "compress_size", 0) or 1) for i in infos) or 1
                done = 0
                base_out = os.path.abspath(out_dir)
                for info in infos:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    name = info.filename.replace("\\", "/")
                    dest = os.path.abspath(os.path.join(base_out, name))
                    if not (dest == base_out or dest.startswith(base_out + os.sep)):
                        continue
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


def extract_archive(src, out_dir, password="", progress=None, cancel=None, engine=None):
    """解压归档，或从伪装图片中取出并解压。返回 {'kind','embedded','count'}"""
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if not src or not os.path.isfile(src):
        raise ValueError(T("找不到要解压的文件"))
    info = detect_archive(src)
    if not info:
        raise ValueError(T("没有在文件里找到可识别的压缩包（支持 7z / zip，或本软件生成的伪装图片）"))
    kind = info["kind"]
    wanted = engine or load_settings().get("extract_engine", ENGINE_BUILTIN)
    eng = resolve_engine(wanted) if wanted in ENGINE_ORDER else ENGINE_BUILTIN
    if eng == ENGINE_INTERNAL and kind not in ("7z", "zip"):
        # 兼容引擎解不了 rar/gz 等，若本机有外部工具则自动顶上
        for k in (ENGINE_BUILTIN, ENGINE_BANDIZIP, ENGINE_SYSTEM7Z):
            if engine_available(k):
                eng = k
                break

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
        after = _list_rel_files(out_dir)
        new_files = after - before
        count = len(new_files) if new_files else len(after)
        return {"kind": kind, "embedded": info["embedded"], "count": count}
    except Cancelled:
        if not existed:
            shutil.rmtree(out_dir, ignore_errors=True)
        raise
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def hide_file(image_path, src_path, out_path, fmt, password, progress=None, cancel=None, engine=None):
    """把 src_path 加密后追加到 image_path 末尾，写出到 out_path
    progress(frac, text)：frac 为 0~1 的总进度（None 表示不确定进度），text 为说明
    cancel: threading.Event；置位后尽快中止（压缩阶段直接结束压缩进程），并删掉写了一半的成品
    engine: 压缩程序（builtin / bandizip / system7z / internal），默认读取设置（内置 7-Zip）
    """
    from PIL import Image

    if os.path.abspath(out_path) == os.path.abspath(image_path):
        raise ValueError(T("输出文件不能覆盖原图，请换一个输出路径"))
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    with Image.open(image_path) as im:
        size = im.size
        fmt_name = im.format

    tmpdir = tempfile.mkdtemp(prefix="iv_")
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

        count = make_archive(src_path, arc, fmt, password, arch_progress, cancel=cancel, engine=engine)
        if cancel is not None and cancel.is_set():
            raise Cancelled()

        # 第二阶段：把「原图 + 加密包」分块写出（0.8 → 1.0）
        total_out = os.path.getsize(image_path) + os.path.getsize(arc)
        done = 0
        last_emit = 0.0
        with open(out_path, "wb") as fo:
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
                            progress(0.8 + 0.2 * done / total_out, T("正在写入输出图片…"))
        return {
            "count": count,
            "image_size": size,
            "image_format": fmt_name,
            "out_size": os.path.getsize(out_path),
        }
    except Cancelled:
        # 清掉写了一半的输出文件（不碰原图）
        try:
            if os.path.abspath(out_path) != os.path.abspath(image_path) and os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# 图形界面（PySide6）
# --------------------------------------------------------------------------
def run_gui():
    from PySide6.QtCore import Qt, QSize, QRectF, QPointF, QTimer, QObject, Signal, QEvent, QLocale
    from PySide6.QtGui import (
        QIcon, QPixmap, QPainter, QColor, QPen, QBrush, QPainterPath,
        QFont, QImage, QAction,
    )
    from PySide6.QtWidgets import (
        QApplication, QWidget, QFrame, QLabel, QLineEdit, QPushButton,
        QToolButton, QVBoxLayout, QHBoxLayout, QFileDialog, QMessageBox,
        QMenu, QProgressBar, QGraphicsDropShadowEffect, QSizePolicy,
        QDialog, QRadioButton, QButtonGroup, QStackedWidget,
        QScrollArea, QAbstractButton,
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
    class SettingsDialog(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setObjectName("settingsDlg")
            self.setWindowTitle(T("设置"))
            self.setModal(True)
            self.setMinimumWidth(640)
            self.setFixedSize(660, 672)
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
            outer = QVBoxLayout(self); outer.setContentsMargins(20, 14, 20, 12); outer.setSpacing(7)
            ttl = QLabel(T("设置")); ttl.setStyleSheet("font-size:17px; font-weight:800; color:%s;" % TEXT)
            sub = QLabel(T("选择压缩、解压时调用的程序。默认使用随软件内置的 7-Zip，无需安装任何解压软件。"))
            sub.setStyleSheet("font-size:11.5px; color:%s;" % MUTED)
            outer.addWidget(ttl); outer.addWidget(sub)

            # 界面语言（重启后生效）
            lang_row = QHBoxLayout(); lang_row.setContentsMargins(2, 1, 2, 1); lang_row.setSpacing(12)
            lang_lbl = QLabel(T("界面语言")); lang_lbl.setStyleSheet("font-size:12.5px; font-weight:700; color:%s; background:transparent;" % TEXT)
            lang_row.addWidget(lang_lbl)
            self.lang_group = QButtonGroup(self); self.lang_group.setExclusive(True)
            for idx, (code, native_name) in enumerate(SUPPORTED_LANGS):
                lrb = QRadioButton(native_name)
                lrb.setObjectName("radio"); lrb.setStyleSheet("font-size:12.5px; padding: 1px 0;")
                lrb.setCursor(Qt.CursorShape.PointingHandCursor)
                lrb.setChecked(code == LANG)
                self.lang_group.addButton(lrb, idx)
                lang_row.addWidget(lrb)
            lang_row.addStretch(1)
            lang_tip = QLabel(T("（切换后重启软件生效）"))
            lang_tip.setStyleSheet("font-size:10.5px; color:%s; background:transparent;" % MUTED)
            lang_row.addWidget(lang_tip)
            outer.addLayout(lang_row)

            bl = QVBoxLayout(); bl.setContentsMargins(0, 1, 0, 1); bl.setSpacing(6)

            bl.addWidget(self._build_section(T("压缩程序"), "compress_engine",
                                             T("用于 7z 压缩（图片加密、普通压缩）。zip 加密固定使用内置 AES-256 引擎，不受此项影响。")))
            bl.addWidget(self._build_section(T("解压程序"), "extract_engine",
                                             T("用于解压 7z / zip 等压缩包，以及还原伪装在图片里的内容。内置兼容引擎仅支持 7z / zip。")))
            note = QLabel(T("提示：如果所选的程序之后不可用（例如被卸载），软件会自动改用内置 7-Zip。"))
            note.setStyleSheet("font-size:11px; color:%s;" % MUTED)
            note.setWordWrap(True)
            bl.addWidget(note)
            bl.addStretch(1)
            outer.addLayout(bl, 1)

            row = QHBoxLayout(); row.addStretch(1)
            btn_cancel = small_btn(T("取消"), "circle", 92); btn_cancel.setFixedHeight(36)
            btn_cancel.clicked.connect(self.reject)
            btn_ok = QPushButton(T("保存设置")); btn_ok.setObjectName("primaryBtn")
            btn_ok.setIcon(make_icon("check_circle", "#FFFFFF", 16)); btn_ok.setIconSize(QSize(16, 16))
            btn_ok.setFixedHeight(36); btn_ok.setMinimumWidth(124)
            btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_ok.clicked.connect(self._save)
            row.addWidget(btn_cancel); row.addSpacing(6); row.addWidget(btn_ok)
            outer.addLayout(row)
            translate_tree(self)

        def _sub_text(self, kind):
            p = self.paths.get(kind)
            if kind == ENGINE_BUILTIN:
                return T("随软件自带，无需安装 · 支持 7z 多线程压缩与解压（官方 7-Zip 21.07 引擎）") if self.avail[kind] else T("未找到内置引擎文件 7za.exe，暂不可用")
            if kind == ENGINE_BANDIZIP:
                return (T("已检测到：%s") % p) if p else T("未检测到（需要本机安装 Bandizip）")
            if kind == ENGINE_SYSTEM7Z:
                return (T("已检测到：%s") % p) if p else T("未检测到（需要本机安装 7-Zip）")
            return T("使用 Python 库 py7zr / pyzipper 兜底，不依赖外部程序；速度较慢，仅支持 7z / zip")

        def _build_section(self, title, key, note):
            card = Card(title, "options")
            tip = QLabel(note); tip.setStyleSheet("font-size:10.5px; color:%s; background:transparent; border:none;" % MUTED)
            tip.setWordWrap(True)
            card.body.addWidget(tip)
            group = QButtonGroup(self)
            group.setExclusive(True)
            cur = self.cur.get(key, ENGINE_BUILTIN)
            if not self.avail.get(cur, False):
                cur = ENGINE_BUILTIN if self.avail.get(ENGINE_BUILTIN, False) else ENGINE_INTERNAL
            self.groups[key] = group
            for idx, kind in enumerate(ENGINE_ORDER):
                rb = QRadioButton(T(ENGINE_LABELS[kind]) + (T("（推荐 · 默认）") if kind == ENGINE_BUILTIN else ""))
                rb.setStyleSheet("font-size:12.5px; padding: 1px 0;")
                rb.setObjectName("radio")
                rb.setEnabled(self.avail.get(kind, False))
                rb.setChecked(kind == cur)
                rb.setCursor(Qt.CursorShape.PointingHandCursor)
                if kind == cur and not rb.isEnabled():
                    rb.setChecked(True)
                group.addButton(rb, idx)
                card.body.addWidget(rb)
                sl = QLabel(self._sub_text(kind))
                sl.setObjectName("subLbl")
                sl.setWordWrap(True)
                sl.setStyleSheet("font-size:10.5px; color:%s; background:transparent; border:none; margin-left:22px; margin-bottom:2px;" % MUTED)
                card.body.addWidget(sl)
            return card

        def _save(self):
            data = {}
            for key, group in self.groups.items():
                gid = group.checkedId()
                data[key] = ENGINE_ORDER[gid] if 0 <= gid < len(ENGINE_ORDER) else ENGINE_BUILTIN
            gid = self.lang_group.checkedId()
            if 0 <= gid < len(SUPPORTED_LANGS):
                data["language"] = SUPPORTED_LANGS[gid][0]
            else:
                data["language"] = LANG
            save_settings(data)
            self.accept()

    # ---- 密码库管理（内置，不再生成桌面 txt） ----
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
            sub = QLabel(T("密码库已内置在软件中，不再生成桌面 txt 文件；添加的密码只保存在当前电脑的用户数据目录。"))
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
                lab = QLabel(pw); lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                lab.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % TEXT)
                bcopy = QPushButton(T("复制")); bcopy.setObjectName("linkBtn"); bcopy.setFixedHeight(26)
                bcopy.setCursor(Qt.CursorShape.PointingHandCursor)
                bcopy.clicked.connect(lambda checked=False, x=pw: self._copy(x))
                bdel = QPushButton(T("删除")); bdel.setObjectName("linkBtn"); bdel.setFixedHeight(26)
                bdel.setStyleSheet("QPushButton#linkBtn { background:transparent; border:none; color:#EF4444; font-size:12px; padding:2px 8px; } QPushButton#linkBtn:hover { background:#FEF2F2; border-radius:6px; }")
                bdel.setCursor(Qt.CursorShape.PointingHandCursor)
                bdel.clicked.connect(lambda checked=False, x=pw: self._delete(x))
                rl.addWidget(lab, 1); rl.addWidget(bcopy); rl.addWidget(bdel)
                self.list_lay.addWidget(rowf)
            self.list_lay.addStretch(1)

        def _copy(self, pw):
            QApplication.clipboard().setText(pw)
            self.msg.setText(T("已复制到剪贴板"))

        def _add(self):
            pw = self.inp.text().strip()
            if not pw:
                return
            if add_password(pw):
                self.inp.clear(); self.msg.setText(T("已添加到密码库"))
            else:
                self.msg.setText(T("该密码已在密码库中"))
            self._refresh()

        def _delete(self, pw):
            if remove_password(pw):
                self.msg.setText(T("已从密码库删除"))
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

    # ---- 主窗口 ----
    class MainWindow(QWidget):
        # (result, error, out_path, mode)
        work_done = Signal(object, object, str, str)

        def __init__(self):
            super().__init__()
            self.setWindowTitle(T(APP_TITLE))
            self.setObjectName("root")
            scr = QApplication.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else None
            if avail is not None:
                w = min(1180, max(880, int(avail.width() * 0.86)))
                h = min(720, max(640, int(avail.height() * 0.88)))
            else:
                w, h = 1160, 680
            self.resize(w, h)
            self.setMinimumSize(920, 630)
            if avail is not None:
                self.move(avail.center().x() - w // 2, avail.center().y() - h // 2)
            self.setAcceptDrops(True)

            self.settings = load_settings()
            self.mode = "hide"
            # 图片加密页状态
            self.image_path = ""
            self.src_path = ""
            self._auto_out = ""
            self._custom_out = ""
            self.fmt = "7z"
            self._pw_visible = False
            # 普通压缩页状态
            self.c_src = ""
            self.c_fmt = "7z"
            self._c_auto_out = ""
            self._c_custom_out = ""
            self._c_pw_visible = False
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

            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(0)

            body = QWidget(); body.setObjectName("scrollBody")
            body.setStyleSheet("QWidget#scrollBody{background:transparent;}")
            root = QVBoxLayout(body)
            root.setContentsMargins(18, 10, 18, 4)
            root.setSpacing(6)
            outer.addWidget(body, 1)

            # ===== 顶栏 =====
            hdr = QHBoxLayout(); hdr.setContentsMargins(2, 0, 2, 0)
            lt = QVBoxLayout(); lt.setSpacing(1)
            ttl = QLabel(APP_TITLE); ttl.setStyleSheet("font-size:20px; font-weight:800; color:%s;" % TEXT)
            sub = QLabel("加密藏图 · 7z 压缩 · 解压还原，全部本地完成")
            sub.setStyleSheet("font-size:11px; color:%s;" % MUTED)
            lt.addWidget(ttl); lt.addWidget(sub)
            self.btn_gear = QToolButton()
            self.btn_gear.setIcon(make_icon("gear", "#6B7A90", 19)); self.btn_gear.setIconSize(QSize(19, 19))
            self.btn_gear.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_gear.setObjectName("iconBtn")
            self.btn_gear.setToolTip("设置（压缩 / 解压程序）· 密码库")
            self.btn_gear.clicked.connect(self.show_gear_menu)
            hdr.addLayout(lt); hdr.addStretch(1); hdr.addWidget(self.btn_gear, 0, Qt.AlignmentFlag.AlignTop)
            root.addLayout(hdr)

            # ===== 页签 =====
            tabrow = QHBoxLayout(); tabrow.setContentsMargins(2, 0, 2, 0); tabrow.setSpacing(8)
            self.tab_group = QButtonGroup(self); self.tab_group.setExclusive(True)
            self.tab_btns = {}
            for key, label in (("hide", "图片加密"), ("compress", "压缩"), ("extract", "解压")):
                b = QPushButton(label)
                b.setCheckable(True)
                b.setObjectName("tabBtn")
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setFixedHeight(30); b.setMinimumWidth(100)
                b.clicked.connect(lambda checked=False, k=key: self.switch_mode(k))
                tabrow.addWidget(b)
                self.tab_btns[key] = b
                self.tab_group.addButton(b)
            tabrow.addStretch(1)
            root.addLayout(tabrow)

            self.stack = QStackedWidget()
            self.stack.setStyleSheet("QStackedWidget{background:transparent;}")
            root.addWidget(self.stack)

            # ============ 页 1：图片加密 ============
            page_hide = QWidget()
            ph = QVBoxLayout(page_hide); ph.setContentsMargins(0, 2, 0, 0); ph.setSpacing(6)

            c1 = Card("载体图片", "image")
            row1 = QHBoxLayout(); row1.setSpacing(14)
            self.drop = DropZone("拖拽图片到此处", None, IMG_EXT)
            self.drop.clicked.connect(self.choose_image)
            self.drop.imageDropped.connect(self.set_image)
            self.preview = Preview()
            row1.addWidget(self.drop, 1)
            sep = QFrame(); sep.setFixedWidth(1); sep.setStyleSheet("background:%s; border:none;" % BORDER)
            row1.addWidget(sep)
            row1.addWidget(self.preview)
            c1.body.addLayout(row1)
            ph.addWidget(c1)

            c2 = Card("隐藏内容", "folder")
            row2 = QHBoxLayout(); row2.setSpacing(10)
            self.btn_file = small_btn("选择文件", "doc", 190)
            self.btn_folder = small_btn("选择文件夹", "folder", 190)
            self.btn_file.clicked.connect(self.choose_file)
            self.btn_folder.clicked.connect(self.choose_folder)
            row2.addWidget(self.btn_file); row2.addWidget(self.btn_folder); row2.addStretch(1)
            c2.body.addLayout(row2)
            self.filebar = QFrame(); self.filebar.setObjectName("fileBar"); self.filebar.setFixedHeight(36)
            fb = QHBoxLayout(self.filebar); fb.setContentsMargins(12, 0, 12, 0); fb.setSpacing(8)
            self._fb_icon = QLabel(); self._fb_icon.setPixmap(make_icon("doc", MUTED2, 16).pixmap(16, 16))
            self._fb_icon.setStyleSheet("background:transparent; border:none;")
            self.lbl_src = QLabel("尚未选择文件"); self.lbl_src.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % MUTED)
            fb.addStretch(1); fb.addWidget(self._fb_icon); fb.addWidget(self.lbl_src); fb.addStretch(1)
            c2.body.addWidget(self.filebar)
            ph.addWidget(c2)

            c3 = Card("密码", "lock")
            row3 = QHBoxLayout(); row3.setSpacing(10)
            self.pw_edit = QLineEdit()
            self.pw_edit.setObjectName("pwEdit")
            self.pw_edit.setPlaceholderText("输入密码")
            self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.pw_edit.setFixedHeight(34)
            self.pw_edit.addAction(make_icon("lock", MUTED2, 16), QLineEdit.ActionPosition.LeadingPosition)
            self.eye_act = self.pw_edit.addAction(make_icon("eye", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.eye_act.triggered.connect(self.toggle_pw)
            self.btn_rand = small_btn("随机生成", "dice", 150); self.btn_rand.setFixedHeight(34)
            self.btn_rand.clicked.connect(self.fill_pw)
            self.btn_lib = QPushButton("密码库")
            self.btn_lib.setIcon(make_icon("shield", BLUE, 16)); self.btn_lib.setIconSize(QSize(16, 16))
            self.btn_lib.setObjectName("linkBtn")
            self.btn_lib.setCursor(Qt.CursorShape.PointingHandCursor); self.btn_lib.setFixedHeight(34)
            self.btn_lib.clicked.connect(self.show_pw_menu)
            div = QFrame(); div.setFixedWidth(1); div.setStyleSheet("background:%s; border:none;" % BORDER)
            row3.addWidget(self.pw_edit, 1); row3.addWidget(self.btn_rand)
            row3.addWidget(div); row3.addWidget(self.btn_lib)
            c3.body.addLayout(row3)
            ph.addWidget(c3)

            c4 = Card("选项", "options")
            row4 = QHBoxLayout(); row4.setSpacing(14)
            self.card_7z = ChoiceCard("7z", "7z · 推荐（隐藏文件名）", "更高的安全性，隐藏文件名称")
            self.card_zip = ChoiceCard("zip", "zip · 通用", "更好的兼容性，文件名可见")
            self.card_7z.clicked.connect(self.select_fmt); self.card_zip.clicked.connect(self.select_fmt)
            row4.addWidget(self.card_7z, 1); row4.addWidget(self.card_zip, 1)
            c4.body.addLayout(row4)
            self.lbl_h_engine = QLabel("")
            self.lbl_h_engine.setStyleSheet("font-size:11px; color:%s; background:transparent; border:none;" % MUTED)
            c4.body.addWidget(self.lbl_h_engine)
            self.card_7z.set_selected(True)
            ph.addWidget(c4)
            ph.addStretch(1)
            self.stack.addWidget(page_hide)

            # ============ 页 2：普通压缩 ============
            page_c = QWidget()
            pc = QVBoxLayout(page_c); pc.setContentsMargins(0, 2, 0, 0); pc.setSpacing(6)

            cc1 = Card("要压缩的内容", "folder")
            rowc1 = QHBoxLayout(); rowc1.setSpacing(10)
            self.btn_c_file = small_btn("选择文件", "doc", 190)
            self.btn_c_folder = small_btn("选择文件夹", "folder", 190)
            self.btn_c_file.clicked.connect(self.choose_c_file)
            self.btn_c_folder.clicked.connect(self.choose_c_folder)
            rowc1.addWidget(self.btn_c_file); rowc1.addWidget(self.btn_c_folder); rowc1.addStretch(1)
            cc1.body.addLayout(rowc1)
            self.c_filebar = QFrame(); self.c_filebar.setObjectName("fileBar"); self.c_filebar.setFixedHeight(36)
            cfb = QHBoxLayout(self.c_filebar); cfb.setContentsMargins(12, 0, 12, 0); cfb.setSpacing(8)
            self._cb_icon = QLabel(); self._cb_icon.setPixmap(make_icon("doc", MUTED2, 16).pixmap(16, 16))
            self._cb_icon.setStyleSheet("background:transparent; border:none;")
            self.lbl_c_src = QLabel("尚未选择文件"); self.lbl_c_src.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % MUTED)
            cfb.addStretch(1); cfb.addWidget(self._cb_icon); cfb.addWidget(self.lbl_c_src); cfb.addStretch(1)
            cc1.body.addWidget(self.c_filebar)
            pc.addWidget(cc1)

            cc2 = Card("压缩选项", "options")
            rowc2 = QHBoxLayout(); rowc2.setSpacing(14)
            self.card_c7z = ChoiceCard("7z", "7z · 推荐（可隐藏文件名）", "压缩率高，支持加密并隐藏文件名称")
            self.card_czip = ChoiceCard("zip", "zip · 通用", "兼容性最好，Windows 自带解压即可打开")
            self.card_c7z.clicked.connect(self.select_c_fmt); self.card_czip.clicked.connect(self.select_c_fmt)
            rowc2.addWidget(self.card_c7z, 1); rowc2.addWidget(self.card_czip, 1)
            cc2.body.addLayout(rowc2)
            self.lbl_c_engine = QLabel("")
            self.lbl_c_engine.setStyleSheet("font-size:11px; color:%s; background:transparent; border:none;" % MUTED)
            cc2.body.addWidget(self.lbl_c_engine)
            self.card_c7z.set_selected(True)
            pc.addWidget(cc2)

            cc3 = Card("密码（可选）", "lock")
            rowc3 = QHBoxLayout(); rowc3.setSpacing(10)
            self.c_pw_edit = QLineEdit()
            self.c_pw_edit.setObjectName("pwEdit")
            self.c_pw_edit.setPlaceholderText("设置密码（可留空，留空则不加密）")
            self.c_pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.c_pw_edit.setFixedHeight(34)
            self.c_pw_edit.addAction(make_icon("lock", MUTED2, 16), QLineEdit.ActionPosition.LeadingPosition)
            self.c_eye_act = self.c_pw_edit.addAction(make_icon("eye", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.c_eye_act.triggered.connect(self.toggle_c_pw)
            self.btn_c_rand = small_btn("随机生成", "dice", 150); self.btn_c_rand.setFixedHeight(34)
            self.btn_c_rand.clicked.connect(self.fill_c_pw)
            self.btn_c_lib = QPushButton("密码库")
            self.btn_c_lib.setIcon(make_icon("shield", BLUE, 16)); self.btn_c_lib.setIconSize(QSize(16, 16))
            self.btn_c_lib.setObjectName("linkBtn")
            self.btn_c_lib.setCursor(Qt.CursorShape.PointingHandCursor); self.btn_c_lib.setFixedHeight(34)
            self.btn_c_lib.clicked.connect(lambda: self._password_menu(self.c_pw_edit, self.btn_c_lib))
            divc = QFrame(); divc.setFixedWidth(1); divc.setStyleSheet("background:%s; border:none;" % BORDER)
            rowc3.addWidget(self.c_pw_edit, 1); rowc3.addWidget(self.btn_c_rand)
            rowc3.addWidget(divc); rowc3.addWidget(self.btn_c_lib)
            cc3.body.addLayout(rowc3)
            pc.addWidget(cc3)
            pc.addStretch(1)
            self.stack.addWidget(page_c)

            # ============ 页 3：解压 ============
            page_x = QWidget()
            px = QVBoxLayout(page_x); px.setContentsMargins(0, 2, 0, 0); px.setSpacing(6)

            xc1 = Card("选择压缩包或伪装图片", "archive")
            self.xdrop = DropZone("拖拽压缩包 / 伪装图片到此处", None, None)
            self.xdrop.clicked.connect(self.choose_extract_file)
            self.xdrop.imageDropped.connect(self.set_extract_source)
            xc1.body.addWidget(self.xdrop)
            self.x_filebar = QFrame(); self.x_filebar.setObjectName("fileBar"); self.x_filebar.setFixedHeight(36)
            xfb = QHBoxLayout(self.x_filebar); xfb.setContentsMargins(12, 0, 12, 0); xfb.setSpacing(8)
            self._xb_icon = QLabel(); self._xb_icon.setPixmap(make_icon("doc", MUTED2, 16).pixmap(16, 16))
            self._xb_icon.setStyleSheet("background:transparent; border:none;")
            self.lbl_x_src = QLabel("尚未选择文件（支持 7z / zip 等，自动识别伪装图片）")
            self.lbl_x_src.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % MUTED)
            xfb.addStretch(1); xfb.addWidget(self._xb_icon); xfb.addWidget(self.lbl_x_src); xfb.addStretch(1)
            xc1.body.addWidget(self.x_filebar)
            px.addWidget(xc1)

            xc2 = Card("密码", "lock")
            rowx2 = QHBoxLayout(); rowx2.setSpacing(10)
            self.x_pw_edit = QLineEdit()
            self.x_pw_edit.setObjectName("pwEdit")
            self.x_pw_edit.setPlaceholderText("输入密码（无密码可留空）")
            self.x_pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.x_pw_edit.setFixedHeight(34)
            self.x_pw_edit.addAction(make_icon("lock", MUTED2, 16), QLineEdit.ActionPosition.LeadingPosition)
            self.x_eye_act = self.x_pw_edit.addAction(make_icon("eye", "#7C8798", 17), QLineEdit.ActionPosition.TrailingPosition)
            self.x_eye_act.triggered.connect(self.toggle_x_pw)
            self.btn_x_lib = QPushButton("密码库")
            self.btn_x_lib.setIcon(make_icon("shield", BLUE, 16)); self.btn_x_lib.setIconSize(QSize(16, 16))
            self.btn_x_lib.setObjectName("linkBtn")
            self.btn_x_lib.setCursor(Qt.CursorShape.PointingHandCursor); self.btn_x_lib.setFixedHeight(34)
            self.btn_x_lib.clicked.connect(lambda: self._password_menu(self.x_pw_edit, self.btn_x_lib))
            rowx2.addWidget(self.x_pw_edit, 1); rowx2.addWidget(self.btn_x_lib)
            xc2.body.addLayout(rowx2)
            self.lbl_x_engine = QLabel("")
            self.lbl_x_engine.setStyleSheet("font-size:11px; color:%s; background:transparent; border:none;" % MUTED)
            px.addWidget(xc2)
            px.addWidget(self.lbl_x_engine)
            px.addStretch(1)
            self.stack.addWidget(page_x)

            # ===== 进度行 =====
            rowp = QHBoxLayout(); rowp.setContentsMargins(4, 0, 4, 0); rowp.setSpacing(10)
            self.lbl_pct = QLabel("0%"); self.lbl_pct.setFixedWidth(36)
            self.lbl_pct.setStyleSheet("font-size:11px; font-weight:700; color:%s;" % BLUE)
            self.pb = QProgressBar(); self.pb.setRange(0, 100); self.pb.setValue(0); self.pb.setTextVisible(False)
            self.pb.setFixedHeight(7)
            self.lbl_state = QLabel("就绪"); self.lbl_state.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.lbl_state.setStyleSheet("font-size:11px; color:%s;" % MUTED)
            self.lbl_time = QLabel("用时 –")
            self.lbl_time.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.lbl_time.setStyleSheet("font-size:11.5px; color:%s;" % MUTED)
            rowp.addWidget(self.lbl_pct); rowp.addWidget(self.pb, 1)
            rowp.addWidget(self.lbl_time); rowp.addWidget(self.lbl_state)

            # ===== 底部：输出路径 + 开始按钮 =====
            rowb = QHBoxLayout(); rowb.setContentsMargins(2, 2, 2, 0); rowb.setSpacing(8)
            self._out_icon = QLabel(); self._out_icon.setPixmap(make_icon("folder", "#5B6B82", 18).pixmap(18, 18))
            self._out_icon.setStyleSheet("background:transparent;")
            self.out_lbl = QLabel("输出路径:"); self.out_lbl.setStyleSheet("font-size:12.5px; color:%s;" % TEXT)
            self.out_edit = QLineEdit(); self.out_edit.setObjectName("outEdit"); self.out_edit.setReadOnly(True)
            self.out_edit.setFixedHeight(34)
            self.out_edit.setPlaceholderText("选择载体图片和隐藏内容后自动生成")
            self.out_edit.installEventFilter(self)
            self.out_edit.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.out_edit.customContextMenuRequested.connect(self.show_out_menu)
            self.btn_go = QPushButton("开始加密")
            self.btn_go.setObjectName("primaryBtn")
            self.btn_go.setIcon(make_icon("shield", "#FFFFFF", 19)); self.btn_go.setIconSize(QSize(19, 19))
            self.btn_go.setFixedHeight(40); self.btn_go.setMinimumWidth(176)
            self.btn_go.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_go.clicked.connect(self.on_go)
            rowb.addWidget(self._out_icon); rowb.addWidget(self.out_lbl); rowb.addWidget(self.out_edit, 1); rowb.addSpacing(4)
            self.btn_out = small_btn("选择位置…", "folder", 112)
            self.btn_out.setMinimumHeight(34)
            self.btn_out.setToolTip("选择输出保存到哪个文件夹、叫什么名字")
            self.btn_out.clicked.connect(self._out_clicked)
            rowb.addWidget(self.btn_out); rowb.addSpacing(4); rowb.addWidget(self.btn_go)

            bottom = QWidget(); bottom.setObjectName("bottomBar")
            bottom.setStyleSheet("QWidget#bottomBar{background:transparent;}")
            bl = QVBoxLayout(bottom); bl.setContentsMargins(18, 2, 18, 10); bl.setSpacing(4)
            bl.addLayout(rowp); bl.addLayout(rowb)
            outer.addWidget(bottom)

            self.timer = QTimer(self); self.timer.timeout.connect(self._poll); self.timer.start(60)
            self.refresh_engine_labels()
            self._refresh_mode_ui()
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
            self.lbl_h_engine.setText(T("压缩程序：%s · 可在右上角 ⚙ 设置更改（zip 加密固定使用内置 AES）") % self._engine_note("compress_engine"))
            self.lbl_c_engine.setText(T("压缩程序：%s · 可在右上角 ⚙ 设置更改（zip 固定使用内置 AES）") % self._engine_note("compress_engine"))
            self.lbl_x_engine.setText(T("解压程序：%s · 可在右上角 ⚙ 设置更改") % self._engine_note("extract_engine"))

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
            self.tab_btns[key].setChecked(True)
            self.stack.setCurrentIndex({"hide": 0, "compress": 1, "extract": 2}[key])
            self.pb.setRange(0, 100); self.pb.setValue(0)
            self.lbl_pct.setText("0%"); self.lbl_time.setText(T("用时 –")); self.lbl_state.setText(T("就绪"))
            self._state_key = "idle"
            self._refresh_mode_ui()

        def _refresh_mode_ui(self):
            self.tab_btns[self.mode].setChecked(True)
            if self.mode == "hide":
                self.out_lbl.setText(T("输出路径:"))
                self.out_edit.setPlaceholderText(T("选择载体图片和隐藏内容后自动生成"))
                self.out_edit.setText(self._custom_out or self._auto_out)
                self.btn_out.setText(T("选择位置…"))
            elif self.mode == "compress":
                self.out_lbl.setText(T("输出路径:"))
                self.out_edit.setPlaceholderText(T("选择要压缩的内容后自动生成"))
                self.out_edit.setText(self._c_custom_out or self._c_auto_out)
                self.btn_out.setText(T("选择位置…"))
            else:
                self.out_lbl.setText(T("解压到:"))
                self.out_edit.setPlaceholderText(T("选择压缩包或伪装图片后自动生成"))
                self.out_edit.setText(self._x_custom_dir or self._x_auto_dir)
                self.btn_out.setText(T("选择文件夹…"))
            self.out_edit.setCursorPosition(0)
            self._set_busy_ui(False)

        # ---------- 右上角设置 / 密码库菜单 ----------
        def show_gear_menu(self):
            m = QMenu(self)
            m.setStyleSheet(MENU_QSS)
            a0 = m.addAction(T("设置（压缩 / 解压程序）…")); a0.triggered.connect(self.open_settings)
            m.addSeparator()
            a1 = m.addAction(T("密码库管理…")); a1.triggered.connect(self.edit_lib)
            m.addSeparator()
            a3 = m.addAction(T("关于")); a3.triggered.connect(self.about)
            m.exec(self.btn_gear.mapToGlobal(self.btn_gear.rect().bottomLeft()))

        def open_settings(self):
            dlg = SettingsDialog(self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.settings = load_settings()
                self.refresh_engine_labels()
                self.lbl_state.setText(T("设置已保存"))
                if self.settings.get("language") and self.settings.get("language") != LANG:
                    QMessageBox.information(self, T("提示"), T("语言设置已保存，重启软件后生效。"))

        # ---------- 密码库菜单 ----------
        def _password_menu(self, edit, btn):
            m = QMenu(self)
            m.setStyleSheet(MENU_QSS)
            pws = load_passwords()
            if pws:
                for pw in pws:
                    act = m.addAction(pw)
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
            added = add_password(pw)
            self.lbl_state.setText(T("已存入密码库") if added else T("该密码已在密码库中"))

        def save_pw(self):
            self._save_pw_from(self.pw_edit)

        def edit_lib(self):
            dlg = PasswordLibraryDialog(self)
            dlg.exec()

        def about(self):
            QMessageBox.information(self, T("关于"), T("图片伪装加密工具 · ImageVault\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库已内置在软件中，不会在桌面生成任何文件。"))

        # ---------- 图片 / 文件选择（图片加密页） ----------
        def choose_image(self):
            p, _ = QFileDialog.getOpenFileName(self, T("选择载体图片"), "",
                                               T("图片文件 (*.jpg *.jpeg *.png *.bmp *.gif *.webp *.tif *.tiff);;所有文件 (*.*)"))
            if p:
                self.set_image(p)

        def set_image(self, path):
            self.image_path = path
            self.preview.set_image(path)
            self.update_output()

        def choose_file(self):
            p, _ = QFileDialog.getOpenFileName(self, T("选择要隐藏的文件"))
            if p:
                self.set_source(p)

        def choose_folder(self):
            p = QFileDialog.getExistingDirectory(self, T("选择要隐藏的文件夹"))
            if p:
                self.set_source(p)

        def set_source(self, path):
            self.src_path = path
            name = os.path.basename(path.rstrip("\\/"))
            try:
                if os.path.isdir(path):
                    files = collect_files(path)
                    size = sum(os.path.getsize(f) for f, _ in files)
                    info = T("%d 个文件  ·  %s") % (len(files), fmt_size(size))
                    icon = "folder"
                    name = name + "  ·  " + info
                else:
                    name = "%s  ·  %s" % (name, fmt_size(os.path.getsize(path)))
                    icon = "doc"
            except OSError:
                icon = "doc"
            self._fb_icon.setPixmap(make_icon(icon, BLUE, 16).pixmap(16, 16))
            self.lbl_src.setText(name)
            self.lbl_src.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % TEXT)
            self.update_output()

        def update_output(self):
            if not self.image_path or not self.src_path:
                return
            d = os.path.dirname(self.image_path)
            src = self.src_path.rstrip("\\/")
            base = os.path.basename(src)
            stem = os.path.splitext(base)[0] if os.path.isfile(src) else base
            ext = os.path.splitext(self.image_path)[1] or ".jpg"
            out = os.path.join(d, stem + "_加密" + ext)
            i = 1
            while os.path.exists(out):
                out = os.path.join(d, "%s_加密(%d)%s" % (stem, i, ext))
                i += 1
            self._auto_out = out
            if self.mode == "hide":
                self.out_edit.setText(self._custom_out or out)
                self.out_edit.setCursorPosition(0)

        # ---------- 输出位置选择（图片加密页） ----------
        def _default_out_for(self):
            if not (self.image_path and self.src_path):
                return ""
            d = os.path.dirname(self.image_path)
            src = self.src_path.rstrip("\\/")
            base = os.path.basename(src)
            stem = os.path.splitext(base)[0] if os.path.isfile(src) else base
            ext = os.path.splitext(self.image_path)[1] or ".jpg"
            return os.path.join(d, stem + "_加密" + ext)

        def choose_output(self):
            if not (self.image_path and os.path.isfile(self.image_path)):
                QMessageBox.warning(self, T("提示"), T("请先选择载体图片")); return
            if not (self.src_path and os.path.exists(self.src_path)):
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
            self.out_edit.setText(p)
            self.out_edit.setCursorPosition(0)

        def reset_output(self):
            self._custom_out = ""
            self.update_output()
            self.out_edit.setCursorPosition(0)

        # ---------- 普通压缩页 ----------
        def choose_c_file(self):
            p, _ = QFileDialog.getOpenFileName(self, T("选择要压缩的文件"))
            if p:
                self.set_c_source(p)

        def choose_c_folder(self):
            p = QFileDialog.getExistingDirectory(self, T("选择要压缩的文件夹"))
            if p:
                self.set_c_source(p)

        def set_c_source(self, path):
            self.c_src = path
            self._c_custom_out = ""
            name = os.path.basename(path.rstrip("\\/"))
            try:
                if os.path.isdir(path):
                    files = collect_files(path)
                    size = sum(os.path.getsize(f) for f, _ in files)
                    info = T("%d 个文件  ·  %s") % (len(files), fmt_size(size))
                    icon = "folder"
                    name = name + "  ·  " + info
                else:
                    name = "%s  ·  %s" % (name, fmt_size(os.path.getsize(path)))
                    icon = "doc"
            except OSError:
                icon = "doc"
            self._cb_icon.setPixmap(make_icon(icon, BLUE, 16).pixmap(16, 16))
            self.lbl_c_src.setText(name)
            self.lbl_c_src.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % TEXT)
            self.update_c_output()

        def _default_c_out(self):
            if not self.c_src:
                return ""
            src = self.c_src.rstrip("\\/")
            base = os.path.basename(src)
            stem = os.path.splitext(base)[0] if os.path.isfile(src) else base
            d = os.path.dirname(src) or "."
            ext = ".7z" if self.c_fmt == "7z" else ".zip"
            return os.path.join(d, stem + ext)

        def update_c_output(self):
            if not self.c_src:
                return
            src = self.c_src.rstrip("\\/")
            base = os.path.basename(src)
            stem = os.path.splitext(base)[0] if os.path.isfile(src) else base
            d = os.path.dirname(src) or "."
            ext = ".7z" if self.c_fmt == "7z" else ".zip"
            out = os.path.join(d, stem + ext)
            i = 1
            while os.path.exists(out):
                out = os.path.join(d, "%s(%d)%s" % (stem, i, ext))
                i += 1
            self._c_auto_out = out
            if self.mode == "compress":
                self.out_edit.setText(self._c_custom_out or out)
                self.out_edit.setCursorPosition(0)

        def choose_c_output(self):
            if not (self.c_src and os.path.exists(self.c_src)):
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
            if os.path.isfile(self.c_src) and os.path.abspath(p) == os.path.abspath(self.c_src):
                QMessageBox.warning(self, T("提示"), T("输出不能覆盖要压缩的源文件，请换个文件名或位置")); return
            self._c_custom_out = p
            self.out_edit.setText(p)
            self.out_edit.setCursorPosition(0)

        def reset_c_output(self):
            self._c_custom_out = ""
            self.update_c_output()
            self.out_edit.setCursorPosition(0)

        def select_c_fmt(self, key):
            if self.c_fmt == key:
                return
            self.c_fmt = key
            self.card_c7z.set_selected(key == "7z")
            self.card_czip.set_selected(key == "zip")
            self._c_custom_out = ""
            self.update_c_output()

        # ---------- 解压页 ----------
        def choose_extract_file(self):
            p, _ = QFileDialog.getOpenFileName(
                self, T("选择要解压的文件"), "",
                T("压缩包或图片 (*.7z *.zip *.rar *.tar *.gz *.tgz *.xz *.bz2 *.jpg *.jpeg *.png *.bmp *.webp *.gif);;所有文件 (*.*)"))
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
                kl = {"7z": "7z", "zip": "zip", "rar": "rar", "gz": "gz", "xz": "xz", "bz2": "bz2"}.get(info["kind"], T("压缩包"))
                if info["embedded"]:
                    desc = T("伪装图片 · 内含 %s · %s") % (kl, fmt_size(info["size"]))
                    icon = "image"
                else:
                    desc = T("%s 压缩包 · %s") % (kl, fmt_size(info["size"]))
                    icon = "archive"
                color = TEXT
            else:
                desc = T("未识别到压缩包（支持 7z / zip 等）")
                icon = "doc"
                color = "#D97706"
            shown = name if len(name) <= 26 else (name[:12] + "…" + name[-11:])
            self._xb_icon.setPixmap(make_icon(icon, BLUE if info else "#D97706", 16).pixmap(16, 16))
            self.lbl_x_src.setText("%s  ·  %s" % (shown, desc))
            self.lbl_x_src.setStyleSheet("font-size:12.5px; color:%s; background:transparent; border:none;" % color)

            d = os.path.dirname(os.path.abspath(path)) or "."
            stem = os.path.splitext(name)[0]
            stem = re.sub(r"_加密(\(\d+\))?$", "", stem) or stem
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
            m.setStyleSheet(MENU_QSS)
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
            if obj is self.out_edit and ev.type() == QEvent.Type.MouseButtonRelease and ev.button() == Qt.MouseButton.LeftButton:
                r = self.out_edit.rect()
                if r.contains(ev.position().toPoint()):
                    self._out_clicked()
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
            self.card_7z.set_selected(key == "7z")
            self.card_zip.set_selected(key == "zip")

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
                b.setIcon(make_icon("stop", "#FFFFFF", 17)); b.setIconSize(QSize(17, 17))
                b.setToolTip(T("点击立即取消（也可按 Esc）"))
            else:
                b.setObjectName("primaryBtn")
                if self.mode == "hide":
                    b.setText(T("开始加密")); b.setIcon(make_icon("shield", "#FFFFFF", 19))
                elif self.mode == "compress":
                    b.setText(T("开始压缩")); b.setIcon(make_icon("archive", "#FFFFFF", 19))
                else:
                    b.setText(T("开始解压")); b.setIcon(make_icon("folder", "#FFFFFF", 19))
                b.setIconSize(QSize(19, 19))
                b.setToolTip("")
            b.setEnabled(True)
            b.style().unpolish(b); b.style().polish(b); b.update()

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
            img, src, out = self.image_path, self.src_path, self.out_edit.text().strip()
            pw = self.pw_edit.text()
            fmt = self.fmt
            if not (img and os.path.isfile(img)):
                QMessageBox.warning(self, T("提示"), T("请先选择载体图片")); return
            if not (src and os.path.exists(src)):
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
            if not pw:
                QMessageBox.warning(self, T("提示"), T("请输入密码（或点「密码库」选一个）")); return
            if len(pw) < 8:
                r = QMessageBox.question(self, T("密码太短"), T("密码少于 8 位，安全性很弱。\n仍要继续吗？"))
                if r != QMessageBox.StandardButton.Yes:
                    return

            cancel_ev = self._begin_task()
            engine = self.settings.get("compress_engine", ENGINE_BUILTIN)

            def worker():
                try:
                    res = hide_file(img, src, out, fmt, pw, self._on_progress, cancel=cancel_ev, engine=engine)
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
            if not (src and os.path.exists(src)):
                QMessageBox.warning(self, T("提示"), T("请选择要压缩的文件或文件夹")); return
            if not out:
                QMessageBox.warning(self, T("提示"), T("请先选择要压缩的内容")); return
            if os.path.isfile(src) and os.path.abspath(out) == os.path.abspath(src):
                QMessageBox.warning(self, T("提示"), T("输出不能覆盖要压缩的源文件，请换个文件名或位置")); return
            if os.path.isdir(src):
                try:
                    if os.path.commonpath([os.path.abspath(out), os.path.abspath(src)]) == os.path.abspath(src):
                        QMessageBox.warning(self, T("提示"), T("输出位置不能放在要压缩的文件夹里面，请换到外面")); return
                except ValueError:
                    pass
            if not os.path.isdir(os.path.dirname(os.path.abspath(out))):
                QMessageBox.warning(self, T("提示"), T("输出位置所在的文件夹不存在，请重新选择输出位置")); return
            if os.path.exists(out) and out != self._c_auto_out:
                r = QMessageBox.question(self, T("文件已存在"), T("输出位置已有一个同名文件：\n%s\n\n是否覆盖它？") % out)
                if r != QMessageBox.StandardButton.Yes:
                    return
            if pw and len(pw) < 8:
                r = QMessageBox.question(self, T("密码太短"), T("密码少于 8 位，安全性很弱。\n仍要继续吗？"))
                if r != QMessageBox.StandardButton.Yes:
                    return

            cancel_ev = self._begin_task()
            engine = self.settings.get("compress_engine", ENGINE_BUILTIN)

            def worker():
                try:
                    res = compress_plain(src, out, fmt, pw, self._on_progress, cancel=cancel_ev, engine=engine)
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
                r = QMessageBox.question(self, T("文件夹已有内容"), T("目标文件夹里已有文件：\n%s\n\n继续解压会用同名文件覆盖它们，是否继续？") % out)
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
                msg = (T("完成！%d 个文件已加密藏进图片\n\n用时：%.1f 秒\n输出：%s（%.1f KB）\n\n")
                       + T("还原方法：在「解压」页选择这张图片并输入密码；或改后缀 .%s 后交给 Bandizip / 7-Zip / WinRAR 解压")) % (
                    r["count"], self._elapsed, out, r["out_size"] / 1024.0, fmt)
                QMessageBox.information(self, T("完成"), msg)
                self.update_output()
            elif mode == "compress":
                msg = (T("压缩完成！共 %d 个文件\n\n用时：%.1f 秒\n输出：%s（%s）\n加密：%s\n\n")
                       + T("可在「解压」页选择该压缩包直接解压")) % (
                    r["count"], self._elapsed, out, fmt_size(r["out_size"]),
                    T("已加密") if r.get("encrypted") else T("未加密"))
                QMessageBox.information(self, T("完成"), msg)
                self.update_c_output()
            else:
                msg = T("解压完成！共 %d 个文件\n\n用时：%.1f 秒\n解压到：%s\n来源：%s") % (
                    r.get("count", 0), self._elapsed, out,
                    T("伪装图片（已从图片中还原）") if r.get("embedded") else T("压缩包"))
                QMessageBox.information(self, T("完成"), msg)
            self.lbl_state.setText(T("完成 ✓"))

    def fmt_size(n):
        if n >= 1024 * 1024:
            return "%.1f MB" % (n / 1048576.0)
        if n >= 1024:
            return "%.0f KB" % (n / 1024.0)
        return "%d B" % n

    QSS = """
    * { font-family: "Microsoft YaHei UI"; }
    QWidget#root, QDialog#settingsDlg { background: #F4F6FB; color: #1F2937; }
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
    QToolTip { background: #1F2937; color: #FFFFFF; border: none; padding: 4px 8px; font-size: 12px; }
    QScrollBar:vertical { background: transparent; width: 9px; margin: 2px 2px 2px 0; }
    QScrollBar::handle:vertical { background: #C9D3E2; border-radius: 3px; min-height: 30px; }
    QScrollBar::handle:vertical:hover { background: #AEBACE; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; background: none; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
    """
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
    app.setStyleSheet(QSS)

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

    demo_img = os.environ.get("IV_DEMO_IMAGE", "")
    demo_src = os.environ.get("IV_DEMO_SRC", "")
    demo_pw = os.environ.get("IV_DEMO_PW", "")
    if demo_img and os.path.exists(demo_img):
        win.set_image(demo_img)
    if demo_src and os.path.exists(demo_src):
        win.set_source(demo_src)
        win.set_c_source(demo_src)
    if demo_pw:
        win.pw_edit.setText(demo_pw)
    demo_csrc = os.environ.get("IV_DEMO_C_SRC", "")
    if demo_csrc and os.path.exists(demo_csrc):
        win.set_c_source(demo_csrc)
    demo_xsrc = os.environ.get("IV_DEMO_X_SRC", "")
    if demo_xsrc and os.path.exists(demo_xsrc):
        win.set_extract_source(demo_xsrc)
    if demo_pw:
        win.x_pw_edit.setText(demo_pw)
    prog = os.environ.get("IV_DEMO_PROGRESS", "")
    if prog.isdigit():
        win.pb.setValue(int(prog)); win.lbl_pct.setText("%s%%" % prog)
        win.lbl_state.setText(T("压缩加密中 (2/4)：DM_20261221005332_002.jpg"))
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
            plain2_ok, _p2 = check_tree(plain2_dir)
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
    '图片伪装加密工具 · ImageVault\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库已内置在软件中，不会在桌面生成任何文件。': 'Image Disguise Encryption · ImageVault\n\nCompress and encrypt files, then append them to the end of an image — the image still opens normally. Also supports plain 7z / zip compression and extraction.\nChoose compression / extraction programs in ⚙ Settings (top right); defaults to Built-in 7-Zip.\nThe password library is built into the app and never creates files on your Desktop.',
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
    '随软件自带，无需安装 · 支持 7z 多线程压缩与解压（官方 7-Zip 21.07 引擎）': 'Bundled, no installation needed · multi-threaded 7z compression and extraction (official 7-Zip 21.07 engine)',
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
    '密码库已内置在软件中，不再生成桌面 txt 文件；添加的密码只保存在当前电脑的用户数据目录。': "The password library is built into the app — no txt file is created on your Desktop. Added passwords are stored only in the current user's data folder on this PC.",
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
    '图片伪装加密工具 · ImageVault\n\n把文件压缩加密后追加到图片末尾，图片仍可正常打开；也支持普通 7z / zip 压缩和解压还原。\n压缩 / 解压程序可在右上角 ⚙ 设置中选择，默认使用内置 7-Zip。\n密码库已内置在软件中，不会在桌面生成任何文件。': '圖片偽裝加密工具 · ImageVault\n\n把檔案壓縮加密後追加到圖片末尾，圖片仍可正常開啟；也支援普通 7z / zip 壓縮和解壓還原。\n壓縮 / 解壓程式可在右上角 ⚙ 設定中選擇，預設使用內建 7-Zip。\n密碼庫已內建在軟體中，不會在桌面生成任何檔案。',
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
    '随软件自带，无需安装 · 支持 7z 多线程压缩与解压（官方 7-Zip 21.07 引擎）': '隨軟體自帶，無需安裝 · 支援 7z 多執行緒壓縮與解壓（官方 7-Zip 21.07 引擎）',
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
    '密码库已内置在软件中，不再生成桌面 txt 文件；添加的密码只保存在当前电脑的用户数据目录。': '密碼庫已內建在軟體中，不再生成桌面 txt 檔案；新增的密碼只儲存在當前電腦的使用者資料目錄。',
    '输入要添加的密码': '輸入要新增的密碼',
    '添加': '新增',
    '已复制到剪贴板': '已複製到剪貼簿',
    '已添加到密码库': '已新增到密碼庫',
    '已从密码库删除': '已從密碼庫刪除',
    '复制': '複製',
    '删除': '刪除',
}

if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        r = selftest(sys.argv[2])
        print(r)
        allok = all(all(v[k] for k in ("content_match", "wrong_pw_rejected", "picture_ok", "header_hidden")) for v in r.values())
        sys.exit(0 if allok else 1)
    run_gui()