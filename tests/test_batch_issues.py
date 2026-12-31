"""核实批量整理中的实时收录数和待处理清单。"""
import copy
import io
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import organize_music as music
from app_config import DEFAULT_CONFIG
from audio_tools import AudioInfo


class BatchIssueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.src = self.root / "input"
        self.src.mkdir()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["organize"].update(request_delay_sec=0, write_audio_tags=False)
        self.cfg["naming"].update(pattern="{title}", per_song_folder=False)

    def batch(self, query=None, **kwargs):
        with (patch.object(music, "read_audio_hints", return_value=("", "", 1000)),
              patch.object(music, "query_song_multi_source", side_effect=query,
                           return_value=(music.SongMetadata("new", "band"), "new", False, ""))):
            return music.run_organize_batch(self.cfg, self.root, **kwargs)

    def test_only_unfinished_items_are_reported_with_actual_paths(self):
        for name in "abcdefg":
            (self.src / f"{name}.mp3").write_bytes(name.encode())
        unmatched = self.root / "unmatched"
        unmatched.mkdir()
        (unmatched / "d.mp3").write_bytes(b"previous")

        def query(name, session, **kwargs):
            if name in "ab":
                return music.SongMetadata("same", "band"), name, False, ""
            if name == "f":
                raise PermissionError("locked")
            if name == "g":
                raise RuntimeError("bad response")
            return None, name, name == "c", "时长相差 20 秒" if name == "e" else ""

        live = []
        result = self.batch(query, on_issue=live.append)
        self.assertEqual((result["ok"], result["skipped"], result["missed"], result["errors"]), (1, 1, 2, 3))
        self.assertEqual(result["issues"], live)
        self.assertEqual([row["status"] for row in live],
                         ["网络异常", "未命中", "时长不匹配拦截", "文件被占用", "异常失败"])
        self.assertEqual([row["orig"] for row in live], [f"{n}.mp3" for n in "cdefg"])
        self.assertEqual([Path(row["path"]) for row in live],
                         [self.src / "c.mp3", unmatched / "d (2).mp3", unmatched / "e.mp3",
                          self.src / "f.mp3", self.src / "g.mp3"])
        self.assertTrue(all(Path(row["path"]).is_file() and row["reason"] for row in live))
        self.assertEqual(live[2]["reason"], "时长相差 20 秒")
        self.assertIn("locked", live[3]["reason"])
        self.assertEqual(live[4]["reason"], "bad response")
        self.assertEqual(len(result["rows"]), 7)

    def test_failed_after_move_points_to_new_location(self):
        (self.src / "old.mp3").write_bytes(b"source")
        with patch.object(music, "_write_sidecars_and_upsert", side_effect=PermissionError("locked")):
            result = self.batch()
        issue, = result["issues"]
        self.assertEqual(issue["orig"], "old.mp3")
        self.assertEqual(Path(issue["path"]), self.root / "library" / "new.mp3")
        self.assertEqual(Path(issue["path"]).read_bytes(), b"source")

    def test_compression_failure_keeps_original_path_and_reason(self):
        audio = self.src / "broken.flac"
        audio.write_bytes(b"broken")
        self.cfg["organize"]["compress_audio"] = True
        with patch.object(music, "probe", side_effect=music.AudioError("invalid FLAC")):
            result = self.batch()
        self.assertEqual(result["compression_errors"], 1)
        issue, = result["issues"]
        self.assertEqual(issue["status"], "归档失败")
        self.assertEqual(Path(issue["path"]), audio)
        self.assertEqual(issue["reason"], "invalid FLAC")

    def test_empty_batch_and_invalid_cue(self):
        self.assertEqual(self.batch()["issues"], [])
        sheet = self.src / "bad.cue"
        sheet.write_text("REM EMPTY", encoding="utf-8")
        live = []
        result = self.batch(on_issue=live.append)
        self.assertEqual((result["total"], result["errors"]), (0, 1))
        self.assertEqual(live, result["issues"])
        issue, = live
        self.assertEqual(issue["status"], "曲目表异常")
        self.assertEqual(Path(issue["path"]), sheet)
        self.assertIn("TRACK", issue["reason"])

    def test_failed_split_identifies_sheet_and_track(self):
        (self.src / "album.wav").write_bytes(b"source")
        sheet = self.src / "album.cue"
        sheet.write_text('FILE "album.wav" WAVE\nTRACK 01 AUDIO\nTITLE "Opening"\nINDEX 01 00:00:00',
                         encoding="utf-8")
        info = AudioInfo("pcm_s16le", 1.0, 0, 44100, 2, None)
        with (patch("cue_sheet.probe", return_value=info),
              patch.object(music.ArchiveCopy, "stage", side_effect=music.AudioError("decode failed"))):
            result = self.batch()
        issue, = result["issues"]
        self.assertEqual(issue["status"], "分轨失败")
        self.assertIn("01 Opening", issue["orig"])
        self.assertEqual(Path(issue["path"]), sheet)
        self.assertEqual(issue["reason"], "decode failed")

    def test_stopping_keeps_reported_items_only(self):
        stop = threading.Event()
        files = [self.src / f"{name}.mp3" for name in "abc"]
        for file in files:
            file.write_bytes(b"source")
        result = self.batch(lambda *a, **kw: (None, "", False, ""), selected_files=files,
                            on_issue=lambda issue: stop.set(), stop_event=stop)
        self.assertTrue(result["stopped"])
        self.assertEqual([Path(row["path"]) for row in result["issues"]], files[:1])
        self.assertTrue(all(file.exists() for file in files))

    def library_count(self):
        with closing(sqlite3.connect(self.root / "library.db")) as reader:
            return reader.execute("SELECT COUNT(*) FROM songs").fetchone()[0]

    def test_live_counts_match_committed_rows_in_existing_library(self):
        self.cfg["organize"].update(scrape_workers=1, move_source=False)
        (self.src / "a.mp3").write_bytes(b"a")

        def query(name, session, **kwargs):
            return music.SongMetadata(name, "band"), name, False, ""

        self.assertEqual(self.batch(query)["ok"], 1)
        for name in "bc":
            (self.src / f"{name}.mp3").write_bytes(name.encode())
        counts = []
        progress = []

        def report(count):
            self.assertEqual(count, self.library_count())
            counts.append((count, progress[-1] if progress else 0))

        result = self.batch(query, on_library_count=report,
                            on_progress=lambda cur, total, name: progress.append(cur))
        self.assertEqual((result["ok"], result["skipped"]), (2, 1))
        self.assertTrue(any(n == 2 and cur < result["total"] for n, cur in counts))
        self.assertEqual(counts[-1][0], 3)

        counts.clear()
        self.cfg["organize"]["conflict_policy"] = "overwrite"
        self.assertEqual(self.batch(query, on_library_count=report)["ok"], 3)
        self.assertEqual(self.library_count(), 3)
        self.assertTrue(all(n == 3 for n, _ in counts))

    def test_stop_commits_and_reports_last_completed_song(self):
        for name in "abc":
            (self.src / f"{name}.mp3").write_bytes(name.encode())
        counts = []
        stop = threading.Event()

        def progress(cur, total, name):
            if cur == 1:
                stop.set()

        result = self.batch(stop_event=stop, on_progress=progress, on_library_count=counts.append)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["ok"], 1)
        self.assertEqual(self.library_count(), 1)
        self.assertEqual(counts[-1], 1)

    def test_cli_issues_show_literal_brackets_and_keep_exit_code(self):
        audio = self.src / "[red]demo.mp3"
        audio.write_bytes(b"source")
        stream = io.StringIO()
        with (patch("sys.argv", ["organize_music.py"]),
              patch("app_config.get_app_dir", return_value=self.root),
              patch.object(music, "console", music.Console(file=stream, width=240)),
              patch.object(music, "query_song_multi_source", side_effect=ValueError("[bold]error"))):
            self.assertEqual(music.main(), 2)
        summary, issues = stream.getvalue().split("待处理清单")
        self.assertIn("曲库入库整理汇总", summary)
        self.assertIn("异常失败", issues)
        self.assertIn("[bold]error", issues)
        self.assertIn(str(audio), issues)
