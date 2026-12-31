"""离线验证曲库页的检索范围、分页、排序与按需读取。"""

import gc
import os
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import db


class LibraryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.database = self.root / "library.db"
        with closing(db.connect_db(self.database)) as conn:
            for n in range(103):
                db.upsert_song(
                    conn,
                    {
                        "title": f"曲目{n:03}",
                        "artist": "乐队" if n else "个人",
                        "album": "专辑_01" if n else "专辑101",
                        "styles": ["民谣" if n else "流行"],
                        "release_year": str(2020 + n % 4),
                        "duration_ms": 201000 - n * 1000,
                        "has_lrc": n == 1,
                        "plain_lyrics": "sample" if n == 1 else "",
                        "audio_path": self.root / f"{n}.flac",
                        "lrc_path": self.root / f"{n}.lrc",
                    },
                    commit=False,
                )
            conn.commit()

    def test_compact_search_omits_lyrics_and_keeps_field_scope(self):
        with closing(db.connect_db(self.database)) as conn:
            rows = db.search_songs(conn, compact=True, lyrics="sample", album="_01", style="民谣")
            self.assertEqual([song["title"] for song in rows], ["曲目001"])
            self.assertNotIn("plain_lyrics", rows[0])
            self.assertFalse(db.search_songs(conn, album="_01", style="流行"))
            self.assertFalse(db.search_songs(conn, keyword="sample"))
            self.assertEqual(db.search_songs(conn, compact=True, keyword="sample", include_lyrics=True), rows)

    @unittest.skipUnless(sys.platform == "win32" or os.getenv("DISPLAY"), "需要桌面环境")
    def test_search_page(self):
        import gui_app

        with (
            patch("gui_app.get_app_dir", return_value=self.root),
            patch("app_config.get_app_dir", return_value=self.root),
        ):
            app = gui_app.MusicLibraryApp()
        self.addCleanup(gc.collect)
        self.addCleanup(app.destroy)

        def cancel_timers():
            for timer in app.tk.call("after", "info"):
                app.tk.call("after", "cancel", timer)

        self.addCleanup(cancel_timers)
        app.cfg["paths"]["database"] = str(self.database)

        def check_count(n):
            deadline = time.monotonic() + 5
            while app.lbl_search_count.cget("text") == "检索中…" and time.monotonic() < deadline:
                app.update()
                time.sleep(0.01)
            app.update()
            self.assertEqual(app.lbl_search_count.cget("text"), f"{n} 首")
            self.assertEqual(len(app.search_rows), n)

        app._show_page("search")
        check_count(103)
        self.assertEqual(len(app.tree.get_children()), 100)
        app._sort_tree("duration", False)
        app.update()
        self.assertEqual(app.selected_song["title"], "曲目102")
        app._next_page.invoke()
        app.update()
        self.assertEqual(len(app.tree.get_children()), 3)
        self.assertEqual(app.selected_song["title"], "曲目002")

        app.ent_s_kw.insert(0, "sample")
        app.cmb_s_scope.set("歌曲名")
        app._run_search()
        check_count(0)
        self.assertFalse(app.selected_song)
        app.cmb_s_scope.set("歌词")
        app._run_search()
        check_count(1)
        self.assertNotIn("plain_lyrics", app.selected_song)
        self.assertEqual(app._load_selected_lyrics(), "sample")
        (self.root / "1.lrc").write_text("sidecar", encoding="utf-8")
        self.assertEqual(app._load_selected_lyrics(), "sidecar")

        app.cmb_s_style.set("流行 (1)")
        app._run_search()
        check_count(0)
        old_request = app._search_request
        app._reset_search()
        check_count(103)
        app._finish_search(old_request, self.database, "", rows=[])
        self.assertEqual(len(app.search_rows), 103)
        self.assertEqual(app.cmb_s_scope.get(), "全部字段")
        self.assertEqual(app.cmb_s_style.get(), "全部风格")
