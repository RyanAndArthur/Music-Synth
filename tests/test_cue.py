"""两秒立体声静音，44.1 kHz。APE 用 mac -c2000，其余用 FFmpeg 生成。
silence.json 按扩展名存储 zlib + base64 数据，无需在用户机器上安装编码器。
"""
import base64
import copy
import io
import json
import os
import tempfile
import unittest
import wave
import zlib
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mutagen.flac import FLAC
from mutagen.id3 import ID3
from PIL import Image

import audio_tools as audio
import db
import organize_music as music
from app_config import DEFAULT_CONFIG, load_or_init_config
from audio_tags import AUDIO_EXTS, LEGACY_EXTS, read_embedded

SAMPLES = json.loads(Path(__file__).with_name("silence.json").read_text(encoding="ascii"))
ALBUM = '''REM DATE 2020
PERFORMER "合唱团"
TITLE "夜曲"
FILE "原始 专辑.wav" WAVE
  TRACK 01 AUDIO
    TITLE "开场"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "终曲"
    PERFORMER "小明"
    INDEX 00 00:00:65
    INDEX 01 00:01:01
'''
tools = unittest.skipUnless(audio.tools_ready() or os.getenv("CHECK_WINDOWS_EXE"), "需要 FFmpeg")


class CueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.src = self.root / "input"
        self.src.mkdir()
        self.out = self.root / "library"
        self.sheet = self.src / "专辑.CUE"
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["organize"]["request_delay_sec"] = 0
        self.cfg["naming"].update(artist_folder=True, per_song_folder=False)
        self.log = []
        img = io.BytesIO()
        Image.new("RGB", (24, 24), "gold").save(img, "PNG")
        self.cover = (img.getvalue(), "image/png")

    def sample(self, ext=".ape"):
        path = self.src / ("原始 专辑" + ext)
        path.write_bytes(zlib.decompress(base64.b64decode(SAMPLES[ext])))
        return path

    def batch(self, hit=None, **options):
        self.log.clear()
        with (patch.object(music, "query_song_multi_source", return_value=(hit, "query", True, "")) as q,
              patch.object(music, "download_cover_bytes", return_value=self.cover)):
            self.query = q
            return music.run_organize_batch(self.cfg, self.root, **options,
                                            on_log=lambda _, s: self.log.append(s))

    def test_upgrade_and_custom_extensions(self):
        path = self.root / "config.yaml"
        for exts, expected in [(LEGACY_EXTS, AUDIO_EXTS), ([".wav"], [".wav"])]:
            path.write_text(json.dumps({"organize": {"supported_extensions": exts}}))
            cfg, _ = load_or_init_config(path)
            self.assertEqual(cfg["organize"]["supported_extensions"], list(expected))
            self.assertTrue(cfg["organize"]["split_cue"])

    @tools
    def test_new_formats_tags_and_index(self):
        for ext in SAMPLES:
            with self.subTest(ext=ext):
                path = self.sample(ext)
                meta = music.SongMetadata("海", "小明", "故乡", "2026", styles=["古典"], plain_lyrics="晚风")
                self.assertTrue(music.write_audio_tags(path, meta, self.cover))
                self.assertEqual(music.read_audio_hints(path)[:2], ("海", "小明"))
                embedded = read_embedded(path)
                self.assertEqual(embedded.cover, self.cover[0])
                self.assertEqual(embedded.lyrics, "晚风")
                self.assertEqual((embedded.album, embedded.year), ("故乡", "2026"))
                self.assertAlmostEqual(embedded.duration_ms, 2000, delta=100)
                info = audio.probe(path)
                audio.verify_decode(path, info)
                self.assertEqual(info.needs_mp3(320), ext in (".ape", ".aiff", ".wv"))
        with closing(db.connect_db(self.root / "library.db")) as conn:
            self.assertEqual(db.rebuild_index_from_library(conn, self.src), len(SAMPLES))
            for row in conn.execute("SELECT * FROM songs").fetchall():
                self.assertEqual((row["title"], row["artist"], row["has_cover"]), ("海", "小明", 1))
                db.update_song_styles(conn, row["id"], ["民谣"])
                self.assertEqual(read_embedded(Path(row["audio_path"])).genre, "民谣")

    @tools
    def test_single_song_compression_and_passthrough(self):
        self.cfg["organize"]["compress_audio"] = True
        for ext in SAMPLES:
            with self.subTest(ext=ext):
                src = self.sample(ext)
                original = src.read_bytes()
                result = self.batch(music.SongMetadata(ext[1:], "甲"), selected_files=[src])
                self.assertEqual(result["ok"], 1, self.log)
                suffix = ext if ext in (".wma", ".aac") else ".mp3"
                path = self.out / "甲" / ("甲 - " + ext[1:] + suffix)
                self.assertTrue(path.exists())
                if suffix == ".mp3":
                    self.assertEqual(audio.probe(path).bitrate, 320000)
                else:
                    self.assertEqual(read_embedded(path).title, ext[1:])
                self.assertEqual(src.read_bytes(), original)

    @tools
    def test_ape_gbk_album_offline_and_repeat(self):
        src = self.sample()
        self.sheet.write_bytes(ALBUM.encode("gbk"))
        originals = {p: p.read_bytes() for p in (src, self.sheet)}
        result = self.batch()
        self.assertEqual((result["total"], result["ok"], result["cue_tracks"]), (2, 2, 2), self.log)
        self.assertCountEqual([(c.kwargs["tag_title"], c.kwargs["local_duration_ms"])
                               for c in self.query.call_args_list], [("开场", 1013), ("终曲", 987)])
        self.assertEqual([row["name"] for row in result["rows"]], ["合唱团 - 开场", "小明 - 终曲"])
        for i, (artist, title, samples) in enumerate([("合唱团", "开场", 44688), ("小明", "终曲", 43512)], 1):
            out = self.out / artist / f"{artist} - {title}.flac"
            tags = FLAC(out)
            self.assertEqual(tags.info.total_samples, samples)
            self.assertEqual(tags["album"], ["夜曲"])
            self.assertEqual(tags["tracknumber"], [str(i)])
            self.assertEqual(tags["artist"], [artist])
            self.assertEqual(tags["title"], [title])
            data = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
            self.assertEqual(data["track_number"], i)
            self.assertEqual(data["source"], "CUE")
        with patch.object(audio, "transcode", side_effect=AssertionError):
            self.assertEqual(self.batch(selected_files=[src, self.sheet])["skipped"], 2, self.log)
        self.assertEqual({p: p.read_bytes() for p in self.src.iterdir()}, originals)

    @tools
    def test_mp3_cue_with_online_lyrics_and_cover(self):
        src = self.sample(".wv")
        self.sheet.write_bytes(ALBUM.encode("utf-16"))
        originals = {p: p.read_bytes() for p in (src, self.sheet)}
        self.cfg["organize"].update(compress_audio=True, bitrate_kbps=192, save_cover_file=True)
        hit = music.SongMetadata("曲目", "歌手", synced_lyrics="[00:00.00]中文", cover_url="test")
        result = self.batch(hit, selected_files=[src])
        self.assertEqual((result["transcoded"], result["cue_tracks"]), (2, 2), self.log)
        path = self.out / "小明" / "小明 - 终曲.mp3"
        self.assertEqual(audio.probe(path).bitrate, 192000)
        self.assertEqual(str(ID3(path)["TRCK"]), "2")
        self.assertTrue(ID3(path).getall("APIC"))
        self.assertTrue(path.with_suffix(".png").exists())
        self.assertTrue(path.with_suffix(".lrc").exists())
        with patch.object(audio, "transcode", side_effect=AssertionError):
            repeat = self.batch(selected_files=[src])
        self.query.assert_not_called()
        self.assertEqual((repeat["skipped"], repeat["local_skips"]), (2, 2), self.log)
        self.assertEqual({p: p.read_bytes() for p in self.src.iterdir()}, originals)

    @tools
    def test_pcm_boundary_is_exact(self):
        # 边界两侧的振幅相反，核对解码后的每个样本，防止只检查时长漏掉偏移。
        src = self.src / "原始 专辑.wav"
        with wave.open(str(src), "wb") as f:
            f.setparams((1, 2, 44100, 0, "NONE", ""))
            f.writeframes(b"\x01\x01" * 44688 + b"\x02\x02" * 43512)
        self.sheet.write_text(ALBUM, encoding="utf-8-sig")
        self.assertEqual(self.batch(selected_files=[self.sheet])["cue_tracks"], 2, self.log)
        # 输出为 FLAC，STREAMINFO 中的 MD5 由编码器根据未压缩 PCM 计算。
        import hashlib
        for artist, title, data in [("合唱团", "开场", b"\x01\x01" * 44688), ("小明", "终曲", b"\x02\x02" * 43512)]:
            path = self.out / artist / f"{artist} - {title}.flac"
            self.assertEqual(FLAC(path).info.md5_signature, int(hashlib.md5(data).hexdigest(), 16))

    @tools
    def test_multiple_files_in_place(self):
        first = self.sample()
        second = self.sample(".aiff")
        text = ALBUM.replace("原始 专辑.wav", first.name).replace("  TRACK 02", f'FILE "{second.name}" WAVE\n  TRACK 02')
        self.sheet.write_text(text.replace("00:01:01", "00:00:00").replace("INDEX 00 00:00:65", ""), encoding="utf-8")
        self.cfg["organize"]["save_to_source_dir"] = True
        self.assertEqual(self.batch()["cue_tracks"], 2, self.log)
        self.assertEqual(len(list(self.src.rglob("*.flac"))), 2)
        self.assertEqual(self.batch()["skipped"], 2, self.log)
        self.assertTrue(first.exists() and second.exists())
        with closing(db.connect_db(self.root / "library.db")) as conn:
            self.assertEqual(db.rebuild_index_from_library(conn, self.src), 2)

    @tools
    def test_bad_sheets_never_move_album(self):
        src = self.sample()
        original = src.read_bytes()
        for line in ("00:00:00", "00:00:75", "00:02:00", "00:65:10", "garbage", ""):
            self.sheet.write_text(ALBUM.replace("00:01:01", line), encoding="utf-8")
            result = self.batch()
            self.assertEqual((result["cue_errors"], result["ok"]), (1, 0), self.log)
            self.assertEqual(src.read_bytes(), original)
            self.query.assert_not_called()
        self.sheet.write_text(ALBUM.replace("原始 专辑.wav", "../outside.ape"), encoding="utf-8")
        with patch("cue_sheet.probe", side_effect=AssertionError):
            self.assertEqual(self.batch(selected_files=[self.sheet])["cue_errors"], 1)
        self.assertEqual(src.read_bytes(), original)

    def test_wavpack_companion_stays_with_source(self):
        src = self.sample(".wv")
        correction = src.with_suffix(".wvc")
        correction.write_bytes(b"companion")
        self.assertEqual(self.batch(music.SongMetadata("月亮", "甲"))["ok"], 1, self.log)
        self.assertTrue(src.is_file() and correction.is_file())
        self.assertEqual((self.out / "甲" / "甲 - 月亮.wvc").read_bytes(), correction.read_bytes())
        self.assertFalse(audio.AudioInfo("wavpack", 60, 180000, 44100, 2, None, hybrid=True).needs_mp3(320))

    @tools
    def test_split_failure_preserves_existing_copy(self):
        src = self.sample()
        self.sheet.write_text(ALBUM, encoding="utf-8")
        path = self.out / "合唱团" / "合唱团 - 开场.flac"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"keep me")
        self.cfg["organize"]["conflict_policy"] = "overwrite"
        with patch.object(audio, "verify_decode", side_effect=audio.AudioError("bad track")):
            self.assertEqual(self.batch()["errors"], 2, self.log)
        self.assertEqual(path.read_bytes(), b"keep me")
        self.assertTrue(src.exists() and self.sheet.exists())
        self.assertFalse(list(self.out.rglob("*.json")))
