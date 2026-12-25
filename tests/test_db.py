import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import db


class SongIndexTests(unittest.TestCase):
    def test_unchanged_record_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            record = {"audio_path": root / "sample.mp3", "title": "Sample", "added_at": "2026-01-02"}
            with closing(db.connect_db(root / "library.db")) as conn:
                db.upsert_song(conn, record)
                before = conn.total_changes
                db.upsert_song(conn, record, commit=False)
                self.assertEqual(conn.total_changes, before)
                self.assertFalse(conn.in_transaction)

    def test_legacy_migration_then_read_while_writer_active(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "library.db"
            with closing(sqlite3.connect(path)) as legacy, legacy:
                legacy.execute(
                    "CREATE TABLE songs (unified_name TEXT NOT NULL UNIQUE, audio_path TEXT NOT NULL)"
                )
                legacy.execute("INSERT INTO songs VALUES (?, ?)", ("旧歌", str(path.with_suffix(".mp3"))))

            with closing(db.connect_db(path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                with closing(db.connect_db(path)) as reader:
                    self.assertFalse(reader.in_transaction)
                    self.assertEqual(db.search_songs(reader)[0]["unified_name"], "旧歌")

    def test_existing_library_gets_indexed_case_insensitive_lookup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "library.db"
            with closing(db.connect_db(path)) as conn:
                # 模拟升级前已入库的同名多格式曲目。
                conn.execute("DROP INDEX idx_songs_audio_lower")
                for ext in (".mp3", ".flac"):
                    db.upsert_song(conn, {"audio_path": root / ("曲目A" + ext), "title": "原名"})
                first_id = conn.execute("SELECT MIN(id) FROM songs").fetchone()[0]

            with closing(db.connect_db(path)) as conn:
                audio = root / "曲目a.MP3"
                statements = []
                conn.set_trace_callback(statements.append)
                db.upsert_song(conn, {"audio_path": audio, "title": "新名"})
                conn.set_trace_callback(None)
                lookup = next(sql for sql in statements if sql.strip().upper().startswith("SELECT"))
                plan = conn.execute("EXPLAIN QUERY PLAN " + lookup).fetchone()
                self.assertIn("SEARCH", plan["detail"])
                self.assertIn("idx_songs_audio_lower", plan["detail"])

                rows = conn.execute("SELECT * FROM songs ORDER BY id").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["id"], first_id)
                self.assertEqual(rows[0]["audio_path"], str(audio.resolve()))
                self.assertEqual(rows[0]["title"], "新名")
                self.assertEqual(rows[1]["title"], "原名")
