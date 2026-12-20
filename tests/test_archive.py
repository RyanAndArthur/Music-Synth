"""离线集成测试。用合成音频测试实际的编码器，只模拟音乐平台。"""
import copy
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave
from contextlib import closing

from mutagen.id3 import ID3
from PIL import Image

import audio_tools as audio
import build
import organize_music as music
from app_config import DEFAULT_CONFIG, load_or_init_config
from db import connect_db, rebuild_index_from_library


def make_wave(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setparams((2, 2, 44100, 0, "NONE", ""))
        out.writeframes(b"\x00\x08\x00\x08\x00\xf8\x00\xf8" * 22050)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "input" / "原始 音乐.wav"
        make_wave(self.src)
        self.library = self.root / "library"
        self.meta = music.SongMetadata(title="晴天", artist="甲/乙", synced_lyrics="[00:00.00]晴天",
                                       cover_url="https://example.org/cover", duration_ms=1000)
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["organize"].update(request_delay_sec=0, save_cover_file=True)
        self.cfg["naming"]["artist_folder"] = True
        self.cover = io.BytesIO()
        Image.new("RGB", (8, 8), "gold").save(self.cover, "JPEG")
        self.messages = []

    def batch(self, **kwargs):
        with (
            patch.object(music, "query_song_multi_source", return_value=(self.meta, "晴天", False, "")),
            patch.object(music, "download_cover_bytes", return_value=(self.cover.getvalue(), "image/jpeg")),
        ):
            return music.run_organize_batch(self.cfg, self.root, **kwargs,
                                            on_log=lambda level, text: self.messages.append(text))

    def test_legacy_settings_and_paths(self):
        old = self.root / "old.yaml"
        old.write_text("naming:\n  per_song_folder: false\n", encoding="utf-8")
        cfg, _ = load_or_init_config(old)
        self.assertFalse(cfg["naming"]["artist_folder"])
        self.assertFalse(cfg["organize"]["compress_audio"])
        self.assertEqual(cfg["organize"]["bitrate_kbps"], 320)
        for by_artist in (False, True):
            for per_song in (False, True):
                dest = music.archive_path(self.library, self.meta, "歌名", ".wav", by_artist, per_song)
                expected = self.library / ("甲" if by_artist else "") / ("歌名" if per_song else "") / "歌名.wav"
                self.assertEqual(dest, expected)

    def test_artist_names(self):
        for raw, folder in [("甲、乙", "甲"), ("甲 feat. 乙", "甲"), ("甲&乙", "甲"), ("", "未知歌手"),
                            ("..", "未知歌手"), ("CON", "_CON"), ("A:*B", "A B")]:
            self.meta.artist = raw
            self.assertEqual(music.artist_directory(self.meta), folder)
        self.meta.primary_artist = "AC/DC"
        self.assertEqual(music.artist_directory(self.meta), "AC、DC")

    def test_artist_only_and_in_place(self):
        self.cfg["organize"]["move_source"] = False
        self.cfg["naming"]["per_song_folder"] = False
        with patch.object(music, "probe", side_effect=AssertionError):
            self.assertEqual(self.batch()["ok"], 1)
            self.assertTrue((self.library / "甲" / "甲、乙 - 晴天.wav").is_file())
            self.cfg["organize"]["save_to_source_dir"] = True
            self.assertEqual(self.batch()["ok"], 1)
            self.assertTrue((self.src.parent / "甲、乙 - 晴天.json").is_file())
        self.cfg["organize"]["compress_audio"] = True
        with self.assertRaises(ValueError):
            self.batch()

    def test_unmatched_and_overlapping_input(self):
        self.cfg["organize"]["compress_audio"] = True
        self.meta = None
        self.assertEqual(self.batch()["missed"], 1)
        self.assertTrue(self.src.exists())
        self.cfg["paths"]["library"] = "input"
        with self.assertRaises(ValueError):
            self.batch()

    def test_codec_decisions(self):
        for codec, bitrate, should_encode in [
            ("flac", 80000, True), ("alac", 256000, True), ("pcm_s16le", 128000, True),
            ("mp3", 320000, True), ("mp3", 256000, False), ("aac", 192000, False),
            ("opus", 120000, False), ("vorbis", 300000, True), ("aac", 256011, False),
        ]:
            info = audio.AudioInfo(codec, 1, bitrate, 44100, 2, None)
            self.assertEqual(info.needs_mp3(256), should_encode)

    def test_failed_validation_keeps_prior_copy_and_original(self):
        self.cfg["organize"].update(compress_audio=True, conflict_policy="overwrite")
        previous = self.library / "甲" / "甲、乙 - 晴天" / "甲、乙 - 晴天.mp3"
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b"previous")
        original = self.src.read_bytes()
        with (
            patch.object(music, "probe", return_value=audio.AudioInfo("flac", 1, 0, 44100, 2, None)),
            patch.object(audio, "transcode", side_effect=lambda _, path, *_args: path.write_bytes(b"new")),
            patch.object(audio, "verify_mp3", side_effect=audio.AudioError("bad duration")),
        ):
            outcome = self.batch()
        self.assertEqual(outcome["compression_errors"], 1, self.messages)
        self.assertEqual(previous.read_bytes(), b"previous")
        self.assertEqual(self.src.read_bytes(), original)
        self.assertEqual(list(previous.parent.iterdir()), [previous])
        with closing(sqlite3.connect(self.root / "library.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM songs").fetchone()[0], 0)

    @unittest.skipUnless(audio.tools_ready() or os.getenv("CHECK_WINDOWS_EXE"), "需要 FFmpeg")
    def test_real_encoding_and_index(self):
        self.cfg["organize"].update(compress_audio=True, conflict_policy="overwrite")
        original = self.src.read_bytes()
        dest = self.library / "甲" / "甲、乙 - 晴天" / "甲、乙 - 晴天.mp3"
        for rate in (128, 192, 256, 320):
            self.cfg["organize"]["bitrate_kbps"] = rate
            outcome = self.batch()
            self.assertEqual(outcome["ok"], 1, self.messages)
            self.assertEqual(outcome["transcoded"], 1)
            self.assertEqual(outcome["artist_folders"], 1)
            self.assertEqual(outcome["original_bytes"], len(original))
            self.assertEqual(outcome["archive_bytes"], dest.stat().st_size)
            self.assertEqual(audio.probe(dest).bitrate, 1000 * rate)
            self.assertEqual(self.src.read_bytes(), original)
        self.assertEqual(ID3(dest)["TPE1"].text, ["甲/乙"])
        self.assertTrue(ID3(dest).getall("APIC"))
        self.assertTrue(ID3(dest).getall("USLT"))
        self.assertTrue(dest.with_suffix(".lrc").is_file())
        self.assertTrue(dest.with_suffix(".jpg").is_file())
        info = json.loads(dest.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(info["audio_file"], dest.name)
        self.assertEqual(info["artist"], "甲/乙")
        self.cfg["organize"]["conflict_policy"] = "skip"
        with patch.object(audio, "transcode", side_effect=AssertionError):
            self.assertEqual(self.batch()["skipped"], 1)
        self.cfg["organize"]["conflict_policy"] = "rename"
        self.assertEqual(self.batch()["ok"], 1)
        alt = dest.parent.parent / "甲、乙 - 晴天 (2)" / "甲、乙 - 晴天 (2).mp3"
        self.assertTrue(alt.exists())
        db = connect_db(self.root / "library.db")
        try:
            self.assertEqual(rebuild_index_from_library(db, self.library), 2)
            paths = {Path(row[0]) for row in db.execute("SELECT audio_path FROM songs")}
            # Windows 临时目录可使用 8.3 短名，数据库保存完整路径。
            self.assertEqual(paths, {dest.resolve(strict=True), alt.resolve(strict=True)})
        finally:
            db.close()

    @unittest.skipUnless(audio.tools_ready() or os.getenv("CHECK_WINDOWS_EXE"), "需要 FFmpeg")
    def test_selected_files_no_upscaling_or_second_encode(self):
        self.cfg["organize"].update(compress_audio=True, write_audio_tags=False)
        self.cfg["naming"].update(per_song_folder=False)
        low = self.src.with_suffix(".mp3")
        audio.transcode(self.src, low, audio.probe(self.src), 128)
        for rate in (128, 320):
            self.cfg["organize"].update(bitrate_kbps=rate, conflict_policy="overwrite")
            with patch.object(audio, "transcode", side_effect=AssertionError):
                outcome = self.batch(selected_files=[low])
            self.assertEqual(outcome["copied"], 1, self.messages)
            self.assertEqual((self.library / "甲" / "甲、乙 - 晴天.mp3").read_bytes(), low.read_bytes())

    @unittest.skipUnless(audio.tools_ready() or os.getenv("CHECK_WINDOWS_EXE"), "需要 FFmpeg")
    def test_broken_file_does_not_interrupt_batch(self):
        self.cfg["organize"].update(compress_audio=True)
        damaged = self.src.with_name("bad.flac")
        damaged.write_bytes(b"not audio")
        outcome = self.batch(selected_files=[damaged, self.src])
        self.assertEqual(outcome["compression_errors"], 1, self.messages)
        self.assertEqual(outcome["transcoded"], 1, self.messages)
        self.assertEqual(damaged.read_bytes(), b"not audio")
        self.assertEqual(len(list(self.library.rglob("*.mp3"))), 1)
        self.assertEqual(len(list(self.library.rglob("*.json"))), 1)

    @unittest.skipUnless(os.getenv("CHECK_WINDOWS_EXE"), "需要 Windows EXE")
    def test_bundled_tools_without_path(self):
        from PyInstaller.archive.readers import CArchiveReader

        name, version = build.read_version()
        archive = CArchiveReader(str(build.ROOT / "dist" / f"{name}_v{version}.exe"))
        folder = self.root / "audio"
        folder.mkdir()
        for exe in ("ffmpeg.exe", "ffprobe.exe"):
            entry = next(n for n in archive.toc if Path(n) == Path("audio") / exe)
            (folder / exe).write_bytes(archive.extract(entry))
        with (
            patch.object(audio, "__file__", str(self.root / "audio_tools.py")),
            patch.object(sys, "frozen", True, create=True),
            patch.dict(os.environ, PATH=""),
        ):
            self.assertTrue(audio.tools_ready())
            self.cfg["organize"]["compress_audio"] = True
            self.assertEqual(self.batch()["transcoded"], 1, self.messages)
