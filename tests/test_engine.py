"""同源复用、限流、按需补缺和并行写入的离线回归。"""
import copy
import json
import tempfile
import threading
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import organize_music as music
from app_config import DEFAULT_CONFIG
from scrape_pool import ScrapePool, ScrapeSession
from scrape_sources import PROVIDERS


def reply(data, status=200):
    return SimpleNamespace(status_code=status, json=lambda: data, headers={})


class SourceSchedulingTests(unittest.TestCase):
    def test_only_unconditional_sources_overlap_and_ties_keep_source_order(self):
        with closing(ScrapePool(2, 0, None)) as pool:
            gate = threading.Barrier(2, timeout=5)

            def adapter(*_, source, **kwargs):
                gate.wait()
                return music.SongMetadata(
                    "Song", "Band", source=source["kind"], match_score=1, styles=["Rock"],
                ), True

            with (patch.object(music, "search_netease", side_effect=adapter),
                  patch.object(music, "search_kugou", side_effect=adapter),
                  patch.object(music, "search_itunes_genre_and_meta") as extra):
                meta, *_ = music.query_song_multi_source("Song", pool._session())
            extra.assert_not_called()
            self.assertEqual(meta.source, "ne")

    def test_genre_lookup_does_not_wait_for_source_without_genre(self):
        started = threading.Event()

        def kg(*_, **kw):
            self.assertTrue(started.wait(5))
            return music.SongMetadata("Song", "Band", source="kg", match_score=1), True

        def genre(*_, **kw):
            started.set()
            return music.SongMetadata("Song", "Band", source="it", match_score=1, styles=["Rock"]), True

        with (closing(ScrapePool(2, 0, None)) as pool,
              patch.object(music, "search_netease", return_value=(None, True)),
              patch.object(music, "search_kugou", side_effect=kg),
              patch.object(music, "search_itunes_genre_and_meta", side_effect=genre)):
            result, *_ = music.query_song_multi_source("Song", pool._session())
        self.assertEqual(result.source, "kg")
        self.assertIn("Rock", result.styles)

    def test_plain_lyrics_can_gain_sync_without_replacing_main_metadata(self):
        main = music.SongMetadata("Song", "Band", album="A", match_score=0.9, plain_lyrics="demo")
        backup = music.SongMetadata("Song", "Band", album="B", match_score=1,
                                    synced_lyrics="[00:01]demo", lyric_source="LRCLIB")
        sources = [PROVIDERS["ne"], dict(PROVIDERS["lr"], when="lyrics")]
        with (patch.object(music, "search_netease", return_value=(main, True)) as first,
              patch.object(music, "search_lrclib", return_value=(backup, True))):
            meta, *_ = music.query_song_multi_source("Song - Band", Mock(), sources=sources)
        first.assert_called_once()
        self.assertEqual((meta.album, meta.synced_lyrics), ("A", "[00:01]demo"))

    def test_same_query_reuses_response_but_checks_each_duration(self):
        data = {"results": [{"trackName": "Song", "artistName": "Band", "trackTimeMillis": 120000}]}
        with (closing(ScrapePool(3, 0, None)) as pool,
              patch.object(requests.Session, "get", return_value=reply(data)) as get):
            def search(duration, session):
                return music.search_itunes_genre_and_meta("Song", "Song", "", session, duration)[0]

            jobs = [future for _, future in pool.ordered(search, [120000, 240000, 120000])]
            self.assertEqual([j.result() is not None for j in jobs], [True, False, True])
            get.assert_called_once()
            self.assertEqual(pool.cache_hits, 2)

    def test_concurrent_album_requests_share_one_fetch_and_retry_after_failure(self):
        with closing(ScrapePool(3, 0, None)) as pool, ThreadPoolExecutor(2) as executor:
            started, release = threading.Event(), threading.Event()
            key = ("url", 1)
            failed = Mock(side_effect=ValueError)
            with self.assertRaises(ValueError):
                pool.shared_json(key, failed)

            def fetch():
                started.set()
                self.assertTrue(release.wait(5))
                return {"data": {"publishtime": "2000"}}, 100

            load = Mock(side_effect=fetch)
            first = executor.submit(pool.shared_json, key, load)
            self.assertTrue(started.wait(5))
            second = executor.submit(pool.shared_json, key, load)
            release.set()
            self.assertEqual(first.result(), second.result())
            load.assert_called_once()
            for i in range(300):
                pool.shared_json(("url", i), fetch)
            self.assertLessEqual(len(pool._json), 256)

    def test_quota_is_rolling_and_other_hosts_remain_available(self):
        with closing(ScrapePool(2, 0, None)) as pool:
            for i in range(20):
                self.assertEqual(pool.quota_wait("itunes.apple.com", i), 0)
            self.assertEqual(pool.quota_wait("itunes.apple.com", 22), 38)
            self.assertEqual(pool.quota_wait("music.163.com", 22), 0)
            self.assertEqual(pool.quota_wait("itunes.apple.com", 60), 0)
            self.assertEqual(pool.quota_wait("itunes.apple.com", 60), 1)

    def test_cooldown_does_not_hold_global_slots_or_prevent_stop(self):
        with closing(ScrapePool(1, 0, None)) as pool, ThreadPoolExecutor(1) as executor:
            waiting = threading.Event()
            blocked = ScrapeSession(pool, 0)
            pool.cooldown["one.invalid"] = float("inf")
            wait = pool.stop.wait

            def pause(_):
                waiting.set()
                wait(5)

            with (patch.object(requests.Session, "get", return_value=reply({})),
                  patch.object(pool.stop, "wait", pause)):
                job = executor.submit(blocked.get, "https://one.invalid")
                self.assertTrue(waiting.wait(5))
                self.assertEqual(pool._session().get("https://two.invalid").status_code, 200)
                pool.stop.set()
                with self.assertRaises(requests.RequestException):
                    job.result(timeout=5)


class BatchEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.src = self.root / "input"
        self.src.mkdir()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["organize"].update(request_delay_sec=0, move_source=False)
        self.cfg["naming"].update(per_song_folder=False)
        self.song = self.src / "Song - Band.wav"
        self.make_wave(self.song)
        self.out = self.root / "library" / "Band - Song.wav"
        self.meta = music.SongMetadata(
            "Song", "Band", synced_lyrics="[00:00.50]sample", plain_lyrics="sample",
            source="NetEase", source_id="123", lyric_source="NetEase", duration_ms=1000, match_score=1,
        )

    def make_wave(self, path):
        with wave.open(str(path), "wb") as out:
            out.setparams((1, 2, 8000, 0, "NONE", ""))
            out.writeframes(bytes(16000))

    def run_batch(self, **kw):
        return music.run_organize_batch(self.cfg, self.root, **kw)

    def initial(self):
        with patch.object(music, "query_song_multi_source", return_value=(self.meta, "Song", False, "")):
            self.assertEqual(self.run_batch()["ok"], 1)

    def test_business_limit_or_bad_data_is_not_a_miss(self):
        self.cfg["organize"].update(move_source=True, move_unmatched=True,
                                    scrape_sources=[PROVIDERS["ne"], PROVIDERS["kg"]])
        for response in ({"code": 405}, {"result": "unavailable"}, {"result": {"songs": 999}}):
            def fake(url, **kwargs):
                return reply(response if "163.com" in url else {"data": {"info": []}})

            with patch.object(requests.Session, "get", side_effect=fake):
                result = self.run_batch()
            self.assertEqual((result["errors"], result["missed"]), (1, 0))
            self.assertTrue(self.song.is_file())

    def test_failed_cover_preserves_original_for_retry(self):
        self.cfg["organize"]["move_source"] = True
        self.meta.cover_url = "https://cover.invalid/album"
        with (patch.object(music, "query_song_multi_source", return_value=(self.meta, "Song", False, "")),
              patch.object(music, "download_cover_bytes", return_value=None)):
            result = self.run_batch()
        self.assertEqual(result["issues"][0]["status"], "资料不完整")
        self.assertTrue(self.song.is_file())
        self.assertFalse(self.out.exists())

    def test_restore_missing_lyrics_and_art_from_verified_tags(self):
        self.meta.cover_url = "https://cover.invalid/album"
        self.meta.synced_lyrics = "[00:00.10]line one\n[00:00.50]line two"
        self.meta.plain_lyrics = "line one\nline two"
        self.cfg["organize"]["save_cover_file"] = True
        image = b"\xff\xd8\xff" + bytes(2000)
        with patch.object(music, "download_cover_bytes", return_value=(image, "image/jpeg")):
            self.initial()
        jpg, lrc = self.out.with_suffix(".jpg"), self.out.with_suffix(".lrc")
        lyric = lrc.read_bytes()
        jpg.unlink()
        lrc.unlink()
        with patch.object(music, "query_song_multi_source", side_effect=AssertionError):
            result = self.run_batch()
        self.assertEqual((result["repaired"], result["http_requests"]), (1, 0))
        self.assertEqual((jpg.read_bytes(), lrc.read_bytes()), (image, lyric))

    def test_id_repair_validates_text_and_falls_back_on_bad_timeline(self):
        self.cfg["organize"]["write_audio_tags"] = False
        self.initial()
        lrc = self.out.with_suffix(".lrc")
        for value, fallback in (("[00:00.50]sample", 0), ("[00:30]sample", 1), ("[00:00]other", 1)):
            lrc.unlink()
            with (patch.object(requests.Session, "get", return_value=reply({"lrc": {"lyric": value}})) as get,
                  patch.object(music, "query_song_multi_source", return_value=(self.meta, "Song", False, "")) as query):
                result = self.run_batch()
            self.assertEqual((result["errors"], query.call_count), (0, fallback))
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.kwargs["params"]["id"], "123")
            self.assertEqual(lrc.read_text().strip(), self.meta.synced_lyrics)

    def test_only_publish_tags_on_verified_copies_in_input_order(self):
        self.make_wave(self.src / "Other - Band.wav")
        paired = threading.Barrier(2, timeout=5)
        original = music.write_audio_tags

        def write(path, *args):
            self.assertTrue(path.parent.name.startswith(".music-batch-"))
            paired.wait()
            return original(path, *args)

        def lookup(name, *args, **kwargs):
            return music.dataclasses.replace(self.meta, title=name.split()[0]), name, False, ""

        with (patch.object(music, "query_song_multi_source", side_effect=lookup),
              patch.object(music, "write_audio_tags", write), patch.object(music.os, "cpu_count", return_value=4)):
            result = self.run_batch()
        self.assertEqual([r["name"] for r in result["rows"]], ["Band - Other", "Band - Song"])
        self.assertEqual(len(list(self.src.glob("*.wav"))), 2)
        self.assertEqual(json.loads(self.out.with_suffix(".json").read_text())["title"], "Song")
        self.assertFalse(list(self.out.parent.glob(".music-batch-*")))
