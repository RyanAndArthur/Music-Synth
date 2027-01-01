import copy
import io
import json
import sqlite3
import tempfile
import unittest
import wave
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import organize_music as music
from app_config import DEFAULT_CONFIG
from audio_tags import read_embedded
from recording_catalog import MAX_AGE


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = self.root / "input" / "Song - Artist.wav"
        self.src.parent.mkdir()
        with wave.open(str(self.src), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(bytes(16000 * 4))
        image = io.BytesIO()
        Image.new("RGB", (320, 320), "navy").save(image, "JPEG")
        self.art = image.getvalue()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["organize"].update(request_delay_sec=0, move_source=False)
        for source in self.cfg["organize"]["scrape_sources"]:
            source["enabled"] = source["kind"] == "kg"
        self.calls = 0
        self.score = 1
        self.enterContext(patch.object(music, "search_kugou", self.lookup))
        self.enterContext(patch.object(music, "download_cover_bytes", return_value=(self.art, "image/jpeg")))

    def lookup(self, q, a, b, session, **kwargs):
        self.calls += 1
        # 另一并发来源限流。独立来源仍须拿到完整、时长可信的精确匹配才能复用。
        session.limited_hosts.add("unavailable.example")
        session.failed_hosts.add("unavailable.example")
        return music.SongMetadata(
            "Song", "Artist", "Album", "2001", duration_ms=4100, cover_url="https://art.example/1",
            synced_lyrics="\ufeff[00:01.00]sample\r\n[00:02.00]text", plain_lyrics="sample\ntext",
            source="Kugou", source_id="abc123", match_score=self.score, language="英语",
            lyric_source="Kugou", styles=["Pop"],
        ), True

    def batch(self, target="library"):
        self.cfg["paths"]["library"] = target
        result = music.run_organize_batch(self.cfg, self.root)
        self.assertEqual((result["ok"] + result["skipped"], result["errors"]), (1, 0), result)
        self.output = next((self.root / target).rglob("*.wav"))
        return result["catalog_hits"]

    def database(self):
        return self.enterContext(closing(sqlite3.connect(self.root / "library.db")))

    def test_same_file_other_folder_reuses_complete_profile_and_respects_bom(self):
        self.assertEqual(self.batch(), 0)
        first = self.output
        with patch.object(music, "fingerprint", side_effect=AssertionError("已归档不应重复读盘")):
            self.assertEqual(self.batch(), 0)
        self.assertEqual(self.batch("new"), 1)
        self.assertEqual(self.calls, 1)
        self.assertEqual(first.with_suffix(".lrc").read_bytes(), self.output.with_suffix(".lrc").read_bytes())
        self.assertEqual(read_embedded(self.output).cover, self.art)
        db = self.database()
        ids, meta = db.execute("SELECT source_ids,metadata FROM recording_catalog").fetchone()
        self.assertEqual(json.loads(ids), {"kg": "abc123"})
        self.assertEqual(json.loads(meta)["source_duration_ms"], 4100)
        self.assertNotIn("sample", meta)

    def test_change_same_size_or_change_policy_never_hits(self):
        self.batch()
        with self.src.open("r+b") as f:
            f.seek(-1, 2)
            f.write(b"x")
        self.assertEqual(self.batch("second"), 0)
        self.cfg["organize"]["max_duration_diff_sec"] = 5
        self.assertEqual(self.batch("third"), 0)
        self.assertEqual(self.calls, 3)

    def test_invalid_art_lyrics_metadata_and_age_force_lookups(self):
        self.cfg["organize"]["save_cover_file"] = True
        self.batch()
        self.output.with_suffix(".jpg").write_bytes(b"broken")
        self.assertEqual(self.batch("second"), 0)
        self.output.with_suffix(".lrc").write_text("[00:01.00]other", encoding="utf-8")
        self.assertEqual(self.batch("third"), 0)
        db = self.database()
        with db:
            db.execute("UPDATE recording_catalog SET verified_at=verified_at-?", (MAX_AGE + 1,))
        self.assertEqual(self.batch("fourth"), 0)
        with db:
            db.execute("UPDATE recording_catalog SET metadata='{}'")
        self.assertEqual(self.batch("fifth"), 0)
        self.assertEqual(self.calls, 5)

    def test_uncertain_fallback_is_never_cached_on_throttle(self):
        self.score = .86
        self.batch()
        self.assertEqual(self.batch("second"), 0)
        self.assertEqual(self.calls, 2)

    def test_artist_upgrade_tracks_library_paths(self):
        self.batch()
        db = self.database()
        dest = str(self.output.parent / "new.wav")
        with db:
            db.execute("UPDATE songs SET audio_path=?", (dest,))
        row = db.execute("SELECT audio_path FROM recording_catalog").fetchone()
        self.assertEqual(row, (dest,))
