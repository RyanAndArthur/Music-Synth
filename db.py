"""
SQLite 本地曲库索引模块
支持按歌名、歌手、风格（精确/模糊）、综合关键词（含歌词）毫秒级检索，
并支持基于 library/ 下的 info.json 一键重建索引。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS songs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unified_name TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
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
    audio_path TEXT NOT NULL,
    lrc_path TEXT DEFAULT '',
    info_path TEXT NOT NULL,
    plain_lyrics TEXT DEFAULT '',
    added_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_songs_title ON songs(title);
CREATE INDEX IF NOT EXISTS idx_songs_artist ON songs(artist);
CREATE INDEX IF NOT EXISTS idx_songs_styles ON songs(styles_text);
"""


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def upsert_song(conn: sqlite3.Connection, record: dict[str, Any]) -> None:
    styles = record.get("styles") or []
    if isinstance(styles, str):
        styles = [s.strip() for s in styles.split(",") if s.strip()]
    # 去重保序
    seen: set[str] = set()
    clean_styles: list[str] = []
    for s in styles:
        s_clean = str(s).strip()
        if s_clean and s_clean not in seen:
            seen.add(s_clean)
            clean_styles.append(s_clean)

    styles_json = json.dumps(clean_styles, ensure_ascii=False)
    styles_text = " / ".join(clean_styles)

    conn.execute(
        """
        INSERT INTO songs (
            unified_name, title, artist, album, styles, styles_text,
            language, release_year, duration_ms, source, lyric_source,
            has_lrc, has_cover, folder_path, audio_path, lrc_path,
            info_path, plain_lyrics, added_at
        ) VALUES (
            :unified_name, :title, :artist, :album, :styles, :styles_text,
            :language, :release_year, :duration_ms, :source, :lyric_source,
            :has_lrc, :has_cover, :folder_path, :audio_path, :lrc_path,
            :info_path, :plain_lyrics, :added_at
        )
        ON CONFLICT(unified_name) DO UPDATE SET
            title = excluded.title,
            artist = excluded.artist,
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
            audio_path = excluded.audio_path,
            lrc_path = excluded.lrc_path,
            info_path = excluded.info_path,
            plain_lyrics = excluded.plain_lyrics,
            added_at = excluded.added_at
        """,
        {
            "unified_name": record["unified_name"],
            "title": record.get("title", ""),
            "artist": record.get("artist", ""),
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
            "folder_path": record.get("folder_path", ""),
            "audio_path": record.get("audio_path", ""),
            "lrc_path": record.get("lrc_path", ""),
            "info_path": record.get("info_path", ""),
            "plain_lyrics": record.get("plain_lyrics", ""),
            "added_at": record.get("added_at") or datetime.now().isoformat(timespec="seconds"),
        },
    )
    conn.commit()


def search_songs(
    conn: sqlite3.Connection,
    title: str = "",
    artist: str = "",
    style: str = "",
    keyword: str = "",
    include_lyrics: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if title:
        clauses.append("title LIKE ?")
        params.append(f"%{title.strip()}%")
    if artist:
        clauses.append("artist LIKE ?")
        params.append(f"%{artist.strip()}%")
    if style:
        clauses.append("(styles_text LIKE ? OR language LIKE ?)")
        params.extend([f"%{style.strip()}%", f"%{style.strip()}%"])
    if keyword:
        kw = f"%{keyword.strip()}%"
        if include_lyrics:
            clauses.append(
                "(title LIKE ? OR artist LIKE ? OR album LIKE ? OR styles_text LIKE ? OR language LIKE ? OR plain_lyrics LIKE ?)"
            )
            params.extend([kw, kw, kw, kw, kw, kw])
        else:
            clauses.append(
                "(title LIKE ? OR artist LIKE ? OR album LIKE ? OR styles_text LIKE ? OR language LIKE ?)"
            )
            params.extend([kw, kw, kw, kw, kw])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM songs {where_sql} ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE"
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


def update_song_styles(conn: sqlite3.Connection, song_id: int, new_styles: list[str]) -> bool:
    row = conn.execute("SELECT * FROM songs WHERE id = ?", (song_id,)).fetchone()
    if not row:
        return False

    clean: list[str] = []
    seen: set[str] = set()
    for s in new_styles:
        s2 = s.strip()
        if s2 and s2 not in seen:
            seen.add(s2)
            clean.append(s2)

    styles_json = json.dumps(clean, ensure_ascii=False)
    styles_text = " / ".join(clean)
    conn.execute(
        "UPDATE songs SET styles = ?, styles_text = ? WHERE id = ?",
        (styles_json, styles_text, song_id),
    )
    conn.commit()

    # 同步写回对应的 info.json（确保下次重建索引不丢失手动修改的风格）
    info_path = Path(row["info_path"])
    if info_path.is_file():
        try:
            data = json.loads(info_path.read_text(encoding="utf-8"))
            data["styles"] = clean
            data["updated_at"] = datetime.now().isoformat(timespec="seconds")
            info_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # 若音频是 MP3，也同步更新 ID3 TCON (流派/风格)
    audio_path = Path(row["audio_path"])
    if audio_path.is_file() and audio_path.suffix.lower() == ".mp3":
        try:
            from mutagen.id3 import ID3, TCON, error as id3_error

            try:
                tags = ID3(audio_path)
            except id3_error:
                tags = ID3()
            tags.delall("TCON")
            if clean:
                tags.add(TCON(encoding=3, text=clean))
            tags.save(audio_path)
        except Exception:
            pass

    return True


def rebuild_index_from_library(conn: sqlite3.Connection, library_dir: Path) -> int:
    """扫描 library/ 下所有歌曲信息 JSON（同时兼容新版 <歌名>.json 与旧版 info.json），重建 SQLite 索引。"""
    conn.execute("DELETE FROM songs")
    conn.commit()

    if not library_dir.is_dir():
        return 0

    count = 0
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
            lrc_file = data.get("lrc_file", "")
            lrc_path = (folder / lrc_file) if lrc_file else Path("")

            upsert_song(
                conn,
                {
                    "unified_name": data.get("unified_name") or info_file.stem,
                    "title": data.get("title", ""),
                    "artist": data.get("artist", ""),
                    "album": data.get("album", ""),
                    "styles": data.get("styles") or [],
                    "language": data.get("language", ""),
                    "release_year": data.get("release_year", ""),
                    "duration_ms": data.get("duration_ms", 0),
                    "source": data.get("source", ""),
                    "lyric_source": data.get("lyric_source", ""),
                    "has_lrc": bool(lrc_file and lrc_path.is_file()),
                    "has_cover": bool(data.get("has_cover_embedded")),
                    "folder_path": str(folder),
                    "audio_path": str(audio_path),
                    "lrc_path": str(lrc_path) if (lrc_file and lrc_path.is_file()) else "",
                    "info_path": str(info_file),
                    "plain_lyrics": data.get("plain_lyrics", ""),
                    "added_at": data.get("updated_at") or datetime.now().isoformat(timespec="seconds"),
                },
            )
            count += 1
        except Exception:
            continue

    return count
