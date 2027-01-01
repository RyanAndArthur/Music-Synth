"""目录规则和智能归档。迁移只处理当前曲库内已索引的文件，不联网。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from audio_tags import AUDIO_EXTS


MODES = {
    "flat": "直接平铺",
    "artist": "按歌手",
    "letter": "按首字母",
    "both": "首字母 + 歌手",
    "smart": "智能混合",
}


def archive_mode(naming: dict[str, Any]) -> str:
    mode = naming.get("archive_mode")
    if mode is None:
        return "artist" if naming.get("artist_folder") else "flat"
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"不支持的归档方式：{mode}")
    return mode


@lru_cache(maxsize=8192)
def sanitize_filename(name: str) -> str:
    """Windows 安全文件名，多位歌手斜杠替换为顿号。"""
    s = name.replace("/", "、").replace("\\", "、")
    s = re.sub(r'[:*?"<>|]+', " ", re.sub(r"[\x00-\x1f]", " ", s))
    s = re.sub(r"\s+", " ", s).strip(" .")
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]) *(?:\.|$)", s, re.I):
        s = "_" + s
    return s or "Unknown"


@lru_cache(maxsize=8192)
def artist_name(artist: str, primary: str = "") -> str:
    """优先采用音源提供的第一位歌手，保持 AC/DC 等名称完整。"""
    first = (
        primary.strip()
        or re.split(r"[/、&＆;；，,]|\s+(?:feat\.?|ft\.?)\s+", artist or "", maxsplit=1, flags=re.I)[0]
    )
    name = sanitize_filename(first)
    return "未知歌手" if name.casefold() in ("unknown", "unknown artist", "未知") else name


def artist_directory(meta: Any) -> str:
    return artist_name(meta.artist, meta.primary_artist or "")


@lru_cache(maxsize=8192)
def artist_initial(artist: str) -> str:
    """中文取拼音首字母，字母统一大写，数字、符号分别归组。"""
    name = artist.strip()
    if not name or name == "未知歌手":
        return "其他"
    first = unicodedata.normalize("NFKD", name[0])[0]
    if first.isdecimal():
        return "0-9"
    if unicodedata.name(first, "").startswith("CJK UNIFIED IDEOGRAPH"):
        # 不按拼音分组的曲库不必加载读音词典。
        from pypinyin import Style, lazy_pinyin

        first = lazy_pinyin(name[:4], style=Style.FIRST_LETTER)[0]
    initial = first.upper()
    return initial if len(initial) == 1 and "A" <= initial <= "Z" else "其他"


def archive_path(
    root: Path, meta: Any, name: str, suffix: str, by_artist: bool | str, per_song: bool, *, promoted: bool = False
) -> Path:
    """兼容旧版 by_artist 布尔参数。预览传入 promoted，实际入库读取现有目录。"""
    mode = by_artist if isinstance(by_artist, str) else ("artist" if by_artist else "flat")
    if mode != "flat":
        artist = artist_directory(meta)
        if mode in {"letter", "both", "smart"}:
            root /= artist_initial(artist)
        if mode in {"artist", "both"} or (mode == "smart" and promoted):
            root /= artist
    if per_song:
        root /= name
    return root / f"{name}{suffix}"


def alternate_json_path(audio: Path) -> Path:
    ext = audio.suffix[1:].lower() or "alt"
    return audio.with_name(f"{audio.stem} ({ext}).json")


@dataclass(frozen=True)
class UpgradePlan:
    artist: str
    target: Path
    count: int
    moves: tuple[tuple[Path, Path], ...]
    threshold: int
    stamps: tuple[tuple[int, int, int], ...]


def _plans(conn: sqlite3.Connection, root: Path, threshold: int, artists: set[str] | None) -> list[UpgradePlan]:
    """通过歌手索引先筛选数量达标者，只检查这些歌手在选定曲库内的有效文件。"""
    if type(threshold) is not int or threshold < 2:
        raise ValueError("歌手独立建目录的门槛至少为 2 首")
    if artists is None:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT archive_artist FROM songs GROUP BY archive_artist HAVING COUNT(*) >= ?", (threshold,)
            )
        ]
    else:
        names = sorted(artists)
    plans = []
    for artist in names:
        if not artist or artist == "未知歌手" or artist != sanitize_filename(artist):
            continue
        letter = root / artist_initial(artist)
        target = letter / artist
        rows = conn.execute(
            "SELECT audio_path FROM songs WHERE archive_artist = ? ORDER BY audio_path", (artist,)
        ).fetchall()
        if len(rows) < threshold or all(row[0].startswith(str(target) + os.sep) for row in rows):
            continue
        count = 0
        moves, stamps = [], []
        for row in rows:
            source = Path(row[0])
            if source.suffix.lower() not in AUDIO_EXTS:
                continue
            folder = source.parent
            # 只识别程序使用的四种目录布局。若原来每歌有独立目录，保留这一层。
            if folder in (target, root, root / artist, letter):
                dest = target / source.name
            elif folder.name == source.stem and folder.parent in (target, root, root / artist, letter):
                dest = target / folder.name / source.name
            else:
                continue
            try:
                if not source.is_file() or source.resolve() != source:
                    continue
                stat = source.stat()
            except FileNotFoundError:
                continue
            count += 1
            if source != dest:
                stamps.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
                moves.append((source, dest))
        if count >= threshold and moves:
            plans.append(UpgradePlan(artist, target, count, tuple(moves), threshold, tuple(stamps)))
    return plans


def preview_upgrades(
    db_path: Path, library_dir: Path, threshold: int, *, artists: set[str] | None = None
) -> list[UpgradePlan]:
    """只生成待升级歌手和文件清单。没有索引时不创建空库。"""
    if not db_path.is_file() or not library_dir.is_dir():
        return []
    from db import connect_db

    with closing(connect_db(db_path)) as conn:
        return _plans(conn, library_dir.resolve(), threshold, artists)


def _rename_exclusive(source: Path, target: Path) -> None:
    """迁移始终位于同一曲库，Windows 的 rename 已有禁止覆盖语义。"""
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target)
        try:
            source.unlink()
        except OSError:
            target.unlink()
            raise


def _sidecar(source: Path, indexed: str, ext: str) -> Path | None:
    """旧版索引可能存有绝对路径，禁止移动同目录内无关的文件。"""
    path = Path(indexed) if indexed else source.with_suffix(ext)
    allowed = {source.with_suffix(ext)}
    if ext == ".json":
        allowed.add(alternate_json_path(source))
        if source.parent.name == source.stem:
            allowed.add(source.parent / "info.json")
    if path not in allowed or path.is_symlink():
        raise ValueError(f"索引指向非配套文件，未移动：{path}")
    if not path.is_file():
        return None
    if ext == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or data.get("audio_file") not in (None, "", source.name)
            or (not data.get("audio_file") and data.get("unified_name") != source.stem)
        ):
            raise ValueError(f"配套记录与歌曲不符，未移动：{path}")
    return path


def _move_files(conn: sqlite3.Connection, root: Path, plans: list[UpgradePlan]) -> int:
    """先完整核实目标、配套文件和索引，再逐一迁移。失败时反向恢复。"""
    files: dict[Path, Path] = {}
    targets: set[str] = set()
    moving = {source for plan in plans for source, _ in plan.moves}
    updates = []
    for plan in plans:
        for source, dest in plan.moves:
            row = conn.execute(
                "SELECT id, info_path, lrc_path FROM songs WHERE audio_path = ?", (str(source),)
            ).fetchone()
            if conn.execute("SELECT 1 FROM songs WHERE LOWER(audio_path) = LOWER(?)", (str(dest),)).fetchone():
                raise FileExistsError(f"目标已在索引中：{dest}")
            companions = [source.with_suffix(ext) for ext in (".jpg", ".png")]
            if source.suffix.lower() == ".wv":
                companions.append(source.with_suffix(".wvc"))
            new_paths = []
            for col, ext in (("info_path", ".json"), ("lrc_path", ".lrc")):
                path = _sidecar(source, row[col], ext)
                if path:
                    companions.append(path)
                    new_paths.append(str(dest.parent / path.name))
                else:
                    new_paths.append("")
            # 仅升级部分歌手时，不能带走其他同名曲目正在使用的歌词和封面。
            for candidate in conn.execute("SELECT audio_path FROM songs WHERE unified_name=?", (source.stem,)):
                other = Path(candidate[0])
                if (
                    other not in moving
                    and other.with_suffix("") == source.with_suffix("")
                    and other.is_file()
                    and any(p.is_file() and p.suffix in {".lrc", ".jpg", ".png"} for p in companions)
                ):
                    raise ValueError(f"另有同名文件共用配套文件，未移动：{other}")
            for path in (source, *companions):
                if path != source and not path.is_file():
                    continue
                target = dest.parent / path.name
                if path in files and files[path] == target:
                    continue  # 同名多格式可以共用歌词和封面。
                if path in files or path.resolve() != path or target.parent.resolve() != target.parent:
                    raise ValueError(f"路径不明确或含符号链接，未移动：{path}")
                key = str(target).casefold()
                if key in targets or os.path.lexists(target):
                    raise FileExistsError(f"目标重名，未覆盖：{target}")
                targets.add(key)
                files[path] = target
            updates.append((str(dest), str(dest.parent), *new_paths, bool(new_paths[1]), row["id"]))

    moved: list[tuple[Path, Path]] = []
    created = set()
    try:
        for source, dest in files.items():
            parent = dest.parent
            while parent != root and not parent.exists():
                created.add(parent)
                parent = parent.parent
            dest.parent.mkdir(parents=True, exist_ok=True)
            _rename_exclusive(source, dest)
            moved.append((source, dest))
        conn.executemany(
            "UPDATE songs SET audio_path=?, folder_path=?, info_path=?, lrc_path=?, has_lrc=? WHERE id=?", updates
        )
        conn.commit()
    except BaseException as exc:
        recovery_errors = []
        for old, new in reversed(moved):
            try:
                _rename_exclusive(new, old)
            except OSError as error:
                recovery_errors.append(str(error))
        _remove_empty(created)
        if recovery_errors:
            raise OSError("回退遇到文件占用，请检查：" + " / ".join(recovery_errors)) from exc
        raise
    old_dirs = {folder for source in files for folder in source.parents if root in folder.parents}
    _remove_empty(old_dirs)
    return len(updates)


def _remove_empty(dirs: set[Path]) -> None:
    for folder in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass  # 不删除包含其他文件的目录。


def apply_upgrades(db_path: Path, library_dir: Path, plans: list[UpgradePlan]) -> int:
    """重验预览，保证只移动已确认的歌曲。索引与文件按同一份清单更新。"""
    if not plans:
        return 0
    from db import connect_db

    root = library_dir.resolve(strict=True)
    with closing(connect_db(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _plans(conn, root, plans[0].threshold, {p.artist for p in plans})
        if current != sorted(plans, key=lambda p: p.artist):
            raise ValueError("曲库已变化，请重新预览后再升级")
        return _move_files(conn, root, current)
