"""已提交前缀、待处理重试及桌面恢复流程。"""
import copy
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import organize_music as music
from app_config import DEFAULT_CONFIG
from audio_tools import AudioInfo
from batch_journal import BatchJournal, BatchState, Target
from cue_sheet import CueTrack


class JournalTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["organize"].update(request_delay_sec=0, write_audio_tags=False)
        self.input = self.root / "input"
        self.input.mkdir()
        self.paths = [self.input / f"{name}.mp3" for name in "abcd"]
        for path in self.paths:
            path.write_bytes(path.name.encode())

    def journal(self):
        return BatchJournal(self.root, self.cfg, self.fail)

    def test_interrupted_restart_uses_persisted_prefix_and_separates_paths(self):
        run = self.journal()
        with patch("batch_journal.time.monotonic", return_value=123):
            run.start(self.paths)
            run.checkpoint(1)
            self.assertEqual(len(self.journal().read().pending), 4)
        with patch("batch_journal.time.monotonic", return_value=129):
            run.checkpoint(2)
        restarted = self.journal().read()
        self.assertEqual([t.path for t in restarted.pending], [str(p) for p in self.paths[2:]])
        self.cfg["paths"]["database"] = "other.db"
        self.assertEqual(self.journal().read(), BatchState())
        self.cfg["paths"]["database"] = "library.db"
        self.assertEqual(self.journal().read(), restarted)
        self.paths[2].write_bytes(b"replacement")
        selected, carry = restarted.select(self.cfg, "resume")
        self.assertEqual(selected, [Target.capture(self.paths[3])])
        self.assertEqual(carry.failures[0][0]["status"], "待核对")

    def test_stop_resume_and_retry_preserve_other_failures_and_moved_paths(self):
        stop = threading.Event()
        run = self.journal()

        def progress(cur, total, name):
            run.position = cur
            if cur == 3:
                stop.set()

        with (patch.object(music, "read_audio_hints", return_value=("", "", 1000)),
              patch.object(music, "query_song_multi_source", return_value=(None, "", False, ""))):
            res = music.run_organize_batch(self.cfg, self.root, stop_event=stop, on_plan=run.start,
                                           on_issue=run.issue, on_progress=progress, on_checkpoint=run.checkpoint)
        self.assertTrue(res["stopped"])
        saved = run.finish()
        self.assertEqual(saved, self.journal().read())
        self.assertEqual(saved.pending, [Target.capture(self.paths[3])])
        self.assertEqual(len(saved.failures), 3)
        retry = self.journal()
        retry.requested, retry.state = saved.select(self.cfg, "retry", 1)
        moved = self.root / "unmatched" / "b.mp3"
        self.assertEqual(retry.requested, [Target.capture(moved)])
        retry.start([moved])
        retry.checkpoint(1)
        left = retry.finish()
        self.assertEqual(left, self.journal().read())
        self.assertEqual(left.pending, saved.pending)
        self.assertEqual([i["orig"] for i, _ in left.failures], ["a.mp3", "c.mp3"])
        (self.root / "unmatched" / "c.mp3").unlink()
        available, carry = left.select(self.cfg, "retry_all")
        self.assertEqual(available, [Target.capture(self.root / "unmatched" / "a.mp3")])
        self.assertEqual(carry.failures, left.failures[1:])

    def test_cue_resume_limits_tracks_and_validates_the_disc(self):
        sheet = self.input / "disc.cue"
        sheet.write_text("test", encoding="utf-8")
        source = self.paths[0]
        info = AudioInfo("pcm_s16le", 2.0, 0, 44100, 2, None)
        tracks = [CueTrack(sheet, source, number, "track", "", "", "", info, 0, None) for number in (1, 2)]
        run = self.journal()
        run.start(tracks)
        run.checkpoint(1)
        saved = run.finish()
        selected, _ = saved.select(self.cfg, "resume")
        self.assertEqual(selected, [Target.capture(tracks[1])])
        plan = []
        stop = threading.Event()
        stop.set()
        with patch.object(music, "expand_cues", return_value=(tracks, {source})):
            music.run_organize_batch(self.cfg, self.root, selected_files=[sheet],
                                     resume_tracks={(sheet, 2)}, on_plan=plan.extend, stop_event=stop)
        self.assertEqual(plan, tracks[1:])
        source.write_bytes(b"new disc")
        self.assertFalse(saved.select(self.cfg, "resume")[0])

    def test_completion_clears_paths_but_keeps_late_upgrade_issues(self):
        run = self.journal()
        run.start(self.paths)
        run.checkpoint(4)
        issue = {"orig": "artist", "path": str(self.paths[0]), "status": "升级失败", "reason": "locked"}
        run.issue(issue)
        self.assertEqual(run.finish(), self.journal().read())
        saved = self.journal().read()
        self.assertFalse(saved.pending)
        self.assertFalse(saved.select(self.cfg, "retry_all")[0])
        new = self.journal()
        new.start(self.paths)
        new.checkpoint(4)
        self.assertEqual(new.finish(), BatchState())
        self.assertEqual(self.journal().read(), BatchState())

    def test_unwritable_journal_keeps_in_memory_resume(self):
        warnings = []
        run = BatchJournal(self.root, self.cfg, warnings.append)
        run.path.mkdir()
        run.start(self.paths)
        run.checkpoint(2)
        self.assertEqual(len(run.finish().pending), 2)
        self.assertEqual(len(warnings), 1)

    @unittest.skipUnless(sys.platform == "win32" or os.getenv("DISPLAY"), "需要桌面环境")
    def test_desktop_restart_retry_and_bounded_log(self):
        import gui_app
        from app_config import save_config

        self.cfg["organize"].update(conflict_policy="overwrite")
        save_config(self.cfg, self.root / "config.yaml")
        run = self.journal()
        run.start(self.paths)
        run.issue({"orig": "a.mp3", "path": str(self.paths[0]), "status": "网络异常", "reason": "timeout"})
        run.checkpoint(3)
        run.finish()

        with (patch("gui_app.get_app_dir", return_value=self.root),
              patch("app_config.get_app_dir", return_value=self.root),
              patch.object(music, "read_audio_hints", return_value=("", "", 1000)),
              patch.object(music, "query_song_multi_source", return_value=(music.SongMetadata("title", "band"), "title", False, "")),
              patch.object(gui_app, "run_organize_batch", wraps=music.run_organize_batch) as batch):
            app = gui_app.MusicLibraryApp()
            try:
                app.update()
                self.assertTrue(app.btn_resume.winfo_ismapped())
                self.assertEqual(len(app.batch_issues), 1)
                app._append_logs([("info", str(i)) for i in range(gui_app.LOG_LINES + 10)])
                lines = app.log_box.get("1.0", "end-1c").splitlines()
                self.assertEqual(len(lines), gui_app.LOG_LINES)
                self.assertEqual(lines[0], "10")
                for button, expected in ((app.retry_buttons[0], self.paths[0]), (app.btn_resume, self.paths[3])):
                    button.invoke()
                    app.worker_thread.join(10)
                    self.assertFalse(app.worker_thread.is_alive())
                    with patch.object(app, "after"):
                        while not app.ui_queue.empty():
                            app._poll_ui_queue()
                    options = batch.call_args.kwargs
                    self.assertEqual(options["selected_files"], [expected])
                    self.assertEqual(options["cfg"]["organize"]["conflict_policy"], "skip")
                    self.assertEqual(app.cfg["organize"]["conflict_policy"], "overwrite")
                    self.assertTrue(expected.exists())
                self.assertEqual(app._saved_batch, BatchState())
                self.assertEqual(self.journal().read(), BatchState())
            finally:
                app._search_request.set()
                for timer in app.tk.call("after", "info"):
                    app.tk.call("after", "cancel", timer)
                app.destroy()
