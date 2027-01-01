"""并发配置、来源调度和备用目录的身份保护。"""
import copy
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import organize_music as music
from app_config import DEFAULT_CONFIG, load_or_init_config, recommended_workers, save_config
from scrape_pool import ScrapePool
from scrape_sources import DEFAULT_SOURCES, PROVIDERS


class ParallelSettingsTests(unittest.TestCase):
    def test_recommendation_and_upgrade_preserve_user_choices(self):
        for cpu, slots in ((None, 12), (4, 12), (12, 24), (16, 32), (64, 32)):
            with self.subTest(cpu=cpu), patch("app_config.os.cpu_count", return_value=cpu):
                self.assertEqual(recommended_workers(), slots)
        legacy = copy.deepcopy(DEFAULT_SOURCES[3::-1])
        legacy[0].update(name="备用词库", enabled=False)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            save_config({"organize": {"scrape_workers": 7, "scrape_sources": legacy}}, path)
            cfg, _ = load_or_init_config(path)
            org = cfg["organize"]
            self.assertEqual(org["scrape_workers"], 7)
            self.assertTrue(org["parallel_sources"])
            self.assertEqual(org["audio_workers"], 0)
            sources = org["scrape_sources"]
            self.assertEqual(sources[:4], legacy)
            self.assertEqual([(s["kind"], s["enabled"]) for s in sources[4:]],
                             [("dz", False), ("mb", False), ("qq", False)])
            sources[-2].update(enabled=True, when="cover")
            save_config(cfg, path)
            self.assertEqual(load_or_init_config(path)[0], cfg)

    def test_invalid_limits_do_not_start_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            for key, bad in (("audio_workers", 17), ("audio_workers", True), ("scrape_workers", 65),
                             ("parallel_sources", "false"), ("parallel_sources", 0)):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    music.run_organize_batch({"organize": {key: bad}}, Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_single_song_parallelism_and_ordered_ties(self):
        for parallel, workers in ((True, 32), (False, 32), (True, 1)):
            with self.subTest(parallel=parallel, workers=workers), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "input").mkdir()
                (root / "input" / "Song.mp3").write_bytes(b"input")
                cfg = copy.deepcopy(DEFAULT_CONFIG)
                cfg["organize"].update(scrape_workers=workers, parallel_sources=parallel, request_delay_sec=0,
                                       write_audio_tags=False, scrape_sources=DEFAULT_SOURCES[:2])
                calls = []
                barrier = threading.Barrier(2, timeout=5) if parallel and workers > 1 else None

                def lookup(*args, source, **kwargs):
                    calls.append(source["kind"])
                    if barrier:
                        barrier.wait()
                    return music.SongMetadata("Song", source["kind"], match_score=1), True

                with (patch.object(music, "read_audio_hints", return_value=("", "", 120000)),
                      patch.object(music, "search_netease", lookup), patch.object(music, "search_kugou", lookup)):
                    result = music.run_organize_batch(cfg, root)
                self.assertEqual(result["ok"], 1, result)
                self.assertEqual([p.stem for p in (root / "library").rglob("*.mp3")], ["ne - Song"])
                self.assertEqual(sorted(calls) if barrier else calls, ["kg", "ne"] if barrier else ["ne", "kg"])

    def test_short_retries_never_drop_version_or_known_artist(self):
        dz = dict(PROVIDERS["dz"], enabled=True)
        record = dict(id=1, title="Song", artist=dict(name="Band"), duration=120)
        for name, title, artist in (("Band - Song 2", "", ""), ("Song - Other", "", ""),
                                    ("song", "Song", "Other"), ("Song", "", "Other")):
            with self.subTest(name=name):
                session = Mock()
                session.get.return_value = SimpleNamespace(status_code=200, json=lambda: {"data": [record]})
                meta, _, failed, _ = music.query_song_multi_source(name, session, title, artist, sources=[dz])
                self.assertFalse(failed)
                self.assertIsNone(meta)

    def test_cover_only_source_cannot_replace_identity_or_lyrics(self):
        sources = [PROVIDERS["ne"], dict(PROVIDERS["dz"], enabled=True, when="cover")]
        for artist, cover in (("Band", "url"), ("Other", "")):
            primary = music.SongMetadata("Song", "Band", source="first", match_score=.96, synced_lyrics="text")
            extra = music.SongMetadata("Song", artist, source="extra", match_score=1, cover_url="url")
            with (patch.object(music, "search_netease", return_value=(primary, True)),
                  patch.object(music, "search_deezer", return_value=(extra, True))):
                meta, *_ = music.query_song_multi_source("Song", Mock(), sources=sources)
            self.assertEqual((meta.source, meta.artist, meta.synced_lyrics, meta.cover_url),
                             ("first", "Band", "text", cover))

    def test_cover_trigger_preserves_other_selected_fields_from_same_recording(self):
        sources = [PROVIDERS["ne"], dict(PROVIDERS["kg"], when="cover")]
        primary = music.SongMetadata("Song", "Band", source="first", match_score=.96)
        extra = music.SongMetadata("Song", "Band", source="extra", match_score=1,
                                   cover_url="url", plain_lyrics="text", language="EN")
        with (patch.object(music, "search_netease", return_value=(primary, True)),
              patch.object(music, "search_kugou", return_value=(extra, True))):
            meta, *_ = music.query_song_multi_source("Song", Mock(), sources=sources)
        self.assertEqual((meta.source, meta.cover_url, meta.plain_lyrics, meta.language),
                         ("first", "url", "text", "EN"))

    def test_independent_quotas_and_json_quota_errors(self):
        with closing(ScrapePool(32, 0, None)) as pool:
            for host, gap in (("musicbrainz.org", 1.05), ("api.deezer.com", .25)):
                self.assertEqual(pool.quota_wait(host, 10), 0)
                self.assertAlmostEqual(pool.quota_wait(host, 10.1), gap - .1)
                self.assertEqual(pool.quota_wait(host, 12), 0)
            self.assertEqual(pool.quota_wait("music.163.com", 10), 0)
            response = SimpleNamespace(status_code=200, json=lambda: {"error": {"code": 4}})
            session = pool._session()
            with patch.object(requests.Session, "get", return_value=response), self.assertRaises(requests.RequestException):
                session.get_json(PROVIDERS["dz"]["url"])
            self.assertEqual(session.limited_hosts, {"api.deezer.com"})
            self.assertFalse(pool._json)

    def test_many_in_flight_covers_do_not_evict_waiters(self):
        barrier = threading.Barrier(20, timeout=5)

        def download():
            barrier.wait()
            return b"cover", "image/png"

        with closing(ScrapePool(4, 0, None)) as pool, ThreadPoolExecutor(20) as threads:
            jobs = [threads.submit(pool.cover, str(i), download) for i in range(20)]
            self.assertTrue(all(job.result()[0] == b"cover" for job in jobs))
            self.assertEqual(len(pool._covers), 16)
