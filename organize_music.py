#!/usr/bin/env python3
"""
独立音乐曲库整理与统一命名入库工具 (MusicLibrary v1.0.1+)
功能：
  1. 支持递归扫描 input/ 目录中的散乱歌曲（结合文件名清洗 + 原音频内嵌标签兜底检索）
  2. 多源联网检索（网易云音乐 / 酷狗音乐 / LRCLIB / iTunes），区分「断网异常」与「曲库未命中」
  3. 完美支持「单曲独立子文件夹」与「单目录平铺（含原地整理 input==library）」两种模式，自动补齐缺失 .lrc/.json 并入库
  4. 支持 MP3 / FLAC / M4A / OGG / OPUS 标签写入，单曲异常隔离不中断整批任务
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
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from db import connect_db, rebuild_index_from_library, upsert_song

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
    s = INVALID_WIN_CHARS_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s or "Unknown"


def parse_song_name(raw_name: str) -> tuple[str, str]:
    """
    清洗文件名，拆出 (part1, part2)，兼容 '001.歌名 - 歌手' 与 '歌手 - 歌名'，
    同时自动剥离 Windows 重复后缀 '(1)' / '- 副本'，并保护 G-Dragon / A-Lin 等连字符艺名不被误拆。
    """
    name = raw_name.strip()
    name = WIN_DUP_SUFFIX_RE.sub("", name).strip()
    name = LEADING_INDEX_RE.sub("", name)
    name = BRACKET_NOISE_RE.sub("", name).strip()
    name = WIN_DUP_SUFFIX_RE.sub("", name).strip()

    # 1. 优先按两侧带空格的标准分隔符拆分（最安全，不会拆坏 G-Dragon / Jay-Z）
    for sep in (" - ", " – ", " — "):
        if sep in name:
            parts = [p.strip() for p in name.split(sep, 1)]
            if parts[0] and parts[1]:
                return parts[0], parts[1]

    # 2. 若整个名字本身就是连字符艺人名，不拆分
    if HYPHENATED_ARTIST_RE.match(name):
        return name, ""

    # 3. 退一步按紧邻连字符/下划线拆分（跳过单字母前缀如 A-Lin / G-Dragon / T-ara）
    for sep in ("-", "_"):
        if sep in name:
            idx = 0
            while True:
                pos = name.find(sep, idx)
                if pos == -1:
                    break
                left = name[:pos].strip()
                right = name[pos + 1 :].strip()
                # 若左侧仅 1 个英文字母（如 A-Lin / G-Dragon），视为艺名内部连字符，继续找下一个分隔符
                if sep == "-" and len(left) == 1 and left.isascii() and left.isalpha():
                    idx = pos + 1
                    continue
                if left and right:
                    return left, right
                idx = pos + 1

    return name, ""


def read_audio_hints(audio_path: Path) -> tuple[str, str, int]:
    """读取原音频文件自带的内嵌标题、歌手标签与本地精确时长（毫秒），用于无意义文件名的检索兜底。"""
    title = ""
    artist = ""
    duration_ms = 0
    try:
        import mutagen

        easy = mutagen.File(audio_path, easy=True)
        if easy is not None:
            if getattr(easy, "info", None) and getattr(easy.info, "length", 0):
                duration_ms = int(easy.info.length * 1000)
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
    except Exception:
        pass
    return title, artist, duration_ms


def strip_lrc_timestamps(lrc: str) -> str:
    lines: list[str] = []
    for raw in lrc.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        cleaned = re.sub(r"\[\d{1,2}:\d{2}(?:[\.:]\d{1,3})?\]", "", raw).strip()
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
    """结合语种、标题与歌词特征，为缺少官方流派标签的华语/网络歌曲补充精准风格。"""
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
# 音源 1: 网易云音乐（返回 (SongMetadata | None, api_reachable)）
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


def search_netease(query: str, part1: str, part2: str, session: requests.Session) -> tuple[SongMetadata | None, bool]:
    try:
        resp = session.get(
            "https://music.163.com/api/search/get/web",
            params={"s": query, "type": 1, "limit": 8, "offset": 0},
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
    best_sc = -1.0
    for s in songs:
        t = s.get("name", "")
        a = "/".join(x.get("name", "") for x in (s.get("artists") or []) if x.get("name"))
        sc = score_candidate(t, a, part1, part2, query)
        if sc > best_sc:
            best_sc = sc
            best = (s, t, a, sc)

    if not best or best_sc < 0.48:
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
        synced_lrc = clean_lrc_text((lyr.get("lrc") or {}).get("lyric") or "")
    except Exception:
        pass

    styles = fetch_netease_styles(sid, session)

    return (
        SongMetadata(
            title=title,
            artist=artists,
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
# 音源 2: 酷狗音乐
# ==============================================================================
def fetch_kugou_lyrics(keyword: str, file_hash: str, session: requests.Session) -> str:
    try:
        params: dict[str, Any] = {"ver": 1, "man": "yes", "client": "mobi", "keyword": keyword}
        if file_hash:
            params["hash"] = file_hash
        r = session.get("http://krcs.kugou.com/search", params=params, headers=GENERIC_HEADERS, timeout=10).json()
        cands = r.get("candidates") or []
        if not cands:
            return ""
        best = cands[0]
        dl = session.get(
            "http://lyrics.kugou.com/download",
            params={
                "ver": 1,
                "client": "pc",
                "id": best["id"],
                "accesskey": best["accesskey"],
                "fmt": "lrc",
                "charset": "utf8",
            },
            headers=GENERIC_HEADERS,
            timeout=10,
        ).json()
        content = dl.get("content")
        if not content:
            return ""
        return clean_lrc_text(base64.b64decode(content).decode("utf-8", errors="replace"))
    except Exception:
        return ""


def search_kugou(query: str, part1: str, part2: str, session: requests.Session) -> tuple[SongMetadata | None, bool]:
    try:
        resp = session.get(
            "http://mobilecdn.kugou.com/api/v3/search/song",
            params={"format": "json", "keyword": query, "page": 1, "pagesize": 8},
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
    best_sc = -1.0
    for item in items:
        t = item.get("songname", "")
        a = item.get("singername", "")
        sc = score_candidate(t, a, part1, part2, query)
        if sc > best_sc:
            best_sc = sc
            best = (item, t, a, sc)

    if not best or best_sc < 0.48:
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

    lrc = fetch_kugou_lyrics(f"{title} {artist}".strip(), song_hash, session)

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
# 音源 3: LRCLIB + iTunes Search API
# ==============================================================================
def search_itunes_genre_and_meta(query: str, part1: str, part2: str, session: requests.Session) -> tuple[SongMetadata | None, bool]:
    try:
        resp = session.get(
            "https://itunes.apple.com/search",
            params={"term": query, "media": "music", "entity": "song", "limit": 6, "country": "CN"},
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
    best_sc = -1.0
    for it in items:
        t = it.get("trackName") or ""
        a = it.get("artistName") or ""
        sc = score_candidate(t, a, part1, part2, query)
        if sc > best_sc:
            best_sc = sc
            best = (it, t, a, sc)
    if not best or best_sc < 0.50:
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


def search_lrclib(query: str, part1: str, part2: str, session: requests.Session) -> tuple[SongMetadata | None, bool]:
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
    best_sc = -1.0
    for it in items[:8]:
        t = it.get("trackName") or ""
        a = it.get("artistName") or ""
        sc = score_candidate(t, a, part1, part2, query)
        if sc > best_sc:
            best_sc = sc
            best = (it, t, a, sc)
    if not best or best_sc < 0.50:
        return None, True
    it, t, a, sc = best
    synced = clean_lrc_text(it.get("syncedLyrics") or "")
    plain = clean_lrc_text(it.get("plainLyrics") or "") or (strip_lrc_timestamps(synced) if synced else "")
    return (
        SongMetadata(
            title=t,
            artist=a,
            album=it.get("albumName") or "",
            duration_ms=int((it.get("duration") or 0) * 1000),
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
) -> tuple[SongMetadata | None, str, bool]:
    """
    结合文件名与音频内嵌标签执行多源查询。
    返回: (SongMetadata | None, used_query, is_network_error)
    当所有音源接口均因断网/超时不可达时，is_network_error=True，避免将正常歌曲误移入 unmatched/。
    """
    part1, part2 = parse_song_name(raw_name)

    # 构建候选查询序列: list[(query_str, score_part1, score_part2)]
    search_plans: list[tuple[str, str, str]] = []
    seen_q: set[str] = set()

    def add_plan(q_str: str, p1: str, p2: str) -> None:
        q_clean = q_str.strip()
        if q_clean and q_clean.lower() not in seen_q:
            seen_q.add(q_clean.lower())
            search_plans.append((q_clean, p1, p2))

    filename_is_generic = bool(GENERIC_FILENAME_RE.match(part1)) and not part2

    # 若文件名像 track01 / 001 等无意义序号且内嵌标签有歌名，优先按内嵌标签搜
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

    # 内嵌标签作为补充兜底（文件名未命中时自动启用）
    if not filename_is_generic and tag_title:
        add_plan(f"{tag_title} {tag_artist}".strip(), tag_title, tag_artist)
        if tag_artist:
            add_plan(tag_title, tag_title, "")

    if not search_plans:
        return None, raw_name, False

    best_meta: SongMetadata | None = None
    used_query = search_plans[0][0]
    any_api_reachable = False

    for q, sp1, sp2 in search_plans:
        cands: list[SongMetadata] = []

        ne, ok_ne = search_netease(q, sp1, sp2, session)
        any_api_reachable = any_api_reachable or ok_ne
        if ne:
            cands.append(ne)

        kg, ok_kg = search_kugou(q, sp1, sp2, session)
        any_api_reachable = any_api_reachable or ok_kg
        if kg:
            cands.append(kg)

        if not cands or not any(c.styles for c in cands):
            it, ok_it = search_itunes_genre_and_meta(q, sp1, sp2, session)
            any_api_reachable = any_api_reachable or ok_it
            if it:
                cands.append(it)
        if not cands:
            lr, ok_lr = search_lrclib(q, sp1, sp2, session)
            any_api_reachable = any_api_reachable or ok_lr
            if lr:
                cands.append(lr)

        if cands:
            cands.sort(key=lambda m: (m.match_score + (0.08 if m.synced_lyrics else 0.0)), reverse=True)
            top = cands[0]

            for other in cands[1:]:
                same_song = similarity(other.title, top.title) >= 0.85
                same_artist = similarity(other.artist, top.artist) >= 0.70
                if not same_song or other.match_score < 0.72:
                    continue
                if not top.synced_lyrics and other.synced_lyrics:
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
        if not best_meta.duration_ms and local_duration_ms > 0:
            best_meta.duration_ms = local_duration_ms
        best_meta.styles = infer_extra_styles(best_meta)
        return best_meta, used_query, False

    is_network_error = not any_api_reachable
    return None, used_query, is_network_error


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
    """将完整元数据写入音频标签（全面支持 MP3 / FLAC / M4A / OGG / OPUS）。"""
    ext = audio_path.suffix.lower()
    lrc_body = meta.synced_lyrics or meta.plain_lyrics
    try:
        if ext == ".mp3":
            from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, USLT, error as id3_error

            try:
                tags = ID3(audio_path)
            except id3_error:
                tags = ID3()

            tags.delall("TIT2")
            tags.add(TIT2(encoding=3, text=meta.title))
            if meta.artist:
                tags.delall("TPE1")
                tags.add(TPE1(encoding=3, text=meta.artist))
            if meta.album:
                tags.delall("TALB")
                tags.add(TALB(encoding=3, text=meta.album))
            if meta.styles:
                tags.delall("TCON")
                tags.add(TCON(encoding=3, text=meta.styles))
            if meta.release_year:
                tags.delall("TDRC")
                tags.add(TDRC(encoding=3, text=meta.release_year))
            if lrc_body:
                tags.delall("USLT")
                tags.add(USLT(encoding=3, lang="chi", desc="", text=lrc_body))
            if cover_data is not None:
                img_bytes, mime = cover_data
                tags.delall("APIC")
                tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=img_bytes))

            tags.save(audio_path)
            return True

        if ext == ".flac":
            from mutagen.flac import FLAC, Picture

            audio = FLAC(audio_path)
            audio["title"] = meta.title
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
    """安全判断两个路径是否指向同一个物理文件（兼容 Windows 大小写差异）。"""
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
    """
    选择歌曲配套 JSON 路径：
    默认 <unified_name>.json；若在平铺模式下同目录同时存在同歌不同格式（如 .mp3 和 .flac），
    自动为后一种格式使用 <unified_name> (<ext>).json，防止相互覆盖。
    """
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
    """
    收集待整理音频文件：
    - 支持递归遍历多级子目录；
    - 当 library / unmatched 恰好作为子目录位于 input 内部时自动剪枝排除；
    - 当用户将 input 和 library 设为同一个目录（原地整理）时，允许正常扫描顶层与子目录。
    """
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
            # 只有当排除目录是 input 的子目录（而非 input 本身）时才剪枝，从而兼容 input == library 原地整理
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
                if cand.resolve() in excluded_resolved:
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


def _write_sidecars_and_upsert(
    conn: Any,
    session: requests.Session,
    meta: SongMetadata,
    used_query: str,
    orig_filename: str,
    unified_name: str,
    song_folder: Path,
    dest_audio: Path,
    per_song_folder: bool,
    write_tags: bool,
    save_cover_file: bool,
    only_fill_missing: bool = False,
) -> tuple[bool, Path, Path]:
    """统一执行：封面下载、音频写标签、写出 .lrc、写出 .json 以及 SQLite upsert_song 入库。"""
    lrc_path = song_folder / f"{unified_name}.lrc"
    info_path = choose_sidecar_json_path(song_folder, unified_name, dest_audio.name, per_song_folder)

    need_cover = (not only_fill_missing) or (save_cover_file and not dest_audio.with_suffix(".jpg").is_file())
    cover_data = download_cover_bytes(meta.cover_url, session) if (meta.cover_url and need_cover) else None

    if write_tags and not only_fill_missing:
        write_audio_tags(dest_audio, meta, cover_data)

    if save_cover_file and cover_data is not None:
        ext_img = ".png" if "png" in cover_data[1] else ".jpg"
        cov_file = song_folder / f"{unified_name}{ext_img}"
        if not only_fill_missing or not cov_file.is_file():
            cov_file.write_bytes(cover_data[0])

    has_lrc = lrc_path.is_file()
    if not only_fill_missing or not has_lrc:
        if meta.synced_lyrics:
            lrc_path.write_text(clean_lrc_text(meta.synced_lyrics) + "\n", encoding="utf-8")
            has_lrc = True
        elif meta.plain_lyrics:
            lrc_path.write_text(clean_lrc_text(meta.plain_lyrics) + "\n", encoding="utf-8")
            has_lrc = True

    now_str = datetime.now().isoformat(timespec="seconds")
    has_embedded_cover = cover_data is not None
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
            "has_cover_embedded": has_embedded_cover,
            "has_synced_lyrics": bool(meta.synced_lyrics),
            "audio_file": dest_audio.name,
            "lrc_file": lrc_path.name if has_lrc else "",
            "plain_lyrics": meta.plain_lyrics,
            "updated_at": now_str,
        }
        info_path.write_text(json.dumps(info_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 无论新建、原地更新还是跳过重复音频，始终确保写入 SQLite 检索库！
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
    )
    return has_lrc, lrc_path, info_path


def run_organize_batch(
    cfg: dict[str, Any],
    base_dir: Path,
    override_input: Path | None = None,
    on_log: Any = None,
    on_progress: Any = None,
    stop_event: Any = None,
) -> dict[str, Any]:
    """
    GUI 与 CLI 共用的统一批量入库整理引擎：
    - 支持平铺模式 (per_song_folder=False) 与原地整理 (input==library)，杜绝自冲突跳过与 SameFileError；
    - 单曲异常隔离，任何文件被占用或权限报错不会中断整批队列；
    - 断网保护，接口全部不可达时不误移原文件到 unmatched。
    """
    from app_config import resolve_app_path

    def emit(level: str, msg: str) -> None:
        if on_log is not None:
            on_log(level, msg)

    paths_cfg = cfg.get("paths", {})
    naming_cfg = cfg.get("naming", {})
    org_cfg = cfg.get("organize", {})

    input_dir = override_input.resolve() if override_input else resolve_app_path(paths_cfg.get("input", "input"), base_dir)
    library_dir = resolve_app_path(paths_cfg.get("library", "library"), base_dir)
    unmatched_dir = resolve_app_path(paths_cfg.get("unmatched", "unmatched"), base_dir)
    db_path = resolve_app_path(paths_cfg.get("database", "library.db"), base_dir)

    for d in (library_dir, unmatched_dir):
        d.mkdir(parents=True, exist_ok=True)
    if override_input is None:
        input_dir.mkdir(parents=True, exist_ok=True)

    supported_exts = {e.lower() for e in org_cfg.get("supported_extensions", [".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus"])}
    recursive_scan = bool(org_cfg.get("recursive_scan", True))
    move_source = bool(org_cfg.get("move_source", True))
    move_unmatched = bool(org_cfg.get("move_unmatched", True))
    conflict_policy = str(org_cfg.get("conflict_policy", "skip")).lower()
    delay_sec = max(0.0, float(org_cfg.get("request_delay_sec", 0.35)))
    write_tags = bool(org_cfg.get("write_audio_tags", True))
    save_cover_file = bool(org_cfg.get("save_cover_file", False))
    naming_pattern = naming_cfg.get("pattern", "{artist} - {title}")
    per_song_folder = bool(naming_cfg.get("per_song_folder", True))

    files = collect_audio_files(
        input_dir=input_dir,
        supported_exts=supported_exts,
        recursive=recursive_scan,
        exclude_dirs=(library_dir, unmatched_dir),
    )

    total = len(files)
    if total == 0:
        mode_hint = "（已开启递归扫描子目录）" if recursive_scan else "（仅扫描顶层目录）"
        emit("warn", f"输入目录中没有找到可处理的音频文件{mode_hint}：{input_dir}")
        if on_progress is not None:
            on_progress(0, 0, "")
        return {"ok": 0, "skipped": 0, "missed": 0, "errors": 0, "stopped": False, "total": 0, "rows": []}

    mode_desc = "含所有子文件夹" if recursive_scan else "仅顶层目录"
    folder_desc = "独立子文件夹" if per_song_folder else "单目录平铺"
    emit("info", f"共发现 {total} 首待整理歌曲（{mode_desc} | 存储结构：{folder_desc}），开始联网检索与归档...")

    conn = connect_db(db_path)
    session = requests.Session()

    ok_cnt = 0
    skip_cnt = 0
    miss_cnt = 0
    err_cnt = 0
    stopped = False
    rows: list[dict[str, str]] = []

    try:
        for idx, src_file in enumerate(files, start=1):
            if stop_event is not None and stop_event.is_set():
                stopped = True
                emit("warn", f"已收到停止指令，安全终止（已完成 {idx - 1}/{total} 首）。")
                break

            try:
                display_name = str(src_file.relative_to(input_dir)) if input_dir.is_dir() else src_file.name
            except Exception:
                display_name = src_file.name

            if on_progress is not None:
                on_progress(idx - 1, total, display_name)

            emit("info", f"[{idx}/{total}] 正在检索：{display_name}")

            # 单曲全流程异常隔离：任何文件被占用或权限报错绝不中断整批任务
            try:
                tag_title, tag_artist, local_dur_ms = read_audio_hints(src_file)
                meta, used_query, is_net_err = query_song_multi_source(
                    src_file.stem,
                    session,
                    tag_title=tag_title,
                    tag_artist=tag_artist,
                    local_duration_ms=local_dur_ms,
                )

                if meta is None:
                    if is_net_err:
                        emit("error", f"  网络连接失败或音源接口超时，为保护原文件安全暂不移动：{src_file.name}")
                        err_cnt += 1
                        rows.append({"orig": display_name, "status": "网络异常", "name": "-", "styles": "-", "lrc": "-"})
                    else:
                        emit("error", f"  未命中任何音源：{src_file.name}")
                        if move_unmatched and override_input is None and src_file.exists():
                            moved = safe_move(src_file, unmatched_dir)
                            emit("warn", f"  已移至未匹配目录：{moved.name}")
                        miss_cnt += 1
                        rows.append({"orig": display_name, "status": "未命中", "name": "-", "styles": "-", "lrc": "无"})
                    if on_progress is not None:
                        on_progress(idx, total, display_name)
                    continue

                unified_name = format_unified_name(naming_pattern, meta)
                song_folder = (library_dir / unified_name) if per_song_folder else library_dir
                song_folder.mkdir(parents=True, exist_ok=True)
                dest_audio = song_folder / f"{unified_name}{src_file.suffix.lower()}"

                same_file = is_same_file_path(src_file, dest_audio)
                styles_str = " / ".join(meta.styles) if meta.styles else "未分类"

                # --------------------------------------------------------------
                # 情况 1: 源文件本身就在目标位置（例如平铺原地整理 input==library 且文件名已规范）
                # 绝不能跳过不写歌词/JSON/入库，也绝不能 copy2 覆盖自己触发 SameFileError！
                # --------------------------------------------------------------
                if same_file:
                    # Windows 下若仅扩展名大小写不同（如 .MP3 -> .mp3），规范化文件名
                    if src_file.name != dest_audio.name:
                        os.replace(str(src_file), str(dest_audio))

                    expected_lrc = song_folder / f"{unified_name}.lrc"
                    expected_json = choose_sidecar_json_path(song_folder, unified_name, dest_audio.name, per_song_folder)
                    need_lrc = bool(meta.synced_lyrics or meta.plain_lyrics) and not expected_lrc.is_file()
                    need_json = not expected_json.is_file()

                    only_missing = (conflict_policy == "skip") and (not need_lrc) and (not need_json)
                    has_lrc, _, _ = _write_sidecars_and_upsert(
                        conn=conn,
                        session=session,
                        meta=meta,
                        used_query=used_query,
                        orig_filename=src_file.name,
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

                # --------------------------------------------------------------
                # 情况 2: 目标位置已存在另一个同名文件（非源文件自身）
                # --------------------------------------------------------------
                if dest_audio.exists():
                    if conflict_policy == "skip":
                        # 自愈补齐：即便跳过覆盖音频，也检查目标文件是否缺 .lrc / .json 并确保写入数据库！
                        has_lrc, _, _ = _write_sidecars_and_upsert(
                            conn=conn,
                            session=session,
                            meta=meta,
                            used_query=used_query,
                            orig_filename=src_file.name,
                            unified_name=unified_name,
                            song_folder=song_folder,
                            dest_audio=dest_audio,
                            per_song_folder=per_song_folder,
                            write_tags=write_tags,
                            save_cover_file=save_cover_file,
                            only_fill_missing=True,
                        )
                        lrc_str = f"有({meta.lyric_source})" if has_lrc else "无"
                        emit("warn", f"  曲库已存在同名歌曲，已补齐歌词/信息并确保入库（跳过重复音频）：{unified_name}")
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
                            cand_folder = (library_dir / cand_uname) if per_song_folder else library_dir
                            cand_audio = cand_folder / f"{cand_uname}{src_file.suffix.lower()}"
                            if not cand_audio.exists():
                                unified_name = cand_uname
                                song_folder = cand_folder
                                song_folder.mkdir(parents=True, exist_ok=True)
                                dest_audio = cand_audio
                                break
                            dup_idx += 1

                    elif conflict_policy == "overwrite":
                        if move_source and override_input is None:
                            dest_audio.unlink(missing_ok=True)

                # --------------------------------------------------------------
                # 情况 3: 正常移动或复制音频文件，写出标签 / .lrc / .json 并入库
                # --------------------------------------------------------------
                if move_source and override_input is None:
                    shutil.move(str(src_file), str(dest_audio))
                else:
                    shutil.copy2(str(src_file), str(dest_audio))

                has_lrc, _, _ = _write_sidecars_and_upsert(
                    conn=conn,
                    session=session,
                    meta=meta,
                    used_query=used_query,
                    orig_filename=src_file.name,
                    unified_name=unified_name,
                    song_folder=song_folder,
                    dest_audio=dest_audio,
                    per_song_folder=per_song_folder,
                    write_tags=write_tags,
                    save_cover_file=save_cover_file,
                    only_fill_missing=False,
                )

                lrc_str = f"有({meta.lyric_source})" if has_lrc else "无"
                emit("success", f"  ✓ 已入库 [{meta.source}] {unified_name} | 风格：{styles_str} | 歌词：{lrc_str}")
                ok_cnt += 1
                rows.append({
                    "orig": display_name,
                    "status": f"成功({meta.source})",
                    "name": unified_name,
                    "styles": styles_str,
                    "lrc": lrc_str,
                })

            except PermissionError as exc:
                err_cnt += 1
                emit("error", f"  处理失败（文件正被播放器或其他程序占用，请关闭占用后重试）：{src_file.name} ({exc})")
                rows.append({"orig": display_name, "status": "文件被占用", "name": "-", "styles": "-", "lrc": "-"})
            except Exception as exc:
                err_cnt += 1
                emit("error", f"  处理异常（已隔离，继续处理下一首）：{src_file.name} -> {exc}")
                rows.append({"orig": display_name, "status": "异常失败", "name": "-", "styles": "-", "lrc": "-"})

            if on_progress is not None:
                on_progress(idx, total, display_name)

            if idx < total and delay_sec > 0:
                if stop_event is not None and stop_event.wait(delay_sec):
                    stopped = True
                    emit("warn", f"已收到停止指令，安全终止（已完成 {idx}/{total} 首）。")
                    break
                elif stop_event is None:
                    time.sleep(delay_sec)
    finally:
        conn.close()

    emit("info", f"任务结束：成功入库 {ok_cnt} 首 | 跳过/已同步 {skip_cnt} 首 | 未命中 {miss_cnt} 首 | 异常 {err_cnt} 首")
    return {
        "ok": ok_cnt,
        "skipped": skip_cnt,
        "missed": miss_cnt,
        "errors": err_cnt,
        "stopped": stopped,
        "total": total,
        "rows": rows,
    }


def main() -> int:
    """命令行入口：直接复用 run_organize_batch，与桌面 UI 保持 100% 一致的行为。"""
    from app_config import get_app_dir, load_or_init_config, resolve_app_path

    parser = argparse.ArgumentParser(description="独立音乐曲库整理与统一命名入库工具")
    parser.add_argument("input_path", nargs="?", help="可选：指定待整理目录或单个音频文件（默认读取 config.yaml 的 input）")
    parser.add_argument("--config", default="", help="配置文件路径")
    parser.add_argument("--copy", action="store_true", help="复制文件入库（保留 input 原文件）")
    parser.add_argument("--overwrite", action="store_true", help="曲库已存在同名歌曲时强制覆盖")
    parser.add_argument("--flat", action="store_true", help="关闭每首歌独立子文件夹，采用单目录平铺存储")
    parser.add_argument("--reindex", action="store_true", help="扫描 library/ 重建 SQLite 检索库")
    args = parser.parse_args()

    app_dir = get_app_dir()
    cfg_path = Path(args.config).resolve() if args.config else (app_dir / "config.yaml")
    cfg, _ = load_or_init_config(cfg_path)
    cfg = copy.deepcopy(cfg)

    paths_cfg = cfg.get("paths", {})
    library_dir = resolve_app_path(paths_cfg.get("library", "library"), app_dir)
    db_path = resolve_app_path(paths_cfg.get("database", "library.db"), app_dir)

    if args.reindex:
        conn = connect_db(db_path)
        total = rebuild_index_from_library(conn, library_dir)
        conn.close()
        console.print(f"[bold green]索引重建完成！共收录 {total} 首歌曲 -> {db_path}[/bold green]")
        return 0

    if args.copy:
        cfg.setdefault("organize", {})["move_source"] = False
        cfg.setdefault("organize", {})["move_unmatched"] = False
    if args.overwrite:
        cfg.setdefault("organize", {})["conflict_policy"] = "overwrite"
    if args.flat:
        cfg.setdefault("naming", {})["per_song_folder"] = False

    override_input = Path(args.input_path).resolve() if args.input_path else None

    def cli_log(level: str, msg: str) -> None:
        style_map = {"success": "green", "warn": "yellow", "error": "red", "info": "cyan"}
        color = style_map.get(level, "white")
        console.print(f"[{color}]{msg}[/{color}]")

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
            color = "green" if st.startswith("成功") else ("yellow" if ("跳过" in st or "已同步" in st) else "red")
            table.add_row(r["orig"], f"[{color}]{st}[/{color}]", r["name"], r["styles"], r["lrc"])
        console.print(table)

    return 0 if res.get("errors", 0) == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
