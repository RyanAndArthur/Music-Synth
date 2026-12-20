#!/usr/bin/env python3
"""
一键打包带版本号的独立免安装 Windows EXE
自动读取 version.py 中的 __version__，输出：dist/MusicLibrary_v<版本号>.exe

用法：
  python build.py                    # 按 version.py 中的当前版本号打包
  python build.py --version 1.1.0    # 自动更新 version.py 为 1.1.0 并打包
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERSION_FILE = ROOT / "version.py"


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


def main() -> int:
    parser = argparse.ArgumentParser(description="打包带版本号的 MusicLibrary Windows EXE")
    parser.add_argument("--version", help="可选：先更新 version.py 中的版本号再打包（如 1.1.0）")
    args = parser.parse_args()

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
        "--name",
        exe_name,
        "--collect-data",
        "customtkinter",
        "--collect-all",
        "certifi",
        "--hidden-import",
        "mutagen.id3",
        "--hidden-import",
        "mutagen.flac",
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(ROOT / "build"),
        "--specpath",
        str(ROOT / "build"),
        str(ROOT / "gui_app.py"),
    ]
    res = subprocess.run(cmd, cwd=str(ROOT))
    if res.returncode != 0:
        return res.returncode

    out_exe = ROOT / "dist" / f"{exe_name}.exe"
    if out_exe.is_file():
        size_mb = out_exe.stat().st_size / (1024 * 1024)
        print(f"\n[OK] 打包完成：{out_exe} ({size_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
