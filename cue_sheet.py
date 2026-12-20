"""读取外部 CUE 曲目表，按 INDEX 01 对应的采样位置建立曲目。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from audio_tags import AUDIO_EXTS
from audio_tools import AudioError, AudioInfo, probe

OUTPUT_MARKER = ".musiclibrary-cue"
FILE_LINE = re.compile(r'FILE\s+(?:"([^"]+)"|(.+?))\s+\S+', re.I)


@dataclass(frozen=True)
class CueTrack:
    sheet: Path
    source: Path
    number: int
    title: str
    artist: str
    album: str
    year: str
    info: AudioInfo
    start: int
    end: int | None

    @property
    def duration(self) -> float:
        rate = self.info.sample_rate
        stop = self.end / rate if self.end is not None else self.info.duration
        return stop - self.start / rate


@dataclass
class _Entry:
    number: int
    title: str = ""
    artist: str = ""
    frame: int | None = None


def _read_sheet(sheet: Path) -> list[str]:
    if sheet.is_symlink() or sheet.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("不读取符号链接或超过 2 MB 的曲目表")
    raw = sheet.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16").splitlines()
    for encoding in ("utf-8-sig", "gb18030", "big5", "cp1252"):
        try:
            return raw.decode(encoding).splitlines()
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别 CUE 编码，请保存为 UTF-8")


def _local_audio(name: str, folder: Path, siblings: list[Path], protected: set[Path]) -> Path:
    # 仅引用同目录文件，不访问 CUE 指定的绝对路径、网络位置或上级目录。
    name = name.replace("\\", "/").removeprefix("./")
    if "/" in name or ":" in name or "\0" in name or not name.strip():
        basename = name.rsplit("/", 1)[-1].casefold()
        protected.update(p for p in siblings if p.name.casefold() == basename)
        raise ValueError("FILE 必须指向同目录音频")
    matches = [p for p in siblings if p.name.casefold() == name.casefold()]
    if not matches and Path(name).suffix.lower() in AUDIO_EXTS:
        # 抓轨后由 WAV 压成 APE / FLAC，曲目表可能仍写着 WAV。
        matches = [p for p in siblings if p.stem.casefold() == Path(name).stem.casefold()]
    protected.update(matches)
    if len(matches) != 1:
        raise ValueError(f"找不到唯一的同名音频 {name}")
    audio = matches[0]
    if audio.is_symlink() or audio.resolve().parent != folder or not audio.is_file():
        raise ValueError(f"只允许同目录的普通音频文件 {name}")
    return audio


def _parse(lines: list[str], references: dict[int, Path]) -> tuple[str, str, str, dict[Path, list[_Entry]]]:
    album = artist = year = ""
    groups: dict[Path, list[_Entry]] = {}
    entries = None
    current = None
    last_number = 0
    for i, line in enumerate(lines):
        parts = line.strip().split(None, 1)
        if not parts:
            continue
        key = parts[0].upper()
        value = parts[1].strip() if len(parts) > 1 else ""
        if key == "FILE":
            if i not in references or references[i] in groups:
                raise ValueError(f"第 {i + 1} 行 FILE 无效或重复")
            entries = []
            groups[references[i]] = entries
            current = None
        elif key == "TRACK":
            track = re.fullmatch(r"(\d{1,3})\s+AUDIO", value, re.I)
            if entries is None or not track or int(track[1]) <= last_number:
                raise ValueError(f"第 {i + 1} 行需要递增的音频轨号和有效 FILE")
            last_number = int(track[1])
            current = _Entry(last_number)
            entries.append(current)
        elif key == "INDEX":
            idx = re.fullmatch(r"(\d{1,2})\s+(\d{1,4}):(\d{2}):(\d{2})", value)
            if not idx or current is None or int(idx[3]) >= 60 or int(idx[4]) >= 75:
                raise ValueError(f"第 {i + 1} 行 INDEX 时间无效")
            if int(idx[1]) == 1:
                if current.frame is not None:
                    raise ValueError(f"第 {i + 1} 行 INDEX 01 重复")
                current.frame = (int(idx[2]) * 60 + int(idx[3])) * 75 + int(idx[4])
        elif key in ("TITLE", "PERFORMER"):
            value = value.strip('"').strip()
            if key == "TITLE":
                if current is None:
                    album = value
                else:
                    current.title = value
            elif current is None:
                artist = value
            else:
                current.artist = value
        elif key == "REM" and (date := re.match(r'DATE\s+"?(\d{4})', value, re.I)):
            year = date[1]
    if not groups or not all(groups.values()):
        raise ValueError("缺少 FILE 或 TRACK")
    return album, artist, year, groups


def read_tracks(sheet: Path, protected: set[Path], allowed: set[str],
                selected: set[Path] | None = None) -> list[CueTrack]:
    folder = sheet.parent.resolve()
    siblings = [p for p in folder.iterdir() if p.suffix.lower() in AUDIO_EXTS and not p.name.startswith(".")]
    # 即使索引损坏，也不让已有的原盘进入普通的移动或重命名流程。
    reserved = {p for p in siblings if p.stem.casefold() == sheet.stem.casefold()}
    references = {}
    errors = []
    try:
        lines = _read_sheet(sheet)
        for i, line in enumerate(lines):
            match = FILE_LINE.fullmatch(line.strip())
            if match:
                try:
                    references[i] = _local_audio(match[1] or match[2], folder, siblings, reserved)
                except ValueError as exc:
                    errors.append(str(exc))
        if selected is not None and not reserved.intersection(selected):
            return []
        if errors:
            raise ValueError("，".join(errors))
        album, artist, year, groups = _parse(lines, references)
        tracks = []
        for source, entries in groups.items():
            if source.suffix.lower() not in allowed or (selected is not None and source not in selected):
                continue
            info = probe(source)
            starts = []
            for entry in entries:
                if entry.frame is None:
                    raise ValueError(f"第 {entry.number} 轨缺少 INDEX 01")
                sample = (entry.frame * info.sample_rate + 37) // 75
                if sample >= round(info.duration * info.sample_rate) or (starts and sample <= starts[-1]):
                    raise ValueError(f"第 {entry.number} 轨时间越界或未递增")
                starts.append(sample)
            for entry, start, end in zip(entries, starts, starts[1:] + [None]):
                tracks.append(CueTrack(sheet, source, entry.number, entry.title,
                                       entry.artist or artist, album, year, info, start, end))
    except Exception:
        protected.update(reserved)
        raise
    protected.update(references.values())
    return tracks


def expand_cues(files: list[Path], allowed: set[str], explicit: bool,
                on_error: Callable[[Path, str], None]) -> tuple[list[Path | CueTrack], set[Path]]:
    """手选曲目只关联所选音频，手选 CUE 则读取表中全部音频。"""
    audio = {p.parent.resolve() / p.name for p in files if p.suffix.lower() != ".cue"} if explicit else set()
    sheets = {p.parent.resolve() / p.name for p in files if p.suffix.lower() == ".cue"}
    nearby = set()
    if explicit:
        for folder in {p.parent for p in audio}:
            nearby.update(p for p in folder.iterdir() if p.suffix.lower() == ".cue" and p.is_file())
    protected: set[Path] = set()
    handled: set[Path] = set()
    tasks: list[Path | CueTrack] = []
    for sheet in sorted(sheets) + sorted(nearby - sheets):
        try:
            tracks = read_tracks(sheet, protected, allowed, None if sheet in sheets else audio)
            if not tracks and sheet in sheets:
                raise ValueError("没有符合音频后缀设置的轨道")
            tasks.extend(t for t in tracks if t.source not in handled)
            handled.update(t.source for t in tracks)
        except (AudioError, ValueError, OSError) as exc:
            on_error(sheet, str(exc))
    tasks.extend(p for p in files if p.suffix.lower() != ".cue"
                 and (not protected or (p.parent.resolve() / p.name) not in protected))
    return tasks, protected
