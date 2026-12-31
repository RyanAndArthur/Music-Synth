#!/usr/bin/env python3
"""
独立音乐曲库整理与统一命名入库工具 (MusicLibrary v1.1.0+)
功能：
  1. 支持递归扫描 input/ 目录中的散乱歌曲（结合文件名清洗 + 原音频内嵌标签兜底检索）
  2. 多源联网检索（网易云音乐 / 酷狗音乐 / LRCLIB / iTunes），内置「歌曲总时长 + LRC 歌词时间轴」双重时长校验，严防剪辑版/Live版/同名异曲错配歌词
  3. 支持三种目录模式：
     - 保存到源目录 (save_to_source_dir=True)：只需选 input，直接在每首歌原所在文件夹重命名并生成同名 .lrc / .json / .jpg
     - 独立子文件夹 (per_song_folder=True)：归档至 library/<歌手 - 歌名>/
     - 单目录平铺 (per_song_folder=False)：全部平铺归档至 library/
  4. 支持常见有损与无损音频的标签写入，具备断网防误移保护与单曲异常隔离
"""

from __future__ import annotations

import argparse
import base64
import copy
import dataclasses
import difflib
import json
import os
import re
import shutil
import stat
import time
import wave
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import BoundedSemaphore, Event
from typing import Any

import requests
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from app_config import DEFAULT_SCRAPE_WORKERS, MAX_SCRAPE_WORKERS
from audio_tags import AUDIO_EXTS, FORMATS, read_embedded, write_embedded
from audio_tools import ArchiveCopy, AudioError, BITRATES, DEFAULT_BITRATE, probe
from cue_sheet import CueTrack, OUTPUT_MARKER, expand_cues
from db import connect_db, duplicate_candidates, rebuild_index_from_library, upsert_song
from scrape_pool import Cover, ScrapePool, ScrapeSession

console = Console()
BASE_DIR = Path(__file__).resolve().parent

LEADING_INDEX_RE = re.compile(r"^\s*(?:\[\d+\]|\(\d+\)|\d{1,4})\s*[\.\-_、\s]\s*")
WIN_DUP_SUFFIX_RE = re.compile(r"(?:\s*-\s*副本|\s*_副本|\s*\(\d{1,2}\))+$", re.IGNORECASE)
BRACKET_NOISE_RE = re.compile(
    r"[\(\[（【](?:官方版|完整版|高清|无损|flac|320k|128k|hq|sq|mv|歌词版|高音质|正版|原版)[\)\]）】]",
    re.IGNORECASE,
)
GENERIC_FILENAME_RE = re.compile(
    r"^(?:track|audio|music|song|record|recording|aud|vid|file|未知|录音|音频|曲目)?[\s_\-\d]*$",
    re.IGNORECASE,
)
HYPHENATED_ARTIST_RE = re.compile(
    r"^(?:[a-zA-Z]-[a-zA-Z0-9]{2,}|jay-z|g-dragon|a-lin|t-ara|ne-yo|yo-yo|alt-j|blink-182)$",
    re.IGNORECASE,
)
INVALID_WIN_CHARS_RE = re.compile(r'[\\/:*?"<>|]+')
LRC_TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[\.:](\d{1,3}))?\]")

NETEASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://music.163.com/",
}
GENERIC_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
}

ITUNES_GENRE_MAP = {
    "mandopop": "华语流行",
    "cantopop": "粤语流行",
    "c-pop": "华语流行",
    "pop": "流行",
    "rock": "摇滚",
    "folk": "民谣",
    "singer/songwriter": "民谣",
    "hip-hop/rap": "说唱",
    "hip-hop": "说唱",
    "rap": "说唱",
    "electronic": "电子",
    "dance": "电音/舞曲",
    "r&b/soul": "R&B",
    "soundtrack": "影视原声",
    "anime": "二次元/动漫",
    "jazz": "爵士",
    "classical": "古典",
    "country": "乡村",
    "metal": "金属",
    "alternative": "另类/独立",
    "indie pop": "独立流行",
    "j-pop": "日语流行",
    "k-pop": "韩语流行",
}

KEEP_NETEASE_TAGS = {
    "流行", "摇滚", "民谣", "电子", "舞曲", "说唱", "轻音乐", "爵士", "乡村",
    "R&B/Soul", "古典", "民族", "英伦", "金属", "朋克", "蓝调", "雷鬼", "古风",
    "怀旧", "清新", "浪漫", "伤感", "治愈", "放松", "孤独", "感动", "兴奋",
    "快乐", "安静", "思念", "影视原声", "ACG", "校园", "综艺", "华语", "欧美",
    "日语", "韩语", "粤语", "网络歌曲", "DJ",
}


@dataclasses.dataclass
class SongMetadata:
    title: str
    artist: str
    album: str = ""
    release_year: str = ""
    duration_ms: int = 0
    cover_url: str = ""
    synced_lyrics: str = ""
    plain_lyrics: str = ""
    styles: list[str] = dataclasses.field(default_factory=list)
    language: str = ""
    source: str = ""
    lyric_source: str = ""
    source_id: str = ""
    match_score: float = 0.0
    primary_artist: str = ""
    track_number: int = 0


@dataclasses.dataclass
class DurationRejection:
    title: str
    artist: str
    cand_duration_ms: int
    source: str
    diff_ms: int


@dataclasses.dataclass
class _ScrapeResult:
    source_stat: os.stat_result
    duration_ms: int
    match: tuple[SongMetadata | None, str, bool, str]
    cover: Cover | None
    rate_limited: bool


@dataclasses.dataclass
class _LocalMatch:
    source_stat: os.stat_result
    record: dict[str, Any]
    files: dict[Path, os.stat_result]


def fmt_ms(ms: int) -> str:
    if ms <= 0:
        return "未知"
    sec = int(round(ms / 1000.0))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(f"未找到配置文件: {config_path}")
    return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}


def normalize_text(text: str) -> str:
    text = text.lower().strip()
    return re.sub(r"[\s\-_·•,，。!！?？'\"`~()（）\[\]【】]+", "", text)


def similarity(a: str, b: str) -> float:
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return 0.88
    return difflib.SequenceMatcher(None, na, nb).ratio()


def sanitize_filename(name: str) -> str:
    """将歌名/歌手转换为 Windows 安全文件名（多位歌手斜杠替换为顿号）。"""
    s = name.replace("/", "、").replace("\\", "、")
    s = INVALID_WIN_CHARS_RE.sub(" ", re.sub(r"[\x00-\x1f]", " ", s))
    s = re.sub(r"\s+", " ", s).strip(" .")
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]) *(?:\.|$)", s, re.I):
        s = "_" + s
    return s or "Unknown"


def parse_song_name(raw_name: str) -> tuple[str, str]:
    """清洗文件名，拆出 (part1, part2)，兼容 '001.歌名 - 歌手' 与 '歌手 - 歌名'。"""
    name = raw_name.strip()
    name = WIN_DUP_SUFFIX_RE.sub("", name).strip()
    name = LEADING_INDEX_RE.sub("", name)
    name = BRACKET_NOISE_RE.sub("", name).strip()
    name = WIN_DUP_SUFFIX_RE.sub("", name).strip()

    for sep in (" - ", " – ", " — "):
        if sep in name:
            parts = [p.strip() for p in name.split(sep, 1)]
            if parts[0] and parts[1]:
                return parts[0], parts[1]

    if HYPHENATED_ARTIST_RE.match(name):
        return name, ""

    for sep in ("-", "_"):
        if sep in name:
            idx = 0
            while True:
                pos = name.find(sep, idx)
                if pos == -1:
                    break
                left = name[:pos].strip()
                right = name[pos + 1 :].strip()
                if sep == "-" and len(left) == 1 and left.isascii() and left.isalpha():
                    idx = pos + 1
                    continue
                if left and right:
                    return left, right
                idx = pos + 1

    return name, ""


def read_audio_hints(audio_path: Path) -> tuple[str, str, int]:
    """
    读取原音频文件自带的内嵌标题、歌手标签与精确本地时长（毫秒）。
    对 APEv2、ASF 和内嵌 ID3 使用相应的容器读取器。
    """
    title = ""
    artist = ""
    duration_ms = 0
    try:
        import mutagen

        if audio_path.suffix.lower() in FORMATS:
            info = read_embedded(audio_path)
            return info.title, info.artist, info.duration_ms
        easy = mutagen.File(audio_path, easy=True)
        if easy is not None:
            if getattr(easy, "info", None) and getattr(easy.info, "length", 0):
                duration_ms = int(round(easy.info.length * 1000))
            tags = easy.tags or {}
            t_val = tags.get("title")
            a_val = tags.get("artist")
            if isinstance(t_val, list) and t_val:
                title = str(t_val[0]).strip()
            elif t_val:
                title = str(t_val).strip()
            if isinstance(a_val, list) and a_val:
                artist = str(a_val[0]).strip()
            elif a_val:
                artist = str(a_val).strip()

        if duration_ms <= 0:
            raw = mutagen.File(audio_path)
            if raw is not None and getattr(raw, "info", None) and getattr(raw.info, "length", 0):
                duration_ms = int(round(raw.info.length * 1000))
    except Exception:
        pass

    # WAV 标准库兜底提取精确时长
    if duration_ms <= 0 and audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                rate = wf.getframerate()
                frames = wf.getnframes()
                if rate > 0 and frames > 0:
                    duration_ms = int(round((frames / float(rate)) * 1000))
        except Exception:
            pass

    return title, artist, duration_ms


# ==============================================================================
# 时长与 LRC 时间轴双重校验模块
# ==============================================================================
def check_duration_match(
    cand_duration_ms: int,
    local_duration_ms: int,
    verify_duration: bool,
    max_diff_ms: int,
) -> tuple[bool, float]:
    """
    校验候选歌曲时长是否与本地音频时长匹配：
    - 返回 (是否通过, 时长接近度加分 0.0~0.10)
    - 当开启校验且本地与候选均有有效时长时，超出 max_diff_ms 直接拦截！
    """
    if not verify_duration or local_duration_ms <= 0 or cand_duration_ms <= 0:
        return True, 0.0
    diff_ms = abs(cand_duration_ms - local_duration_ms)
    if diff_ms > max_diff_ms:
        return False, 0.0
    closeness = 1.0 - (diff_ms / float(max(1, max_diff_ms)))
    return True, round(closeness * 0.10, 4)


def parse_lrc_max_timestamp_ms(lrc: str) -> int:
    """提取 LRC 同步歌词中有实际歌词文本的最大时间戳（毫秒），忽略空白结束标记行。"""
    max_ms = 0
    for raw_line in lrc.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        matches = list(LRC_TIMESTAMP_RE.finditer(raw_line))
        if not matches:
            continue
        lyric_body = LRC_TIMESTAMP_RE.sub("", raw_line).strip()
        if not lyric_body:
            continue
        for m in matches:
            minutes = int(m.group(1))
            seconds = int(m.group(2))
            frac = m.group(3) or "0"
            if len(frac) == 1:
                ms_part = int(frac) * 100
            elif len(frac) == 2:
                ms_part = int(frac) * 10
            else:
                ms_part = int(frac[:3])
            ts_ms = (minutes * 60 + seconds) * 1000 + ms_part
            if ts_ms > max_ms:
                max_ms = ts_ms
    return max_ms


def is_lrc_compatible_with_duration(
    lrc: str,
    local_duration_ms: int,
    verify_duration: bool,
    max_diff_ms: int,
) -> bool:
    """
    二次校验 LRC 歌词内部时间轴：
    如果 LRC 中非空歌词行的最大时间轴明显超出了本地音频总时长，说明该歌词属于更长的版本（错配），予以拦截。
    """
    if not verify_duration or local_duration_ms <= 0 or not lrc:
        return True
    max_ts_ms = parse_lrc_max_timestamp_ms(lrc)
    if max_ts_ms <= 0:
        return True
    tolerance_ms = max(5000, max_diff_ms)
    return max_ts_ms <= (local_duration_ms + tolerance_ms)


def strip_lrc_timestamps(lrc: str) -> str:
    lines: list[str] = []
    for raw in lrc.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        cleaned = re.sub(r"\[\d{1,3}:\d{2}(?:[\.:]\d{1,3})?\]", "", raw).strip()
        if cleaned and not re.match(r"^\[(ti|ar|al|by|offset|id):", cleaned, re.IGNORECASE):
            lines.append(cleaned)
    return "\n".join(lines)


def clean_lrc_text(lrc: str) -> str:
    return lrc.replace("\r\n", "\n").replace("\r", "\n").strip()


def score_candidate(cand_title: str, cand_artist: str, part1: str, part2: str, raw_query: str) -> float:
    if part1 and part2:
        s1 = similarity(cand_title, part1) * 0.65 + similarity(cand_artist, part2) * 0.35
        s2 = similarity(cand_title, part2) * 0.65 + similarity(cand_artist, part1) * 0.35
        score = max(s1, s2)
    else:
        score = similarity(cand_title, part1) * 0.85 + similarity(f"{cand_title} {cand_artist}", part1) * 0.15

    raw_lower = raw_query.lower()
    cand_lower = cand_title.lower()
    for tag in ("伴奏", "instrumental", "karaoke", "dj"):
        if tag in cand_lower and tag not in raw_lower:
            score -= 0.18
    if "live" in cand_lower and "live" not in raw_lower:
        score -= 0.08
    return max(0.0, min(1.0, score))


def infer_extra_styles(meta: SongMetadata) -> list[str]:
    styles = list(meta.styles)

    def add(tag: str) -> None:
        if tag and tag not in styles:
            styles.append(tag)

    lang = (meta.language or "").strip()
    if "粤" in lang:
        add("粤语")
        add("粤语流行")
    elif "国" in lang or "华" in lang:
        add("华语")
    elif "英" in lang:
        add("欧美")
    elif "日" in lang:
        add("日语")
    elif "韩" in lang:
        add("韩语")
    elif "闽" in lang:
        add("闽南语")

    title_alb = f"{meta.title} {meta.album}".lower()
    text_all = f"{meta.title} {meta.album} {meta.plain_lyrics}".lower()

    if any(k in title_alb for k in ("dj", "remix", "电音", "舞曲")):
        add("DJ/电音")
    if "live" in title_alb or "现场" in title_alb:
        add("Live现场")
    if any(k in text_all for k in ("江湖", "红尘", "青丝", "天涯", "烟雨", "长安", "佳人", "清风明月")):
        add("古风")
    if any(k in text_all for k in ("rap", "说唱", "hiphop", "freestyle")):
        add("说唱")

    has_core_genre = any(
        t in styles for t in ("流行", "华语流行", "粤语流行", "摇滚", "民谣", "说唱", "电子", "DJ/电音", "古风", "R&B", "爵士", "古典")
    )
    if not has_core_genre:
        if any(k in text_all for k in ("晚风", "吉他", "民谣", "远方", "山风", "流浪", "岁月")):
            add("民谣")
        add("华语流行" if ("华语" in styles or "国" in lang or re.search(r"[\u4e00-\u9fff]", meta.title)) else "流行")

    if not any(t in styles for t in ("伤感", "治愈", "浪漫", "怀旧", "励志", "快乐")):
        sad_hits = sum(1 for k in ("眼泪", "沉默", "寂寞", "落寞", "折磨", "失恋", "伤心", "心碎", "遗憾", "离别") if k in text_all)
        warm_hits = sum(1 for k in ("温柔", "晚风", "阳光", "微笑", "幸福", "浪漫", "治愈", "陪伴") if k in text_all)
        nostalgia_hits = sum(1 for k in ("岁月", "青春", "回忆", "往事", "旧梦", "故乡", "春秋", "人生路") if k in text_all)
        if sad_hits >= 2:
            add("伤感")
        elif nostalgia_hits >= 2:
            add("怀旧")
        elif warm_hits >= 2:
            add("治愈")

    return styles


# ==============================================================================
# 音源 1: 网易云音乐（支持候选曲目时长校验 + LRC 时间轴校验）
# ==============================================================================
def fetch_netease_styles(song_id: str, session: requests.Session) -> list[str]:
    tags: list[str] = []
    try:
        pl = session.get(
            "https://music.163.com/api/discovery/simiPlaylist",
            params={"songid": song_id, "limit": 6},
            headers=NETEASE_HEADERS,
            timeout=8,
        ).json()
        counts: dict[str, int] = {}
        for p in pl.get("playlists") or []:
            for t in p.get("tags") or []:
                if t in KEEP_NETEASE_TAGS:
                    counts[t] = counts.get(t, 0) + 1
        tags = [k for k, _ in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:5]]
    except Exception:
        pass
    return tags


def search_netease(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
) -> tuple[SongMetadata | None, bool]:
    try:
        resp = session.get(
            "https://music.163.com/api/search/get/web",
            params={"s": query, "type": 1, "limit": 10, "offset": 0},
            headers=NETEASE_HEADERS,
            timeout=10,
        )
        if resp.status_code >= 500 or resp.status_code == 429:
            return None, False
        songs = (resp.json().get("result") or {}).get("songs") or []
    except requests.RequestException:
        return None, False
    except Exception:
        return None, True

    if not songs:
        return None, True

    best = None
    best_rank = -1.0
    for s in songs:
        t = s.get("name", "")
        a = "/".join(x.get("name", "") for x in (s.get("artists") or []) if x.get("name"))
        text_sc = score_candidate(t, a, part1, part2, query)
        if text_sc < 0.48:
            continue

        cand_dur = int(s.get("duration") or 0)
        dur_ok, dur_bonus = check_duration_match(cand_dur, local_duration_ms, verify_duration, max_diff_ms)
        if not dur_ok:
            if rejections is not None and text_sc >= 0.55:
                rejections.append(DurationRejection(t, a, cand_dur, "NetEase", abs(cand_dur - local_duration_ms)))
            continue

        rank = text_sc + dur_bonus
        if rank > best_rank:
            best_rank = rank
            best = (s, t, a, min(1.0, rank))

    if not best:
        return None, True

    s, title, artists, sc = best
    sid = str(s["id"])
    album = (s.get("album") or {}).get("name", "")
    duration_ms = int(s.get("duration") or 0)
    cover_url = ""
    release_year = ""

    try:
        detail = session.get(
            "https://music.163.com/api/song/detail/",
            params={"id": sid, "ids": f"[{sid}]"},
            headers=NETEASE_HEADERS,
            timeout=10,
        ).json()
        ds = detail.get("songs") or []
        if ds:
            alb = ds[0].get("album") or {}
            cover_url = alb.get("picUrl") or ""
            if alb.get("name"):
                album = alb["name"]
            pub_ts = alb.get("publishTime")
            if pub_ts and pub_ts > 0:
                release_year = str(datetime.fromtimestamp(pub_ts / 1000, tz=timezone.utc).year)
    except Exception:
        pass

    synced_lrc = ""
    try:
        lyr = session.get(
            "https://music.163.com/api/song/lyric",
            params={"id": sid, "lv": 1, "kv": 1, "tv": -1},
            headers=NETEASE_HEADERS,
            timeout=10,
        ).json()
        raw_lrc = clean_lrc_text((lyr.get("lrc") or {}).get("lyric") or "")
        if raw_lrc and is_lrc_compatible_with_duration(raw_lrc, local_duration_ms, verify_duration, max_diff_ms):
            synced_lrc = raw_lrc
    except Exception:
        pass

    styles = fetch_netease_styles(sid, session)

    return (
        SongMetadata(
            title=title,
            artist=artists,
            primary_artist=next((a["name"] for a in s.get("artists") or [] if a.get("name")), ""),
            album=album,
            release_year=release_year,
            duration_ms=duration_ms,
            cover_url=cover_url,
            synced_lyrics=synced_lrc,
            plain_lyrics=strip_lrc_timestamps(synced_lrc) if synced_lrc else "",
            styles=styles,
            source="NetEase",
            lyric_source="NetEase" if synced_lrc else "",
            source_id=sid,
            match_score=round(sc, 3),
        ),
        True,
    )


# ==============================================================================
# 音源 2: 酷狗音乐（歌曲时长 + 歌词候选列表时长 + LRC 时间轴三重校验）
# ==============================================================================
def fetch_kugou_lyrics(
    keyword: str,
    file_hash: str,
    session: requests.Session,
    target_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
) -> str:
    try:
        params: dict[str, Any] = {"ver": 1, "man": "yes", "client": "mobi", "keyword": keyword}
        if target_duration_ms > 0:
            params["duration"] = target_duration_ms
        if file_hash:
            params["hash"] = file_hash
        r = session.get("http://krcs.kugou.com/search", params=params, headers=GENERIC_HEADERS, timeout=10).json()
        cands = r.get("candidates") or []
        if not cands:
            return ""

        # 过滤并按「时长误差最小优先 + 官方评分优先」排序歌词候选
        valid_cands: list[tuple[int, int, dict[str, Any]]] = []
        for c in cands:
            c_dur = int(c.get("duration") or 0)
            c_score = int(c.get("score") or 0)
            if verify_duration and target_duration_ms > 0 and c_dur > 0:
                diff = abs(c_dur - target_duration_ms)
                if diff > max_diff_ms:
                    continue
            else:
                diff = abs(c_dur - target_duration_ms) if (target_duration_ms > 0 and c_dur > 0) else 0
            valid_cands.append((diff, -c_score, c))

        valid_cands.sort(key=lambda x: (x[0], x[1]))

        # 依次尝试前 3 个最佳候选，校验 LRC 内部最大时间轴不越界
        for _diff, _neg_sc, cand in valid_cands[:3]:
            dl = session.get(
                "http://lyrics.kugou.com/download",
                params={
                    "ver": 1,
                    "client": "pc",
                    "id": cand["id"],
                    "accesskey": cand["accesskey"],
                    "fmt": "lrc",
                    "charset": "utf8",
                },
                headers=GENERIC_HEADERS,
                timeout=10,
            ).json()
            content = dl.get("content")
            if not content:
                continue
            decoded = clean_lrc_text(base64.b64decode(content).decode("utf-8", errors="replace"))
            if decoded and is_lrc_compatible_with_duration(decoded, target_duration_ms, verify_duration, max_diff_ms):
                return decoded
        return ""
    except Exception:
        return ""


def search_kugou(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
) -> tuple[SongMetadata | None, bool]:
    try:
        resp = session.get(
            "http://mobilecdn.kugou.com/api/v3/search/song",
            params={"format": "json", "keyword": query, "page": 1, "pagesize": 10},
            headers=GENERIC_HEADERS,
            timeout=10,
        )
        if resp.status_code >= 500 or resp.status_code == 429:
            return None, False
        items = (resp.json().get("data") or {}).get("info") or []
    except requests.RequestException:
        return None, False
    except Exception:
        return None, True

    if not items:
        return None, True

    best = None
    best_rank = -1.0
    for item in items:
        t = item.get("songname", "")
        a = item.get("singername", "")
        text_sc = score_candidate(t, a, part1, part2, query)
        if text_sc < 0.48:
            continue

        cand_dur = int(item.get("duration") or 0) * 1000
        dur_ok, dur_bonus = check_duration_match(cand_dur, local_duration_ms, verify_duration, max_diff_ms)
        if not dur_ok:
            if rejections is not None and text_sc >= 0.55:
                rejections.append(DurationRejection(t, a, cand_dur, "Kugou", abs(cand_dur - local_duration_ms)))
            continue

        rank = text_sc + dur_bonus
        if rank > best_rank:
            best_rank = rank
            best = (item, t, a, min(1.0, rank))

    if not best:
        return None, True

    item, title, artist, sc = best
    song_hash = item.get("hash") or ""
    album = item.get("album_name") or ""
    duration_ms = int(item.get("duration") or 0) * 1000
    trans = item.get("trans_param") or {}
    language = trans.get("language") or ""
    union_cover = trans.get("union_cover") or ""
    cover_url = union_cover.replace("{size}", "400") if union_cover else ""
    release_year = ""

    album_id = item.get("album_id")
    if album_id:
        try:
            alb = session.get(
                "http://mobilecdn.kugou.com/api/v3/album/info",
                params={"albumid": album_id},
                headers=GENERIC_HEADERS,
                timeout=8,
            ).json().get("data") or {}
            if not cover_url and alb.get("imgurl"):
                cover_url = alb["imgurl"].replace("{size}", "400")
            pub = alb.get("publishtime") or ""
            if len(pub) >= 4 and pub[:4].isdigit():
                release_year = pub[:4]
        except Exception:
            pass

    ref_dur = local_duration_ms if local_duration_ms > 0 else duration_ms
    lrc = fetch_kugou_lyrics(
        f"{title} {artist}".strip(),
        song_hash,
        session,
        target_duration_ms=ref_dur,
        verify_duration=verify_duration,
        max_diff_ms=max_diff_ms,
    )

    return (
        SongMetadata(
            title=title,
            artist=artist,
            album=album,
            release_year=release_year,
            duration_ms=duration_ms,
            cover_url=cover_url,
            synced_lyrics=lrc,
            plain_lyrics=strip_lrc_timestamps(lrc) if lrc else "",
            language=language,
            source="Kugou",
            lyric_source="Kugou" if lrc else "",
            source_id=song_hash,
            match_score=round(sc, 3),
        ),
        True,
    )


# ==============================================================================
# 音源 3: LRCLIB + iTunes Search API（同样执行时长校验）
# ==============================================================================
def search_itunes_genre_and_meta(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
) -> tuple[SongMetadata | None, bool]:
    try:
        resp = session.get(
            "https://itunes.apple.com/search",
            params={"term": query, "media": "music", "entity": "song", "limit": 8, "country": "CN"},
            headers=GENERIC_HEADERS,
            timeout=10,
        )
        if resp.status_code >= 500 or resp.status_code == 429:
            return None, False
        items = resp.json().get("results") or []
    except requests.RequestException:
        return None, False
    except Exception:
        return None, True

    best = None
    best_rank = -1.0
    for it in items:
        t = it.get("trackName") or ""
        a = it.get("artistName") or ""
        text_sc = score_candidate(t, a, part1, part2, query)
        if text_sc < 0.50:
            continue

        cand_dur = int(it.get("trackTimeMillis") or 0)
        dur_ok, dur_bonus = check_duration_match(cand_dur, local_duration_ms, verify_duration, max_diff_ms)
        if not dur_ok:
            if rejections is not None and text_sc >= 0.55:
                rejections.append(DurationRejection(t, a, cand_dur, "iTunes", abs(cand_dur - local_duration_ms)))
            continue

        rank = text_sc + dur_bonus
        if rank > best_rank:
            best_rank = rank
            best = (it, t, a, min(1.0, rank))

    if not best:
        return None, True
    it, t, a, sc = best
    raw_genre = (it.get("primaryGenreName") or "").strip()
    mapped_genre = ITUNES_GENRE_MAP.get(raw_genre.lower(), raw_genre)
    art = (it.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
    rel = (it.get("releaseDate") or "")[:4]
    return (
        SongMetadata(
            title=t,
            artist=a,
            album=it.get("collectionName") or "",
            release_year=rel if rel.isdigit() else "",
            duration_ms=int(it.get("trackTimeMillis") or 0),
            cover_url=art,
            styles=[mapped_genre] if mapped_genre else [],
            source="iTunes",
            source_id=str(it.get("trackId") or ""),
            match_score=round(sc, 3),
        ),
        True,
    )


def search_lrclib(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
) -> tuple[SongMetadata | None, bool]:
    try:
        resp = session.get("https://lrclib.net/api/search", params={"q": query}, headers=GENERIC_HEADERS, timeout=10)
        if resp.status_code >= 500 or resp.status_code == 429:
            return None, False
        items = resp.json()
    except requests.RequestException:
        return None, False
    except Exception:
        return None, True

    if not isinstance(items, list) or not items:
        return None, True
    best = None
    best_rank = -1.0
    for it in items[:10]:
        t = it.get("trackName") or ""
        a = it.get("artistName") or ""
        text_sc = score_candidate(t, a, part1, part2, query)
        if text_sc < 0.50:
            continue

        cand_dur = int(round(float(it.get("duration") or 0) * 1000))
        dur_ok, dur_bonus = check_duration_match(cand_dur, local_duration_ms, verify_duration, max_diff_ms)
        if not dur_ok:
            if rejections is not None and text_sc >= 0.55:
                rejections.append(DurationRejection(t, a, cand_dur, "LRCLIB", abs(cand_dur - local_duration_ms)))
            continue

        raw_synced = clean_lrc_text(it.get("syncedLyrics") or "")
        if raw_synced and not is_lrc_compatible_with_duration(raw_synced, local_duration_ms, verify_duration, max_diff_ms):
            if rejections is not None and text_sc >= 0.55:
                max_ts = parse_lrc_max_timestamp_ms(raw_synced)
                rejections.append(DurationRejection(t, a, max_ts, "LRCLIB(LRC越界)", abs(max_ts - local_duration_ms)))
            continue

        rank = text_sc + dur_bonus
        if rank > best_rank:
            best_rank = rank
            best = (it, t, a, min(1.0, rank), raw_synced, cand_dur)

    if not best:
        return None, True
    it, t, a, sc, synced, cand_dur = best
    plain = clean_lrc_text(it.get("plainLyrics") or "") or (strip_lrc_timestamps(synced) if synced else "")
    return (
        SongMetadata(
            title=t,
            artist=a,
            album=it.get("albumName") or "",
            duration_ms=cand_dur,
            synced_lyrics=synced,
            plain_lyrics=plain,
            source="LRCLIB",
            lyric_source="LRCLIB" if (synced or plain) else "",
            source_id=str(it.get("id") or ""),
            match_score=round(sc, 3),
        ),
        True,
    )


def query_song_multi_source(
    raw_name: str,
    session: requests.Session,
    tag_title: str = "",
    tag_artist: str = "",
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_duration_diff_sec: float = 10.0,
) -> tuple[SongMetadata | None, str, bool, str]:
    """
    结合文件名、音频内嵌标签与精确时长执行多源查询。
    返回: (SongMetadata | None, used_query, is_network_error, duration_reject_reason)
    """
    part1, part2 = parse_song_name(raw_name)
    max_diff_ms = max(1000, int(round(max_duration_diff_sec * 1000)))

    search_plans: list[tuple[str, str, str]] = []
    seen_q: set[str] = set()

    def add_plan(q_str: str, p1: str, p2: str) -> None:
        q_clean = q_str.strip()
        if q_clean and q_clean.lower() not in seen_q:
            seen_q.add(q_clean.lower())
            search_plans.append((q_clean, p1, p2))

    filename_is_generic = bool(GENERIC_FILENAME_RE.match(part1)) and not part2

    if filename_is_generic and tag_title:
        add_plan(f"{tag_title} {tag_artist}".strip(), tag_title, tag_artist)
        if tag_artist:
            add_plan(tag_title, tag_title, "")

    if part1:
        add_plan(f"{part1} {part2}".strip() if part2 else part1, part1, part2)
        if part2:
            cleaned_p2 = re.sub(r"\d+$", "", part2).strip()
            if cleaned_p2 and cleaned_p2 != part2:
                add_plan(f"{part1} {cleaned_p2}", part1, cleaned_p2)
            add_plan(part1, part1, "")

    if not filename_is_generic and tag_title:
        add_plan(f"{tag_title} {tag_artist}".strip(), tag_title, tag_artist)
        if tag_artist:
            add_plan(tag_title, tag_title, "")

    if not search_plans:
        return None, raw_name, False, ""

    best_meta: SongMetadata | None = None
    used_query = search_plans[0][0]
    any_api_reachable = False
    rejections: list[DurationRejection] = []

    for q, sp1, sp2 in search_plans:
        cands: list[SongMetadata] = []

        ne, ok_ne = search_netease(
            q, sp1, sp2, session,
            local_duration_ms=local_duration_ms,
            verify_duration=verify_duration,
            max_diff_ms=max_diff_ms,
            rejections=rejections,
        )
        any_api_reachable = any_api_reachable or ok_ne
        if ne:
            cands.append(ne)

        kg, ok_kg = search_kugou(
            q, sp1, sp2, session,
            local_duration_ms=local_duration_ms,
            verify_duration=verify_duration,
            max_diff_ms=max_diff_ms,
            rejections=rejections,
        )
        any_api_reachable = any_api_reachable or ok_kg
        if kg:
            cands.append(kg)

        if not cands or not any(c.styles for c in cands):
            it, ok_it = search_itunes_genre_and_meta(
                q, sp1, sp2, session,
                local_duration_ms=local_duration_ms,
                verify_duration=verify_duration,
                max_diff_ms=max_diff_ms,
                rejections=rejections,
            )
            any_api_reachable = any_api_reachable or ok_it
            if it:
                cands.append(it)
        if not cands:
            lr, ok_lr = search_lrclib(
                q, sp1, sp2, session,
                local_duration_ms=local_duration_ms,
                verify_duration=verify_duration,
                max_diff_ms=max_diff_ms,
                rejections=rejections,
            )
            any_api_reachable = any_api_reachable or ok_lr
            if lr:
                cands.append(lr)

        if cands:
            cands.sort(key=lambda m: (m.match_score + (0.08 if m.synced_lyrics else 0.0)), reverse=True)
            top = cands[0]

            # 跨源融合补全（由于 cands 均已通过时长校验，借用歌词/风格安全不会错配版本）
            for other in cands[1:]:
                same_song = similarity(other.title, top.title) >= 0.85
                same_artist = similarity(other.artist, top.artist) >= 0.70
                if not same_song or other.match_score < 0.72:
                    continue
                if not top.synced_lyrics and other.synced_lyrics:
                    if is_lrc_compatible_with_duration(other.synced_lyrics, local_duration_ms, verify_duration, max_diff_ms):
                        top.synced_lyrics = other.synced_lyrics
                        top.plain_lyrics = other.plain_lyrics
                        top.lyric_source = other.lyric_source
                if not top.cover_url and other.cover_url and same_artist:
                    top.cover_url = other.cover_url
                if not top.language and other.language:
                    top.language = other.language
                if not top.release_year and other.release_year and same_artist:
                    top.release_year = other.release_year
                if same_artist:
                    for st in other.styles:
                        if st not in top.styles:
                            top.styles.append(st)

            if best_meta is None or (top.match_score + (0.1 if top.synced_lyrics else 0.0)) > (
                best_meta.match_score + (0.1 if best_meta.synced_lyrics else 0.0)
            ):
                best_meta = top
                used_query = q

            if best_meta.match_score >= 0.78 and best_meta.synced_lyrics:
                break

    if best_meta is not None:
        if local_duration_ms > 0:
            best_meta.duration_ms = local_duration_ms
        best_meta.styles = infer_extra_styles(best_meta)
        return best_meta, used_query, False, ""

    is_network_error = not any_api_reachable
    reject_reason = ""
    if not is_network_error and rejections:
        rejections.sort(key=lambda r: r.diff_ms)
        closest = rejections[0]
        reject_reason = (
            f"找到同名歌曲《{closest.title} - {closest.artist}》[{closest.source}]，"
            f"但时长不匹配（本地 {fmt_ms(local_duration_ms)} vs 音源 {fmt_ms(closest.cand_duration_ms)}，"
            f"相差 {closest.diff_ms / 1000.0:.1f}s > 阈值 {max_duration_diff_sec:.0f}s），已拦截防错配"
        )
    return None, used_query, is_network_error, reject_reason


def download_cover_bytes(cover_url: str, session: requests.Session) -> tuple[bytes, str] | None:
    if not cover_url:
        return None
    try:
        r = session.get(cover_url, headers=GENERIC_HEADERS, timeout=10)
        if r.status_code == 200 and r.content and len(r.content) > 1000:
            ct = r.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
            if not ct.startswith("image/"):
                ct = "image/jpeg"
            return r.content, ct
    except Exception:
        pass
    return None


def write_audio_tags(audio_path: Path, meta: SongMetadata, cover_data: tuple[bytes, str] | None) -> bool:
    ext = audio_path.suffix.lower()
    lrc_body = meta.synced_lyrics or meta.plain_lyrics
    try:
        if ext in FORMATS or ext == ".mp3":
            write_embedded(audio_path, meta.styles, title=meta.title, artist=meta.artist,
                           album=meta.album, year=meta.release_year, lyrics=lrc_body, cover=cover_data,
                           track=meta.track_number)
            return True

        if ext == ".flac":
            from mutagen.flac import FLAC, Picture

            audio = FLAC(audio_path)
            audio["title"] = meta.title
            if meta.track_number:
                audio["tracknumber"] = str(meta.track_number)
            if meta.artist:
                audio["artist"] = meta.artist
            if meta.album:
                audio["album"] = meta.album
            if meta.styles:
                audio["genre"] = meta.styles
            if meta.release_year:
                audio["date"] = meta.release_year
            if lrc_body:
                audio["lyrics"] = lrc_body
            if cover_data is not None:
                img_bytes, mime = cover_data
                pic = Picture()
                pic.type = 3
                pic.mime = mime
                pic.desc = "Cover"
                pic.data = img_bytes
                audio.clear_pictures()
                audio.add_picture(pic)
            audio.save()
            return True

        if ext == ".m4a":
            from mutagen.mp4 import MP4, MP4Cover

            mp4 = MP4(audio_path)
            if mp4.tags is None:
                mp4.add_tags()
            mp4.tags["\xa9nam"] = [meta.title]
            if meta.artist:
                mp4.tags["\xa9ART"] = [meta.artist]
            if meta.album:
                mp4.tags["\xa9alb"] = [meta.album]
            if meta.styles:
                mp4.tags["\xa9gen"] = [" / ".join(meta.styles)]
            if meta.release_year:
                mp4.tags["\xa9day"] = [meta.release_year]
            if lrc_body:
                mp4.tags["\xa9lyr"] = [lrc_body]
            if cover_data is not None:
                img_bytes, mime = cover_data
                img_fmt = MP4Cover.FORMAT_PNG if "png" in mime.lower() else MP4Cover.FORMAT_JPEG
                mp4.tags["covr"] = [MP4Cover(img_bytes, imageformat=img_fmt)]
            mp4.save()
            return True

        if ext in (".ogg", ".opus"):
            import mutagen
            from mutagen.flac import Picture

            ogg = mutagen.File(audio_path)
            if ogg is not None:
                ogg["title"] = [meta.title]
                if meta.artist:
                    ogg["artist"] = [meta.artist]
                if meta.album:
                    ogg["album"] = [meta.album]
                if meta.styles:
                    ogg["genre"] = meta.styles
                if meta.release_year:
                    ogg["date"] = [meta.release_year]
                if lrc_body:
                    ogg["lyrics"] = [lrc_body]
                if cover_data is not None:
                    img_bytes, mime = cover_data
                    pic = Picture()
                    pic.type = 3
                    pic.mime = mime
                    pic.desc = "Cover"
                    pic.data = img_bytes
                    ogg["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
                ogg.save()
                return True
    except Exception:
        return False
    return False


def format_unified_name(pattern: str, meta: SongMetadata) -> str:
    fields = {
        "artist": sanitize_filename(meta.artist or "未知歌手"),
        "title": sanitize_filename(meta.title or "未知歌曲"),
        "album": sanitize_filename(meta.album or "未知专辑"),
        "year": sanitize_filename(meta.release_year or ""),
    }
    try:
        rendered = pattern.format(**fields)
    except Exception:
        rendered = f"{fields['artist']} - {fields['title']}"
    return sanitize_filename(rendered)


def artist_directory(meta: SongMetadata) -> str:
    """优先使用音源的结构化歌手列表，合唱分隔符不影响标签。"""
    artist = meta.primary_artist.strip()
    if not artist:
        artist = re.split(r"[/、&＆;；，,]|\s+(?:feat\.?|ft\.?)\s+", meta.artist or "", maxsplit=1, flags=re.I)[0]
    name = sanitize_filename(artist)
    return "未知歌手" if name.casefold() in ("unknown", "unknown artist", "未知") else name


def archive_path(root: Path, meta: SongMetadata, name: str, suffix: str,
                 by_artist: bool, per_song: bool) -> Path:
    if by_artist:
        root /= artist_directory(meta)
    if per_song:
        root /= name
    return root / f"{name}{suffix}"


def safe_move(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / src.name
    if target.exists():
        if is_same_file_path(src, target):
            return target
        idx = 2
        while True:
            cand = dest_dir / f"{src.stem} ({idx}){src.suffix}"
            if not cand.exists():
                target = cand
                break
            idx += 1
    shutil.move(str(src), str(target))
    return target


def is_same_file_path(a: Path, b: Path) -> bool:
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
    except Exception:
        pass
    try:
        return str(a.resolve()).lower() == str(b.resolve()).lower()
    except Exception:
        return str(a).lower() == str(b).lower()


def choose_sidecar_json_path(song_folder: Path, unified_name: str, audio_filename: str, per_song_folder: bool) -> Path:
    primary = song_folder / f"{unified_name}.json"
    if per_song_folder or not primary.is_file():
        return primary

    try:
        existing_data = json.loads(primary.read_text(encoding="utf-8"))
        existing_audio = str(existing_data.get("audio_file") or "")
        if existing_audio and existing_audio.lower() != audio_filename.lower():
            if (song_folder / existing_audio).is_file():
                ext_tag = Path(audio_filename).suffix.lstrip(".").lower() or "alt"
                return song_folder / f"{unified_name} ({ext_tag}).json"
    except Exception:
        pass
    return primary


def collect_audio_files(
    input_dir: Path,
    supported_exts: set[str],
    recursive: bool = True,
    exclude_dirs: tuple[Path, ...] = (),
) -> list[Path]:
    if input_dir.is_file():
        return [input_dir] if input_dir.suffix.lower() in supported_exts else []
    if not input_dir.is_dir():
        return []

    try:
        input_resolved = input_dir.resolve()
    except Exception:
        input_resolved = input_dir

    excluded_resolved: set[Path] = set()
    for ex in exclude_dirs:
        try:
            ex_res = ex.resolve()
            if ex_res != input_resolved:
                excluded_resolved.add(ex_res)
        except Exception:
            pass

    if not recursive:
        return [
            p
            for p in sorted(input_dir.iterdir())
            if p.is_file() and p.suffix.lower() in supported_exts and not p.name.startswith(".")
        ]

    found: list[Path] = []
    for root_str, dirs, filenames in os.walk(input_dir):
        root_path = Path(root_str)
        pruned_dirs: list[str] = []
        for d in sorted(dirs):
            if d.startswith("."):
                continue
            cand = root_path / d
            try:
                if cand.resolve() in excluded_resolved or (cand / OUTPUT_MARKER).is_file():
                    continue
            except Exception:
                pass
            pruned_dirs.append(d)
        dirs[:] = pruned_dirs

        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            p = root_path / fn
            if p.suffix.lower() in supported_exts:
                found.append(p)

    return found


def _unchanged(path: Path, before: os.stat_result) -> bool:
    current = path.stat()
    return (os.path.samestat(before, current) and before.st_size == current.st_size
            and before.st_mtime_ns == current.st_mtime_ns)


def _same_recording(
    src: Path, before: os.stat_result, track: CueTrack | None, title: str, artist: str, duration: int,
    audio: Path, data: dict[str, Any], meta: SongMetadata,
) -> bool:
    if (title and title.casefold() != meta.title.casefold()) or (artist and artist.casefold() != meta.artist.casefold()):
        return False
    saved_duration = int(data.get("duration_ms", 0))
    # 跳过联网比在线候选校验更严格，只容许一秒以内的容器舍入差异。
    if saved_duration <= 0 or abs(saved_duration - duration) > 1000:
        return False
    if track:
        return bool(track.title and data.get("track_number") == track.number
                    and data.get("original_filename") == src.name and (not track.album or track.album == meta.album))
    if audio == src:
        return True
    # 乱名原件需同时核对文件属性，不能仅凭同名同长认定是之前的输入。
    if (data.get("original_filename") == src.name and saved_duration == duration
            and data.get("original_size") == before.st_size and data.get("original_mtime_ns") == before.st_mtime_ns):
        return True
    first, second = parse_song_name(src.stem)
    if second:
        pair = (sanitize_filename(meta.title).casefold(), sanitize_filename(meta.artist).casefold())
        return (first.casefold(), second.casefold()) in (pair, pair[::-1])
    return bool(title and artist and (GENERIC_FILENAME_RE.fullmatch(first) or first.casefold() == title.casefold()))


def _find_existing(
    src: Path, before: os.stat_result, track: CueTrack | None, title: str, artist: str, duration: int,
    *, root: Path, pattern: str, by_artist: bool, per_song: bool, save_cover: bool,
    compress: bool, bitrate: int, max_diff_ms: int, protected: set[Path],
    indexed: Callable[[int], list[Path]] | None, probe_slots: BoundedSemaphore, stop: Event,
) -> _LocalMatch | None:
    """只读核实已入库的歌曲。路径与时长仅用于找候选，不单独作为重复依据。"""
    if duration <= 0:
        return None
    suffixes = [src.suffix.lower()]
    if track:
        suffixes = [".mp3" if compress else ".flac"]
    elif compress and suffixes[0] != ".mp3":
        suffixes.append(".mp3")

    resolved_root = root.resolve()

    def candidates() -> Iterator[Path]:
        hints = [SongMetadata(title, artist, album=track.album if track else "", release_year=track.year if track else "")]
        if not track:
            first, second = parse_song_name(src.stem)
            hints.extend((SongMetadata(second, first), SongMetadata(first, second)))
        for hint in hints:
            name = format_unified_name(pattern, hint)
            for suffix in suffixes:
                if not track:
                    yield archive_path(root, hint, src.stem, suffix, by_artist, per_song)
                if hint.title:
                    yield archive_path(root, hint, name, suffix, by_artist, per_song)
        # 处理原文件名与最终归档名完全不同、或模板引用专辑和年份的旧曲库。
        if indexed:
            for path in indexed(duration):
                if path.suffix.lower() in suffixes and path.is_relative_to(resolved_root):
                    yield root / path.relative_to(resolved_root)

    output_suffix = suffixes[0] if len(suffixes) == 1 else None
    seen = set()
    for audio in candidates():
        if stop.is_set():
            raise CancelledError
        if audio in seen:
            continue
        seen.add(audio)
        try:
            audio_stat = audio.lstat()
            if not stat.S_ISREG(audio_stat.st_mode) or not audio_stat.st_size:
                continue
            resolved = audio.resolve()
            if resolved in protected or not resolved.is_relative_to(resolved_root):
                continue
            info = choose_sidecar_json_path(audio.parent, audio.stem, audio.name, per_song)
            lrc = audio.with_suffix(".lrc")
            paths = [info, lrc]
            if save_cover:
                jpg = audio.with_suffix(".jpg")
                paths.append(jpg if jpg.is_file() else audio.with_suffix(".png"))
            files = {p: p.lstat() for p in paths}
            if any(not stat.S_ISREG(s.st_mode) or not s.st_size for s in files.values()):
                continue
            files[audio] = audio_stat
            if audio_stat.st_mtime_ns > files[info].st_mtime_ns:
                continue
            data = json.loads(info.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("audio_file") != audio.name or data.get("unified_name") != audio.stem:
                continue
            if data.get("audio_size", audio_stat.st_size) != audio_stat.st_size or data.get("lrc_file") not in (None, "", lrc.name):
                continue
            if not all(isinstance(data.get(k, ""), str) for k in (
                "title", "artist", "album", "release_year", "primary_artist", "language", "source",
                "lyric_source", "plain_lyrics", "updated_at",
            )):
                continue
            styles = data.get("styles", [])
            if not isinstance(styles, list) or not all(isinstance(style, str) for style in styles):
                continue
            meta = SongMetadata(data["title"], data["artist"], data.get("album", ""), data.get("release_year", ""),
                                primary_artist=data.get("primary_artist", ""))
            if not meta.title or not meta.artist:
                continue
            name = format_unified_name(pattern, meta)
            if archive_path(root, meta, name, audio.suffix, by_artist, per_song) != audio:
                continue
            if not _same_recording(src, before, track, title, artist, duration, audio, data, meta):
                continue
            lyrics = lrc.read_text(encoding="utf-8-sig")
            if not lyrics.strip() or not is_lrc_compatible_with_duration(lyrics, duration, True, max_diff_ms):
                continue
            if output_suffix is None:
                # 有损格式可能按原编码复制，不能仅凭存在同名 MP3 就跳过。
                with probe_slots:
                    if stop.is_set():
                        raise CancelledError
                    output_suffix = ArchiveCopy(src, probe(src), bitrate).suffix
            if output_suffix != audio.suffix.lower():
                continue
            record = dict(data, audio_path=audio, folder_path=audio.parent, info_path=info, lrc_path=lrc,
                          has_lrc=True, has_cover=bool(data.get("has_cover_embedded") or save_cover),
                          added_at=data.get("updated_at"))
            return _LocalMatch(before, record, files)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, AudioError):
            continue
    return None


def _sidecars_complete(audio: Path, meta: SongMetadata, per_song_folder: bool, save_cover_file: bool) -> bool:
    if (meta.synced_lyrics or meta.plain_lyrics) and not audio.with_suffix(".lrc").is_file():
        return False
    if save_cover_file and meta.cover_url and not any(audio.with_suffix(ext).is_file() for ext in (".jpg", ".png")):
        return False
    return choose_sidecar_json_path(audio.parent, audio.stem, audio.name, per_song_folder).is_file()


def _write_sidecars_and_upsert(
    conn: Any,
    cover_data: Cover | None,
    meta: SongMetadata,
    used_query: str,
    orig_filename: str,
    original_stat: os.stat_result,
    unified_name: str,
    song_folder: Path,
    dest_audio: Path,
    per_song_folder: bool,
    write_tags: bool,
    save_cover_file: bool,
    only_fill_missing: bool = False,
    archive_copy: ArchiveCopy | None = None,
) -> tuple[bool, Path, Path]:
    """按扫描顺序写音频标签、配套文件及 SQLite 索引。"""
    lrc_path = song_folder / f"{unified_name}.lrc"
    info_path = choose_sidecar_json_path(song_folder, unified_name, dest_audio.name, per_song_folder)

    if only_fill_missing and (not save_cover_file or (song_folder / f"{unified_name}.jpg").is_file()
                              or (song_folder / f"{unified_name}.png").is_file()):
        cover_data = None

    if archive_copy is not None:
        with archive_copy.stage(dest_audio) as staged:
            if write_tags and not write_audio_tags(staged, meta, cover_data):
                raise AudioError("无法写入归档副本的音频标签")
    elif write_tags and not only_fill_missing:
        write_audio_tags(dest_audio, meta, cover_data)

    cover_saved_name = ""
    if save_cover_file:
        if cover_data is not None:
            ext_img = ".png" if "png" in cover_data[1].lower() else ".jpg"
            cov_file = song_folder / f"{unified_name}{ext_img}"
            if not only_fill_missing or not cov_file.is_file():
                cov_file.write_bytes(cover_data[0])
            cover_saved_name = cov_file.name
        elif (song_folder / f"{unified_name}.jpg").is_file():
            cover_saved_name = f"{unified_name}.jpg"
        elif (song_folder / f"{unified_name}.png").is_file():
            cover_saved_name = f"{unified_name}.png"

    has_lrc = lrc_path.is_file()
    if not only_fill_missing or not has_lrc:
        if meta.synced_lyrics:
            lrc_path.write_text(clean_lrc_text(meta.synced_lyrics) + "\n", encoding="utf-8")
            has_lrc = True
        elif meta.plain_lyrics:
            lrc_path.write_text(clean_lrc_text(meta.plain_lyrics) + "\n", encoding="utf-8")
            has_lrc = True

    now_str = datetime.now().isoformat(timespec="seconds")
    has_embedded_cover = ((write_tags and cover_data is not None) or bool(cover_saved_name)
                          or (archive_copy is not None and archive_copy.info.cover_index is not None))
    if only_fill_missing and info_path.is_file():
        try:
            old_info = json.loads(info_path.read_text(encoding="utf-8"))
            has_embedded_cover = bool(old_info.get("has_cover_embedded", has_embedded_cover))
        except Exception:
            pass

    if not only_fill_missing or not info_path.is_file():
        info_data = {
            "unified_name": unified_name,
            "original_filename": orig_filename,
            "original_size": original_stat.st_size,
            "original_mtime_ns": original_stat.st_mtime_ns,
            "matched_query": used_query,
            "title": meta.title,
            "artist": meta.artist,
            "album": meta.album,
            "styles": meta.styles,
            "language": meta.language,
            "release_year": meta.release_year,
            "duration_ms": meta.duration_ms,
            "source": meta.source,
            "lyric_source": meta.lyric_source,
            "source_id": meta.source_id,
            "match_score": meta.match_score,
            "cover_url": meta.cover_url,
            "cover_file": cover_saved_name,
            "has_cover_embedded": has_embedded_cover,
            "has_synced_lyrics": bool(meta.synced_lyrics),
            "audio_file": dest_audio.name,
            "audio_size": dest_audio.stat().st_size,
            "lrc_file": lrc_path.name if has_lrc else "",
            "plain_lyrics": meta.plain_lyrics,
            "updated_at": now_str,
        }
        if meta.track_number:
            info_data["track_number"] = meta.track_number
        if meta.primary_artist:
            info_data["primary_artist"] = meta.primary_artist
        info_path.write_text(json.dumps(info_data, ensure_ascii=False, indent=2), encoding="utf-8")

    upsert_song(
        conn,
        {
            "unified_name": unified_name,
            "title": meta.title,
            "artist": meta.artist,
            "album": meta.album,
            "styles": meta.styles,
            "language": meta.language,
            "release_year": meta.release_year,
            "duration_ms": meta.duration_ms,
            "source": meta.source,
            "lyric_source": meta.lyric_source,
            "has_lrc": has_lrc,
            "has_cover": has_embedded_cover,
            "folder_path": str(song_folder),
            "audio_path": str(dest_audio),
            "lrc_path": str(lrc_path) if has_lrc else "",
            "info_path": str(info_path),
            "plain_lyrics": meta.plain_lyrics,
            "added_at": now_str,
        },
        commit=False,
    )
    return has_lrc, lrc_path, info_path


def run_organize_batch(
    cfg: dict[str, Any],
    base_dir: Path,
    override_input: Path | None = None,
    on_log: Any = None,
    on_progress: Any = None,
    stop_event: Any = None,
    selected_files: list[Path] | None = None,
    on_library_count: Callable[[int], None] | None = None,
    on_issue: Callable[[dict[str, str]], None] | None = None,
) -> dict[str, Any]:
    from app_config import resolve_app_path

    def emit(level: str, msg: str) -> None:
        if on_log is not None:
            on_log(level, msg)

    def audio_notice(message: str) -> None:
        emit("info", f"  {message}")

    paths_cfg = cfg.get("paths", {})
    naming_cfg = cfg.get("naming", {})
    org_cfg = cfg.get("organize", {})

    supported_exts = {e.lower() for e in org_cfg.get("supported_extensions", AUDIO_EXTS)}
    split_cue = bool(org_cfg.get("split_cue", True))
    supported_exts.discard(".cue")
    recursive_scan = bool(org_cfg.get("recursive_scan", True))
    save_to_source_dir = bool(org_cfg.get("save_to_source_dir", False))
    compress = bool(org_cfg.get("compress_audio", False))
    bitrate = org_cfg.get("bitrate_kbps", DEFAULT_BITRATE)
    if compress and save_to_source_dir:
        raise ValueError("压缩只用于独立曲库副本，请先关闭「保存到源目录」")
    if compress and (not isinstance(bitrate, int) or bitrate not in BITRATES):
        raise ValueError("目标码率必须是 128、192、256 或 320 kbps")
    by_artist = not save_to_source_dir and bool(naming_cfg.get("artist_folder", False))
    verify_duration = bool(org_cfg.get("verify_duration", True))
    max_duration_diff_sec = max(1.0, float(org_cfg.get("max_duration_diff_sec", 10.0)))
    allow_move = not compress and override_input is None and selected_files is None
    move_source = allow_move and bool(org_cfg.get("move_source", True))
    move_unmatched = allow_move and bool(org_cfg.get("move_unmatched", True))
    conflict_policy = str(org_cfg.get("conflict_policy", "skip")).lower()
    delay_sec = max(0.0, float(org_cfg.get("request_delay_sec", 0.35)))
    workers = org_cfg.get("scrape_workers", DEFAULT_SCRAPE_WORKERS)
    if type(workers) is not int or not 1 <= workers <= MAX_SCRAPE_WORKERS:
        raise ValueError(f"同时刮削歌曲数必须是 1 到 {MAX_SCRAPE_WORKERS} 之间的整数")
    write_tags = bool(org_cfg.get("write_audio_tags", True))
    save_cover_file = bool(org_cfg.get("save_cover_file", False))
    naming_pattern = naming_cfg.get("pattern", "{artist} - {title}")
    per_song_folder = False if save_to_source_dir else bool(naming_cfg.get("per_song_folder", True))

    input_dir = override_input.resolve() if override_input else resolve_app_path(paths_cfg.get("input", "input"), base_dir)
    library_dir = resolve_app_path(paths_cfg.get("library", "library"), base_dir)
    unmatched_dir = resolve_app_path(paths_cfg.get("unmatched", "unmatched"), base_dir)
    db_path = resolve_app_path(paths_cfg.get("database", "library.db"), base_dir)

    if override_input is None and selected_files is None:
        input_dir.mkdir(parents=True, exist_ok=True)
    if not save_to_source_dir:
        library_dir.mkdir(parents=True, exist_ok=True)
        if move_unmatched:
            unmatched_dir.mkdir(parents=True, exist_ok=True)

    exclude_tuple = () if save_to_source_dir else (library_dir, unmatched_dir)
    files = selected_files if selected_files is not None else collect_audio_files(
        input_dir=input_dir,
        supported_exts=supported_exts | {".cue"} if split_cue else supported_exts,
        recursive=recursive_scan,
        exclude_dirs=exclude_tuple,
    )

    rows: list[dict[str, str]] = []
    issues: list[dict[str, str]] = []

    def record_issue(orig: str, status: str, path: Path, reason: str, lrc: str = "-") -> None:
        rows.append({"orig": orig, "status": status, "name": "-", "styles": "-", "lrc": lrc})
        issue = {"orig": orig, "status": status, "path": str(path.absolute()), "reason": reason or status}
        issues.append(issue)
        if on_issue is not None:
            on_issue(issue)

    def cue_error(sheet: Path, reason: str) -> None:
        emit("error", f"CUE 分轨失败，已保留原件：{sheet.name}（{reason}）")
        record_issue(sheet.name, "曲目表异常", sheet, reason)

    if split_cue:
        tasks, protected = expand_cues(files, supported_exts, selected_files is not None or input_dir.is_file(), cue_error)
    else:
        tasks = [p for p in files if p.suffix.lower() != ".cue"]
        protected = set()
        if len(tasks) != len(files):
            emit("warn", "已关闭自动分轨，跳过所选 CUE")
    total = len(tasks)
    sheet_errors = len(rows)
    if compress:
        library_root = library_dir.resolve()
        if any(p.resolve().is_relative_to(library_root) for p in (*files, *protected)):
            raise ValueError("压缩时存储目录不能包含原件，请选择独立目录")
    if total == 0:
        mode_hint = "（已开启递归扫描子目录）" if recursive_scan else "（仅扫描顶层目录）"
        if not sheet_errors:
            emit("warn", f"输入目录中没有找到可处理的音频文件{mode_hint}：{input_dir}")
        if on_progress is not None:
            on_progress(0, 0, "")
        return {
            "ok": 0, "skipped": 0, "local_skips": 0, "missed": 0, "errors": sheet_errors,
            "stopped": False, "total": 0, "rows": rows, "issues": issues,
            "cue_tracks": 0, "cue_errors": sheet_errors,
            "artist_folders": 0, "transcoded": 0, "copied": 0, "compression_errors": 0,
            "original_bytes": 0, "archive_bytes": 0,
        }

    mode_desc = "含所有子文件夹" if recursive_scan else "仅顶层目录"
    if save_to_source_dir:
        folder_desc = "保存到源目录（就地生成歌词/JSON/封面）"
    else:
        folder_desc = "独立子文件夹" if per_song_folder else "单目录平铺"
        if by_artist:
            folder_desc = "按歌手归档 / " + folder_desc
        if compress:
            emit("info", f"已开启副本压缩，目标 MP3 {bitrate} kbps。保留全部原件。")
    dur_desc = f"时长校验 ±{max_duration_diff_sec:.0f}s" if verify_duration else "不限时长"
    emit("info", f"共发现 {total} 首待整理歌曲（{mode_desc} | {folder_desc} | {dur_desc}）...")

    workers = min(total, workers)
    emit("info", f"同时检索最多 {workers} 首，每路间隔 {delay_sec:g} 秒，按扫描顺序入库。")

    probe_slots = BoundedSemaphore(2)

    def scrape(task: Path | CueTrack, session: ScrapeSession) -> _ScrapeResult | _LocalMatch:
        # 工作线程只读取源文件、检索与下载。文件冲突、写入及界面回调由批处理线程处理。
        src = task.source if isinstance(task, CueTrack) else task
        before = src.stat()
        if isinstance(task, CueTrack):
            title, artist = task.title, task.artist
            duration = round(task.duration * 1000)
            name = " - ".join(filter(None, (title, artist))) if title else ""
        else:
            title, artist, duration = read_audio_hints(src)
            name = src.stem
        if conflict_policy == "skip":
            track = task if isinstance(task, CueTrack) else None
            root = src.parent if save_to_source_dir else library_dir
            if track and save_to_source_dir:
                root /= sanitize_filename(track.sheet.stem) + " (分轨)"
            if not (track and save_to_source_dir and root.is_symlink()):
                match_local = _find_existing(
                    src, before, track, title, artist, duration, root=root, pattern=naming_pattern,
                    by_artist=by_artist, per_song=per_song_folder, save_cover=save_cover_file,
                    compress=compress, bitrate=bitrate, max_diff_ms=round(max_duration_diff_sec * 1000),
                    protected=protected, indexed=indexed, probe_slots=probe_slots, stop=pool.stop,
                )
                if match_local:
                    return match_local
        session.begin_lookup()
        match = query_song_multi_source(
            name, session, tag_title=title, tag_artist=artist, local_duration_ms=duration,
            verify_duration=verify_duration, max_duration_diff_sec=max_duration_diff_sec,
        )
        meta = match[0]
        cover = None
        if meta and meta.cover_url and (write_tags or save_cover_file) and not pool.stop.is_set():
            # 已整理的歌曲在跳过模式下只查缺补漏，避免重复下载已有封面。
            complete = False
            if conflict_policy == "skip" and not compress and not isinstance(task, CueTrack):
                root = src.parent if save_to_source_dir else library_dir
                dest = archive_path(root, meta, format_unified_name(naming_pattern, meta),
                                    src.suffix.lower(), by_artist, per_song_folder)
                complete = dest.is_file() and _sidecars_complete(dest, meta, per_song_folder, save_cover_file)
            if not complete:
                cover = pool.cover(meta.cover_url, lambda: download_cover_bytes(meta.cover_url, session))
        return _ScrapeResult(before, duration, match, cover, bool(session.limited_hosts))

    ok_cnt = 0
    skip_cnt = 0
    local_skips = 0
    miss_cnt = 0
    err_cnt = sheet_errors
    split_count = 0
    encoded = copied = failed = original_bytes = archive_bytes = 0
    artists: set[str] = set()
    track_count = sum(isinstance(t, CueTrack) for t in tasks)
    if track_count:
        emit("info", f"CUE 自动分轨共 {track_count} 轨，保留原盘和曲目表")

    # 原地覆盖时，目标有可能是尚未整理的另一首输入，不能用预取结果覆盖它。
    remaining = {p.resolve() for p in tasks if isinstance(p, Path)} if conflict_policy == "overwrite" else set()
    with (
        closing(connect_db(db_path)) as conn,
        duplicate_candidates(db_path, enabled=conflict_policy == "skip") as indexed,
        closing(ScrapePool(workers, delay_sec, stop_event)) as pool,
        conn,
    ):
        last_commit = time.monotonic()

        def commit_batch() -> None:
            # 用写入线程的连接统计已提交记录，跳过、覆盖和补录不会虚增收录数。
            nonlocal last_commit
            if conn.in_transaction:
                conn.commit()
                last_commit = time.monotonic()
                if on_library_count is not None:
                    on_library_count(conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0])

        for idx, (task, lookup) in enumerate(pool.ordered(scrape, tasks), start=1):
            track = task if isinstance(task, CueTrack) else None
            src_file = track.source if track else task
            if pool.stop.is_set():
                break
            # 仅合并已就绪的连续结果，不在等待网络或执行转码时占用数据库写锁。
            # 慢盘复制大文件时也要及时提交上一首，不等整个并发批次完成。
            refresh_due = on_library_count is not None and time.monotonic() - last_commit >= 0.5
            if refresh_due or not lookup.done() or track or compress or (idx - 1) % workers == 0:
                commit_batch()

            try:
                display_name = str(src_file.relative_to(input_dir)) if input_dir.is_dir() else src_file.name
            except Exception:
                display_name = src_file.name

            if track:
                display_name = f"{track.sheet.name} · {track.number:02d} {track.title}"
            # 记录用户可定位的文件，成功移动后再切换到新路径，分轨始终定位到曲目表。
            issue_path = track.sheet if track else src_file
            if on_progress is not None:
                on_progress(idx - 1, total, display_name)

            try:
                if remaining and not track:
                    remaining.discard(src_file.resolve())
                correction = src_file.with_suffix(".wvc")
                has_correction = src_file.suffix.lower() == ".wv" and correction.is_file()
                if has_correction:
                    emit("info", "  保留 WavPack 原件和 WVC 校正文件。分轨及转码仅解码 WV 主音轨。")
                emit("info", f"[{idx}/{total}] 正在处理：{display_name}")
                result = lookup.result()
                if pool.stop.is_set():
                    raise CancelledError
                if not _unchanged(src_file, result.source_stat):
                    raise ValueError("检索期间源文件已更改，请重新整理此文件")

                if isinstance(result, _LocalMatch):
                    if not all(_unchanged(p, stamp) for p, stamp in result.files.items()):
                        raise ValueError("查重期间目标文件已更改，请重新整理此文件")
                    record = result.record
                    upsert_song(conn, record, commit=False)
                    skip_cnt += 1
                    local_skips += 1
                    emit("info", f"  本地已核实，跳过联网：{record['unified_name']}")
                    rows.append({"orig": display_name, "status": "跳过(本地已核实)", "name": record["unified_name"],
                                 "styles": " / ".join(record.get("styles") or []) or "未分类", "lrc": "有"})
                    if on_progress is not None:
                        on_progress(idx, total, display_name)
                    continue

                meta, used_query, is_net_err, reject_reason = result.match
                if result.rate_limited:
                    emit("warn", "  音源限流，已暂停向该站点发起新请求。频繁出现时请调低同时刮削歌曲数。")
                if track:
                    if meta is None:
                        emit("warn", f"  {reject_reason or '未获取在线信息'}，使用 CUE 曲目信息")
                        meta = SongMetadata("", "", source="CUE")
                    # 保留用户的曲名、表演者和专辑，在线结果补充歌词、封面和缺失字段。
                    meta = dataclasses.replace(
                        meta, title=track.title or meta.title or f"{track.sheet.stem} - {track.number:02d}",
                        artist=track.artist or meta.artist, album=track.album or meta.album,
                        release_year=track.year or meta.release_year, track_number=track.number,
                        primary_artist="" if track.artist else meta.primary_artist, duration_ms=result.duration_ms,
                    )
                if meta is None:
                    if is_net_err or result.rate_limited:
                        emit("error", f"  网络异常、接口超时或限流，已保留原文件：{src_file.name}")
                        err_cnt += 1
                        reason = "音源限流，请稍后重试或调低同时刮削歌曲数" if result.rate_limited else "网络连接失败或音源接口超时"
                        record_issue(display_name, "网络异常", issue_path, reason)
                    else:
                        if reject_reason:
                            emit("warn", f"  ⚠️ {reject_reason}")
                            status_label = "时长不匹配拦截"
                        else:
                            emit("error", f"  未命中任何音源：{src_file.name}")
                            status_label = "未命中"

                        # 保存到源目录模式下，未命中/时长不符的歌曲一律安全保留在原源目录不乱挪！
                        if (not save_to_source_dir) and move_unmatched and not has_correction and src_file.exists():
                            issue_path = safe_move(src_file, unmatched_dir)
                            emit("warn", f"  已移至未匹配目录：{issue_path.name}")
                        miss_cnt += 1
                        record_issue(display_name, status_label, issue_path, reject_reason or "未命中任何音源", lrc="无")
                    if on_progress is not None:
                        on_progress(idx, total, display_name)
                    continue

                unified_name = format_unified_name(naming_pattern, meta)
                if track:
                    plan = ArchiveCopy(src_file, track.info, bitrate if compress else 0, track, audio_notice)
                else:
                    plan = ArchiveCopy(src_file, probe(src_file), bitrate, on_notice=audio_notice) if compress else None
                suffix = plan.suffix if plan else src_file.suffix.lower()
                root = src_file.parent if save_to_source_dir else library_dir
                if track and save_to_source_dir:
                    root = src_file.parent / (sanitize_filename(track.sheet.stem) + " (分轨)")
                    if root.is_symlink() or root.resolve().parent != src_file.parent:
                        raise AudioError("分轨输出目录必须位于原盘旁")
                    root.mkdir(exist_ok=True)
                    (root / OUTPUT_MARKER).touch(exist_ok=True)
                dest_audio = archive_path(root, meta, unified_name, suffix, by_artist, per_song_folder)
                song_folder = dest_audio.parent
                if not song_folder.resolve().is_relative_to(root.resolve()):
                    raise ValueError("目标目录超出了所选曲库范围")
                song_folder.mkdir(parents=True, exist_ok=True)

                if dest_audio.resolve() in protected:
                    raise AudioError("归档路径与 CUE 原盘重合")
                same_file = is_same_file_path(src_file, dest_audio)
                if plan and (same_file or dest_audio.is_symlink()):
                    raise AudioError("归档路径指向原件或符号链接，已取消写入")
                styles_str = " / ".join(meta.styles) if meta.styles else "未分类"

                # 情况 1: 源文件本身已在目标位置（源目录模式已规范命名，或平铺原地整理）
                if same_file:
                    if src_file.name != dest_audio.name:
                        os.replace(str(src_file), str(dest_audio))
                        issue_path = dest_audio

                    only_missing = conflict_policy == "skip" and _sidecars_complete(
                        dest_audio, meta, per_song_folder, save_cover_file,
                    )
                    has_lrc, _, _ = _write_sidecars_and_upsert(
                        conn=conn,
                        cover_data=result.cover,
                        meta=meta,
                        used_query=used_query,
                        orig_filename=src_file.name,
                        original_stat=result.source_stat,
                        unified_name=unified_name,
                        song_folder=song_folder,
                        dest_audio=dest_audio,
                        per_song_folder=per_song_folder,
                        write_tags=write_tags,
                        save_cover_file=save_cover_file,
                        only_fill_missing=only_missing,
                    )
                    lrc_str = f"有({meta.lyric_source})" if has_lrc else "无"
                    if only_missing:
                        emit("warn", f"  已存在且配套文件齐全，已同步入库：{unified_name}")
                        skip_cnt += 1
                        rows.append({"orig": display_name, "status": "已同步入库", "name": unified_name, "styles": styles_str, "lrc": lrc_str})
                    else:
                        emit("success", f"  ✓ 原地补全并入库 [{meta.source}] {unified_name} | 风格：{styles_str} | 歌词：{lrc_str}")
                        ok_cnt += 1
                        rows.append({"orig": display_name, "status": f"成功({meta.source})", "name": unified_name, "styles": styles_str, "lrc": lrc_str})

                    if on_progress is not None:
                        on_progress(idx, total, display_name)
                    continue

                # 情况 2: 目标位置已存在另一个同名文件（非源文件自身）
                if dest_audio.exists():
                    if conflict_policy == "skip":
                        has_lrc, _, _ = _write_sidecars_and_upsert(
                            conn=conn,
                            cover_data=result.cover,
                            meta=meta,
                            used_query=used_query,
                            orig_filename=src_file.name,
                            original_stat=result.source_stat,
                            unified_name=unified_name,
                            song_folder=song_folder,
                            dest_audio=dest_audio,
                            per_song_folder=per_song_folder,
                            write_tags=write_tags,
                            save_cover_file=save_cover_file,
                            only_fill_missing=True,
                        )
                        lrc_str = f"有({meta.lyric_source})" if has_lrc else "无"
                        emit("warn", f"  目标已存在同名歌曲，已补齐歌词/信息并确保入库（跳过重复音频）：{unified_name}")
                        skip_cnt += 1
                        rows.append({"orig": display_name, "status": "跳过(已入库)", "name": unified_name, "styles": styles_str, "lrc": lrc_str})
                        if on_progress is not None:
                            on_progress(idx, total, display_name)
                        continue

                    elif conflict_policy == "rename":
                        dup_idx = 2
                        base_uname = unified_name
                        while True:
                            cand_uname = f"{base_uname} ({dup_idx})"
                            cand_audio = archive_path(root, meta, cand_uname, suffix, by_artist, per_song_folder)
                            cand_folder = cand_audio.parent
                            if not cand_folder.resolve().is_relative_to(root.resolve()):
                                raise ValueError("目标目录超出了所选曲库范围")
                            if not cand_audio.exists() and not cand_audio.is_symlink():
                                unified_name = cand_uname
                                song_folder = cand_folder
                                song_folder.mkdir(parents=True, exist_ok=True)
                                dest_audio = cand_audio
                                break
                            dup_idx += 1

                    elif conflict_policy == "overwrite":
                        if remaining and dest_audio.resolve() in remaining:
                            raise AudioError("目标是另一首待处理原件，请使用自动编号")
                        if move_source and not plan and not has_correction:
                            dest_audio.unlink(missing_ok=True)
                    else:
                        raise ValueError(f"不支持的同名冲突策略：{conflict_policy}")

                # 情况 3: 移动/重命名或复制音频文件，写出标签 / .lrc / .json / .jpg 并入库
                # 在「保存到源目录」模式下，默认直接重命名原文件（除非用户显式关闭 move_source 希望保留旧名原文件副本）
                copy_correction = has_correction and suffix == ".wv"
                if copy_correction and dest_audio.with_suffix(".wvc").exists():
                    raise AudioError("目标目录已有同名 WVC 校正文件，请选择自动编号")
                if plan:
                    source_size = src_file.stat().st_size
                    action = f"转为 MP3 {bitrate} kbps" if plan.encode else ("分轨为 FLAC" if track else "保留原编码")
                    emit("info", f"  {action}  ·  {dest_audio.relative_to(root)}")
                elif move_source and not has_correction:
                    shutil.move(str(src_file), str(dest_audio))
                    issue_path = dest_audio
                else:
                    shutil.copy2(str(src_file), str(dest_audio))

                has_lrc, _, _ = _write_sidecars_and_upsert(
                    conn=conn,
                    cover_data=result.cover,
                    meta=meta,
                    used_query=used_query,
                    orig_filename=src_file.name,
                    original_stat=result.source_stat,
                    unified_name=unified_name,
                    song_folder=song_folder,
                    dest_audio=dest_audio,
                    per_song_folder=per_song_folder,
                    write_tags=write_tags,
                    save_cover_file=save_cover_file,
                    only_fill_missing=False,
                    archive_copy=plan,
                )
                if copy_correction:
                    shutil.copy2(correction, dest_audio.with_suffix(".wvc"))
                if by_artist:
                    artists.add(artist_directory(meta).casefold())
                if track:
                    split_count += 1
                if plan and compress:
                    # 整盘字节数只统计一次，按对应曲目时长分摊。
                    original_bytes += round(source_size * track.duration / track.info.duration) if track else source_size
                    archive_bytes += dest_audio.stat().st_size
                    if plan.encode:
                        encoded += 1
                    else:
                        copied += 1

                lrc_str = f"有({meta.lyric_source})" if has_lrc else "无"
                loc_tag = "已保存至源目录" if save_to_source_dir else "已入库"
                emit("success", f"  ✓ {loc_tag} [{meta.source}] {unified_name} | 风格：{styles_str} | 歌词：{lrc_str}")
                ok_cnt += 1
                rows.append({
                    "orig": display_name,
                    "status": f"成功({meta.source})",
                    "name": unified_name,
                    "styles": styles_str,
                    "lrc": lrc_str,
                })

            except CancelledError:
                break
            except AudioError as exc:
                failed += int(compress)
                err_cnt += 1
                status = "分轨失败" if track else "归档失败"
                emit("error", f"  {status}，已保留原件：{display_name} ({exc})")
                record_issue(display_name, status, issue_path, str(exc))
            except PermissionError as exc:
                err_cnt += 1
                emit("error", f"  处理失败（文件正被播放器或其他程序占用，请关闭占用后重试）：{src_file.name} ({exc})")
                record_issue(display_name, "文件被占用", issue_path, f"请关闭占用程序或检查文件权限（{exc}）")
            except Exception as exc:
                err_cnt += 1
                emit("error", f"  处理异常（已隔离，继续处理下一首）：{src_file.name} -> {exc}")
                record_issue(display_name, "异常失败", issue_path, str(exc) or type(exc).__name__)

            if on_progress is not None:
                on_progress(idx, total, display_name)

        commit_batch()
        completed = len(rows) - sheet_errors
        stopped = completed < total
        if stopped:
            emit("warn", f"已收到停止指令，安全终止（已完成 {completed}/{total} 首）。")

    emit("info", f"任务结束：成功入库 {ok_cnt} 首 | 跳过/已同步 {skip_cnt} 首 | 未命中/时长拦截 {miss_cnt} 首 | 异常 {err_cnt} 首")
    if local_skips:
        emit("info", f"其中 {local_skips} 首已在本地核实，未发起联网请求。")
    if track_count:
        emit("info", f"本次新生成 {split_count} 轨，原盘与 CUE 已保留")
    if by_artist:
        emit("info", f"本次归档到 {len(artists)} 个歌手目录")
    if compress:
        emit("info", f"转码 {encoded} 首    保留原编码 {copied} 首    压缩归档失败 {failed} 首")
        if original_bytes:
            diff = original_bytes - archive_bytes
            change = "减少" if diff >= 0 else "增加"
            emit("info", f"原件 {original_bytes / 1e6:.2f} MB → 副本 {archive_bytes / 1e6:.2f} MB，"
                         f"副本体积{change} {abs(diff) / 1e6:.2f} MB（{abs(diff) / original_bytes:.1%}）")
    return {
        "cue_tracks": split_count,
        "cue_errors": sheet_errors,
        "artist_folders": len(artists),
        "transcoded": encoded,
        "copied": copied,
        "compression_errors": failed,
        "original_bytes": original_bytes,
        "archive_bytes": archive_bytes,
        "ok": ok_cnt,
        "skipped": skip_cnt,
        "local_skips": local_skips,
        "missed": miss_cnt,
        "errors": err_cnt,
        "stopped": stopped,
        "total": total,
        "rows": rows,
        "issues": issues,
    }


def main() -> int:
    from app_config import get_app_dir, load_or_init_config, resolve_app_path

    parser = argparse.ArgumentParser(description="独立音乐曲库整理与统一命名入库工具")
    parser.add_argument("input_path", nargs="?", help="可选：指定待整理目录、音频文件或 CUE 曲目表（默认读取 config.yaml 的 input）")
    parser.add_argument("--config", default="", help="配置文件路径")
    parser.add_argument("--copy", action="store_true", help="复制文件入库（保留 input 原文件）")
    parser.add_argument("--overwrite", action="store_true", help="曲库已存在同名歌曲时强制覆盖")
    parser.add_argument("--flat", action="store_true", help="关闭每首歌独立子文件夹，采用单目录平铺存储")
    parser.add_argument("--in-place", action="store_true", help="保存到源目录：直接在每首歌原所在文件夹生成歌词/JSON/封面")
    parser.add_argument("--no-duration-check", action="store_true", help="关闭歌曲时长匹配校验")
    parser.add_argument("--workers", type=int, choices=range(1, MAX_SCRAPE_WORKERS + 1),
                        help="本次同时刮削的歌曲数，设为 1 逐首检索")
    parser.add_argument("--max-duration-diff", type=float, default=0.0, help="允许最大时长误差秒数（如 10）")
    parser.add_argument("--reindex", action="store_true", help="扫描曲库目录重建 SQLite 检索库")
    args = parser.parse_args()

    app_dir = get_app_dir()
    cfg_path = Path(args.config).resolve() if args.config else (app_dir / "config.yaml")
    cfg, _ = load_or_init_config(cfg_path)
    cfg = copy.deepcopy(cfg)

    paths_cfg = cfg.get("paths", {})
    org_cfg = cfg.setdefault("organize", {})
    if args.workers is not None:
        org_cfg["scrape_workers"] = args.workers
    if args.in_place:
        org_cfg["save_to_source_dir"] = True

    scan_root = resolve_app_path(
        paths_cfg.get("input", "input") if org_cfg.get("save_to_source_dir") else paths_cfg.get("library", "library"),
        app_dir,
    )
    db_path = resolve_app_path(paths_cfg.get("database", "library.db"), app_dir)

    if args.reindex:
        conn = connect_db(db_path)
        total = rebuild_index_from_library(conn, scan_root)
        conn.close()
        console.print(Text(f"索引重建完成！扫描目录 {scan_root}，共收录 {total} 首歌曲 -> {db_path}", style="bold green"))
        return 0

    if args.copy:
        org_cfg["move_source"] = False
        org_cfg["move_unmatched"] = False
    if args.overwrite:
        org_cfg["conflict_policy"] = "overwrite"
    if args.flat:
        cfg.setdefault("naming", {})["per_song_folder"] = False
    if args.no_duration_check:
        org_cfg["verify_duration"] = False
    if args.max_duration_diff > 0:
        org_cfg["max_duration_diff_sec"] = args.max_duration_diff

    override_input = Path(args.input_path).resolve() if args.input_path else None

    def cli_log(level: str, msg: str) -> None:
        style_map = {"success": "green", "warn": "yellow", "error": "red", "info": "cyan"}
        color = style_map.get(level, "white")
        console.print(Text(msg, style=color))

    res = run_organize_batch(
        cfg=cfg,
        base_dir=app_dir,
        override_input=override_input,
        on_log=cli_log,
    )

    rows = res.get("rows") or []
    if rows:
        console.print()
        table = Table(title="曲库入库整理汇总", show_header=True)
        table.add_column("原文件名")
        table.add_column("状态")
        table.add_column("统一命名", style="bold cyan")
        table.add_column("风格标签", style="magenta")
        table.add_column("歌词")
        for r in rows:
            st = r["status"]
            color = "green" if st.startswith("成功") else ("yellow" if ("跳过" in st or "已同步" in st or "时长" in st) else "red")
            table.add_row(Text(r["orig"]), Text(st, style=color), Text(r["name"]), Text(r["styles"]), Text(r["lrc"]))
        console.print(table)

    issues = res.get("issues") or []
    if issues:
        console.print()
        pending = Table(title=f"待处理清单（{len(issues)} 项）")
        pending.add_column("原文件或曲目")
        pending.add_column("状态", style="yellow")
        pending.add_column("原因")
        pending.add_column("当前路径")
        for issue in issues:
            pending.add_row(Text(issue["orig"]), Text(issue["status"]), Text(issue["reason"]), Text(issue["path"]))
        console.print(pending)

    return 0 if res.get("errors", 0) == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
