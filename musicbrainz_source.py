"""MusicBrainz 录音检索和所选发行的 Cover Art Archive 正面封面。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import requests

from scrape_sources import PROVIDERS, ScrapeSource
from version import APP_NAME, __version__

if TYPE_CHECKING:
    from organize_music import DurationRejection, SongMetadata

_HEADERS = {
    "User-Agent": f"{APP_NAME}/{__version__} ( https://github.com/RyanAndArthur/Music-Synth )",
    "Accept": "application/json",
}
_MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_SPECIAL = re.compile(r'([+\-!(){}\[\]^"~*?:\\/&|])')


def _query(first: str, second: str) -> str:
    """Lucene 字段里的值按字面匹配，保留版本信息，兼容歌手在前的文件名。"""
    a, b = (_SPECIAL.sub(r"\\\1", part) for part in (first, second))
    if not b:
        return f'recording:"{a}"'
    return f'(recording:"{a}" AND artist:"{b}") OR (recording:"{b}" AND artist:"{a}")'


def _release(recording: dict) -> dict:
    # 搜索结果可能同时包含其他歌手的合辑。优先该艺人的正式发行，再按日期排序。
    releases = recording.get("releases")
    if not isinstance(releases, list):
        return {}
    candidates = [
        item for item in releases
        if isinstance(item, dict) and item.get("status") == "Official"
        and isinstance(item.get("title"), str) and item["title"].strip()
        and isinstance(item.get("date") or "", str)
        and _MBID.fullmatch(str(item.get("id", "")))
    ]

    def priority(item):
        group = item.get("release-group")
        secondary = group.get("secondary-types") if isinstance(group, dict) else None
        compilation = isinstance(secondary, list) and "Compilation" in secondary
        return compilation, item.get("date") or "9999"

    return min(candidates, key=priority, default={})


def _front(session: requests.Session, release_id: str) -> str:
    from organize_music import _get_json

    # CAA 的 404 表示这张发行没有封面。只查选定发行，不借用其他版本的图片。
    base = f"https://coverartarchive.org/release/{release_id}/"
    try:
        data = _get_json(session, base, headers=_HEADERS, timeout=8)
    except (requests.RequestException, ValueError):
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("images"), list) or data.get("release") not in (
        f"http://musicbrainz.org/release/{release_id}", f"https://musicbrainz.org/release/{release_id}",
    ):
        return ""
    for item in data["images"]:
        if not isinstance(item, dict) or item.get("front") is not True or item.get("approved") is not True:
            continue
        image_id = str(item.get("id", ""))
        if not re.fullmatch(r"[0-9]{1,24}", image_id):
            continue
        thumbs = item.get("thumbnails")
        if not isinstance(thumbs, dict):
            continue
        for size in ("500", "1200", "250"):
            url = f"{base}{image_id}-{size}.jpg"
            if thumbs.get(size) in (url, url.replace("https:", "http:")):
                return url
    return ""


def search_musicbrainz(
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
    from organize_music import (
        DurationRejection,
        SongMetadata,
        _get_json,
        check_duration_match,
        normalize_text,
        score_candidate,
    )

    source = source or PROVIDERS["mb"]
    try:
        data = _get_json(session, source["url"], headers=_HEADERS, timeout=10,
                         params={"query": _query(part1 or query, part2), "fmt": "json", "limit": 10})
    except (requests.RequestException, ValueError):
        return None, False
    if not isinstance(data, dict) or not isinstance(data.get("recordings"), list):
        return None, False

    best = None
    malformed = False
    first, second = normalize_text(part1 or query), normalize_text(part2)
    for item in data["recordings"][:10]:
        if not isinstance(item, dict) or not _MBID.fullmatch(str(item.get("id", ""))):
            malformed = True
            continue
        title = item.get("title")
        credits = item.get("artist-credit") or []
        if not isinstance(title, str) or not title or not isinstance(credits, list) or not credits:
            malformed = True
            continue
        if item.get("video"):
            continue
        comment = str(item.get("disambiguation") or "")
        variant = re.search(r"\b(live|remix|karaoke|instrumental|demo)\b|现场|伴奏", comment, re.IGNORECASE)
        if variant and variant[0].casefold() not in query.casefold():
            continue
        try:
            names = [c.get("name") or c["artist"]["name"] for c in credits]
            artist = "".join(
                name + (credit.get("joinphrase") or "") for name, credit in zip(names, credits, strict=True)
            ).strip()
            duration = int(item.get("length") or 0)
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
            malformed = True
            continue
        # Lucene 也会命中曲目别名或子串，不能用时长奖励把另一歌手或现场版排到前面。
        t, a = normalize_text(title), normalize_text(artist)
        matches = (first, second) in ((t, a), (a, t)) if part2 else t == first
        if not t or not a or not matches:
            continue
        if verify_duration and local_duration_ms > 0 and duration <= 0:
            continue
        ok, bonus = check_duration_match(duration, local_duration_ms, verify_duration, max_diff_ms)
        if not ok:
            if rejections is not None:
                rejections.append(DurationRejection(title, artist, duration, "MusicBrainz",
                                                    abs(duration - local_duration_ms)))
            continue
        rank = score_candidate(title, artist, part1 or query, part2, query) + bonus
        if best is None or rank > best[0]:
            best = (rank, item, title, artist, names[0], duration)

    if best is None:
        return None, not malformed

    rank, item, title, artist, primary, duration = best
    release = _release(item)
    date = str(release.get("date") if release else item.get("first-release-date"))
    cover = _front(session, release["id"]) if release and "cover" in source["fields"] else ""
    return SongMetadata(
        title=title, artist=artist, primary_artist=primary, album=release.get("title", ""),
        release_year=date[:4] if re.match(r"^\d{4}(?:-|$)", date) else "",
        duration_ms=duration, cover_url=cover, source="MusicBrainz", source_id=item["id"],
        match_score=round(min(1.0, rank), 3),
    ), True
