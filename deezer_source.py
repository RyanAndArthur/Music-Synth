"""Deezer 公开曲目检索。只使用搜索返回的录音信息和专辑封面。"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import requests

from scrape_sources import PROVIDERS, ScrapeSource

if TYPE_CHECKING:
    from organize_music import DurationRejection, SongMetadata


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _artwork(album: dict) -> str:
    for key in ("cover_big", "cover_medium", "cover"):
        url = _text(album.get(key))
        try:
            parts = urlsplit(url)
            if parts.scheme == "https" and parts.hostname and parts.username is None:
                return url
        except ValueError:
            continue
    return ""


def search_deezer(
    query: str,
    part1: str,
    part2: str,
    session: requests.Session,
    local_duration_ms: int = 0,
    verify_duration: bool = True,
    max_diff_ms: int = 10000,
    rejections: list[DurationRejection] | None = None,
    *,
    source: ScrapeSource | None = None,
) -> tuple[SongMetadata | None, bool]:
    from organize_music import (
        GENERIC_HEADERS,
        DurationRejection,
        SongMetadata,
        _get_json,
        check_duration_match,
        normalize_text,
        score_candidate,
    )

    source = source or PROVIDERS["dz"]
    try:
        result = _get_json(
            session, source["url"], params={"q": query, "limit": 8}, headers=GENERIC_HEADERS, timeout=10,
        )
    except (requests.RequestException, ValueError):
        return None, False
    if not isinstance(result, dict) or result.get("error") or not isinstance(result.get("data"), list):
        return None, False

    first, second = normalize_text(part1), normalize_text(part2)
    best = None
    best_rank = -1.0
    malformed = False
    for item in result["data"][:8]:
        if not isinstance(item, dict) or not isinstance(item.get("artist"), dict):
            malformed = True
            continue
        track_id = str(item.get("id"))
        seconds = str(item.get("duration"))
        title = _text(item.get("title"))
        artist = _text(item["artist"].get("name"))
        if (not title or not artist or not track_id.isdecimal() or not seconds.isdecimal()
                or len(seconds) > 8 or int(seconds) <= 0 or item.get("type", "track") != "track"):
            malformed = True
            continue

        # 标题可能已经包含版本说明。即使秒数相同也不能用现场版、翻唱或重制版代替原版。
        version = _text(item.get("title_version"))
        if version and normalize_text(version) not in normalize_text(title):
            title = f"{title} {version}"
        name, singer = normalize_text(title), normalize_text(artist)
        if not name or not singer:
            continue
        if second:
            if (name, singer) not in ((first, second), (second, first)):
                continue
        elif first not in (name, name + singer, singer + name):
            continue

        score = score_candidate(title, artist, part1, part2, query)
        if score < 0.50:
            continue
        duration = int(seconds) * 1000
        valid, bonus = check_duration_match(duration, local_duration_ms, verify_duration, max_diff_ms)
        if not valid:
            if rejections is not None and score >= 0.55:
                rejections.append(DurationRejection(title, artist, duration, "Deezer", abs(duration - local_duration_ms)))
            continue
        rank = score + bonus
        if rank <= best_rank:
            continue
        album = item.get("album") if isinstance(item.get("album"), dict) else {}
        year = _text(album.get("release_date"))[:4]
        best = SongMetadata(
            title=title,
            artist=artist,
            primary_artist=artist,
            album=_text(album.get("title")),
            release_year=year if len(year) == 4 and year.isdecimal() else "",
            duration_ms=duration,
            cover_url=_artwork(album) if "cover" in source["fields"] else "",
            source="Deezer",
            source_id=track_id,
            match_score=round(min(1.0, rank), 3),
        )
        best_rank = rank

    return best, best is not None or not malformed
