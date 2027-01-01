"""
便携式配置管理模块（兼容源码运行与 PyInstaller 单文件 .exe 打包）
在任意新电脑上双击 .exe 时，自动在 .exe 同级目录读取或初始化 config.yaml。
"""

from __future__ import annotations

import copy
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from audio_tags import AUDIO_EXTS, LEGACY_EXTS
from audio_tools import DEFAULT_BITRATE
from scrape_sources import DEFAULT_SOURCES, PROVIDERS

MAX_SCRAPE_WORKERS = 64


def recommended_workers() -> int:
    """联网以等待为主。保留单站并发和请求配额，避免仅按机器规格放大单站压力。"""
    return min(32, max(12, (os.cpu_count() or 6) * 2))


DEFAULT_SCRAPE_WORKERS = recommended_workers()

DEFAULT_CONFIG: dict[str, Any] = {
    "paths": {
        "input": "input",
        "library": "library",
        "unmatched": "unmatched",
        "database": "library.db",
    },
    "naming": {
        "pattern": "{artist} - {title}",
        "per_song_folder": True,
        "artist_folder": False,
        "artist_threshold": 5,
        "upgrade_mode": "manual",
    },
    "organize": {
        "supported_extensions": list(AUDIO_EXTS),
        "split_cue": True,
        "recursive_scan": True,
        "save_to_source_dir": False,
        "compress_audio": False,
        "bitrate_kbps": DEFAULT_BITRATE,
        "verify_duration": True,
        "max_duration_diff_sec": 10.0,
        "move_source": True,
        "move_unmatched": True,
        "conflict_policy": "skip",
        "scrape_workers": DEFAULT_SCRAPE_WORKERS,
        "parallel_sources": True,
        "audio_workers": 0,
        "scrape_sources": copy.deepcopy(DEFAULT_SOURCES),
        "request_delay_sec": 0.35,
        "write_audio_tags": True,
        "save_cover_file": False,
    },
    "ui": {
        "appearance_mode": "Dark",
    },
}


def get_app_dir() -> Path:
    """获取程序运行目录：打包为 .exe 时返回 .exe 所在目录，源码运行时返回脚本所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def load_or_init_config(config_path: Path | None = None) -> tuple[dict[str, Any], Path]:
    cfg_file = config_path or (get_app_dir() / "config.yaml")
    if cfg_file.is_file():
        raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict) or any(
            key in raw and not isinstance(raw[key], dict) for key in DEFAULT_CONFIG
        ):
            raise ValueError("配置应按 paths、naming、organize 和 ui 分组。")
        merged = deep_merge(DEFAULT_CONFIG, raw)
        # 仅迁移旧版默认列表。保存过分轨设置的配置采用用户当前指定的后缀。
        old = raw.get("organize") or {}
        if "split_cue" not in old and set(old.get("supported_extensions") or ()) == set(LEGACY_EXTS):
            merged["organize"]["supported_extensions"] = list(AUDIO_EXTS)
        # 升级旧版四源列表时只附加关闭的选项，保留现有名称、顺序、触发条件与开关。
        sources = merged["organize"].get("scrape_sources")
        if isinstance(sources, list) and all(isinstance(s, dict) for s in sources):
            if all(any(s.get("key", s.get("kind")) == key for s in sources) for key in ("ne", "kg", "it", "lr")):
                for key in ("dz", "mb", "qq"):
                    item = PROVIDERS[key]
                    if not any(s.get("key", s.get("kind")) == key or s.get("url") == item["url"]
                               or str(s.get("name")).strip().casefold() == item["name"].casefold()
                               for s in sources):
                        sources.append(copy.deepcopy(item))
        return merged, cfg_file

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    save_config(cfg, cfg_file)
    return cfg, cfg_file


def save_config(cfg: dict[str, Any], config_path: Path | None = None) -> Path:
    cfg_file = config_path or (get_app_dir() / "config.yaml")
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# MusicLibrary 音乐曲库整理与检索配置\n"
        "# 支持绝对路径（如 D:/MusicLibrary/input）或相对路径（相对程序所在目录）\n\n"
    )
    body = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, indent=2)
    # 设置页一次提交多个分组。写入中断时保留上一次可用配置。
    with tempfile.NamedTemporaryFile(dir=cfg_file.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        staged.write_text(header + body, encoding="utf-8")
        os.replace(staged, cfg_file)
    finally:
        staged.unlink(missing_ok=True)
    return cfg_file


def resolve_app_path(raw: str, base_dir: Path | None = None) -> Path:
    p = Path(str(raw).strip())
    if p.is_absolute():
        return p
    return (base_dir or get_app_dir()) / p
