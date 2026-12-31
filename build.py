#!/usr/bin/env python3
"""
一键打包带版本号的独立免安装 Windows EXE
自动读取 version.py 中的 __version__，输出：dist/MusicLibrary_v<版本号>.exe

用法：
  python build.py                    # 按 version.py 中的当前版本号打包
  python build.py --version 1.1.0    # 自动更新 version.py 为 1.1.0 并打包
  python build.py --sign <证书指纹>   # 使用 Windows 证书库签名并验证
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parent
VERSION_FILE = ROOT / "version.py"
ICON = ROOT / "assets" / "MusicLibrary.ico"
AUDIO_URL = "https://github.com/RyanAndArthur/Music-Synth/releases/download/v1.1.3/audio-tools.zip"
AUDIO_SHA256 = "1be8a02526a315869a5690498e50eb93dbe71f9cf88085266e552d3a6c761940"
AUDIO_FILES = ("ffmpeg.exe", "ffprobe.exe", "FFmpeg-LGPL.txt", "LAME-COPYING.txt", "LAME-LICENSE.txt")


def prepare_tools(work: Path, archive: Path | None) -> Path:
    """CI 使用同一次构建的工具包。本地首次打包下载并校验已发布的工具包。"""
    if archive is None:
        archive = work / f"audio-tools-{AUDIO_SHA256[:12]}.zip"
        if not archive.is_file():
            print("正在下载 Windows 音频打包工具…")
            with urlopen(AUDIO_URL, timeout=90) as response:
                data = response.read()
            if hashlib.sha256(data).hexdigest() != AUDIO_SHA256:
                raise ValueError("音频工具下载校验失败")
            archive.write_bytes(data)
        elif hashlib.sha256(archive.read_bytes()).hexdigest() != AUDIO_SHA256:
            raise ValueError("音频工具校验失败。自行编译时请通过 --audio-tools 指定工具包")
    folder = work / "audio"
    with ZipFile(archive) as bundle:
        for name in AUDIO_FILES:
            bundle.extract(name, folder)
    return folder


def read_version() -> tuple[str, str]:
    ns: dict[str, str] = {}
    exec(VERSION_FILE.read_text(encoding="utf-8"), ns)
    return ns.get("APP_NAME", "MusicLibrary"), ns.get("__version__", "1.0.0")


def update_version(new_ver: str) -> None:
    clean_ver = new_ver.lstrip("vV").strip()
    if not re.match(r"^\d+\.\d+\.\d+(?:[-.\w]+)?$", clean_ver):
        raise ValueError(f"无效版本号格式：{new_ver}（示例：1.0.0 或 1.1.0）")
    text = VERSION_FILE.read_text(encoding="utf-8")
    updated = re.sub(r'__version__\s*=\s*["\'][^"\']+["\']', f'__version__ = "{clean_ver}"', text)
    VERSION_FILE.write_text(updated, encoding="utf-8")


def certificate_thumbprint(value: str) -> str:
    # 证书管理器复制出的指纹可能带空格和从左到右标记。
    thumbprint = "".join(value.replace("\u200e", "").split()).upper()
    if not re.fullmatch(r"[0-9A-F]{40}", thumbprint):
        raise argparse.ArgumentTypeError("请输入证书的 40 位 SHA-1 指纹")
    return thumbprint


def sign_and_verify(tool: str, exe: Path, thumbprint: str, timestamp_url: str) -> None:
    # /sha1 仅用于在当前用户的 My 证书库中选择证书。文件和时间戳都使用 SHA-256。
    subprocess.run([
        tool, "sign", "/sha1", thumbprint, "/fd", "SHA256",
        "/tr", timestamp_url, "/td", "SHA256", str(exe),
    ], check=True)
    subprocess.run([tool, "verify", "/pa", "/tw", "/v", str(exe)], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="打包带版本号的 MusicLibrary Windows EXE")
    parser.add_argument("--version", help="可选：先更新 version.py 中的版本号再打包（如 1.1.0）")
    parser.add_argument("--sign", metavar="THUMBPRINT", type=certificate_thumbprint,
                        help="使用当前用户个人证书库中的代码签名证书，指定 SHA-1 指纹")
    parser.add_argument("--timestamp-url", default="http://timestamp.digicert.com",
                        help="签名时使用的 RFC 3161 时间戳服务地址")
    parser.add_argument("--audio-tools", type=Path, help="可信的自编译 audio-tools.zip 路径")
    args = parser.parse_args()

    if sys.platform != "win32":
        parser.error("请在 Windows 上打包，PyInstaller 不支持跨平台生成 Windows EXE")
    if not ICON.is_file():
        parser.error(f"找不到应用图标 {ICON}")
    if args.sign:
        signtool = shutil.which("signtool.exe")
        if not signtool:
            parser.error("找不到 signtool.exe，请安装 Windows SDK 并将签名工具目录加入 PATH")

    if args.version:
        update_version(args.version)

    app_name, ver = read_version()
    exe_name = f"{app_name}_v{ver}"

    print("=" * 60)
    print(f"  Building {exe_name}.exe (v{ver})")
    print("=" * 60)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--noupx",
        "--icon", str(ICON),
        "--add-data", f"{ICON}:assets",
        "--name",
        exe_name,
        "--collect-data",
        "customtkinter",
        "--collect-all",
        "pypinyin",
        "--collect-all",
        "certifi",
        "--hidden-import",
        "mutagen.id3",
        "--hidden-import",
        "mutagen.flac",
        "--workpath",
        str(ROOT / "build"),
        "--specpath",
        str(ROOT / "build"),
    ]

    # 仅在请求的所有步骤均成功后替换 dist 中的成品。
    out_exe = ROOT / "dist" / f"{exe_name}.exe"
    work = ROOT / "build"
    work.mkdir(exist_ok=True)
    try:
        audio = prepare_tools(work, args.audio_tools)
        for name in AUDIO_FILES:
            cmd.extend(["--add-data", f"{audio / name}:audio"])
        with TemporaryDirectory(dir=work) as staging:
            cmd.extend(["--distpath", staging, str(ROOT / "gui_app.py")])
            subprocess.run(cmd, cwd=ROOT, check=True)
            exe = Path(staging) / out_exe.name
            if args.sign:
                sign_and_verify(signtool, exe, args.sign, args.timestamp_url)
            out_exe.parent.mkdir(exist_ok=True)
            exe.replace(out_exe)
    except (OSError, subprocess.CalledProcessError, BadZipFile, KeyError, ValueError) as exc:
        print(f"[ERROR] 打包或签名失败，未更新 dist 产物。{exc}", file=sys.stderr)
        return 1

    size_mb = out_exe.stat().st_size / (1024 * 1024)
    status = "已签名并验证" if args.sign else "未签名，Windows 可能显示未知发布者"
    print(f"\n[OK] {out_exe} ({size_mb:.2f} MB) [{status}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
