"""离线验证多首并行检索、按序归档与停止行为。"""
import copy
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

import organize_music as music
from app_config import DEFAULT_CONFIG
from scrape_pool import ScrapePool


class ScrapeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "input"
        self.src.mkdir()
        self.out = self.root / "library"
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["naming"].update(per_song_folder=False, pattern="{title}")
        self.org = self.cfg["organize"]
        self.org.update(request_delay_sec=0, scrape_workers=3, write_audio_tags=False)

    def batch(self, names, query, **kwargs):
        for name in names:
            (self.src / f"{name}.mp3").write_bytes(name.encode())
        with (patch.object(music, "read_audio_hints", return_value=("", "", 120000)),
              patch.object(music, "query_song_multi_source", query)):
            return music.run_organize_batch(self.cfg, self.root, **kwargs)

    def indexed(self):
        with closing(sqlite3.connect(self.root / "library.db")) as conn:
            return [r[0] for r in conn.execute("SELECT unified_name FROM songs ORDER BY id")]

    def test_concurrent_lookups_ordered_rename_and_shared_cover(self):
        self.org.update(conflict_policy="rename", save_cover_file=True)
        ready = threading.Barrier(3, timeout=5)
        last_started = threading.Event()
        sessions = {}
        callbacks = []

        def lookup(name, session, **kwargs):
            sessions[name] = session
            ready.wait()
            if name == "a":
                last_started.wait(5)
            meta = music.SongMetadata("same", "band", cover_url="album", plain_lyrics=name)
            return meta, name, False, ""

        def cover(url, session):
            last_started.set()
            return b"cover", "image/png"

        def progress(done, total, display):
            callbacks.append((done, threading.get_ident()))

        with patch.object(music, "download_cover_bytes", side_effect=cover) as get:
            result = self.batch("abc", lookup, on_progress=progress)
        self.assertEqual(result["ok"], 3, result)
        self.assertEqual(len(set(sessions.values())), 3)
        self.assertEqual(get.call_count, 1)
        self.assertIsNot(get.call_args.args[1], sessions["a"])
        self.assertEqual([i for i, _ in callbacks], [0, 1, 1, 2, 2, 3])
        self.assertEqual({thread for _, thread in callbacks}, {threading.get_ident()})
        names = ["same", "same (2)", "same (3)"]
        self.assertEqual(self.indexed(), names)
        for name, dest in zip("abc", names):
            self.assertEqual((self.out / f"{dest}.mp3").read_bytes(), name.encode())
            self.assertEqual((self.out / f"{dest}.lrc").read_text(encoding="utf-8").strip(), name)
            self.assertEqual((self.out / f"{dest}.png").read_bytes(), b"cover")

    def test_stop_commits_finished_songs_and_discards_prefetch(self):
        stop = threading.Event()

        def lookup(name, session, **kwargs):
            return music.SongMetadata(name, "band"), name, False, ""

        def progress(done, total, display):
            if done == 1:
                stop.set()

        result = self.batch("abcde", lookup, stop_event=stop, on_progress=progress)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["ok"], 1)
        self.assertEqual(self.indexed(), ["a"])
        self.assertEqual(sorted(p.stem for p in self.src.glob("*.mp3")), list("bcde"))

    def test_skip_avoids_downloading_existing_cover_but_fills_missing(self):
        self.org.update(save_to_source_dir=True, save_cover_file=True)

        def lookup(name, session, **kwargs):
            return music.SongMetadata(name, "band", cover_url=name), name, False, ""

        with patch.object(music, "download_cover_bytes", return_value=(b"jpg", "image/jpeg")) as get:
            self.assertEqual(self.batch("ab", lookup)["ok"], 2)
            (self.src / "b.jpg").unlink()
            get.reset_mock()
            result = self.batch("", lookup)
        self.assertEqual((result["ok"], result["skipped"]), (1, 1))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], "b")
        self.assertEqual((self.src / "b.jpg").read_bytes(), b"jpg")

    def test_stop_during_http_prevents_further_requests_and_writes(self):
        stop = threading.Event()

        def stop_now(*args, **kwargs):
            stop.set()
            return SimpleNamespace(status_code=200, json=lambda: {})

        self.org.update(scrape_workers=1, request_delay_sec=30)
        with patch.object(requests.Session, "get", side_effect=stop_now) as get:
            result = self.batch("ab", music.query_song_multi_source, stop_event=stop)
        self.assertTrue(result["stopped"])
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result["rows"], [])
        self.assertEqual(self.indexed(), [])
        self.assertEqual(len(list(self.src.iterdir())), 2)

    def test_single_song_failure_does_not_shift_or_discard_other_results(self):
        def lookup(name, session, **kwargs):
            if name == "b":
                raise RuntimeError("API error")
            if name == "c":
                (self.src / "c.mp3").write_bytes(b"changed")
            return music.SongMetadata(name, "band", cover_url="unused"), name, False, ""

        with patch.object(music, "download_cover_bytes") as get:
            result = self.batch("abcd", lookup)
        get.assert_not_called()
        self.assertEqual((result["ok"], result["errors"]), (2, 2))
        self.assertEqual(self.indexed(), ["a", "d"])
        self.assertEqual((self.src / "b.mp3").read_bytes(), b"b")
        self.assertEqual((self.src / "c.mp3").read_bytes(), b"changed")

    def test_in_place_overwrite_protects_later_input(self):
        self.org.update(save_to_source_dir=True, conflict_policy="overwrite")

        def lookup(name, session, **kwargs):
            return music.SongMetadata("b", "band"), name, False, ""

        result = self.batch("ab", lookup)
        self.assertEqual((result["errors"], result["ok"]), (1, 1))
        for name in "ab":
            self.assertEqual((self.src / f"{name}.mp3").read_bytes(), name.encode())

    def test_rate_limit_protects_original_even_if_other_sources_answer(self):
        def response(url, **kwargs):
            if "music.163.com" in url:
                return SimpleNamespace(status_code=429, headers={"Retry-After": "2"})
            return SimpleNamespace(status_code=200, json=lambda: {})

        with patch.object(requests.Session, "get", side_effect=response) as get:
            result = self.batch(["sample - band"], music.query_song_multi_source)
        self.assertEqual(sum("music.163.com" in c.args[0] for c in get.call_args_list), 1)
        self.assertEqual((result["errors"], result["missed"]), (1, 0))
        self.assertTrue((self.src / "sample - band.mp3").is_file())

    def test_failed_covers_retry_and_cache_stays_bounded(self):
        with closing(ScrapePool(2, 0, None)) as pool:
            self.assertIsNone(pool.cover("a", lambda: None))
            good = (b"test", "image/jpeg")
            self.assertEqual(pool.cover("a", lambda: good), good)
            for i in range(40):
                self.assertEqual(pool.cover(str(i), lambda: good), good)
            self.assertIsNone(pool.cover("a", lambda: None))

    def test_invalid_worker_counts_fail_before_scanning(self):
        for value in [0, -1, True, 2.5, 999, "many"]:
            self.org["scrape_workers"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                music.run_organize_batch(self.cfg, self.root)
