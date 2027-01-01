"""本地录音资料库。索引只保留身份、来源标识和摘要，图片和歌词复用已核实的本地副本。"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import stat
import time
from concurrent.futures import CancelledError
from pathlib import Path
from threading import BoundedSemaphore, Event

from mutagen import MutagenError

from audio_tags import read_backup

SCHEMA = """
CREATE TABLE IF NOT EXISTS recording_catalog (
    hint TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, policy TEXT NOT NULL,
    title TEXT NOT NULL, artist TEXT NOT NULL, album TEXT NOT NULL, duration_ms INTEGER NOT NULL,
    source_ids TEXT NOT NULL, metadata TEXT NOT NULL, audio_path TEXT NOT NULL,
    lyric_hash TEXT NOT NULL, cover_hash TEXT NOT NULL, mime TEXT NOT NULL, verified_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_catalog_artist ON recording_catalog(artist,album,title);
CREATE INDEX IF NOT EXISTS idx_catalog_audio ON recording_catalog(audio_path);
CREATE TRIGGER IF NOT EXISTS recording_catalog_move AFTER UPDATE OF audio_path ON songs
WHEN OLD.audio_path <> NEW.audio_path BEGIN
    UPDATE recording_catalog SET audio_path=NEW.audio_path WHERE audio_path=OLD.audio_path;
END;
"""

MAX_AGE = 30 * 86400
_IO = BoundedSemaphore(3)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _key(*parts) -> str:
    return _hash(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode())


def fingerprint(path: Path, stop: Event) -> str:
    """仅对需要联网或复用资料的普通文件计算内容摘要。重复入库的快速路径不读音频正文。"""
    if path.is_symlink():
        return ""
    try:
        with _IO, path.open("rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return ""
            digest = hashlib.sha256()
            while not stop.is_set():
                block = f.read(1024 * 1024)
                if not block:
                    return digest.hexdigest()
                digest.update(block)
            raise CancelledError
    except OSError:
        return ""


def hint_key(path: Path, size: int, title: str, artist: str, duration: int, album: str, track: int) -> str:
    # 无歌手标签的同名歌曲可能依赖父目录判定身份。不能以文件名或时长单独命中。
    return _key(path.suffix.lower(), size, duration, title, artist, album, track,
                path.stem.casefold(), "" if artist else path.parent.name.casefold())


def _bounded_read(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError("本地资料大小或文件类型异常")
    with path.open("rb") as f:
        return f.read(limit + 1)


class RecordingCatalog:
    def __init__(self, conn: sqlite3.Connection, sources, verify: bool, max_diff: int, need_cover: bool, scope: str):
        self.conn = conn
        self.max_diff = max_diff
        self.enabled = [s for s in sources if s["enabled"]]
        self.policy = _key(1, self.enabled, verify, max_diff, need_cover, scope)
        self.verify = verify
        fields = {f for s in self.enabled for f in s["fields"]}
        self.cover = need_cover and "cover" in fields
        self.lyrics = "lyrics" in fields
        self.genre = "genre" in fields
        self.language = "language" in fields

    def find(self, hint: str):
        if not hint or not self.verify:
            return None
        return self.conn.execute(
            "SELECT c.*,s.plain_lyrics FROM recording_catalog c LEFT JOIN songs s ON s.audio_path=c.audio_path "
            "WHERE c.hint=?", (hint,),
        ).fetchone()

    @staticmethod
    def known_mid(row) -> str:
        if row is None:
            return ""
        try:
            mid = json.loads(row["source_ids"]).get("qq")
            return mid if isinstance(mid, str) and mid.isascii() and mid.isalnum() and len(mid) <= 40 else ""
        except (ValueError, TypeError, AttributeError):
            return ""

    def restore(self, row, duration: int):
        """仅在调用方确认内容摘要后调用。校验失败时回退到逐首联网，绝不采用半份资料。"""
        from organize_music import SongMetadata, is_lrc_compatible_with_duration

        if (row is None or row["policy"] != self.policy or duration <= 0 or row["duration_ms"] != duration
                or not isinstance(row["verified_at"], int) or not 0 <= time.time() - row["verified_at"] <= MAX_AGE):
            return None
        try:
            data = json.loads(row["metadata"])
            original_ms = data["source_duration_ms"]
            if (any(data[k] != row[k] for k in ("title", "artist", "album", "duration_ms"))
                    or not original_ms or abs(original_ms - duration) > self.max_diff or data["match_score"] < .78
                    or not data["source_id"] or not data["artist"] or not data["title"] or not data["album"]
                    or not data["release_year"] or (self.genre and not data["styles"])
                    or (self.language and not data["language"])):
                return None
            audio = Path(row["audio_path"])
            if not stat.S_ISREG(audio.lstat().st_mode):
                return None
            if self.lyrics or row["lyric_hash"]:
                # 来源可能以 BOM 开头，须保留它才能逐字节还原已归档的 LRC。
                lrc = _bounded_read(audio.with_suffix(".lrc"), 2**20).decode("utf-8").replace("\r\n", "\n").strip()
                plain = row["plain_lyrics"] or ""
                if (not lrc or _key(lrc, plain) != row["lyric_hash"]
                        or not is_lrc_compatible_with_duration(lrc, duration, True, self.max_diff)):
                    return None
                data.update(synced_lyrics=lrc, plain_lyrics=plain)
            cover = None
            if self.cover or row["cover_hash"]:
                if not row["cover_hash"]:
                    return None
                ext = ".png" if "png" in row["mime"] else ".jpg"
                art = audio.with_suffix(ext)
                content = _bounded_read(art, 16 * 2**20) if art.exists() else read_backup(audio).cover
                if not content or _hash(content) != row["cover_hash"]:
                    return None
                cover = content, row["mime"]
            meta = SongMetadata(**dict(data, duration_ms=original_ms))
            meta.duration_ms = duration
            return meta, cover
        except (OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError, MutagenError):
            return None

    def remember(self, hint, digest, meta, audio, cover):
        if (not hint or not digest or not self.verify or not meta.source_id or not meta.source_duration_ms
                or meta.match_score < .78 or abs(meta.source_duration_ms - meta.duration_ms) > self.max_diff):
            return
        from organize_music import clean_lrc_text

        data = dataclasses.asdict(meta)
        synced = clean_lrc_text(data.pop("synced_lyrics"))
        plain = data.pop("plain_lyrics")
        # 没有同步歌词、封面或年份时仍记录 ID，供下批按平台补查。
        self.conn.execute(
            "INSERT OR REPLACE INTO recording_catalog"
            "(hint,fingerprint,policy,title,artist,album,duration_ms,source_ids,metadata,audio_path,"
            "lyric_hash,cover_hash,mime,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (hint, digest, self.policy, meta.title, meta.artist, meta.album, meta.duration_ms,
             json.dumps(meta.source_ids), json.dumps(data, ensure_ascii=False), str(audio.resolve()),
             _key(synced, plain) if synced else "", _hash(cover[0]) if cover else "", cover[1] if cover else "",
             int(time.time())),
        )
