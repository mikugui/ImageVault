# 第三方组件与许可说明 / Third-Party Notices

本项目自身采用仓库根目录 `LICENSE` 中的非商业 Source-Available 许可；该许可**不改变、也不限制**下列第三方组件原本的许可条款。发布或再分发本软件（含 `FilePack.exe`、`FilePack-v2.8.0-win64.exe`）时，请同时保留本说明与 `7-Zip-LICENSE.txt`。

## 1. 随包内置的 7-Zip Extra 26.06（`7za.exe`）

- 文件：`7za.exe`（x64，来自官方 7-Zip 26.06 Extra 包 `7z2606-extra.7z`，2026-11-06 发布，未修改）。
- SHA-256：`DD3757F31C97E33776F2590317D4FB12F2DA075DB3DBB1E3F94D0F2A01D84FFA`
- 许可：主许可为 **GNU LGPL 2.1 或更高版本**；部分代码采用 **BSD 3-Clause**（含 LZFSE / ZSTD 相关代码）与 **BSD 2-Clause**（XXH64 相关代码）。7-Zip Extra 中的 `7za.exe` 不包含 unRAR 解压引擎，因此不附带 unRAR 限制；若未来改用含 `7z.dll` 的完整包，则需另外遵守 unRAR license restriction。
- 官方许可全文见 `7-Zip-LICENSE.txt`（取自 `7z2606-extra.7z` 内的 `License.txt`）。
- 项目主页：<https://www.7-zip.org/> ；发布页：<https://github.com/ip7z/7zip/releases/tag/26.06>

## 2. Python 第三方库（源码运行与打包内置）

| 组件 | 用途 | 许可 |
|---|---|---|
| PySide6 / Qt for Python | 图形界面 | LGPL-3.0（及 Qt 第三方组件各自许可） |
| Pillow | 图片读取与预览 | MIT-CMU / HPND |
| py7zr | 兼容 7z 引擎（可选回退） | LGPL-2.1-or-later |
| pyzipper | 兼容 ZIP（AES）引擎 | MIT |
| pycryptodomex | 旧版主密码密码库的一次性恢复（AES-256-GCM / PBKDF2）及部分兼容逻辑；当前密码库由 Windows DPAPI 保护 | BSD-2-Clause / Public Domain 等（见其 `LICENSE.rst`） |

上述库均以未修改形式随 PyInstaller 打包（或由用户通过 `requirements.txt` 安装），其著作权归各自作者所有。各库完整许可文本可在对应 Python 包安装目录或官方仓库中查看。