#!/usr/bin/env python3
"""
独立音乐曲库整理与统一命名入库工具 (MusicLibrary v1.1.0+)
功能：
  1. 支持递归扫描 input/ 目录中的散乱歌曲（结合文件名清洗 + 原音频内嵌标签兜底检索）
  2. 多源联网检索（网易云音乐 / 酷狗音乐 / LRCLIB / iTunes），内置「歌曲总时长 + LRC 歌词时间轴」双重时长校验，严防剪辑版/Live版/同名异曲错配歌词
  3. 支持多种目录模式：
     - 保存到源目录 (save_to_source_dir=True)：只需选 input，直接在每首歌原所在文件夹重命名并生成同名 .lrc / .json / .jpg
     - 独立子文件夹 (per_song_folder=True)：归档至 library/<歌手 - 歌名>/
     - 平铺、歌手、首字母、首字母+歌手和智能混合，可叠加每首歌独立目录
  4. 支持常见有损与无损音频的标签写入，具备断网防误移保护与单曲异常隔离
"""

from __future__ import annotations

import argparse
import base64
import copy
import dataclasses
import difflib
import errno
import json
import os
import re
import shutil
import sqlite3
import stat
import time
import wave
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event, Lock
from typing import Any

import requests
import yaml
from rich.console import Console
from rich.table import Table
from rich.text import Text

from app_config import DEFAULT_SCRAPE_WORKERS, MAX_SCRAPE_WORKERS
from archive_rules import (
    MODES, alternate_json_path, apply_upgrades, archive_mode, archive_path, artist_directory, artist_initial,
    artist_name, preview_upgrades, sanitize_filename,
)
from audio_tags import AUDIO_EXTS, FORMATS, read_backup, read_embedded, write_embedded
from audio_tools import ArchiveCopy, AudioError, BITRATES, DEFAULT_BITRATE, MAX_AUDIO_WORKERS, audio_worker_count, probe
from cue_sheet import CueTrack, OUTPUT_MARKER, expand_cues
from db import connect_db, duplicate_candidates, rebuild_index_from_library, upsert_song
from deezer_source import search_deezer
from musicbrainz_source import search_musicbrainz
import qq_batch
import qq_credentials
import qq_source
from recording_catalog import RecordingCatalog, fingerprint, hint_key
from scrape_pool import Cover, ScrapePool, ScrapeSession
from scrape_sources import DEFAULT_SOURCES, PROVIDERS, ScrapeSource, normalize_sources, should_query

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
    source_duration_ms: int = 0
    source_ids: dict[str, str] = dataclasses.field(default_factory=dict)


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
    archive_copy: ArchiveCopy | None = None
    prepared: Path | None = None
    notices: list[str] = dataclasses.field(default_factory=list)
    hint: str = ""
    digest: str = ""
    reused: bool = False
    grouped: bool = False


@dataclasses.dataclass
class _LocalMatch:
    source_stat: os.stat_result
    record: dict[str, Any]
    files: dict[Path, os.stat_result]
    repairs: dict[Path, bytes] = dataclasses.field(default_factory=dict)
    queried: bool = False


@dataclasses.dataclass
class _Lookup:
    task: Path | CueTrack
    before: os.stat_result
    title: str
    artist: str
    duration: int
    name: str
    partial: _LocalMatch | None
    index: int = 0
    hint: str = ""
    previous: sqlite3.Row | None = None
    group: _Group | None = None
    album_required: bool = False


@dataclasses.dataclass
class _Group:
    members: list[qq_batch.Hint]
    lock: Lock = dataclasses.field(default_factory=Lock)
    future: Future | None = None


class _IncompleteLookup(Exception):
    """已找到候选，但本次请求失败，保留原件以便继续补全。"""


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


def read_audio_hints(audio_path: Path, *, extra: dict | None = None) -> tuple[str, str, int]:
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
            if extra is not None:
                extra.update(album=info.album, track=info.track)
            return info.title, info.artist, info.duration_ms
        easy = mutagen.File(audio_path, easy=True)
        if easy is not None:
            if getattr(easy, "info", None) and getattr(easy.info, "length", 0):
                duration_ms = int(round(easy.info.length * 1000))
            tags = easy.tags or {}
            if extra is not None:
                album = tags.get("album") or [""]
                track = tags.get("tracknumber") or [""]
                number = str(track[0]).partition("/")[0].strip()
                extra.update(album=str(album[0]), track=int(number) if number.isdecimal() and len(number) <= 4 else 0)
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
def _get_json(session: requests.Session, url: str, **kwargs) -> Any:
    if isinstance(session, ScrapeSession):
        return session.get_json(url, **kwargs)
    response = session.get(url, **kwargs)
    if response.status_code >= 400:
        raise requests.RequestException("检索请求未成功")
    return response.json()


def fetch_netease_styles(song_id: str, session: requests.Session) -> list[str]:
    tags: list[str] = []
    try:
        pl = _get_json(session,
            "https://music.163.com/api/discovery/simiPlaylist",
            params={"songid": song_id, "limit": 6},
            headers=NETEASE_HEADERS,
            timeout=8,
        )
        counts: dict[str, int] = {}
        for p in pl.get("playlists") or []:
            for t in p.get("tags") or []:
                if t in KEEP_NETEASE_TAGS:
                    counts[t] = counts.get(t, 0) + 1
        tags = [k for k, _ in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:5]]
    except Exception:
        pass
    return tags


def _netease_lyrics(sid: str, client: requests.Session, duration: int, verify: bool, limit: int) -> str:
    try:
        lyr = _get_json(client,
            "https://music.163.com/api/song/lyric",
            params={"id": sid, "lv": 1, "kv": 1, "tv": -1},
            headers=NETEASE_HEADERS, timeout=10,
        )
        raw = clean_lrc_text((lyr.get("lrc") or {}).get("lyric") or "")
        if raw and is_lrc_compatible_with_duration(raw, duration, verify, limit):
            return raw
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        pass
    return ""


def _netease_detail(session: requests.Session, sid: str) -> dict:
    """批量只共享 ID 查询，不能按返回顺序或其他录音的专辑填充。"""
    from request_batches import batch_lookup

    url = "https://music.163.com/api/song/detail/"

    def fetch(client, keys):
        params = {"ids": "[" + ",".join(keys) + "]"}
        if len(keys) == 1:
            params["id"] = keys[0]
        data = _get_json(client, url, params=params, headers=NETEASE_HEADERS, timeout=10)
        songs = data.get("songs")
        if not isinstance(songs, list) or str(data.get("code", 200)) != "200":
            return {}
        found = {}
        requested = set(keys)
        for song in songs:
            if not isinstance(song, dict):
                continue
            key = str(song.get("id", ""))
            if not key and len(keys) == len(songs) == 1:
                # 兼容原单曲详情，不接受无 ID 的批量行。
                key = keys[0]
            if key in requested:
                if key in found and found[key] != song:
                    found[key] = None
                elif key not in found:
                    found[key] = song
        return {k: v for k, v in found.items() if v}

    if not sid.isascii() or not sid.isdecimal() or len(sid) > 20:
        return {}
    return batch_lookup(session, url, [sid], fetch, host="music.163.com").get(sid, {})


def search_netease(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
    *, source: ScrapeSource | None = None,
) -> tuple[SongMetadata | None, bool]:
    source = source or PROVIDERS["ne"]
    try:
        resp = _get_json(session,
            source["url"],
            params={"s": query, "type": 1, "limit": 10, "offset": 0},
            headers=NETEASE_HEADERS,
            timeout=10,
        )
        if str(resp.get("code", 200)) != "200" or not isinstance(resp.get("result"), dict):
            return None, False
        songs = resp["result"].get("songs")
        if not isinstance(songs, list):
            return None, resp["result"].get("songCount") == 0
    except requests.RequestException:
        return None, False
    except Exception:
        return None, False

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

    def fetch_lyrics(client: requests.Session) -> str:
        return _netease_lyrics(sid, client, local_duration_ms, verify_duration, max_diff_ms)

    # 先完成候选和时长校验，再用空闲连接同时请求详情、歌词和风格。
    fields = source["fields"]
    lyrics_job = styles_job = None
    if isinstance(session, ScrapeSession) and session.pool.workers > 1:
        if "lyrics" in fields:
            lyrics_job = session.pool.submit_field(session, fetch_lyrics, provider="ne")
        if "genre" in fields:
            styles_job = session.pool.submit_field(
                session, lambda client: fetch_netease_styles(sid, client), provider="ne",
            )

    try:
        alb = _netease_detail(session, sid).get("album")
        if isinstance(alb, dict):
            cover_url = alb.get("picUrl") or ""
            if alb.get("name"):
                album = alb["name"]
            pub_ts = alb.get("publishTime")
            if pub_ts and pub_ts > 0:
                release_year = str(datetime.fromtimestamp(pub_ts / 1000, tz=timezone.utc).year)
    except Exception:
        pass

    synced_lrc = ""
    if "lyrics" in fields:
        synced_lrc = lyrics_job.result() if lyrics_job else fetch_lyrics(session)
    styles = []
    if "genre" in fields:
        styles = styles_job.result() if styles_job else fetch_netease_styles(sid, session)

    return (
        SongMetadata(
            title=title,
            artist=artists,
            primary_artist=next((a["name"] for a in s.get("artists") or [] if a.get("name")), ""),
            album=album,
            release_year=release_year,
            duration_ms=duration_ms,
            cover_url=cover_url if "cover" in source["fields"] else "",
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
        r = _get_json(session, "http://krcs.kugou.com/search", params=params, headers=GENERIC_HEADERS, timeout=10)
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
            dl = _get_json(session,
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
            )
            content = dl.get("content")
            if not content:
                continue
            decoded = clean_lrc_text(base64.b64decode(content).decode("utf-8", errors="replace"))
            if decoded and is_lrc_compatible_with_duration(decoded, target_duration_ms, verify_duration, max_diff_ms):
                return decoded
        return ""
    except Exception:
        return ""


def _kugou_album(session: requests.Session, album_id) -> tuple[str, str]:
    try:
        alb = _get_json(session,
            "http://mobilecdn.kugou.com/api/v3/album/info",
            params={"albumid": album_id}, headers=GENERIC_HEADERS, timeout=8,
        ).get("data") or {}
        pub = (alb.get("publishtime") or "")[:4]
        return (alb.get("imgurl") or "").replace("{size}", "400"), pub if len(pub) == 4 and pub.isdigit() else ""
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        return "", ""


def search_kugou(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
    *, source: ScrapeSource | None = None,
    album_jobs: list[tuple[SongMetadata, Future, bool]] | None = None,
) -> tuple[SongMetadata | None, bool]:
    source = source or PROVIDERS["kg"]
    try:
        resp = _get_json(session,
            source["url"],
            params={"format": "json", "keyword": query, "page": 1, "pagesize": 10},
            headers=GENERIC_HEADERS,
            timeout=10,
        )
        if str(resp.get("status", 1)) != "1" or not isinstance(resp.get("data"), dict):
            return None, False
        items = resp["data"].get("info")
        if not isinstance(items, list):
            return None, False
    except requests.RequestException:
        return None, False
    except Exception:
        return None, False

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

    def get_lyrics(client: requests.Session) -> str:
        return fetch_kugou_lyrics(
            f"{title} {artist}".strip(), song_hash, client,
            target_duration_ms=local_duration_ms or duration_ms,
            verify_duration=verify_duration, max_diff_ms=max_diff_ms,
        )

    want_lyrics = "lyrics" in source["fields"]
    lyrics_job = None
    album_id = item.get("album_id")
    if album_id and want_lyrics and isinstance(session, ScrapeSession) and session.pool.workers > 1:
        lyrics_job = session.pool.submit_field(session, get_lyrics, provider="kg")
    album_job = None
    if album_id:
        if album_jobs is not None and isinstance(session, ScrapeSession):
            album_job = session.pool.submit_field(
                session, lambda client: _kugou_album(client, album_id), provider="kg",
            )
        else:
            art, release_year = _kugou_album(session, album_id)
            cover_url = cover_url or art

    lrc = ""
    if want_lyrics:
        lrc = lyrics_job.result() if lyrics_job else get_lyrics(session)

    meta = SongMetadata(
        title=title,
        artist=artist,
        album=album,
        release_year=release_year,
        duration_ms=duration_ms,
        cover_url=cover_url if "cover" in source["fields"] else "",
        synced_lyrics=lrc,
        plain_lyrics=strip_lrc_timestamps(lrc) if lrc else "",
        language=language if "language" in source["fields"] else "",
        source="Kugou",
        lyric_source="Kugou" if lrc else "",
        source_id=song_hash,
        match_score=round(sc, 3),
    )
    if album_job is not None:
        album_jobs.append((meta, album_job, "cover" in source["fields"]))
    return meta, True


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
    *, source: ScrapeSource | None = None,
) -> tuple[SongMetadata | None, bool]:
    source = source or PROVIDERS["it"]
    try:
        resp = _get_json(session,
            source["url"],
            params={"term": query, "media": "music", "entity": "song", "limit": 8, "country": "CN"},
            headers=GENERIC_HEADERS,
            timeout=10,
        )
        if not isinstance(resp.get("results"), list):
            return None, False
        items = resp["results"]
    except requests.RequestException:
        return None, False
    except Exception:
        return None, False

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
            cover_url=art if "cover" in source["fields"] else "",
            styles=[mapped_genre] if mapped_genre and "genre" in source["fields"] else [],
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
    *, source: ScrapeSource | None = None,
) -> tuple[SongMetadata | None, bool]:
    source = source or PROVIDERS["lr"]
    try:
        items = _get_json(session, source["url"], params={"q": query}, headers=GENERIC_HEADERS, timeout=10)
    except requests.RequestException:
        return None, False
    except Exception:
        return None, False

    if not isinstance(items, list):
        return None, False
    if not items:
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

        raw_synced = clean_lrc_text(it.get("syncedLyrics") or "") if "lyrics" in source["fields"] else ""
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
    plain = ""
    if "lyrics" in source["fields"]:
        plain = clean_lrc_text(it.get("plainLyrics") or "") or strip_lrc_timestamps(synced)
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


def _same_lyrics_target(left: SongMetadata, right: SongMetadata) -> bool:
    artist = normalize_text(left.artist)
    title = normalize_text(left.title)
    # 两个版本都可能落在本地时长的容差内，仍需相互核对录音时长。
    return bool(artist and title and artist == normalize_text(right.artist) and title == normalize_text(right.title)
                and (not left.duration_ms or not right.duration_ms or abs(left.duration_ms - right.duration_ms) <= 3000))


def _fill_lyrics(
    candidates: list[SongMetadata], pending: dict[int, str], session: requests.Session,
    local_ms: int, verify: bool, limit: int, qq_client: qq_source.QQClient | None,
) -> bool:
    """按合并优先级逐个尝试同一录音，已取得有效同步词时不再请求其余候选。"""
    if not candidates:
        return False
    ordered = sorted(candidates, key=lambda m: m.match_score, reverse=True)
    top = ordered[0]
    for meta in ordered:
        if meta is not top and (meta.match_score < .72 or not _same_lyrics_target(meta, top)):
            continue
        if isinstance(session, ScrapeSession) and session.pool.stop.is_set():
            raise CancelledError
        kind = pending.pop(id(meta), None)
        if kind and not (meta.synced_lyrics or meta.plain_lyrics):
            if kind == "qq" and qq_client:
                qq_source.attach_lyric(meta, qq_client, session, local_ms, verify, limit)
            elif kind in ("ne", "kg"):
                if kind == "ne":
                    lrc = _netease_lyrics(meta.source_id, session, local_ms, verify, limit)
                else:
                    lrc = fetch_kugou_lyrics(
                        f"{meta.title} {meta.artist}".strip(), meta.source_id, session,
                        target_duration_ms=local_ms or meta.duration_ms,
                        verify_duration=verify, max_diff_ms=limit,
                    )
                if lrc:
                    meta.plain_lyrics = strip_lrc_timestamps(lrc)
                    if meta.plain_lyrics:
                        meta.lyric_source = meta.source
                        if LRC_TIMESTAMP_RE.search(lrc):
                            meta.synced_lyrics = lrc
        if meta.synced_lyrics and is_lrc_compatible_with_duration(meta.synced_lyrics, local_ms, verify, limit):
            return True
    return False


def query_song_multi_source(
    raw_name: str,
    session: requests.Session,
    tag_title: str = "",
    tag_artist: str = "",
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_duration_diff_sec: float = 10.0,
    *, sources: list[ScrapeSource] | None = None,
    qq_client: qq_source.QQClient | None = None, qq_row: dict | None = None,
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

    verified = qq_source.from_row(qq_row) if qq_row else None
    if verified:
        # 由整组确认的演奏者和版本也约束其他来源，不能用同名歌曲替换。
        search_plans = [(f"{verified.title} {verified.artist}", verified.title, verified.artist)]
    if not search_plans:
        return None, raw_name, False, ""

    best_meta: SongMetadata | None = None
    used_query = search_plans[0][0]
    failed_lookup = False
    rejections: list[DurationRejection] = []
    if sources is None:
        sources = DEFAULT_SOURCES
    adapters = {"ne": search_netease, "kg": search_kugou, "it": search_itunes_genre_and_meta, "lr": search_lrclib,
                "dz": search_deezer, "mb": search_musicbrainz, "qq": qq_source.search_qq}
    want_lyrics = any(s["enabled"] and "lyrics" in s["fields"] for s in sources)
    # 单来源仍并行取详情和歌词。存在多个可取词来源时，先让身份和风格互相印证。
    lyric_sources = [s for s in sources if s["enabled"] and s["when"] == "always"
                     and "lyrics" in s["fields"] and s["kind"] in ("qq", "kg", "ne")]
    deferred = {}
    if len(lyric_sources) > 1:
        for src in lyric_sources:
            # 已整组确认且排在首选的 QQ 候选为满分，可立即与其他平台的检索并行取词。
            if verified and src is lyric_sources[0] and src["kind"] == "qq":
                continue
            deferred[src["key"]] = dict(src, fields=[field for field in src["fields"] if field != "lyrics"])

    parallel = isinstance(session, ScrapeSession) and session.pool.parallel_sources
    # 查询是否缺封面依赖专辑详情。有这类条件时必须先等详情再决定后续来源。
    overlap_albums = parallel and not any(s["enabled"] and s["when"] == "cover" for s in sources)
    for q, sp1, sp2 in search_plans:
        cands: list[SongMetadata] = []
        available: set[str] = set()
        pending: dict[int, str] = {}
        album_jobs: list[tuple[SongMetadata, Future, bool]] = []

        def lookup(src: ScrapeSource, client: requests.Session):
            rejected: list[DurationRejection] = []
            # 备用目录只接受完整的身份提示，不能在短关键词重试时丢掉歌手或版本。
            if not verified and src["kind"] in ("dz", "mb", "qq"):
                # “Song 2” 的尾号也可能是歌名的一部分。只检索原始文件名或完整标签。
                if (sp1, sp2) not in ((part1, part2), (tag_title, tag_artist)):
                    return None, True, rejected
                if not sp2 and (part2 or (tag_title and tag_artist)):
                    return None, True, rejected
            params = {}
            if overlap_albums and src["kind"] == "kg" and src["key"] in deferred:
                params["album_jobs"] = album_jobs
            if src["kind"] == "qq":
                if qq_client is None:
                    return None, False, rejected
                params.update(client=qq_client, row=qq_row)
            candidate, reachable = adapters[src["kind"]](
                q, sp1, sp2, client, local_duration_ms=local_duration_ms,
                verify_duration=verify_duration, max_diff_ms=max_diff_ms,
                rejections=rejected, source=deferred.get(src["key"], src), **params,
            )
            if verified and candidate and not _same_lyrics_target(verified, candidate):
                return None, reachable, rejected
            if (src["kind"] in ("dz", "mb", "qq") and candidate and not sp2 and tag_artist
                    and normalize_text(tag_artist) != normalize_text(candidate.artist)):
                return None, reachable, rejected
            return candidate, reachable, rejected

        # 无条件来源可以同时发起。条件判断、拒绝原因和同分排序仍严格按偏好顺序。
        independent = {}
        if parallel:
            enabled = [s for s in sources if s["enabled"]]
            for src in enabled[1:]:
                if src["when"] == "always":
                    independent[src["key"]] = session.pool.submit_field(
                        session, lambda client, src=src: lookup(src, client), source=True, provider=src["kind"],
                    )
        early = {}
        for i, source in enumerate(sources):
            if source["enabled"] and source["when"] == "lyrics" and pending:
                if _fill_lyrics(cands, pending, session, local_duration_ms, verify_duration, max_diff_ms, qq_client):
                    available.add("lyrics")
                else:
                    available.discard("lyrics")
            if not should_query(source, available):
                if source["key"] in early:
                    early.pop(source["key"]).result()
                continue
            kind = source["kind"]
            job = independent.get(source["key"])
            if job is not None:
                # 例如网易云没有风格而酷狗不提供风格，等待酷狗时就能确定必须查询 iTunes。
                # 只提前紧邻且条件已确定的来源，取结果和合并顺序均保持不变。
                following = next((s for s in sources[i + 1:] if s["enabled"]), None)
                if (following and following["when"] in {"genre", "cover"}
                        and following["when"] not in source["fields"] and should_query(following, available)
                        and not job.done()):
                    early[following["key"]] = session.pool.submit_field(
                        session, lambda client, src=following: lookup(src, client),
                        source=True, provider=following["kind"],
                    )
                candidate, reachable, rejected = job.result()
            elif source["key"] in early or (parallel and pending and source["when"] == "genre"):
                future = early.pop(source["key"], None) or session.pool.submit_field(
                    session, lambda client, src=source: lookup(src, client),
                    source=True, provider=kind,
                )
                if pending and cands and max(m.match_score for m in cands) == 1:
                    if _fill_lyrics(cands, pending, session, local_duration_ms, verify_duration, max_diff_ms, qq_client):
                        available.add("lyrics")
                candidate, reachable, rejected = future.result()
            else:
                candidate, reachable, rejected = lookup(source, session)
            rejections.extend(rejected)
            failed_lookup |= not reachable
            if candidate is None:
                continue
            # 仅有纯文本时仍可从同一录音升级为同步歌词，不能提前结束补查。
            if kind in ("ne", "kg") and candidate.synced_lyrics and candidate.lyric_source:
                candidate.plain_lyrics = candidate.plain_lyrics or strip_lrc_timestamps(candidate.synced_lyrics)
                if not candidate.plain_lyrics or not LRC_TIMESTAMP_RE.search(candidate.synced_lyrics):
                    candidate.synced_lyrics = ""
                    if not candidate.plain_lyrics:
                        candidate.lyric_source = ""
            if candidate.source_id:
                candidate.source_ids[source["key"]] = str(candidate.source_id)
            if kind == "qq" and source["when"] == "genre" and (cands or best_meta):
                matched = max(cands, key=lambda c: c.match_score, default=best_meta)
                if matched and not _same_lyrics_target(candidate, matched):
                    continue
            if source["when"] == "cover" and (cands or best_meta):
                # 补图不能替换当前曲目，也不能借用同名异曲的图片。
                matched = max(cands, key=lambda c: c.match_score, default=best_meta)
                if not matched or not _same_lyrics_target(candidate, matched):
                    continue
                if not matched.cover_url and candidate.cover_url and candidate.match_score >= 0.72:
                    matched.cover_url = candidate.cover_url
                    available.add("cover")
                if not cands or not (set(source["fields"]) - {"cover"}):
                    continue
                # 酷狗等来源同时提供歌词和语言，继续合并已勾选的字段，保留原有主候选。
                candidate.match_score = min(candidate.match_score, matched.match_score)
            if source["when"] == "lyrics":
                # 改用较短关键词重试时，仍需核对上一次匹配的歌曲。
                matched = max(cands, key=lambda c: c.match_score, default=best_meta)
                if matched and not _same_lyrics_target(candidate, matched):
                    continue
            # 保留原有来源标识；用户改名或添加兼容接口时，记录显示名称。
            if source["name"] != PROVIDERS[kind]["name"] or source["key"] != kind:
                candidate.source = source["name"]
                if candidate.lyric_source:
                    candidate.lyric_source = source["name"]
            if source["when"] == "lyrics" and cands and matched and matched.plain_lyrics:
                # 已经有纯文本时只升级同一首的同步歌词，不用补词来源替换整张专辑资料。
                if (candidate.match_score >= 0.72 and candidate.synced_lyrics and not matched.synced_lyrics
                        and is_lrc_compatible_with_duration(candidate.synced_lyrics, local_duration_ms,
                                                            verify_duration, max_diff_ms)):
                    matched.synced_lyrics = candidate.synced_lyrics
                    matched.lyric_source = candidate.lyric_source
                    available.add("lyrics")
                continue
            cands.append(candidate)
            if source["key"] in deferred:
                pending[id(candidate)] = kind
            if qq_client:
                # 新来源有风格但与最佳候选身份不同，仍应让后续来源为最佳候选补查。
                leader = max(cands, key=lambda c: c.match_score)
                aligned = [c for c in cands if _same_lyrics_target(c, leader)]
                available = {"info"}
                for field, attr in (("lyrics", "synced_lyrics"), ("genre", "styles"), ("cover", "cover_url")):
                    if any(getattr(c, attr) and (c is leader or c.match_score >= .72) for c in aligned):
                        available.add(field)
                continue
            available.add("info")
            if candidate.synced_lyrics:
                available.add("lyrics")
            if candidate.cover_url:
                available.add("cover")
            if candidate.styles:
                available.add("genre")

        if pending:
            _fill_lyrics(cands, pending, session, local_duration_ms, verify_duration, max_diff_ms, qq_client)
        for meta, album_job, want_art in album_jobs:
            art, meta.release_year = album_job.result()
            if want_art and not meta.cover_url:
                meta.cover_url = art

        if cands:
            # 优先匹配歌曲，同分沿用来源顺序。歌词作为补充字段，不让其他歌手凭歌词加分胜出。
            cands.sort(key=lambda m: m.match_score, reverse=True)
            top = cands[0]

            # 时长相近仍可能是同名异曲或不同版本，借用歌词前严格核对歌手与曲名。
            for other in cands[1:]:
                same_song = similarity(other.title, top.title) >= 0.85
                same_artist = similarity(other.artist, top.artist) >= 0.70
                if not same_song or other.match_score < 0.72:
                    continue
                same_recording = _same_lyrics_target(top, other)
                if qq_client and not same_recording:
                    continue
                if (same_recording and top.duration_ms and other.duration_ms
                        and abs(top.duration_ms - other.duration_ms) <= min(max_diff_ms, 3000)
                        and (not top.album or not other.album or normalize_text(top.album) == normalize_text(other.album))):
                    top.source_ids.update(other.source_ids)
                    if not top.album:
                        top.album = other.album
                if same_recording and not top.synced_lyrics and other.synced_lyrics:
                    if is_lrc_compatible_with_duration(other.synced_lyrics, local_duration_ms, verify_duration, max_diff_ms):
                        top.synced_lyrics = other.synced_lyrics
                        top.plain_lyrics = other.plain_lyrics
                        top.lyric_source = other.lyric_source
                elif same_recording and not (top.synced_lyrics or top.plain_lyrics) and other.plain_lyrics:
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

            bonus = 0.1 if best_meta and _same_lyrics_target(best_meta, top) else 0.0
            if best_meta is None or (top.match_score + (bonus if top.synced_lyrics else 0.0)) > (
                best_meta.match_score + (bonus if best_meta.synced_lyrics else 0.0)
            ):
                if (bonus and best_meta is not None and top.source_id and top.source_id == best_meta.source_id
                        and top.source == best_meta.source):
                    # 缩短关键词补词成功也要保留同一录音已有的资料。
                    for key in ("album", "release_year", "cover_url", "language", "primary_artist"):
                        if not getattr(top, key):
                            setattr(top, key, getattr(best_meta, key))
                    top.styles.extend(s for s in best_meta.styles if s not in top.styles)
                    if not (top.synced_lyrics or top.plain_lyrics):
                        top.synced_lyrics = best_meta.synced_lyrics
                        top.plain_lyrics = best_meta.plain_lyrics
                        top.lyric_source = best_meta.lyric_source
                best_meta = top
                used_query = q

            if best_meta.match_score >= 0.78 and (best_meta.synced_lyrics or not want_lyrics):
                break

    if best_meta is not None:
        best_meta.source_duration_ms = best_meta.duration_ms
        if local_duration_ms > 0:
            best_meta.duration_ms = local_duration_ms
        best_meta.styles = infer_extra_styles(best_meta)
        return best_meta, used_query, False, ""

    # 只有所有已询问的来源都明确无匹配，才允许移入未匹配目录。
    is_network_error = failed_lookup or (isinstance(session, ScrapeSession) and bool(session.failed_hosts))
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


def _matches_layout(root: Path, meta: SongMetadata, name: str, audio: Path,
                    mode: str, per_song: bool, allow_previous: bool) -> bool:
    """改变分组后仍可复用已验证的旧路径。命名模板变化时继续走常规整理。"""
    if audio == archive_path(root, meta, name, audio.suffix, mode, per_song):
        return True
    return allow_previous and any(
        audio == archive_path(root, meta, name, audio.suffix, layout, nested)
        for layout in ("flat", "artist", "letter", "both") for nested in (False, True)
    )


def _existing_layout(conn: sqlite3.Connection, root: Path, meta: SongMetadata, dest: Path,
                     mode: str, per_song: bool) -> Path:
    """联网后给旧分组补缺失的歌词或封面。只复用曲名、歌手、时长和格式一致的唯一文件。"""
    if not meta.duration_ms or dest.exists():
        return dest
    rows = conn.execute(
        "SELECT audio_path FROM songs WHERE unified_name=? AND artist=? AND title=? "
        "AND duration_ms>0 AND ABS(duration_ms-?)<=1000 LIMIT 9",
        (dest.stem, meta.artist, meta.title, meta.duration_ms),
    ).fetchall()
    if not rows or len(rows) > 8:
        return dest
    root = root.resolve()
    matches = []
    for row in rows:
        path = Path(row[0])
        if path.suffix.lower() != dest.suffix.lower() or not path.is_relative_to(root):
            continue
        if (_matches_layout(root, meta, dest.stem, path, mode, per_song, True)
                and path.is_file() and path.resolve() == path):
            matches.append(path)
    return matches[0] if len(matches) == 1 else dest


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
    # 每曲独立目录下同样可能存放多个格式，不能让后写的格式覆盖前一份配套记录。
    primary = song_folder / f"{unified_name}.json"
    if not primary.is_file():
        return primary

    try:
        existing_data = json.loads(primary.read_text(encoding="utf-8"))
        existing_audio = str(existing_data.get("audio_file") or "")
        if existing_audio and existing_audio.lower() != audio_filename.lower():
            if (song_folder / existing_audio).is_file():
                return alternate_json_path(song_folder / audio_filename)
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
    *, root: Path, pattern: str, mode: str, per_song: bool, save_cover: bool, allow_previous: bool,
    compress: bool, bitrate: int, max_diff_ms: int, protected: set[Path],
    indexed: Callable[[int, set[str]], list[Path]] | None, probe_slots: BoundedSemaphore, stop: Event,
    require_lyrics: bool = True, allow_missing: bool = False,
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
    stem = src.stem

    def candidates() -> Iterator[Path]:
        hints = [SongMetadata(title, artist, album=track.album if track else "", release_year=track.year if track else "")]
        if not track:
            first, second = parse_song_name(stem)
            hints.extend((SongMetadata(second, first), SongMetadata(first, second)))
        names = {stem}
        layouts = ("letter", "both") if mode == "smart" else (mode,)
        for i, hint in enumerate(hints):
            # 平铺模式下原名路径与歌手无关。缺标题的标签只在需要查索引时才格式化。
            name = format_unified_name(pattern, hint) if hint.title else ""
            if name:
                names.add(name)
            for suffix in suffixes:
                for layout in layouts:
                    if not track and (i == 0 or layout != "flat"):
                        yield archive_path(root, hint, stem, suffix, layout, per_song)
                    if name and (track or name != stem):
                        yield archive_path(root, hint, name, suffix, layout, per_song)
        # 处理原文件名与最终归档名完全不同、或模板引用专辑和年份的旧曲库。
        if indexed:
            names.update(format_unified_name(pattern, hint) for hint in hints if not hint.title)
            for path in indexed(duration, names):
                if path.suffix.lower() in suffixes and path.is_relative_to(resolved_root):
                    yield root / path.relative_to(resolved_root)

    output_suffix = suffixes[0] if len(suffixes) == 1 else None
    seen = set()
    partial = None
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
            # 同名多格式使用单独的配套文件。稍后会核对 audio_file，不必在此重复解析 JSON。
            alternate = alternate_json_path(audio)
            info = alternate if alternate.is_file() else audio.with_suffix(".json")
            lrc = audio.with_suffix(".lrc")
            files = {info: info.lstat()}
            missing_lyrics = missing_cover = False
            if require_lyrics or lrc.is_file():
                try:
                    files[lrc] = lrc.lstat()
                except FileNotFoundError:
                    if not allow_missing:
                        continue
                    missing_lyrics = require_lyrics
            if save_cover:
                for ext in (".jpg", ".png"):
                    image = audio.with_suffix(ext)
                    try:
                        files[image] = image.lstat()
                        break
                    except FileNotFoundError:
                        pass
                else:
                    if not allow_missing:
                        continue
                    missing_cover = True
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
            if not _matches_layout(root, meta, name, audio, mode, per_song, allow_previous):
                continue
            if not _same_recording(src, before, track, title, artist, duration, audio, data, meta):
                continue
            if lrc in files:
                lyrics = lrc.read_text(encoding="utf-8-sig")
                if not lyrics.strip() or not is_lrc_compatible_with_duration(lyrics, duration, True, max_diff_ms):
                    continue
            if output_suffix is None:
                # 复用本程序校验过的压缩决策。旧记录、原件变动或码率变化仍需探测，
                # 有损格式可能按原编码复制，不能仅凭存在同名 MP3 就跳过。
                if (data.get("archive_target_kbps") == bitrate and data.get("audio_size") == audio_stat.st_size
                        and data.get("original_filename") == src.name and data.get("original_size") == before.st_size
                        and data.get("original_mtime_ns") == before.st_mtime_ns):
                    output_suffix = audio.suffix.lower()
                else:
                    with probe_slots:
                        if stop.is_set():
                            raise CancelledError
                        output_suffix = ArchiveCopy(src, probe(src), bitrate).suffix
            if output_suffix != audio.suffix.lower():
                continue
            # 同目录配套文件均已用 lstat 核实为普通文件，可复用音频规范路径。
            record = dict(data, audio_path=resolved, folder_path=resolved.parent,
                          info_path=resolved.with_name(info.name),
                          lrc_path=resolved.with_name(lrc.name) if lrc in files else "", has_lrc=lrc in files,
                          has_cover=bool(data.get("has_cover_embedded") or (save_cover and not missing_cover)),
                          missing_lyrics=missing_lyrics, missing_cover=missing_cover,
                          added_at=data.get("updated_at"))
            if missing_lyrics or missing_cover:
                # 旧分组下仍可能有完整副本。优先采用完整记录，且从不以空文件充当缺失。
                if partial is None:
                    partial = _LocalMatch(before, record, files)
                continue
            return _LocalMatch(before, record, files)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, AudioError):
            continue
    return partial


def _recover_missing(match: _LocalMatch, duration: int, max_diff_ms: int, sources: list[ScrapeSource],
                     session: ScrapeSession | None = None) -> bool:
    """优先用已核实的标签补回配套文件。无可靠副本时按原平台 ID 补词，失败再完整匹配。"""
    data = match.record
    audio = data["audio_path"]
    if not data.get("source_id") or not data.get("audio_size"):
        return False
    lrc = ""
    if session is None:
        try:
            backup = read_backup(audio)
            if (backup.title != data["title"] or backup.artist != data["artist"]
                    or abs(backup.duration_ms - duration) > 1000):
                return False
            lrc = backup.lyrics
            if data["missing_cover"]:
                cover = backup.cover
                if not cover or not data.get("has_cover_embedded"):
                    return False
                ext = ".png" if cover.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg" if cover.startswith(b"\xff\xd8") else ""
                if not ext or data.get("cover_file") != audio.with_suffix(ext).name:
                    return False
                match.repairs[audio.with_suffix(ext)] = cover
        except Exception:
            return False
    else:
        if (data["missing_cover"] or not data["missing_lyrics"] or not data.get("has_synced_lyrics")
                or data.get("lyric_source") != data.get("source") or not data.get("plain_lyrics")):
            return False
        kind = {"Kugou": "kg", "NetEase": "ne"}.get(data.get("source"))
        if not kind or PROVIDERS[kind] not in sources:
            return False
        sid = str(data["source_id"])
        # 只向预设接口提交格式合法的平台 ID，不访问配套文件中的网址。
        if kind == "kg" and re.fullmatch(r"[0-9a-fA-F]{32}", sid):
            lrc = fetch_kugou_lyrics(f"{data['title']} {data['artist']}", sid, session, duration, True, max_diff_ms)
        elif kind == "ne" and re.fullmatch(r"[0-9]{1,20}", sid):
            try:
                obj = _get_json(session, "https://music.163.com/api/song/lyric",
                                params={"id": sid, "lv": 1, "kv": 1, "tv": -1}, headers=NETEASE_HEADERS, timeout=10)
                lrc = (obj.get("lrc") or {}).get("lyric") or ""
            except (requests.RequestException, AttributeError, ValueError):
                return False
        match.queried = True

    if data["missing_lyrics"]:
        if not isinstance(lrc, str) or not data.get("has_synced_lyrics"):
            return False
        lrc = clean_lrc_text(lrc)
        if (not LRC_TIMESTAMP_RE.search(lrc) or not data.get("plain_lyrics")
                or strip_lrc_timestamps(lrc) != data["plain_lyrics"]
                or not is_lrc_compatible_with_duration(lrc, duration, True, max_diff_ms)):
            return False
        path = audio.with_suffix(".lrc")
        # 与首次写入的 Path.write_text 保持一致，包括 Windows 的 CRLF。
        match.repairs[path] = (lrc + "\n").replace("\n", os.linesep).encode("utf-8")
        data.update(lrc_path=path, has_lrc=True)
    return bool(match.repairs)


def _skip_conflict(conn: sqlite3.Connection, audio: Path, meta: SongMetadata, per_song: bool,
                   same_file: bool) -> str:
    """共用目录、简短命名模板可能使两首不同的歌指向同一路径。先核对再补漏。"""
    row = conn.execute("SELECT title, artist FROM songs WHERE LOWER(audio_path)=LOWER(?)",
                       (str(audio.resolve()),)).fetchone()
    identities = [(row["title"], row["artist"])] if row else []
    info = choose_sidecar_json_path(audio.parent, audio.stem, audio.name, per_song)
    if info.is_file():
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("audio_file") in (None, "", audio.name):
            identities.append((data.get("title"), data.get("artist")))
    if not same_file and not identities:
        # 手工放入曲库的文件可能只有内嵌标签。已有可靠记录时不重复打开音频。
        title, artist, _ = read_audio_hints(audio)
        identities.append((title, artist))

    def differs(old: object, new: str) -> bool:
        if not isinstance(old, str) or not new:
            return False
        known = old.strip().casefold()
        return known not in {"", "未知歌手", "未知歌曲", "unknown", "unknown artist", new.strip().casefold()}

    for title, artist in identities:
        if differs(title, meta.title) or differs(artist, meta.artist):
            return (f"目标已收录「{artist or '未知歌手'} - {title or '未知歌曲'}」，"
                    f"与本次「{meta.artist} - {meta.title}」不符。已保留原件和目标，请改用自动编号或调整命名。")
    return ""


def _sidecars_complete(audio: Path, meta: SongMetadata, per_song_folder: bool, save_cover_file: bool) -> bool:
    if (meta.synced_lyrics or meta.plain_lyrics) and not audio.with_suffix(".lrc").is_file():
        return False
    if save_cover_file and meta.cover_url and not any(audio.with_suffix(ext).is_file() for ext in (".jpg", ".png")):
        return False
    return choose_sidecar_json_path(audio.parent, audio.stem, audio.name, per_song_folder).is_file()


def _cue_metadata(track: CueTrack, meta: SongMetadata | None, duration_ms: int) -> SongMetadata:
    # 保留用户的曲名、表演者和专辑，在线结果补充歌词、封面和缺失字段。
    if meta is None:
        meta = SongMetadata("", "", source="CUE")
    return dataclasses.replace(
        meta, title=track.title or meta.title or f"{track.sheet.stem} - {track.number:02d}",
        artist=track.artist or meta.artist, album=track.album or meta.album,
        release_year=track.year or meta.release_year, track_number=track.number,
        primary_artist="" if track.artist else meta.primary_artist, duration_ms=duration_ms,
    )


def _stage_audio(plan: ArchiveCopy, path: Path, meta: SongMetadata, write_tags: bool,
                 cover: Cover | None, stop: Event | None = None) -> None:
    with plan.stage(path) as staged:
        if stop is not None and stop.is_set():
            raise CancelledError
        if write_tags and not write_audio_tags(staged, meta, cover):
            raise AudioError("无法写入归档副本的音频标签")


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
    prepared: Path | None = None,
    stop: Event | None = None,
) -> tuple[bool, Path, Path]:
    """按扫描顺序写音频标签、配套文件及 SQLite 索引。"""
    lrc_path = song_folder / f"{unified_name}.lrc"
    info_path = choose_sidecar_json_path(song_folder, unified_name, dest_audio.name, per_song_folder)

    if only_fill_missing and (not save_cover_file or (song_folder / f"{unified_name}.jpg").is_file()
                              or (song_folder / f"{unified_name}.png").is_file()):
        cover_data = None

    if archive_copy is not None and stop is not None and stop.is_set():
        raise CancelledError
    if prepared is not None:
        try:
            prepared.replace(dest_audio)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            # 曲库下的独立挂载点需要在目标分区另行暂存，复制中断时保留旧文件。
            with TemporaryDirectory(prefix=".music-", dir=dest_audio.parent) as temp:
                local_copy = Path(temp) / prepared.name
                shutil.copyfile(prepared, local_copy)
                if stop is not None and stop.is_set():
                    raise CancelledError
                local_copy.replace(dest_audio)
    elif archive_copy is not None:
        # 串行转码、原地分轨也要等完整校验结束后再检查停止信号，避免覆盖旧副本。
        with TemporaryDirectory(prefix=".music-", dir=dest_audio.parent) as temp:
            checked = Path(temp) / ("checked" + archive_copy.suffix)
            _stage_audio(archive_copy, checked, meta, write_tags, cover_data, stop)
            if stop is not None and stop.is_set():
                raise CancelledError
            if not _unchanged(archive_copy.source, original_stat):
                raise AudioError("转码期间源文件已更改，请重新整理此文件")
            checked.replace(dest_audio)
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
            "source_ids": meta.source_ids,
            "source_duration_ms": meta.source_duration_ms,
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
        if archive_copy and archive_copy.target:
            info_data["archive_target_kbps"] = archive_copy.target
        info_path.write_text(json.dumps(info_data, ensure_ascii=False, indent=2), encoding="utf-8")

    upsert_song(
        conn,
        {
            "unified_name": unified_name,
            "title": meta.title,
            "artist": meta.artist,
            "primary_artist": meta.primary_artist,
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
            # 仅补漏时保留首次入库时间，避免下一轮本地核实时又写回一次旧时间。
            "added_at": None if only_fill_missing else now_str,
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
    on_queue: Callable[[list[str]], None] | None = None,
    on_plan: Callable[[list[Path | CueTrack]], None] | None = None,
    on_checkpoint: Callable[[int], None] | None = None,
    resume_tracks: set[tuple[Path, int]] | None = None,
) -> dict[str, Any]:
    from app_config import resolve_app_path
    batch_start = time.monotonic()

    def emit(level: str, msg: str) -> None:
        if on_log is not None:
            on_log(level, msg)

    def audio_notice(message: str) -> None:
        emit("info", f"  {message}")

    paths_cfg = cfg.get("paths", {})
    naming_cfg = cfg.get("naming", {})
    org_cfg = cfg.get("organize", {})
    sources = normalize_sources(org_cfg.get("scrape_sources"))
    source_fields = {field for s in sources if s["enabled"] for field in s["fields"]}
    active = [s for s in sources if s["enabled"]]
    qq = next((s for s in active if s["kind"] == "qq"), None)
    qq_client = None
    scope = ""
    if qq:
        credentials = qq_credentials.load_credentials()
        if not credentials:
            raise ValueError("已启用 QQ 音乐，请在偏好设置中保存本机凭据，或关闭此来源。")
        qq_client = qq_source.QQClient(credentials.app_id, credentials.app_key,
                                       credentials.device_id, credentials.client_ip)
        scope = credentials.app_id
    # 条件来源不能在判断是否缺少字段之前发请求。
    group_enabled = bool(qq and (qq == active[0] or qq["when"] == "always"))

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
    mode = "flat" if save_to_source_dir else archive_mode(naming_cfg)
    auto_upgrade = mode == "smart" and naming_cfg.get("upgrade_mode", "manual") == "auto"
    threshold = naming_cfg.get("artist_threshold", 5)
    if mode == "smart" and (type(threshold) is not int or threshold < 2):
        raise ValueError("独立歌手目录的门槛至少为 2 首")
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
    audio_workers = org_cfg.get("audio_workers", 0)
    if type(audio_workers) is not int or not 0 <= audio_workers <= MAX_AUDIO_WORKERS:
        raise ValueError(f"音频并发数必须是 0 到 {MAX_AUDIO_WORKERS} 之间的整数")
    parallel_sources = org_cfg.get("parallel_sources", True)
    if type(parallel_sources) is not bool:
        raise ValueError("多源并行必须为 true 或 false")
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
    if resume_tracks is not None:
        tasks = [t for t in tasks if not isinstance(t, CueTrack) or (t.sheet, t.number) in resume_tracks]
    total = len(tasks)
    if on_plan is not None:
        on_plan(tasks)
    if on_queue is not None:
        on_queue([
            f"{task.sheet.name} · {task.number:02d} {task.title}" if isinstance(task, CueTrack)
            else str(task.relative_to(input_dir)) if task.is_relative_to(input_dir) else task.name
            for task in tasks
        ])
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
        folder_desc = MODES[mode] + (" / 每歌独立目录" if per_song_folder else "")
        if compress:
            emit("info", f"已开启副本压缩，目标 MP3 {bitrate} kbps。保留全部原件。")
    dur_desc = f"时长校验 ±{max_duration_diff_sec:.0f}s" if verify_duration else "不限时长"
    emit("info", f"共发现 {total} 首待整理歌曲（{mode_desc} | {folder_desc} | {dur_desc}）...")

    routing = "独立来源并行" if parallel_sources and workers > 1 else "逐个来源检索"
    emit("info", f"同时检索最多 {min(total, workers)} 首，共享 {workers} 个联网名额，{routing}，每路间隔 {delay_sec:g} 秒。")

    probe_slots = BoundedSemaphore(2)

    def target_path(root: Path, meta: SongMetadata, name: str, suffix: str) -> Path:
        promoted = False
        if mode == "smart":
            artist = artist_directory(meta)
            promoted = (root / artist_initial(artist) / artist).is_dir()
        return archive_path(root, meta, name, suffix, mode, per_song_folder, promoted=promoted)

    max_diff_ms = round(max_duration_diff_sec * 1000)

    preflight = {}
    grouped: dict[int, _Group] = {}
    positions = iter(range(total))

    def inspect(index: int):
        task = tasks[index]
        src = task.source if isinstance(task, CueTrack) else task
        try:
            before = src.stat()
        except OSError:
            return None  # 交由原有的逐首错误处理报告具体路径
        if isinstance(task, CueTrack):
            hint = qq_batch.Hint(index, task.sheet, task.title, task.artist, task.album, task.number,
                                 round(task.duration * 1000))
        else:
            extra = {}
            title, artist, duration = read_audio_hints(src, extra=extra)
            hint = qq_batch.Hint(index, src, title, artist, extra.get("album", ""), extra.get("track", 0), duration)
        return before, hint

    def plan_groups():
        emit("info", "正在核对本地曲序、专辑和歌手，准备 QQ 音乐批量查询…")
        hints = []
        with ThreadPoolExecutor(max_workers=min(8, workers, total), thread_name_prefix="tags") as readers:
            for start in range(0, total, 128):
                if pool.stop.is_set():
                    return
                for pair in readers.map(inspect, range(start, min(total, start + 128))):
                    if not pair:
                        continue
                    before, hint = pair
                    key = hint_key(hint.path, before.st_size, hint.title, hint.artist, hint.duration_ms,
                                   hint.album, hint.track) if not isinstance(tasks[hint.index], CueTrack) else ""
                    previous = catalog.find(key)
                    mid = catalog.known_mid(previous)
                    if mid:
                        hint = dataclasses.replace(hint, mid=mid, title=previous["title"], artist=previous["artist"],
                                                   album=previous["album"])
                    hints.append(hint)
                    preflight[hint.index] = (before, pair[1], key, mid)
        groups = qq_batch.groups(hints)
        for members in groups:
            group = _Group(members)
            for h in members:
                grouped[h.index] = group
        emit("info", f"QQ 音乐可分组识别 {len(grouped)} 首，共 {len(groups)} 组，已入库的完整曲目仍优先本地核对。")

    def lookup_group(members, session):
        session.begin_lookup()
        return qq_batch.identify(members, qq_client, session, pool.stop, max_diff_ms=max_diff_ms)

    def dispatch(task: Path | CueTrack) -> Future:
        # 本地检查就在调度线程完成，不占用联网队列，也不会被音源冷却拖住。
        index = next(positions)
        group = grouped.pop(index, None)
        src = task.source if isinstance(task, CueTrack) else task
        key = ""
        album_required = False
        if index in preflight:
            before, hint, key, mid = preflight.pop(index)
            album_required = (selected_files is not None or resume_tracks is not None) and qq_batch.needs_album_context(hint)
            if not _unchanged(src, before):
                raise ValueError("预读后源文件已更改，已保留原件")
            title, artist, duration = hint.title, hint.artist, hint.duration_ms
            name = (" - ".join(filter(None, (title, artist))) if title else "") if isinstance(task, CueTrack) else src.stem
        elif isinstance(task, CueTrack):
            before = src.stat()
            title, artist = task.title, task.artist
            duration = round(task.duration * 1000)
            name = " - ".join(filter(None, (title, artist))) if title else ""
        else:
            before = src.stat()
            title, artist, duration = read_audio_hints(src)
            name = src.stem
        match_local = None
        if conflict_policy == "skip":
            track = task if isinstance(task, CueTrack) else None
            root = src.parent if save_to_source_dir else library_dir
            if track and save_to_source_dir:
                root /= sanitize_filename(track.sheet.stem) + " (分轨)"
            if not (track and save_to_source_dir and root.is_symlink()):
                match_local = _find_existing(
                    src, before, track, title, artist, duration, root=root, pattern=naming_pattern,
                    mode=mode, per_song=per_song_folder, save_cover=save_cover_file and "cover" in source_fields,
                    allow_previous=not save_to_source_dir,
                    compress=compress, bitrate=bitrate, max_diff_ms=max_diff_ms,
                    protected=protected, indexed=indexed, probe_slots=probe_slots, stop=pool.stop,
                    require_lyrics="lyrics" in source_fields, allow_missing=True,
                )
                if match_local:
                    data = match_local.record
                    if (not (data["missing_lyrics"] or data["missing_cover"])
                            or _recover_missing(match_local, duration, max_diff_ms, sources)):
                        done = Future()
                        done.set_result(match_local)
                        return done
        if not isinstance(task, CueTrack) and not key:
            key = hint_key(src, before.st_size, title, artist, duration, "", 0)
        previous = catalog.find(key) if conflict_policy == "skip" else None
        return pool.submit(scrape, _Lookup(task, before, title, artist, duration, name, match_local,
                                           index, key, previous, group, album_required))

    def scrape(job: _Lookup, session: ScrapeSession) -> _ScrapeResult | _LocalMatch:
        task = job.task
        src = task.source if isinstance(task, CueTrack) else task
        digest = fingerprint(src, pool.stop) if job.previous is not None else ""
        same = bool(digest and digest == job.previous["fingerprint"])
        if same and not job.partial:
            restored = catalog.restore(job.previous, job.duration)
            if restored:
                meta, cover = restored
                return _ScrapeResult(job.before, job.duration, (meta, job.name, False, ""), cover, False,
                                     reused=True)
        if job.partial:
            session.begin_lookup()
            if _recover_missing(job.partial, job.duration, max_diff_ms, sources, session):
                return job.partial
        qq_row = None
        group = job.group if job.group and (not job.group.members[0].mid or same) else None
        if job.album_required and not group:
            raise _IncompleteLookup("单独重试时缺少演奏者，请一并选择整张专辑或补充歌手标签")
        if group:
            # 每组只在第一首真正需要联网时启动，已全部归档的整组不产生外部请求。
            with group.lock:
                if group.future is None:
                    group.future = pool.submit_group(lookup_group, group.members)
        if not job.partial:
            session.begin_lookup()
        if group:
            try:
                qq_row = group.future.result().get(job.index)
            except qq_batch.AmbiguousAlbum as exc:
                raise _IncompleteLookup(str(exc)) from exc
            except requests.RequestException:
                if pool.stop.is_set():
                    raise CancelledError
            if not qq_row and (job.album_required or qq_batch.unknown_performer(group.members)):
                raise _IncompleteLookup("专辑演奏者无法唯一确认，已保留原件，请核对曲序或补充演奏者")
        if pool.stop.is_set():
            raise CancelledError
        match = query_song_multi_source(
            job.name, session, tag_title=job.title, tag_artist=job.artist, local_duration_ms=job.duration,
            verify_duration=verify_duration, max_duration_diff_sec=max_duration_diff_sec,
            sources=sources, qq_client=qq_client, qq_row=qq_row,
        )
        meta = match[0]
        cover = None
        if meta and meta.cover_url and (write_tags or save_cover_file) and not pool.stop.is_set():
            # 已整理的歌曲在跳过模式下只查缺补漏，避免重复下载已有封面。
            complete = False
            if conflict_policy == "skip" and not compress and not isinstance(task, CueTrack):
                root = src.parent if save_to_source_dir else library_dir
                dest = target_path(root, meta, format_unified_name(naming_pattern, meta), src.suffix.lower())
                complete = dest.is_file() and _sidecars_complete(dest, meta, per_song_folder, save_cover_file)
            if not complete:
                cover = pool.cover(meta.cover_url, lambda: download_cover_bytes(meta.cover_url, session))
                if cover is None and not pool.stop.is_set():
                    raise _IncompleteLookup("封面下载失败，请稍后重试")
        if meta and (session.limited_hosts or session.failed_hosts) and not pool.stop.is_set():
            if "lyrics" in source_fields and not (meta.synced_lyrics or meta.plain_lyrics):
                raise _IncompleteLookup("部分音源未能响应，尚未取得歌词")
            if "cover" in source_fields and (write_tags or save_cover_file) and not meta.cover_url:
                raise _IncompleteLookup("部分音源未能响应，尚未取得封面")
        # 某一并行来源限流并不使其他来源的精确匹配失效。复用前仍逐项检查必需字段和摘要。
        degraded = bool(session.limited_hosts or session.failed_hosts)
        remember = (meta and meta.source_duration_ms and job.hint and verify_duration
                    and meta.source_id and meta.match_score >= (.98 if degraded else .78)
                    and abs(meta.source_duration_ms - job.duration) <= (min(3000, max_diff_ms) if degraded else max_diff_ms))
        if remember and not digest:
            digest = fingerprint(src, pool.stop)
        return _ScrapeResult(job.before, job.duration, match, cover, bool(session.limited_hosts),
                             hint=job.hint if remember else "", digest=digest, grouped=qq_row is not None)

    ok_cnt = 0
    skip_cnt = 0
    local_skips = 0
    repaired = 0
    catalog_hits = group_hits = 0
    miss_cnt = 0
    err_cnt = sheet_errors
    split_count = 0
    encoded = copied = failed = original_bytes = archive_bytes = 0
    artists: set[str] = set()
    touched: set[str] = set()
    track_count = sum(isinstance(t, CueTrack) for t in tasks)
    if track_count:
        emit("info", f"CUE 自动分轨共 {track_count} 轨，保留原盘和曲目表")

    # 音频任务单独限流。临时目录必须与目标位于同一分区，原地分轨沿用逐首暂存。
    slots = 0
    stage_copy = write_tags and not move_source and not compress and not save_to_source_dir
    if (compress or track_count or stage_copy) and not save_to_source_dir and total > 1 and (workers > 1 or audio_workers):
        slots = audio_worker_count(total, audio_workers, copying=not (compress or track_count))
        emit("info", f"音频预处理最多 {slots} 路并行，仅预写临时副本。")

    def prepare(index: int, task: Path | CueTrack, result: _ScrapeResult | _LocalMatch):
        if isinstance(result, _LocalMatch):
            return result
        track = task if isinstance(task, CueTrack) else None
        meta = result.match[0]
        if track:
            meta = _cue_metadata(track, meta, result.duration_ms)
        elif meta is None or not (compress or stage_copy):
            return result
        src = track.source if track else task
        if stage_copy and not track:
            # 只并行预写新副本。原件移动、重名决策、覆盖和发布仍由一个线程执行。
            name = format_unified_name(naming_pattern, meta)
            suffix = src.suffix.lower()
            dest = target_path(library_dir, meta, name, suffix)
            if dest.exists() or src.is_relative_to(library_dir):
                return result
            candidate = Path(staging) / f"{index}{suffix}"
            shutil.copy2(src, candidate)
            if pool.stop.is_set():
                raise CancelledError
            if not write_audio_tags(candidate, meta, result.cover):
                raise AudioError("无法写入临时副本的音频标签")
            result.prepared = candidate
            return result
        plan = ArchiveCopy(src, track.info if track else probe(src), bitrate if compress else 0,
                           track, result.notices.append)
        result.archive_copy = plan
        if conflict_policy == "skip":
            name = format_unified_name(naming_pattern, meta)
            dest = target_path(library_dir, meta, name, plan.suffix)
            if dest.exists():
                return result
            # 旧目录中可能已有副本，只需补漏。推迟到写入线程核实，避免白做一次转码。
            if indexed and meta.duration_ms:
                candidates = indexed(meta.duration_ms, {name})
                if any(p.name == dest.name and p.is_relative_to(library_dir) and p.is_file() for p in candidates):
                    return result
        # 子线程只生成带标签、已验证的私有文件。主线程复核原件后按扫描顺序解决冲突和发布。
        candidate = Path(staging) / f"{index}{plan.suffix}"
        _stage_audio(plan, candidate, meta, write_tags, result.cover, pool.stop)
        result.prepared = candidate
        return result

    # 原地整理要保护本批所有仍存在的原件，包括前面未命中、失败或原位保留的曲目。
    originals = {p.resolve() for p in tasks if isinstance(p, Path)} if conflict_policy == "overwrite" else set()
    with (
        closing(connect_db(db_path)) as conn,
        duplicate_candidates(db_path, enabled=conflict_policy == "skip", batch_size=total) as indexed,
        closing(ScrapePool(workers, delay_sec, stop_event, song_count=total, parallel_sources=parallel_sources)) as pool,
        TemporaryDirectory(prefix=".music-batch-", dir=library_dir) if slots else nullcontext() as staging,
        closing(pool.prepared(pool.scheduled(tasks, dispatch), slots, prepare,
                              skip=lambda result: isinstance(result, _LocalMatch))) as jobs,
        conn,
    ):
        catalog = RecordingCatalog(conn, sources, verify_duration, max_diff_ms, write_tags or save_cover_file, scope)
        if group_enabled:
            plan_groups()
        last_commit = time.monotonic()

        def commit_batch() -> None:
            # 用写入线程的连接统计已提交记录，跳过、覆盖和补录不会虚增收录数。
            nonlocal last_commit
            if conn.in_transaction:
                conn.commit()
                last_commit = time.monotonic()
                if on_library_count is not None:
                    on_library_count(conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0])
            if on_checkpoint is not None:
                on_checkpoint(len(rows) - sheet_errors)

        for idx, (task, lookup) in enumerate(jobs, start=1):
            track = task if isinstance(task, CueTrack) else None
            src_file = track.source if track else task
            if pool.stop.is_set():
                break
            if on_checkpoint is not None and not conn.in_transaction and idx > 1 and (idx - 1) % 64 == 0:
                on_checkpoint(len(rows) - sheet_errors)
            # 短间隔到达的结果合并提交。限制写锁等待，长时间联网或转码前先刷新索引。
            if conn.in_transaction:
                due = (time.monotonic() - last_commit >= 0.35 or (idx - 1) % 64 == 0
                       or (workers == 1 and total <= 64) or (track and not slots))
                if not due and not lookup.done():
                    wait((lookup,), timeout=0.04)
                if due or not lookup.done():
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

            result = None
            try:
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
                    for path, content in result.repairs.items():
                        # 查重以后可能有其他程序补齐这个文件，禁止覆盖。
                        with path.open("xb") as output:
                            output.write(content)
                    upsert_song(conn, record, commit=False, verified_paths=True)
                    if auto_upgrade:
                        touched.add(artist_name(record["artist"], record.get("primary_artist", "")))
                    skip_cnt += 1
                    local_skips += int(not result.queried)
                    repaired += int(bool(result.repairs))
                    status = "按原平台补齐" if result.queried else "本地补齐" if result.repairs else "跳过(本地已核实)"
                    emit("info", f"  {status}：{record['unified_name']}")
                    rows.append({"orig": display_name, "status": status, "name": record["unified_name"],
                                 "styles": " / ".join(record.get("styles") or []) or "未分类",
                                 "lrc": "有" if record["has_lrc"] else "无"})
                    if on_progress is not None:
                        on_progress(idx, total, display_name)
                    continue

                meta, used_query, is_net_err, reject_reason = result.match
                catalog_hits += int(result.reused)
                group_hits += int(result.grouped)
                for notice in result.notices:
                    audio_notice(notice)
                if result.rate_limited:
                    emit("warn", "  音源限流，已暂停向该站点发起新请求。频繁出现时请调低同时刮削歌曲数。")
                if track:
                    if meta is None:
                        emit("warn", f"  {reject_reason or '未获取在线信息'}，使用 CUE 曲目信息")
                    meta = _cue_metadata(track, meta, result.duration_ms)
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
                if result.archive_copy:
                    plan = dataclasses.replace(result.archive_copy, on_notice=audio_notice)
                elif track:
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
                dest_audio = target_path(root, meta, unified_name, suffix)
                if indexed and not save_to_source_dir:
                    dest_audio = _existing_layout(conn, root, meta, dest_audio, mode, per_song_folder)
                song_folder = dest_audio.parent
                if not song_folder.resolve().is_relative_to(root.resolve()):
                    raise ValueError("目标目录超出了所选曲库范围")
                song_folder.mkdir(parents=True, exist_ok=True)

                if dest_audio.resolve() in protected:
                    raise AudioError("归档路径与 CUE 原盘重合")
                same_file = is_same_file_path(src_file, dest_audio)
                if dest_audio.is_symlink() or (plan and same_file):
                    raise AudioError("归档路径指向原件或符号链接，已取消写入")
                styles_str = " / ".join(meta.styles) if meta.styles else "未分类"

                if conflict_policy == "skip" and dest_audio.is_file():
                    conflict = _skip_conflict(conn, dest_audio, meta, per_song_folder, same_file)
                    if conflict:
                        emit("warn", f"  同名冲突：{conflict}")
                        skip_cnt += 1
                        record_issue(display_name, "同名冲突", issue_path, conflict)
                        if on_progress is not None:
                            on_progress(idx, total, display_name)
                        continue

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
                    if auto_upgrade:
                        touched.add(artist_directory(meta))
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
                        if auto_upgrade:
                            touched.add(artist_directory(meta))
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
                            cand_audio = target_path(root, meta, cand_uname, suffix)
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
                        if dest_audio.resolve() in originals:
                            raise AudioError("目标是本批另一首原件，请使用自动编号")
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
                elif result.prepared is None:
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
                    prepared=result.prepared,
                    stop=pool.stop,
                )
                if copy_correction:
                    shutil.copy2(correction, dest_audio.with_suffix(".wvc"))
                if result.hint:
                    catalog.remember(result.hint, result.digest, meta, dest_audio, result.cover)
                if auto_upgrade:
                    touched.add(artist_directory(meta))
                if mode in ("artist", "both") or (
                    mode == "smart" and (song_folder.parent if per_song_folder else song_folder).name == artist_directory(meta)
                ):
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
            except _IncompleteLookup as exc:
                err_cnt += 1
                emit("warn", f"  资料不完整，已保留原件：{display_name}（{exc}）")
                record_issue(display_name, "资料不完整", issue_path, str(exc))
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
            finally:
                # 同批重名、取消或原件被改动时，及时清掉未发布的预处理文件。
                if isinstance(result, _ScrapeResult) and result.prepared is not None:
                    try:
                        result.prepared.unlink(missing_ok=True)
                    except OSError as exc:
                        emit("warn", f"临时副本被占用，批次结束时再次清理（{exc}）")

            if on_progress is not None:
                on_progress(idx, total, display_name)

        commit_batch()
        completed = len(rows) - sheet_errors
        stopped = completed < total
        if stopped:
            emit("warn", f"已收到停止指令，安全终止（已完成 {completed}/{total} 首）。")

    # 等并发查重全部完成后升级，避免尚未处理的预取结果引用已移动的文件。
    if auto_upgrade and touched and not stopped:
        try:
            plans = preview_upgrades(db_path, library_dir, threshold, artists=touched)
        except (OSError, ValueError, sqlite3.Error) as exc:
            emit("warn", f"无法检查待升级的歌手目录（{exc}）")
            err_cnt += 1
            record_issue("智能混合", "升级失败", library_dir, str(exc))
            plans = []
        for upgrade in plans:
            if stop_event is not None and stop_event.is_set():
                stopped = True
                emit("warn", "已停止自动升级，可在偏好设置中预览并继续。")
                break
            try:
                moved = apply_upgrades(db_path, library_dir, [upgrade])
                artists.add(upgrade.artist.casefold())
                emit("info", f"自动升级：{upgrade.artist}，已移入独立目录 {moved} 首")
            except (OSError, ValueError, sqlite3.Error) as exc:
                emit("warn", f"歌手目录升级失败：{upgrade.artist}（{exc}）")
                err_cnt += 1
                record_issue(upgrade.artist, "升级失败", upgrade.moves[0][0], str(exc))

    emit("info", f"任务结束：成功入库 {ok_cnt} 首 | 跳过/已同步 {skip_cnt} 首 | 未命中/时长拦截 {miss_cnt} 首 | 异常 {err_cnt} 首")
    elapsed = max(0.001, time.monotonic() - batch_start)
    stats = f"耗时 {elapsed:.2f} 秒，平均 {completed / elapsed:.2f} 首/秒，联网请求 {pool.requests_made} 次"
    if pool.requests_made:
        stats += f"，每次平均 {1000 * pool.request_seconds / pool.requests_made:.0f} 毫秒"
    if pool.cache_hits or repaired:
        stats += f"，复用接口响应 {pool.cache_hits} 次，直接补齐 {repaired} 首"
    for host, counters in pool.host_stats.items():
        if counters["throttles"] or counters["quota_wait_s"] >= 1:
            emit("info", f"{host} 共请求 {counters['requests']} 次，触发限流 {counters['throttles']} 次，"
                         f"各线程累计配额与重试等待 {counters['quota_wait_s']:.1f} 秒（可重叠）")
    if qq_client or catalog_hits:
        stats += f"，QQ 批量识别 {group_hits} 首，本地资料库复用 {catalog_hits} 首"
    if qq_client and qq_client.last_error:
        emit("warn", qq_client.last_error)
    emit("info", stats + "。")
    if local_skips:
        emit("info", f"其中 {local_skips} 首已在本地核实，未发起联网请求。")
    if track_count:
        emit("info", f"本次新生成 {split_count} 轨，原盘与 CUE 已保留")
    if artists:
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
        "repaired": repaired,
        "http_requests": pool.requests_made,
        "host_stats": pool.host_stats,
        "cache_hits": pool.cache_hits,
        "catalog_hits": catalog_hits,
        "group_hits": group_hits,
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
    parser.add_argument("--audio-workers", type=int, choices=range(MAX_AUDIO_WORKERS + 1),
                        help="本次独立副本处理路数，0 按本机自动选择")
    parser.add_argument("--parallel-sources", action=argparse.BooleanOptionalAction, default=None,
                        help="并行查询互不依赖的来源")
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
    if args.audio_workers is not None:
        org_cfg["audio_workers"] = args.audio_workers
    if args.parallel_sources is not None:
        org_cfg["parallel_sources"] = args.parallel_sources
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
