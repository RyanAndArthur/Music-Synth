#!/usr/bin/env python3
"""
独立音乐曲库整理与统一命名入库工具 (MusicLibrary)
功能：
  1. 扫描 input/ 目录中的散乱歌曲
  2. 多源联网检索（网易云音乐 / 酷狗音乐 / LRCLIB / iTunes），获取精准歌名、歌手、专辑、发行年份、高清封面、同步 .lrc 歌词与风格标签
  3. 按统一规范重命名并归档至 library/<歌手 - 歌名>/
  4. 写入完整音频标签（含风格 TCON、封面 APIC、歌词 USLT）与 info.json，并更新 SQLite 检索库 library.db
"""

from __future__ import annotations

import argparse
import base64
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
BRACKET_NOISE_RE = re.compile(
    r"[\(\[（【](?:官方版|完整版|高清|无损|flac|320k|128k|hq|sq|mv|歌词版|高音质)[\)\]）】]",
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

# 网易云歌单标签中适合保留为音乐风格的标签集合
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


def resolve_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (BASE_DIR / p)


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
    """清洗文件名，拆出 (part1, part2)，兼容 '001.歌名 - 歌手' 与 '歌手 - 歌名'。"""
    name = raw_name.strip()
    name = LEADING_INDEX_RE.sub("", name)
    name = BRACKET_NOISE_RE.sub("", name).strip()

    for sep in (" - ", " – ", " — ", "-", "_"):
        if sep in name:
            parts = [p.strip() for p in name.split(sep, 1)]
            if parts[0] and parts[1]:
                return parts[0], parts[1]
    return name, ""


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

    # 情绪 / 曲风辅助识别（在接口未返回详细风格时补齐）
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
# 音源 1: 网易云音乐（含 simiPlaylist 真实风格标签）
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
        # 取高频前 5 个风格标签
        tags = [k for k, _ in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:5]]
    except Exception:
        pass
    return tags


def search_netease(query: str, part1: str, part2: str, session: requests.Session) -> SongMetadata | None:
    try:
        resp = session.get(
            "https://music.163.com/api/search/get/web",
            params={"s": query, "type": 1, "limit": 8, "offset": 0},
            headers=NETEASE_HEADERS,
            timeout=10,
        )
        songs = (resp.json().get("result") or {}).get("songs") or []
        if not songs:
            return None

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
            return None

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

        return SongMetadata(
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
        )
    except Exception:
        return None


# ==============================================================================
# 音源 2: 酷狗音乐（中文/抖音曲库 + 语种 + 封面 + 同步歌词）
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


def search_kugou(query: str, part1: str, part2: str, session: requests.Session) -> SongMetadata | None:
    try:
        resp = session.get(
            "http://mobilecdn.kugou.com/api/v3/search/song",
            params={"format": "json", "keyword": query, "page": 1, "pagesize": 8},
            headers=GENERIC_HEADERS,
            timeout=10,
        )
        items = (resp.json().get("data") or {}).get("info") or []
        if not items:
            return None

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
            return None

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

        return SongMetadata(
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
        )
    except Exception:
        return None


# ==============================================================================
# 音源 3: LRCLIB + iTunes Search API（国际流派与兜底）
# ==============================================================================
def search_itunes_genre_and_meta(query: str, part1: str, part2: str, session: requests.Session) -> SongMetadata | None:
    try:
        res = session.get(
            "https://itunes.apple.com/search",
            params={"term": query, "media": "music", "entity": "song", "limit": 6, "country": "CN"},
            headers=GENERIC_HEADERS,
            timeout=10,
        ).json()
        items = res.get("results") or []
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
            return None
        it, t, a, sc = best
        raw_genre = (it.get("primaryGenreName") or "").strip()
        mapped_genre = ITUNES_GENRE_MAP.get(raw_genre.lower(), raw_genre)
        art = (it.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
        rel = (it.get("releaseDate") or "")[:4]
        return SongMetadata(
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
        )
    except Exception:
        return None


def search_lrclib(query: str, part1: str, part2: str, session: requests.Session) -> SongMetadata | None:
    try:
        items = session.get("https://lrclib.net/api/search", params={"q": query}, headers=GENERIC_HEADERS, timeout=10).json()
        if not isinstance(items, list) or not items:
            return None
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
            return None
        it, t, a, sc = best
        synced = clean_lrc_text(it.get("syncedLyrics") or "")
        plain = clean_lrc_text(it.get("plainLyrics") or "") or (strip_lrc_timestamps(synced) if synced else "")
        return SongMetadata(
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
        )
    except Exception:
        return None


def query_song_multi_source(raw_name: str, session: requests.Session) -> tuple[SongMetadata | None, str]:
    part1, part2 = parse_song_name(raw_name)
    queries = [f"{part1} {part2}".strip()] if part2 else [part1]
    if part2:
        cleaned_p2 = re.sub(r"\d+$", "", part2).strip()
        if cleaned_p2 and cleaned_p2 != part2:
            queries.append(f"{part1} {cleaned_p2}")
        queries.append(part1)

    best_meta: SongMetadata | None = None
    used_query = queries[0]

    for idx, q in enumerate(queries):
        p2_score = part2 if idx == 0 else ""
        cands: list[SongMetadata] = []

        ne = search_netease(q, part1, p2_score, session)
        if ne:
            cands.append(ne)

        kg = search_kugou(q, part1, p2_score, session)
        if kg:
            cands.append(kg)

        # 若网易云和酷狗都未提供足够风格标签，或均未命中，则查 iTunes / LRCLIB 补全
        if not cands or not any(c.styles for c in cands):
            it = search_itunes_genre_and_meta(q, part1, p2_score, session)
            if it:
                cands.append(it)
        if not cands:
            lr = search_lrclib(q, part1, p2_score, session)
            if lr:
                cands.append(lr)

        if cands:
            cands.sort(key=lambda m: (m.match_score + (0.08 if m.synced_lyrics else 0.0)), reverse=True)
            top = cands[0]

            # 跨源融合补全：仅在确认同一首歌且同一歌手时，才合并风格标签与封面等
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
        best_meta.styles = infer_extra_styles(best_meta)

    return best_meta, used_query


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

            lrc_body = meta.synced_lyrics or meta.plain_lyrics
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
            lrc_body = meta.synced_lyrics or meta.plain_lyrics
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
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = dest_dir / f"{src.stem}_{ts}{src.suffix}"
    shutil.move(str(src), str(target))
    return target


def collect_audio_files(
    input_dir: Path,
    supported_exts: set[str],
    recursive: bool = True,
    exclude_dirs: tuple[Path, ...] = (),
) -> list[Path]:
    """收集待整理音频文件，支持递归遍历多级子目录，并自动排除曲库/未匹配目录以防循环扫描。"""
    if input_dir.is_file():
        return [input_dir] if input_dir.suffix.lower() in supported_exts else []
    if not input_dir.is_dir():
        return []

    excluded_resolved: set[Path] = set()
    for ex in exclude_dirs:
        try:
            excluded_resolved.add(ex.resolve())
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
        # 剪枝：跳过隐藏目录，以及恰好位于输入目录内部的 library / unmatched 目录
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


def run_organize_batch(
    cfg: dict[str, Any],
    base_dir: Path,
    override_input: Path | None = None,
    on_log: Any = None,
    on_progress: Any = None,
    stop_event: Any = None,
) -> dict[str, Any]:
    """
    可编程/GUI 调用的批量入库整理引擎，支持实时日志回调、进度回调与中途安全停止。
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
        return {"ok": 0, "skipped": 0, "missed": 0, "stopped": False, "total": 0, "rows": []}

    mode_desc = "含所有子文件夹" if recursive_scan else "仅顶层目录"
    emit("info", f"共发现 {total} 首待整理歌曲（{mode_desc}），开始联网检索与归档...")
    conn = connect_db(db_path)
    session = requests.Session()

    ok_cnt = 0
    skip_cnt = 0
    miss_cnt = 0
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

            try:
                meta, used_query = query_song_multi_source(src_file.stem, session)
            except Exception as exc:
                emit("error", f"  检索异常：{exc}")
                meta, used_query = None, src_file.stem

            if meta is None:
                emit("error", f"  未命中任何音源：{src_file.name}")
                if move_unmatched and override_input is None and src_file.exists():
                    moved = safe_move(src_file, unmatched_dir)
                    emit("warn", f"  已移至未匹配目录：{moved.name}")
                miss_cnt += 1
                rows.append({"orig": src_file.name, "status": "未命中", "name": "-", "styles": "-", "lrc": "无"})
                if on_progress is not None:
                    on_progress(idx, total, src_file.name)
                continue

            unified_name = format_unified_name(naming_pattern, meta)
            song_folder = (library_dir / unified_name) if per_song_folder else library_dir
            dest_audio = song_folder / f"{unified_name}{src_file.suffix.lower()}"

            if dest_audio.exists():
                if conflict_policy == "skip":
                    emit("warn", f"  曲库已存在，已跳过：{unified_name}")
                    skip_cnt += 1
                    rows.append({
                        "orig": src_file.name,
                        "status": "跳过",
                        "name": unified_name,
                        "styles": " / ".join(meta.styles),
                        "lrc": "-",
                    })
                    if on_progress is not None:
                        on_progress(idx, total, src_file.name)
                    continue
                elif conflict_policy == "rename":
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    unified_name = f"{unified_name} ({ts})"
                    song_folder = (library_dir / unified_name) if per_song_folder else library_dir
                    dest_audio = song_folder / f"{unified_name}{src_file.suffix.lower()}"

            song_folder.mkdir(parents=True, exist_ok=True)
            cover_data = download_cover_bytes(meta.cover_url, session) if meta.cover_url else None

            if move_source and override_input is None:
                shutil.move(str(src_file), str(dest_audio))
            else:
                shutil.copy2(str(src_file), str(dest_audio))

            if write_tags:
                write_audio_tags(dest_audio, meta, cover_data)

            if save_cover_file and cover_data is not None:
                ext_img = ".png" if "png" in cover_data[1] else ".jpg"
                (song_folder / f"{unified_name}{ext_img}").write_bytes(cover_data[0])

            lrc_path = song_folder / f"{unified_name}.lrc"
            has_lrc = False
            if meta.synced_lyrics:
                lrc_path.write_text(clean_lrc_text(meta.synced_lyrics) + "\n", encoding="utf-8")
                has_lrc = True
            elif meta.plain_lyrics:
                lrc_path.write_text(clean_lrc_text(meta.plain_lyrics) + "\n", encoding="utf-8")
                has_lrc = True

            info_path = song_folder / f"{unified_name}.json"
            now_str = datetime.now().isoformat(timespec="seconds")
            info_data = {
                "unified_name": unified_name,
                "original_filename": src_file.name,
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
                "has_cover_embedded": cover_data is not None,
                "has_synced_lyrics": bool(meta.synced_lyrics),
                "audio_file": dest_audio.name,
                "lrc_file": lrc_path.name if has_lrc else "",
                "plain_lyrics": meta.plain_lyrics,
                "updated_at": now_str,
            }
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
                    "has_cover": cover_data is not None,
                    "folder_path": str(song_folder),
                    "audio_path": str(dest_audio),
                    "lrc_path": str(lrc_path) if has_lrc else "",
                    "info_path": str(info_path),
                    "plain_lyrics": meta.plain_lyrics,
                    "added_at": now_str,
                },
            )

            styles_str = " / ".join(meta.styles) if meta.styles else "未分类"
            lrc_str = f"有({meta.lyric_source})" if has_lrc else "无"
            emit("success", f"  ✓ 已入库 [{meta.source}] {unified_name} | 风格：{styles_str} | 歌词：{lrc_str}")
            ok_cnt += 1
            rows.append({
                "orig": src_file.name,
                "status": f"成功({meta.source})",
                "name": unified_name,
                "styles": styles_str,
                "lrc": lrc_str,
            })

            if on_progress is not None:
                on_progress(idx, total, src_file.name)

            if idx < total and delay_sec > 0:
                if stop_event is not None and stop_event.wait(delay_sec):
                    stopped = True
                    emit("warn", f"已收到停止指令，安全终止（已完成 {idx}/{total} 首）。")
                    break
                elif stop_event is None:
                    time.sleep(delay_sec)
    finally:
        conn.close()

    emit("info", f"任务结束：成功入库 {ok_cnt} 首 | 跳过 {skip_cnt} 首 | 未命中 {miss_cnt} 首")
    return {"ok": ok_cnt, "skipped": skip_cnt, "missed": miss_cnt, "stopped": stopped, "total": total, "rows": rows}


def main() -> int:
    parser = argparse.ArgumentParser(description="独立音乐曲库整理与统一命名入库工具")
    parser.add_argument("input_path", nargs="?", help="可选：指定待整理目录或单个音频文件（默认读取 config.yaml 的 input）")
    parser.add_argument("--config", default=str(BASE_DIR / "config.yaml"), help="配置文件路径")
    parser.add_argument("--copy", action="store_true", help="复制文件入库（保留 input 原文件）")
    parser.add_argument("--overwrite", action="store_true", help="曲库已存在同名歌曲时强制覆盖")
    parser.add_argument("--reindex", action="store_true", help="扫描 library/ 中所有 info.json 重建 SQLite 检索库")
    args = parser.parse_args()

    cfg = load_config(Path(args.config))
    paths_cfg = cfg.get("paths", {})
    naming_cfg = cfg.get("naming", {})
    org_cfg = cfg.get("organize", {})

    input_dir = Path(args.input_path).resolve() if args.input_path else resolve_path(paths_cfg.get("input", "input"))
    library_dir = resolve_path(paths_cfg.get("library", "library"))
    unmatched_dir = resolve_path(paths_cfg.get("unmatched", "unmatched"))
    db_path = resolve_path(paths_cfg.get("database", "library.db"))

    for d in (library_dir, unmatched_dir):
        d.mkdir(parents=True, exist_ok=True)
    if not args.input_path:
        input_dir.mkdir(parents=True, exist_ok=True)

    conn = connect_db(db_path)

    if args.reindex:
        total = rebuild_index_from_library(conn, library_dir)
        console.print(f"[bold green]索引重建完成！共收录 {total} 首歌曲 -> {db_path}[/bold green]")
        conn.close()
        return 0

    supported_exts = {e.lower() for e in org_cfg.get("supported_extensions", [".mp3", ".flac", ".wav", ".m4a"])}
    recursive_scan = bool(org_cfg.get("recursive_scan", True))
    move_source = False if args.copy else bool(org_cfg.get("move_source", True))
    move_unmatched = False if args.copy else bool(org_cfg.get("move_unmatched", True))
    conflict_policy = "overwrite" if args.overwrite else str(org_cfg.get("conflict_policy", "skip")).lower()
    delay_sec = float(org_cfg.get("request_delay_sec", 0.35))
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

    if not files:
        console.print(
            Panel(
                f"输入目录 [bold cyan]{input_dir}[/bold cyan] 中没有找到待整理的音频文件。\n"
                f"请把歌曲放入 [bold]{input_dir}[/bold] 后重新双击 [bold]1_organize.bat[/bold]。",
                title="待整理列表为空",
                border_style="yellow",
            )
        )
        conn.close()
        return 0

    console.print(
        Panel(
            f"待整理歌曲: [bold green]{len(files)}[/bold green] 首\n"
            f"统一命名规则: [bold cyan]{naming_pattern}[/bold cyan]\n"
            f"目标曲库目录: {library_dir}\n"
            f"SQLite 索引库: {db_path}",
            title="音乐曲库联网匹配与入库整理",
            border_style="cyan",
        )
    )

    session = requests.Session()
    summary: list[tuple[str, str, str, str, str]] = []
    ok_cnt = 0
    skip_cnt = 0
    miss_cnt = 0

    for idx, src_file in enumerate(files, start=1):
        console.print(f"[{idx}/{len(files)}] 检索整理: [bold]{src_file.name}[/bold] ...")
        meta, used_query = query_song_multi_source(src_file.stem, session)

        if meta is None:
            console.print("  [red]未命中任何音源，保持原名[/red]")
            if move_unmatched and not args.input_path:
                moved = safe_move(src_file, unmatched_dir)
                console.print(f"  [dim]已移至未匹配目录: {moved}[/dim]")
            miss_cnt += 1
            summary.append((src_file.name, "未命中", "-", "-", "-"))
            continue

        unified_name = format_unified_name(naming_pattern, meta)
        song_folder = (library_dir / unified_name) if per_song_folder else library_dir
        dest_audio = song_folder / f"{unified_name}{src_file.suffix.lower()}"

        if dest_audio.exists():
            if conflict_policy == "skip":
                console.print(f"  [yellow]跳过（曲库已存在）:[/yellow] {unified_name}")
                skip_cnt += 1
                summary.append((src_file.name, "已存在跳过", unified_name, " / ".join(meta.styles), "-"))
                continue
            elif conflict_policy == "rename":
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                unified_name = f"{unified_name} ({ts})"
                song_folder = (library_dir / unified_name) if per_song_folder else library_dir
                dest_audio = song_folder / f"{unified_name}{src_file.suffix.lower()}"

        song_folder.mkdir(parents=True, exist_ok=True)
        cover_data = download_cover_bytes(meta.cover_url, session) if meta.cover_url else None

        # 1. 移动或复制音频至统一命名位置
        if move_source and not args.input_path:
            shutil.move(str(src_file), str(dest_audio))
        else:
            shutil.copy2(str(src_file), str(dest_audio))

        # 2. 写入音频标签（含风格 TCON、封面、歌词）
        if write_tags:
            write_audio_tags(dest_audio, meta, cover_data)

        if save_cover_file and cover_data is not None:
            ext_img = ".png" if "png" in cover_data[1] else ".jpg"
            (song_folder / f"{unified_name}{ext_img}").write_bytes(cover_data[0])

        # 3. 写出与音频同名的同步 .lrc 歌词文件
        lrc_path = song_folder / f"{unified_name}.lrc"
        has_lrc = False
        if meta.synced_lyrics:
            lrc_path.write_text(clean_lrc_text(meta.synced_lyrics) + "\n", encoding="utf-8")
            has_lrc = True
        elif meta.plain_lyrics:
            lrc_path.write_text(clean_lrc_text(meta.plain_lyrics) + "\n", encoding="utf-8")
            has_lrc = True

        # 4. 写出与音频同名的歌曲信息 JSON 文件
        info_path = song_folder / f"{unified_name}.json"
        now_str = datetime.now().isoformat(timespec="seconds")
        info_data = {
            "unified_name": unified_name,
            "original_filename": src_file.name,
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
            "has_cover_embedded": cover_data is not None,
            "has_synced_lyrics": bool(meta.synced_lyrics),
            "audio_file": dest_audio.name,
            "lrc_file": lrc_path.name if has_lrc else "",
            "plain_lyrics": meta.plain_lyrics,
            "updated_at": now_str,
        }
        info_path.write_text(json.dumps(info_data, ensure_ascii=False, indent=2), encoding="utf-8")

        # 5. 更新 SQLite 本地检索索引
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
                "has_cover": cover_data is not None,
                "folder_path": str(song_folder),
                "audio_path": str(dest_audio),
                "lrc_path": str(lrc_path) if has_lrc else "",
                "info_path": str(info_path),
                "plain_lyrics": meta.plain_lyrics,
                "added_at": now_str,
            },
        )

        styles_str = " / ".join(meta.styles) if meta.styles else "未分类"
        lrc_str = f"有({meta.lyric_source})" if has_lrc else "无"
        console.print(
            f"  [green]已入库[/green] -> [bold]{unified_name}[/bold] "
            f"| 风格: [magenta]{styles_str}[/magenta] | 歌词: {lrc_str}"
        )
        ok_cnt += 1
        summary.append((src_file.name, f"成功({meta.source})", unified_name, styles_str, lrc_str))

        if idx < len(files) and delay_sec > 0:
            time.sleep(delay_sec)

    conn.close()

    console.print()
    table = Table(title="曲库入库整理汇总", show_header=True)
    table.add_column("原文件名")
    table.add_column("状态")
    table.add_column("统一命名", style="bold cyan")
    table.add_column("风格标签", style="magenta")
    table.add_column("歌词")

    for orig, status, uname, st, lrc_s in summary:
        color = "green" if status.startswith("成功") else ("yellow" if "跳过" in status else "red")
        table.add_row(orig, f"[{color}]{status}[/{color}]", uname, st, lrc_s)

    console.print(table)
    console.print(
        f"[bold]统计:[/bold] 成功入库 [green]{ok_cnt}[/green] | 跳过 [yellow]{skip_cnt}[/yellow] | 未命中 [red]{miss_cnt}[/red]"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
