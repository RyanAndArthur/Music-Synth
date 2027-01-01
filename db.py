"""
SQLite 本地曲库索引模块 (v1.0.1+)
- 以 audio_path（规范化路径）作为唯一键，彻底解决平铺模式下同曲多格式（如 .mp3 + .flac）互相覆盖的问题
- 自动平滑迁移 v1.0.0 旧版表结构（unified_name UNIQUE -> audio_path UNIQUE），不丢任何已有数据
- 支持按歌名、歌手、风格、综合关键词（含歌词）安全转义检索
- 重建索引同时支持 <歌名>.json / info.json，并在缺失 JSON 时自动回退读取音频文件内嵌标签与同名 .lrc 入库
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

from archive_rules import artist_name
from audio_tags import AUDIO_EXTS, FORMATS, read_embedded, write_embedded
from cue_sheet import OUTPUT_MARKER
from recording_catalog import SCHEMA as CATALOG_SCHEMA

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS songs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unified_name TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    archive_artist TEXT NOT NULL DEFAULT '',
    album TEXT DEFAULT '',
    styles TEXT DEFAULT '[]',
    styles_text TEXT DEFAULT '',
    language TEXT DEFAULT '',
    release_year TEXT DEFAULT '',
    duration_ms INTEGER DEFAULT 0,
    source TEXT DEFAULT '',
    lyric_source TEXT DEFAULT '',
    has_lrc INTEGER DEFAULT 0,
    has_cover INTEGER DEFAULT 0,
    folder_path TEXT NOT NULL,
    audio_path TEXT NOT NULL UNIQUE,
    lrc_path TEXT DEFAULT '',
    info_path TEXT DEFAULT '',
    plain_lyrics TEXT DEFAULT '',
    added_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_songs_title ON songs(title);
CREATE INDEX IF NOT EXISTS idx_songs_artist ON songs(artist);
CREATE INDEX IF NOT EXISTS idx_songs_styles ON songs(styles_text);
CREATE INDEX IF NOT EXISTS idx_songs_unified ON songs(unified_name);
CREATE INDEX IF NOT EXISTS idx_songs_duration ON songs(duration_ms);
-- upsert_song 要按路径忽略大小写查重。原始 audio_path 唯一索引无法用于 LOWER()。
CREATE INDEX IF NOT EXISTS idx_songs_audio_lower ON songs(LOWER(audio_path));
"""


def normalize_storage_path(p: str | Path) -> str:
    """规范化文件路径字符串，确保 Windows 下大小写与斜杠一致，避免同一文件重复入库。"""
    raw = str(p).strip()
    if not raw:
        return ""
    try:
        resolved = Path(raw).resolve()
    except Exception:
        resolved = Path(raw)
    return str(resolved)


def _migrate_v100_if_needed(conn: sqlite3.Connection) -> None:
    """检测 v1.0.0 旧表（unified_name UNIQUE 且 audio_path 非 UNIQUE），自动平滑迁移。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='songs'"
    ).fetchone()
    if not row or not row[0]:
        return
    table_sql = row[0].upper()
    # 旧版特征：UNIFIED_NAME TEXT NOT NULL UNIQUE
    if "UNIFIED_NAME TEXT NOT NULL UNIQUE" not in table_sql:
        return

    old_rows = [dict(r) for r in conn.execute("SELECT * FROM songs").fetchall()]
    with conn:
        conn.execute("DROP INDEX IF EXISTS idx_songs_title")
        conn.execute("DROP INDEX IF EXISTS idx_songs_artist")
        conn.execute("DROP INDEX IF EXISTS idx_songs_styles")
        conn.execute("DROP INDEX IF EXISTS idx_songs_unified")
        conn.execute("ALTER TABLE songs RENAME TO songs_v100_bak")
        conn.executescript(SCHEMA_SQL)

        seen_audio: set[str] = set()
        for r in old_rows:
            norm_audio = normalize_storage_path(r.get("audio_path", "")) or r.get("unified_name", "")
            key_lower = norm_audio.lower()
            if key_lower in seen_audio:
                continue
            seen_audio.add(key_lower)
            conn.execute(
                """
                INSERT INTO songs (
                    unified_name, title, artist, album, styles, styles_text,
                    language, release_year, duration_ms, source, lyric_source,
                    has_lrc, has_cover, folder_path, audio_path, lrc_path,
                    info_path, plain_lyrics, added_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r.get("unified_name", ""),
                    r.get("title", ""),
                    r.get("artist", ""),
                    r.get("album", ""),
                    r.get("styles", "[]"),
                    r.get("styles_text", ""),
                    r.get("language", ""),
                    r.get("release_year", ""),
                    int(r.get("duration_ms") or 0),
                    r.get("source", ""),
                    r.get("lyric_source", ""),
                    int(r.get("has_lrc") or 0),
                    int(r.get("has_cover") or 0),
                    r.get("folder_path", ""),
                    norm_audio,
                    r.get("lrc_path", ""),
                    r.get("info_path", ""),
                    r.get("plain_lyrics", ""),
                    r.get("added_at") or datetime.now().isoformat(timespec="seconds"),
                ),
            )
        conn.execute("DROP TABLE songs_v100_bak")


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    _migrate_v100_if_needed(conn)
    # executescript 不自动开启事务。新建曲库只提交一次，已有完整索引时无需写锁。
    with conn:
        conn.executescript("BEGIN DEFERRED;\n" + SCHEMA_SQL + CATALOG_SCHEMA)
        # 不改变检索和标签使用的合唱名单。按第一歌手查找只需访问对应索引区间。
        if not any(row[1] == "archive_artist" for row in conn.execute("PRAGMA table_info(songs)")):
            conn.execute("ALTER TABLE songs ADD COLUMN archive_artist TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_songs_archive ON songs(archive_artist)")
        if conn.execute("SELECT 1 FROM songs WHERE archive_artist='' LIMIT 1").fetchone():
            conn.create_function("first_artist", 1, artist_name)
            conn.execute("UPDATE songs SET archive_artist=first_artist(artist) WHERE archive_artist=''")
    return conn


def _candidate_snapshot(reader: sqlite3.Connection, batch_size: int):
    """大批量时只读一次候选路径，不缓存歌词、标签或封面。结果仍需逐一核实。"""
    limit = min(batch_size * 4, 50_000)
    if batch_size < 128 or reader.execute(
        "SELECT 1 FROM songs LIMIT 1 OFFSET ?", (limit,)
    ).fetchone():
        return None

    durations: dict[int, list[str]] = {}
    names: dict[str, list[str]] = {}
    for duration, name, path in reader.execute(
        "SELECT duration_ms, unified_name, audio_path FROM songs LIMIT ?", (limit + 1,)
    ):
        # 第九个候选是溢出标记，避免大量等长录音占用不必要的内存。
        for group in (durations.setdefault(duration, []), names.setdefault(name, [])):
            if len(group) < 9:
                group.append(path)

    def find(duration_ms: int, hints: set[str] | None = None) -> list[Path]:
        paths = durations.get(duration_ms, [])
        if hints and (not paths or len(paths) > 8):
            paths = [p for name in sorted(hints) for p in names.get(name, ())]
        return [Path(p) for p in paths] if len(paths) <= 8 else []

    return find


@contextmanager
def duplicate_candidates(db_path: Path, *, enabled: bool, batch_size: int = 0):
    """给预取线程只读的路径提示。旧库没有记录原始文件名，可按本地时长缩小范围。"""
    if not enabled:
        yield None
        return
    with closing(sqlite3.connect(db_path, check_same_thread=False, timeout=0.2)) as reader:
        reader.execute("PRAGMA query_only = ON")
        if not reader.execute("SELECT 1 FROM songs LIMIT 1").fetchone():
            yield None
            return
        snapshot = _candidate_snapshot(reader, batch_size)
        if snapshot is not None:
            yield snapshot
            return
        lock = Lock()

        def find(duration_ms: int, names: set[str] | None = None) -> list[Path]:
            # 只在持锁期间读索引。不给同一时长的大批短音频逐一打开配套文件。
            try:
                with lock:
                    rows = reader.execute(
                        "SELECT audio_path FROM songs WHERE duration_ms = ? LIMIT 9", (duration_ms,)
                    ).fetchall()
                    # 用户改过分组，先前路径可能与当前规则不同。时长相同的候选太多、
                    # 或容器时长有舍入差异时，按文件名索引补查，不枚举曲库目录。
                    if names and (not rows or len(rows) > 8):
                        placeholders = ",".join("?" for _ in names)
                        rows = reader.execute(
                            f"SELECT audio_path FROM songs WHERE unified_name IN ({placeholders}) LIMIT 9",
                            tuple(names),
                        ).fetchall()
            except sqlite3.OperationalError:
                return []
            return [Path(row[0]) for row in rows] if len(rows) <= 8 else []

        yield find


def _dedup_styles(styles: Any) -> list[str]:
    if isinstance(styles, str):
        styles = [s.strip() for s in styles.replace("，", ",").replace("/", ",").split(",") if s.strip()]
    seen: set[str] = set()
    clean: list[str] = []
    for s in (styles or []):
        s_clean = str(s).strip()
        if s_clean and s_clean not in seen:
            seen.add(s_clean)
            clean.append(s_clean)
    return clean


def upsert_song(conn: sqlite3.Connection, record: dict[str, Any], commit: bool = True,
                *, verified_paths: bool = False) -> None:
    clean_styles = _dedup_styles(record.get("styles"))
    styles_json = json.dumps(clean_styles, ensure_ascii=False)
    styles_text = " / ".join(clean_styles)

    # 仅本地查重已核实所有配套文件均为同一目录下的普通文件，并解析过实际路径。
    # 其余调用（尤其是旧曲库和外部 JSON）仍须规范化每条路径。
    normalize = str if verified_paths else normalize_storage_path
    norm_audio = normalize(record.get("audio_path", ""))
    if not norm_audio:
        raise ValueError("audio_path 不能为空")

    values = {
        "unified_name": record.get("unified_name") or Path(norm_audio).stem,
        "title": record.get("title", ""),
        "artist": record.get("artist", ""),
        "archive_artist": artist_name(record.get("artist") or "", record.get("primary_artist") or ""),
        "album": record.get("album", ""),
        "styles": styles_json,
        "styles_text": styles_text,
        "language": record.get("language", ""),
        "release_year": record.get("release_year", ""),
        "duration_ms": int(record.get("duration_ms") or 0),
        "source": record.get("source", ""),
        "lyric_source": record.get("lyric_source", ""),
        "has_lrc": 1 if record.get("has_lrc") else 0,
        "has_cover": 1 if record.get("has_cover") else 0,
        "folder_path": normalize(record.get("folder_path", "")) or str(Path(norm_audio).parent),
        "audio_path": norm_audio,
        "lrc_path": normalize(record.get("lrc_path", "")) if record.get("lrc_path") else "",
        "info_path": normalize(record.get("info_path", "")) if record.get("info_path") else "",
        "plain_lyrics": record.get("plain_lyrics", ""),
        "added_at": record.get("added_at"),
    }

    # Windows 大小写不敏感：检查是否已有仅大小写不同的同路径记录
    existing = conn.execute(
        "SELECT * FROM songs WHERE LOWER(audio_path) = LOWER(?)",
        (norm_audio,),
    ).fetchone()
    if existing and (verified_paths or not values["added_at"]):
        values["added_at"] = existing["added_at"]
    if not values["added_at"]:
        values["added_at"] = datetime.now().isoformat(timespec="seconds")
    # 与配套 JSON 一致时不写回相同记录，避免重复扫描触发逐首磁盘同步。
    if existing and all(existing[k] == v for k, v in values.items()):
        if commit:
            conn.commit()
        return
    if existing and existing["audio_path"] != norm_audio:
        conn.execute("UPDATE songs SET audio_path = ? WHERE id = ?", (norm_audio, existing["id"]))

    conn.execute(
        """
        INSERT INTO songs (
            unified_name, title, artist, archive_artist, album, styles, styles_text,
            language, release_year, duration_ms, source, lyric_source,
            has_lrc, has_cover, folder_path, audio_path, lrc_path,
            info_path, plain_lyrics, added_at
        ) VALUES (
            :unified_name, :title, :artist, :archive_artist, :album, :styles, :styles_text,
            :language, :release_year, :duration_ms, :source, :lyric_source,
            :has_lrc, :has_cover, :folder_path, :audio_path, :lrc_path,
            :info_path, :plain_lyrics, :added_at
        )
        ON CONFLICT(audio_path) DO UPDATE SET
            unified_name = excluded.unified_name,
            title = excluded.title,
            artist = excluded.artist,
            archive_artist = excluded.archive_artist,
            album = excluded.album,
            styles = excluded.styles,
            styles_text = excluded.styles_text,
            language = excluded.language,
            release_year = excluded.release_year,
            duration_ms = excluded.duration_ms,
            source = excluded.source,
            lyric_source = excluded.lyric_source,
            has_lrc = excluded.has_lrc,
            has_cover = excluded.has_cover,
            folder_path = excluded.folder_path,
            lrc_path = excluded.lrc_path,
            info_path = excluded.info_path,
            plain_lyrics = excluded.plain_lyrics,
            added_at = excluded.added_at
        """,
        values,
    )
    if commit:
        conn.commit()


def _escape_like(term: str) -> str:
    s = term.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{s}%"


def search_songs(
    conn: sqlite3.Connection,
    title: str = "",
    artist: str = "",
    style: str = "",
    keyword: str = "",
    include_lyrics: bool = False,
    *,
    album: str = "",
    lyrics: str = "",
    compact: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if title.strip():
        clauses.append("title LIKE ? ESCAPE '\\'")
        params.append(_escape_like(title))
    if artist.strip():
        clauses.append("artist LIKE ? ESCAPE '\\'")
        params.append(_escape_like(artist))
    if album.strip():
        clauses.append("album LIKE ? ESCAPE '\\'")
        params.append(_escape_like(album))
    if lyrics.strip():
        clauses.append("plain_lyrics LIKE ? ESCAPE '\\'")
        params.append(_escape_like(lyrics))
    if style.strip():
        clauses.append("(styles_text LIKE ? ESCAPE '\\' OR language LIKE ? ESCAPE '\\')")
        pat = _escape_like(style)
        params.extend([pat, pat])
    if keyword.strip():
        kw = _escape_like(keyword)
        if include_lyrics:
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\' OR album LIKE ? ESCAPE '\\' "
                "OR styles_text LIKE ? ESCAPE '\\' OR language LIKE ? ESCAPE '\\' OR plain_lyrics LIKE ? ESCAPE '\\')"
            )
            params.extend([kw, kw, kw, kw, kw, kw])
        else:
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\' OR album LIKE ? ESCAPE '\\' "
                "OR styles_text LIKE ? ESCAPE '\\' OR language LIKE ? ESCAPE '\\')"
            )
            params.extend([kw, kw, kw, kw, kw])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    # 结果列表只取显示和定位需要的列，用户打开歌词时再读取长文本。
    columns = ("id,title,artist,album,styles_text,release_year,duration_ms,has_lrc,folder_path,"
               "audio_path,lrc_path,unified_name,styles,info_path" if compact else "*")
    sql = f"SELECT {columns} FROM songs {where_sql} ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE"
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def list_all_styles(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    rows = conn.execute("SELECT styles FROM songs").fetchall()
    counts: dict[str, int] = {}
    for row in rows:
        try:
            items = json.loads(row["styles"] or "[]")
        except Exception:
            items = []
        for tag in items:
            counts[tag] = counts.get(tag, 0) + 1
    return sorted(counts.items(), key=lambda x: (-x[1], x[0]))


def list_all_artists(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT artist, COUNT(*) AS cnt FROM songs GROUP BY artist ORDER BY cnt DESC, artist COLLATE NOCASE"
    ).fetchall()
    return [(r["artist"], r["cnt"]) for r in rows]


def _write_styles_to_audio_tag(audio_path: Path, clean_styles: list[str]) -> None:
    if not audio_path.is_file():
        return
    ext = audio_path.suffix.lower()
    try:
        if ext in FORMATS or ext == ".mp3":
            write_embedded(audio_path, clean_styles, styles_only=True)
        elif ext == ".flac":
            from mutagen.flac import FLAC

            fl = FLAC(audio_path)
            if clean_styles:
                fl["genre"] = clean_styles
            elif "genre" in fl:
                del fl["genre"]
            fl.save()
        elif ext == ".m4a":
            from mutagen.mp4 import MP4

            mp4 = MP4(audio_path)
            if mp4.tags is None:
                mp4.add_tags()
            if clean_styles:
                mp4.tags["\xa9gen"] = [" / ".join(clean_styles)]
            elif "\xa9gen" in mp4.tags:
                del mp4.tags["\xa9gen"]
            mp4.save()
        elif ext in (".ogg", ".opus"):
            import mutagen

            ogg = mutagen.File(audio_path)
            if ogg is not None:
                if clean_styles:
                    ogg["genre"] = clean_styles
                elif "genre" in ogg:
                    del ogg["genre"]
                ogg.save()
    except Exception:
        pass


def update_song_styles(conn: sqlite3.Connection, song_id: int, new_styles: list[str]) -> bool:
    row = conn.execute("SELECT * FROM songs WHERE id = ?", (song_id,)).fetchone()
    if not row:
        return False

    clean = _dedup_styles(new_styles)
    styles_json = json.dumps(clean, ensure_ascii=False)
    styles_text = " / ".join(clean)
    conn.execute(
        "UPDATE songs SET styles = ?, styles_text = ? WHERE id = ?",
        (styles_json, styles_text, song_id),
    )
    conn.commit()

    # 同步写回对应的 JSON 文件（若不存在且音频存在，也可补写）
    info_raw = row["info_path"] or ""
    info_path = Path(info_raw) if info_raw else None
    if info_path and info_path.is_file():
        try:
            data = json.loads(info_path.read_text(encoding="utf-8"))
            data["styles"] = clean
            data["updated_at"] = datetime.now().isoformat(timespec="seconds")
            info_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # 同步更新音频文件内嵌流派标签
    audio_path = Path(row["audio_path"])
    _write_styles_to_audio_tag(audio_path, clean)
    return True


def remove_missing_songs(conn: sqlite3.Connection) -> int:
    """清理数据库中音频文件已被移走或删除的失效记录，返回清理条数。"""
    rows = conn.execute("SELECT id, audio_path FROM songs").fetchall()
    stale_ids = [r["id"] for r in rows if not Path(r["audio_path"]).is_file()]
    if not stale_ids:
        return 0
    with conn:
        conn.executemany("DELETE FROM songs WHERE id = ?", [(i,) for i in stale_ids])
    return len(stale_ids)


def _extract_record_from_audio_only(audio_file: Path) -> dict[str, Any]:
    """当目录中仅有音频文件（无配套 .json）时，从音频内嵌标签与文件名兜底提取索引信息。"""
    title = ""
    artist = ""
    album = ""
    year = ""
    styles: list[str] = []
    duration_ms = 0
    has_cover = False
    plain_lyrics = ""

    try:
        import mutagen

        if audio_file.suffix.lower() in FORMATS:
            embedded = read_embedded(audio_file)
            title, artist, album = embedded.title, embedded.artist, embedded.album
            year, styles = embedded.year[:4], _dedup_styles(embedded.genre)
            duration_ms = embedded.duration_ms
            has_cover, plain_lyrics = bool(embedded.cover), embedded.lyrics
            easy = raw_audio = None
        else:
            easy = mutagen.File(audio_file, easy=True)
            raw_audio = mutagen.File(audio_file)
        if easy is not None:
            if getattr(easy, "info", None) and getattr(easy.info, "length", 0):
                duration_ms = int(easy.info.length * 1000)
            tags = easy.tags or {}

            def _first(key: str) -> str:
                v = tags.get(key)
                if isinstance(v, list) and v:
                    return str(v[0]).strip()
                return str(v).strip() if v else ""

            title = _first("title")
            artist = _first("artist")
            album = _first("album")
            raw_date = _first("date")
            if len(raw_date) >= 4 and raw_date[:4].isdigit():
                year = raw_date[:4]
            raw_genres = tags.get("genre") or []
            if isinstance(raw_genres, str):
                raw_genres = [raw_genres]
            for g in raw_genres:
                styles.extend(_dedup_styles(str(g)))

        if raw_audio is not None and raw_audio.tags is not None:
            ext = audio_file.suffix.lower()
            if ext == ".mp3":
                has_cover = bool(raw_audio.tags.getall("APIC"))
                uslts = raw_audio.tags.getall("USLT")
                if uslts and uslts[0].text:
                    plain_lyrics = str(uslts[0].text)
            elif ext == ".flac":
                has_cover = bool(getattr(raw_audio, "pictures", None))
                if "lyrics" in raw_audio and raw_audio["lyrics"]:
                    plain_lyrics = str(raw_audio["lyrics"][0])
            elif ext == ".m4a":
                has_cover = bool(raw_audio.tags.get("covr"))
                if "\xa9lyr" in raw_audio.tags and raw_audio.tags["\xa9lyr"]:
                    plain_lyrics = str(raw_audio.tags["\xa9lyr"][0])
    except Exception:
        pass

    # 若内嵌标签无标题/歌手，回退从文件名拆分（默认 歌手 - 歌名）
    stem = audio_file.stem
    if not title and not artist:
        if " - " in stem:
            p1, p2 = [x.strip() for x in stem.split(" - ", 1)]
            artist, title = p1, p2
        else:
            title = stem
            artist = "未知歌手"
    elif not title:
        title = stem
    elif not artist:
        artist = "未知歌手"

    folder = audio_file.parent
    lrc_cand = audio_file.with_suffix(".lrc")
    has_lrc = lrc_cand.is_file()
    if has_lrc and not plain_lyrics:
        try:
            plain_lyrics = lrc_cand.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass

    return {
        "unified_name": stem,
        "title": title,
        "artist": artist,
        "album": album,
        "styles": styles,
        "language": "",
        "release_year": year,
        "duration_ms": duration_ms,
        "source": "LocalTag",
        "lyric_source": "LocalLRC" if has_lrc else "",
        "has_lrc": has_lrc,
        "has_cover": has_cover,
        "folder_path": str(folder),
        "audio_path": str(audio_file.resolve()),
        "lrc_path": str(lrc_cand.resolve()) if has_lrc else "",
        "info_path": "",
        "plain_lyrics": plain_lyrics,
        "added_at": datetime.now().isoformat(timespec="seconds"),
    }


def rebuild_index_from_library(conn: sqlite3.Connection, library_dir: Path) -> int:
    """
    事务安全地扫描 library/ 重建 SQLite 索引：
    1. 优先读取所有歌曲配套 JSON（兼容 <歌名>.json 与旧版 info.json）；
    2. 对没有配套 JSON 的音频文件，自动回退读取内嵌标签与同名 .lrc 入库，绝不丢歌。
    """
    if not library_dir.is_dir():
        with conn:
            conn.execute("DELETE FROM songs")
        return 0

    records_to_insert: list[dict[str, Any]] = []
    indexed_audio_lower: set[str] = set()
    split_albums: set[Path] = set()

    # Pass 1: 从配套 JSON 恢复完整元数据
    for info_file in sorted(library_dir.rglob("*.json")):
        if info_file.name.startswith("."):
            continue
        try:
            data = json.loads(info_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            if "title" not in data or "artist" not in data:
                continue
            if "audio_file" not in data and "unified_name" not in data:
                continue

            folder = info_file.parent
            audio_file = data.get("audio_file", "")
            audio_path = (folder / audio_file) if audio_file else Path(data.get("audio_path", ""))

            # 若记录的音频名不存在，尝试在同目录找同名音频
            if not audio_path.is_file():
                uname = data.get("unified_name") or info_file.stem
                found_alt = None
                for ext in AUDIO_EXTS:
                    cand = folder / f"{uname}{ext}"
                    if cand.is_file():
                        found_alt = cand
                        break
                if found_alt is None:
                    continue
                audio_path = found_alt

            # 在源目录模式中，已有分轨记录的原盘不再作为一首独立歌曲收录。
            original = data.get("original_filename")
            if (data.get("track_number") and isinstance(original, str) and Path(original).name == original
                    and (folder / OUTPUT_MARKER).is_file()):
                split_albums.add(folder.parent / original)
            norm_audio = normalize_storage_path(audio_path)
            if norm_audio.lower() in indexed_audio_lower:
                continue
            indexed_audio_lower.add(norm_audio.lower())

            lrc_file = data.get("lrc_file", "")
            lrc_path = (folder / lrc_file) if lrc_file else audio_path.with_suffix(".lrc")
            has_lrc = lrc_path.is_file()

            records_to_insert.append(
                {
                    "unified_name": data.get("unified_name") or audio_path.stem,
                    "title": data.get("title", ""),
                    "artist": data.get("artist", ""),
                    "primary_artist": data.get("primary_artist", ""),
                    "album": data.get("album", ""),
                    "styles": data.get("styles") or [],
                    "language": data.get("language", ""),
                    "release_year": data.get("release_year", ""),
                    "duration_ms": data.get("duration_ms", 0),
                    "source": data.get("source", ""),
                    "lyric_source": data.get("lyric_source", ""),
                    "has_lrc": has_lrc,
                    "has_cover": bool(data.get("has_cover_embedded")),
                    "folder_path": str(folder.resolve()),
                    "audio_path": norm_audio,
                    "lrc_path": str(lrc_path.resolve()) if has_lrc else "",
                    "info_path": str(info_file.resolve()),
                    "plain_lyrics": data.get("plain_lyrics", ""),
                    "added_at": data.get("updated_at") or datetime.now().isoformat(timespec="seconds"),
                }
            )
        except Exception:
            continue

    # Pass 2: 兜底扫描目录中无配套 JSON 的音频文件
    for p in sorted(library_dir.rglob("*")):
        if p in split_albums or not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in AUDIO_EXTS:
            continue
        norm_audio = normalize_storage_path(p)
        if norm_audio.lower() in indexed_audio_lower:
            continue
        indexed_audio_lower.add(norm_audio.lower())
        records_to_insert.append(_extract_record_from_audio_only(p))

    # 单一事务原子替换：即便中途出错也不会把原表清空成 0
    with conn:
        conn.execute("DELETE FROM songs")
        for rec in records_to_insert:
            upsert_song(conn, rec, commit=False)

    return len(records_to_insert)
