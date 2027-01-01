"""按 QQ 音乐 MID、专辑或歌手组织本地线索。只交回能独立验证的曲目。"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event


@dataclass(frozen=True)
class Hint:
    index: int
    path: Path
    title: str
    artist: str
    album: str
    track: int
    duration_ms: int
    mid: str = ""
    inferred_album: bool = False
    inferred_artist: bool = False


class AmbiguousAlbum(ValueError):
    """有多个可信演奏版本，或批量详情与已经核实的专辑曲序冲突。"""


_MID = re.compile(r"[a-zA-Z0-9]{1,64}")
_TRACK = re.compile(r"^\s*(?:\[(\d{1,3})\]|(\d{1,3})\s*[.、_\-]|(0\d{1,2})\s+)\s*")
_SEPARATOR = re.compile(r"\s+[-–—]\s+|_|(?<=[\u3400-\u9fff])-(?=[\u3400-\u9fff])")
_FILENAME_SEP = re.compile(r"\s*[-–—_]\s*")
_VERSION = re.compile(r"\b(?:live|remix|instrumental|karaoke|demo|remaster(?:ed)?)\b|现场|伴奏|翻唱|重制|混音", re.IGNORECASE)
_GENERIC = re.compile(r"(?:track|audio|file|曲目|音轨|未知歌曲|录音)?[\s_\-\d]*", re.IGNORECASE)
_SKIP_FOLDER = {
    "music", "my music", "songs", "input", "library", "download", "downloads", "unknown",
    "mp3", "flac", "wav", "音乐", "歌曲", "曲库", "下载", "无损", "无损音乐", "混合", "散曲", "其他",
}
_MIN_ALBUM = 3
_MIN_ARTIST = 6


def unknown_performer(group: list[Hint]) -> bool:
    """groups() 返回的专辑组中尚无明确演奏者的情形。已知 MID 优先按原标识复核。"""
    return bool(group and group[0].album and not group[0].mid
                and any(not h.artist for h in group))


def _key(value: str) -> str:
    # 保留版本词、括号、曲号及尾部数字，避免把原版和重制版合在一起。
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _local(h: Hint) -> Hint:
    stem = h.path.stem.strip()
    prefix = _TRACK.match(stem)
    track = h.track
    if prefix:
        track = track or int(next(n for n in prefix.groups() if n))
        stem = stem[prefix.end():]
    title = h.title.strip()
    artist = h.artist.strip()
    if _key(artist) in {"unknown", "unknown artist", "various artists", "未知", "未知歌手", "群星"}:
        artist = ""
    album = h.album.strip()
    if _key(album) in {"unknown", "unknown album", "未知", "未知专辑"}:
        album = ""
    pair = _SEPARATOR.split(stem, 1)
    if len(pair) == 2:
        for name, song in (pair, pair[::-1]):
            if artist and _key(artist) == _key(name) and not title:
                title = song
            elif title and _key(title) == _key(song) and not artist and _key(name) != _key(album):
                artist = name
    return replace(h, title=title or stem, artist=artist, album=album, track=track)


def _folder(path: Path) -> str:
    name = path.name.strip()
    if (_key(name) in _SKIP_FOLDER or len(name) > 80
            or re.fullmatch(r"(?:cd|disc|disk)?\s*\d*", name, re.IGNORECASE)):
        return ""
    return name


def needs_album_context(hint: Hint) -> bool:
    """单独重试一轨时，不能把之前待核对的演奏者改为搜索结果的第一名。"""
    h = _local(hint)
    return bool(not h.artist and not _SEPARATOR.search(h.title)
                and (h.album or (h.track and _folder(h.path.parent))))


def _filename_agrees(h: Hint, title: str, artist: str) -> bool:
    # CUE 文件名描述整张专辑，不是某一轨的录音身份。
    if h.path.suffix.casefold() == ".cue":
        return True
    stem = _key(_TRACK.sub("", h.path.stem.strip()))
    if stem == title or _GENERIC.fullmatch(stem):
        return True
    if _FILENAME_SEP.search(stem):
        # “歌手 - 歌名”和“歌名 - 歌手”都要核实两边，同时允许歌名本身带连字符。
        combined = _FILENAME_SEP.sub("-", stem)
        return combined in (_FILENAME_SEP.sub("-", text) for text in
                            (title, f"{artist}-{title}", f"{title}-{artist}"))
    # 文件标签常常漏掉现场或伴奏标记，不能因此命中同名录音室版本。
    return not _VERSION.search(stem) and not stem.startswith((title + "(", title + " (", title + " ["))


def groups(hints: list[Hint]) -> list[list[Hint]]:
    """不移动文件。先按已有标识分批，再按专辑和歌手划分，余项走常规单曲匹配。"""
    known = []
    folders = defaultdict(list)
    for item in hints:
        if item.duration_ms <= 0:
            continue
        h = _local(item)
        if _MID.fullmatch(h.mid):
            known.append(h)
        else:
            folders[h.path.parent].append(replace(h, mid="") if h.mid else h)
    result = [known[i:i + 50] for i in range(0, len(known), 50)]
    remaining = []
    # 仅在同一目录内部利用专辑结构，避免同名专辑跨目录拼接。
    for folder, items in folders.items():
        name = _folder(folder)
        albums = defaultdict(list)
        artists = {_key(h.artist) for h in items if h.artist}
        numbered = len(items) >= _MIN_ALBUM and {h.track for h in items} == set(range(1, len(items) + 1))
        for h in items:
            if (not h.album and numbered and name and _key(name) not in artists
                    and len(artists) <= 1 and (h.artist or not _SEPARATOR.search(h.title))):
                h = replace(h, album=name, inferred_album=True)
            albums[_key(h.album)].append(h)
        for album, tracks in albums.items():
            if album and len(tracks) >= _MIN_ALBUM:
                result.append(tracks)
            else:
                remaining.extend(tracks)

    # 同一歌手的作品可能分散在多个目录，文件名也可能是“歌名 - 歌手”。
    # 只有分隔符的一端对应足够多的不同名称，才把那一端当作候选歌手。
    neighbors = defaultdict(set)
    pairs = {}
    named_folders = set()
    for h in remaining:
        if h.artist:
            named_folders.add(h.path.parent)
        else:
            if _GENERIC.fullmatch(h.title):
                named_folders.add(h.path.parent)
            pair = _SEPARATOR.split(h.title, 1)
            if len(pair) == 2 and all(pair):
                named_folders.add(h.path.parent)
                pairs[h.index] = pair
                a, b = map(_key, pair)
                neighbors[a].add(b)
                neighbors[b].add(a)
    singers = defaultdict(list)
    for h in remaining:
        if _GENERIC.fullmatch(h.title):
            continue
        if not h.artist:
            if h.index in pairs:
                pair = pairs[h.index]
                choices = [i for i, part in enumerate(pair) if len(neighbors[_key(part)]) >= _MIN_ARTIST]
                if len(choices) != 1:
                    continue
                i = choices[0]
                h = replace(h, artist=pair[i], title=pair[1-i])
            else:
                name = _folder(h.path.parent)
                if not name or h.path.parent in named_folders:
                    continue
                h = replace(h, artist=name, inferred_artist=True)
        # 名称恰好相同也不能把目录推断与有明确歌手的曲目拼在一起。
        singers[_key(h.artist), h.path.parent if h.inferred_artist else None].append(h)
    result.extend(items for (artist, _), items in singers.items()
                  if artist and len({_key(h.title) for h in items}) >= _MIN_ARTIST)
    return result


def _matches(h: Hint, meta, limit: int, *, numbered: bool = False) -> bool:
    if not meta or meta.duration_ms <= 0 or h.duration_ms <= 0 or abs(meta.duration_ms - h.duration_ms) > limit:
        return False
    if h.album and _key(h.album) != _key(meta.album):
        return False
    if h.artist and _key(h.artist) != _key(meta.artist):
        return False
    if not _filename_agrees(h, _key(meta.title), _key(meta.artist)):
        return False
    if _GENERIC.fullmatch(h.title):
        return numbered and bool(h.track)
    title = _key(meta.title)
    if _key(h.title) == title:
        return True
    parts = tuple(map(_key, _SEPARATOR.split(h.title, 1)))
    return not h.artist and parts in ((title, _key(meta.artist)), (_key(meta.artist), title))


def _whole_album(hints, rows, limit):
    """缺少演奏者时，检查整张专辑的一一对应关系。至少两首有可核对的曲名。"""
    from qq_source import from_row

    if (len(hints) != len(rows) or len(hints) < _MIN_ALBUM
            or sum(not _GENERIC.fullmatch(h.title) for h in hints) < 2):
        return {}
    tracks = [from_row(r) for r in rows]
    if not all(tracks) or len({t.source_id for t in tracks}) != len(rows):
        return {}
    titles = defaultdict(list)
    for idx, track in enumerate(tracks):
        titles[_key(track.title)].append(idx)
    selected = {}
    used = set()
    for h in hints:
        slots = [h.track - 1] if h.track else titles[_key(h.title)]
        if len(slots) != 1:
            return {}
        i = slots[0]
        if (i in used or i < 0 or i >= len(rows)
                or not _matches(h, tracks[i], min(limit, 2000), numbered=True)):
            return {}
        used.add(i)
        selected[h.index] = rows[i]
    return selected


def _by_title(hints, rows, limit):
    from qq_source import from_row

    by_title = defaultdict(list)
    for row in rows:
        meta = from_row(row)
        if meta and meta.source_id:
            by_title[_key(meta.title)].append((meta, row))
    selected = {}
    for h in hints:
        candidates = {m.source_id: row for m, row in by_title[_key(h.title)] if _matches(h, m, limit)}
        if len(candidates) == 1:
            selected[h.index] = next(iter(candidates.values()))
    return selected


def _details(hints, selected, client, session, stop, limit):
    """批量补齐空字段。按 MID 回填，响应顺序、条数和请求顺序可能不同。"""
    from qq_source import from_row

    needed = {}
    for h in hints:
        row = selected.get(h.index)
        if row is None:
            if h.mid:
                needed[h.index] = h.mid
            continue
        meta = from_row(row)
        if not (meta.cover_url and meta.album and meta.language and meta.styles and meta.release_year):
            needed[h.index] = meta.source_id
    mids = list(dict.fromkeys(needed.values()))
    details = {}
    for i in range(0, len(mids), 50):
        if stop.is_set():
            return {}
        for row in client.details(session, mids[i:i + 50]):
            mid = row.get("song_mid")
            if mid:
                # 对同一 ID 返回多份互相矛盾的资料时不任意选取最后一份。
                details[mid] = row if details.get(mid, row) == row else None
    for h in hints:
        if h.index not in needed:
            continue
        previous = selected.pop(h.index, None)
        fetched = details.get(needed[h.index])
        if not fetched or not _matches(h, from_row(fetched), limit, numbered=bool(previous)):
            continue
        merged = dict(previous or {})
        merged.update((k, v) for k, v in fetched.items() if v or not merged.get(k))
        meta = from_row(merged)
        if not _matches(h, meta, limit, numbered=bool(previous)):
            continue
        if previous:
            old = from_row(previous)
            if (_key(old.title) != _key(meta.title) or _key(old.artist) != _key(meta.artist)
                    or (old.album and _key(old.album) != _key(meta.album))):
                continue
        selected[h.index] = merged
    return selected


def identify(hints: list[Hint], client, session, stop: Event, *, max_diff_ms: int = 10000) -> dict[int, dict]:
    """每组独立检索。未返回的条目由普通逐首流程继续识别。"""
    if not hints or stop.is_set():
        return {}
    limit = min(3000, max_diff_ms)
    first = hints[0]
    whole = unknown_performer(hints)
    if all(_MID.fullmatch(h.mid) for h in hints):
        selected = {}
    elif first.album and all(_key(h.album) == _key(first.album) and h.path.parent == first.path.parent
                             for h in hints):
        albums = client.album(session, first.album)
        if stop.is_set():
            return {}
        if all(h.artist for h in hints):
            selected = _by_title(hints, (row for album in albums for row in album), limit)
        elif (not albums and all(h.inferred_album and not h.artist for h in hints)
              and len({_key(h.title) for h in hints}) >= _MIN_ARTIST):
            # 文件名带曲序的歌手目录也会先按专辑查。不能将标签中明确的专辑名当成演奏者。
            hints = [replace(h, artist=first.album, album="") for h in hints]
            rows = client.singer(session, first.album, max_pages=min(10, len(hints) // 3))
            limit = min(limit, 2000)
            selected = _by_title(hints, rows, limit)
            if len(selected) != len(hints):
                return {}
        else:
            candidates = [match for rows in albums if (match := _whole_album(hints, rows, limit))]
            if len(candidates) > 1:
                raise AmbiguousAlbum("多个演奏版本的曲名、曲序和时长均吻合，请核对演奏者")
            if not candidates:
                return {}
            selected = candidates[0]
            limit = min(limit, 2000)
    elif first.artist and all(_key(h.artist) == _key(first.artist) for h in hints):
        rows = client.singer(session, first.artist, max_pages=min(10, max(1, len(hints) // 3)))
        if first.inferred_artist:
            limit = min(limit, 2000)
        selected = _by_title(hints, rows, limit)
        if first.inferred_artist and len(selected) != len(hints):
            return {}
    else:
        return {}
    if stop.is_set():
        return {}
    result = _details(hints, selected, client, session, stop, limit)
    if stop.is_set():
        return {}
    if whole and len(result) != len(hints):
        raise AmbiguousAlbum("专辑与歌曲详情不一致或不完整，请核对演奏者")
    if first.inferred_artist and len(result) != len(hints):
        return {}
    return result
