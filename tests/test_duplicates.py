"""重复整理只用临时文件，不访问音源。"""
import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import organize_music as music
from app_config import DEFAULT_CONFIG
from scrape_pool import ScrapeSession


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "library.db"
        self.src = self.root / "input" / "Song - Band.mp3"
        self.src.parent.mkdir()
        self.src.write_bytes(b"original")
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["naming"]["artist_folder"] = True
        self.org = self.cfg["organize"]
        self.org.update(move_source=False, write_audio_tags=False, save_cover_file=True, request_delay_sec=0)
        self.dest = self.root / "library" / "Band" / "Band - Song" / "Band - Song.mp3"
        self.hit = music.SongMetadata("Song", "Band", duration_ms=120000, styles=["Pop"],
                                      synced_lyrics="[01:59]sample", cover_url="test")

    def batch(self, hints=("", "", 120000)):
        with (patch.object(music, "read_audio_hints", return_value=hints),
              patch.object(music, "query_song_multi_source", return_value=(self.hit, "query", False, "")) as query,
              patch.object(music, "download_cover_bytes", return_value=(b"cover", "image/jpeg")) as cover):
            self.query, self.cover = query, cover
            result = music.run_organize_batch(self.cfg, self.root)
        self.assertEqual(result["errors"], 0, result)
        return result

    def test_local_repeat_without_database_restores_index_and_preserves_custom_styles(self):
        self.assertEqual(self.batch()["ok"], 1)
        info = self.dest.with_suffix(".json")
        data = json.loads(info.read_text(encoding="utf-8"))
        data["styles"] = ["自定义"]
        # 升级前的配套文件也能通过文件名、歌手、标题及时长核实。
        for field in ("original_size", "original_mtime_ns"):
            data.pop(field, None)
        info.write_text(json.dumps(data), encoding="utf-8")
        files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.dest.parent.iterdir()}
        self.db.unlink()
        self.org["request_delay_sec"] = 30
        with patch.object(ScrapeSession, "begin_lookup", side_effect=AssertionError):
            self.assertEqual(self.batch()["local_skips"], 1)
        self.query.assert_not_called()
        self.cover.assert_not_called()
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}, files)
        self.assertEqual(self.src.read_bytes(), b"original")
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute("SELECT styles_text, has_lrc, has_cover FROM songs").fetchone()
            self.assertEqual(row, ("自定义", 1, 1))

    def test_repeated_renamed_input_uses_index_but_rechecks_identity(self):
        self.src = self.src.rename(self.src.with_name("recording-001.mp3"))
        self.assertEqual(self.batch()["ok"], 1)
        self.assertEqual(self.batch()["local_skips"], 1)
        self.query.assert_not_called()
        self.src.write_bytes(b"different recording")
        self.assertEqual(self.batch()["local_skips"], 0)
        self.query.assert_called_once()

    def test_missing_sidecars_still_get_filled(self):
        self.batch()
        for ext in (".lrc", ".json", ".jpg"):
            with self.subTest(ext=ext):
                path = self.dest.with_suffix(ext)
                path.unlink()
                result = self.batch()
                self.assertEqual((result["local_skips"], result["skipped"]), (0, 1))
                self.query.assert_called_once()
                self.assertTrue(path.is_file())

    def test_bad_data_and_duration_mismatch_use_normal_lookup(self):
        self.batch()
        info = self.dest.with_suffix(".json")
        data = json.loads(info.read_text(encoding="utf-8"))
        for changes in ({"duration_ms": 170000}, {"artist": "Other"}, {"styles": [1]}, {"audio_file": "other.mp3"}):
            with self.subTest(changes=changes):
                info.write_text(json.dumps(dict(data, **changes)), encoding="utf-8")
                self.assertEqual(self.batch()["local_skips"], 0)
                self.query.assert_called_once()
        info.write_text(json.dumps(data), encoding="utf-8")
        self.dest.with_suffix(".lrc").write_text("[03:00]Out of range", encoding="utf-8")
        self.assertEqual(self.batch()["local_skips"], 0)
        self.query.assert_called_once()

    def test_different_version_format_layout_and_policies_are_not_fast_skipped(self):
        self.batch()
        live = self.src.rename(self.src.with_name("Band - Song (Live).mp3"))
        self.assertEqual(self.batch(("Song", "Band", 120000))["local_skips"], 0)
        self.query.assert_called_once()
        other = live.rename(self.src.with_suffix(".flac"))
        self.assertEqual(self.batch()["ok"], 1)
        self.assertTrue(self.dest.with_suffix(".flac").is_file())
        other.rename(self.src)
        for policy in ("overwrite", "rename"):
            self.org["conflict_policy"] = policy
            self.assertEqual(self.batch()["ok"], 1)
            self.query.assert_called_once()
        self.org["conflict_policy"] = "skip"
        self.cfg["naming"]["pattern"] = "{title}"
        self.assertEqual(self.batch()["ok"], 1)
        self.query.assert_called_once()
