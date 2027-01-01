"""本地候选索引、缺项核实和重复入库的回归测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import BoundedSemaphore, Event
from unittest.mock import patch

import db
import organize_music as music


class CandidateIndexTests(unittest.TestCase):
    def test_snapshot_matches_sql_for_ambiguous_durations_and_names(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            path = root / "library.db"
            with closing(db.connect_db(path)) as conn, conn:
                for i in range(12):
                    db.upsert_song(conn, {
                        "audio_path": root / f"{i}.mp3",
                        "unified_name": "common" if i < 9 else str(i),
                        "duration_ms": 1000 if i < 10 else 2000,
                    }, commit=False)

            with (db.duplicate_candidates(path, enabled=True) as sql,
                  db.duplicate_candidates(path, enabled=True, batch_size=1000) as snapshot):
                for duration, names in ((1000, None), (1000, {"common"}), (1000, {"9"}),
                                        (2000, {"9"}), (3000, {"11", "9"}), (3000, None)):
                    with self.subTest(duration=duration, names=names):
                        self.assertCountEqual(snapshot(duration, names), sql(duration, names))
                self.assertEqual(snapshot(1000, {"9"}), [root / "9.mp3"])
                self.assertFalse(snapshot(1000, {"common"}))

    def test_snapshot_is_read_only_after_loading_and_bounded_by_batch_size(self):
        with (tempfile.TemporaryDirectory() as folder,
              closing(db.connect_db(Path(folder) / "library.db")) as conn, conn):
            conn.executemany(
                "INSERT INTO songs (unified_name, audio_path, duration_ms, title, artist, folder_path, added_at) "
                "VALUES ('demo', ?, ?, '', '', '', '')",
                ((f"{i}.mp3", i) for i in range(513)),
            )
            self.assertIsNone(db._candidate_snapshot(conn, 128))
            snapshot = db._candidate_snapshot(conn, 200)
            statements = []
            conn.set_trace_callback(statements.append)
            for i in range(513):
                self.assertEqual(snapshot(i), [Path(f"{i}.mp3")])
            self.assertEqual(statements, [])


class VerifiedSongTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.library = self.root / "library"
        self.library.mkdir()
        self.src = self.root / "Song - Band.mp3"
        self.src.write_bytes(b"original")
        self.audio = self.library / "Band - Song.mp3"
        self.audio.write_bytes(b"copy")
        self.info = self.audio.with_suffix(".json")
        self.lrc = self.audio.with_suffix(".lrc")
        self.cover = self.audio.with_suffix(".jpg")
        self.meta = music.SongMetadata("Song", "Band", duration_ms=10000, synced_lyrics="[00:08]demo")
        self.conn = db.connect_db(self.root / "library.db")
        self.addCleanup(self.conn.close)
        self.write(False)

    def write(self, only_fill):
        with self.conn:
            music._write_sidecars_and_upsert(
                self.conn, (b"image", "image/jpeg"), self.meta, "Song", self.src.name, self.src.stat(),
                self.audio.stem, self.library, self.audio, False, False, True, only_fill_missing=only_fill,
            )

    def find(self, *, allow_missing=True, duration=10000):
        return music._find_existing(
            self.src, self.src.stat(), None, "", "", duration,
            root=self.library, pattern="{artist} - {title}", mode="flat", per_song=False,
            save_cover=True, allow_previous=True, compress=False, bitrate=320, max_diff_ms=1000,
            protected=set(), indexed=None, probe_slots=BoundedSemaphore(), stop=Event(),
            allow_missing=allow_missing,
        )

    def test_only_genuinely_missing_files_can_take_the_partial_lookup(self):
        self.lrc.unlink()
        self.assertIsNone(self.find(allow_missing=False))
        partial = self.find()
        self.assertTrue(partial.record["missing_lyrics"])
        self.assertFalse(partial.record["missing_cover"])
        self.assertEqual(set(partial.files), {self.audio, self.info, self.cover})
        self.assertIsNone(self.find(duration=30000))
        self.cover.unlink()
        self.assertTrue(self.find().record["missing_cover"])
        self.lrc.write_text("[01:00]bad timing", encoding="utf-8")
        self.assertIsNone(self.find())
        self.lrc.write_bytes(b"")
        self.assertIsNone(self.find())
        self.lrc.write_text("[00:05]ok", encoding="utf-8")
        self.cover.write_bytes(b"")
        self.assertIsNone(self.find())
        self.cover.unlink()
        self.info.write_text("{}", encoding="utf-8")
        self.assertIsNone(self.find())

    def test_fill_preserves_first_added_time_and_repeat_skips_normalization_and_write(self):
        with self.conn:
            self.conn.execute("UPDATE songs SET added_at='2023-01-01', has_lrc=0")
        self.lrc.unlink()
        self.write(True)
        row = self.conn.execute("SELECT added_at, has_lrc FROM songs").fetchone()
        self.assertEqual(tuple(row), ("2023-01-01", 1))
        before = self.conn.total_changes
        result = self.find()
        with patch.object(db, "normalize_storage_path", side_effect=AssertionError):
            db.upsert_song(self.conn, result.record, commit=False, verified_paths=True)
        self.assertEqual(self.conn.total_changes, before)
        self.assertFalse(self.conn.in_transaction)

        data = json.loads(self.info.read_text("utf-8"))
        data.update(styles=["自定义"], updated_at="2024-01-01")
        self.info.write_text(json.dumps(data), encoding="utf-8")
        db.upsert_song(self.conn, self.find().record, verified_paths=True)
        row = self.conn.execute("SELECT added_at, styles_text FROM songs").fetchone()
        self.assertEqual(tuple(row), ("2023-01-01", "自定义"))
