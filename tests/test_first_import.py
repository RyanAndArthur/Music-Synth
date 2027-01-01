"""首次整理必须保留补充字段、有效歌词来源与录音身份。"""
import json
import unittest
from contextlib import closing
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import organize_music as music
from scrape_pool import ScrapePool
from scrape_sources import DEFAULT_SOURCES, PROVIDERS, five_source_preset


def reply(data):
    return SimpleNamespace(status_code=200, headers={}, json=lambda: data)


class FirstImport(unittest.TestCase):
    def test_explicit_preset_keeps_extra_sources_without_enabling_custom_endpoints(self):
        original = [dict(PROVIDERS["mb"], enabled=True)]
        result = five_source_preset(original)
        self.assertEqual([s["key"] for s in result], ["qq", "ne", "kg", "lr", "it", "mb"])
        self.assertEqual([s["when"] for s in result][0:5], ["always"] * 3 + ["lyrics", "genre"])
        self.assertEqual(result[5], original[0])
        self.assertFalse(PROVIDERS["qq"]["enabled"])
        self.assertEqual(five_source_preset(result), result)
        with self.assertRaises(ValueError):
            five_source_preset([dict(PROVIDERS["kg"], url="https://example.org/")])

    def test_batch_ne_detail_reordered_ids_and_missing_item(self):
        gate = Barrier(3, timeout=5)
        calls = []

        def get(session, url, params, **kwargs):
            ids = json.loads(params["ids"])
            calls.append(ids)
            rows = [{"id": n, "album": {"name": f"record{n}"}} for n in reversed(ids)
                    if n != 2 or len(ids) == 1]
            return reply({"songs": rows})

        def lookup(i, session):
            gate.wait()
            return music._netease_detail(session, str(i))

        with (closing(ScrapePool(3, 0, None)) as pool,
              patch.object(requests.Session, "get", get)):
            jobs = [pool.submit(lookup, i) for i in (1, 2, 3)]
            self.assertEqual([j.result(10)["album"]["name"] for j in jobs],
                             ["record1", "record2", "record3"])
        self.assertEqual(sorted(len(batch) for batch in calls), [1, 3])

    def test_incorrect_and_conflicting_detail_ids_cannot_replace_album(self):
        for rows in ([{"id": 999}], [{"id": 42, "album": "A"}, {"id": 42, "album": "B"}]):
            session = Mock()
            session.get.return_value = reply({"songs": rows})
            self.assertEqual(music._netease_detail(session, "42"), {})

    def test_best_recording_claims_lyrics_without_losing_other_fields(self):
        ne = music.SongMetadata("Song", "Band", album="Album", duration_ms=180000, match_score=.91,
                                source="NetEase", source_id="1", styles=["Rock"])
        kg = music.SongMetadata("Song", "Band", album="Album", duration_ms=180000, match_score=1,
                                source="Kugou", source_id="hash", language="EN")
        with (closing(ScrapePool(4, 0, None)) as pool,
              patch.object(music, "search_netease", return_value=(ne, True)),
              patch.object(music, "search_kugou", return_value=(kg, True)),
              patch.object(music, "fetch_kugou_lyrics", return_value="[00:01]sample") as lyrics,
              patch.object(music, "_netease_lyrics") as other):
            top, *_ = music.query_song_multi_source("Song - Band", pool._session(),
                                                     local_duration_ms=180000, sources=DEFAULT_SOURCES[:2])
        other.assert_not_called()
        lyrics.assert_called_once()
        self.assertEqual((top.source, top.lyric_source, top.language), ("Kugou", "Kugou", "EN"))
        self.assertIn("Rock", top.styles)
        self.assertEqual(top.source_ids, {"ne": "1", "kg": "hash"})

    def test_missing_or_invalid_sync_falls_back_only_for_same_recording(self):
        for artist, should_fill in (("Band", True), ("Someone", False)):
            ne = music.SongMetadata("Song", "Band", match_score=1, source_id="1", source="NetEase")
            kg = music.SongMetadata("Song", artist, match_score=.95, source_id="hash", source="Kugou")
            client = Mock()
            client.get.return_value = reply({"lrc": {"lyric": "[19:00.00]invalid"}})
            with (patch.object(music, "search_netease", return_value=(ne, True)),
                  patch.object(music, "search_kugou", return_value=(kg, True)),
                  patch.object(music, "fetch_kugou_lyrics", return_value="[00:01]sample") as fallback):
                top, *_ = music.query_song_multi_source("Song", client, local_duration_ms=180000,
                                                         sources=DEFAULT_SOURCES[:2])
            self.assertEqual(fallback.called, should_fill)
            self.assertEqual(top.lyric_source, "Kugou" if should_fill else "")

    def test_kg_album_and_lyrics_overlap_after_primary_miss(self):
        have_album = Event()
        have_lyrics = Event()

        def get(session, url, **kwargs):
            if url.endswith("/album/info"):
                have_album.set()
                if not have_lyrics.wait(4):
                    return reply({})
                return reply({"data": {"publishtime": "2008", "imgurl": "album-cover"}})
            return reply({"data": {"info": [{"songname": "Song", "singername": "Band", "hash": "ab",
                                             "album_id": 1234, "duration": 180}]}})

        def fetch(*args, **kwargs):
            have_lyrics.set()
            return "[00:01]test" if have_album.wait(4) else ""

        with (closing(ScrapePool(4, 0, None)) as pool,
              patch.object(requests.Session, "get", get),
              patch.object(music, "search_netease", return_value=(None, True)),
              patch.object(music, "fetch_kugou_lyrics", side_effect=fetch)):
            top, *_ = music.query_song_multi_source("Song - Band", pool._session(),
                                                     local_duration_ms=180000, sources=DEFAULT_SOURCES[:2])
        self.assertEqual((top.synced_lyrics, top.release_year, top.cover_url), ("[00:01]test", "2008", "album-cover"))

    def test_plain_text_does_not_block_sync_upgrade(self):
        for fallback in ("[00:01]sample", ""):
            ne = music.SongMetadata("Song", "Band", match_score=1, source_id="1", source="NetEase")
            kg = music.SongMetadata("Song", "Band", match_score=1, source_id="ab", source="Kugou")
            with (patch.object(music, "search_netease", return_value=(ne, True)),
                  patch.object(music, "search_kugou", return_value=(kg, True)),
                  patch.object(music, "_netease_lyrics", return_value="sample"),
                  patch.object(music, "fetch_kugou_lyrics", return_value=fallback) as backup):
                top, *_ = music.query_song_multi_source("Song", Mock(), local_duration_ms=180000,
                                                         sources=DEFAULT_SOURCES[:2])
            backup.assert_called_once()
            self.assertEqual((top.plain_lyrics, top.synced_lyrics, top.source), ("sample", fallback, "NetEase"))
            self.assertEqual(top.lyric_source, "Kugou" if fallback else "NetEase")

    def test_different_versions_inside_local_tolerance_cannot_share_lyrics(self):
        for when in ("always", "lyrics"):
            studio = music.SongMetadata("Song", "Band", album="Studio", duration_ms=111000,
                                        match_score=1, source="NetEase", source_id="1")
            live = music.SongMetadata("Song", "Band", album="Live", duration_ms=129000,
                                      match_score=1, source="Kugou", source_id="ab")
            if when == "lyrics":
                live.synced_lyrics = "[00:03]wrong"
                live.lyric_source = "Kugou"
            sources = [PROVIDERS["ne"], dict(PROVIDERS["kg"], when=when)]
            with (patch.object(music, "search_netease", return_value=(studio, True)),
                  patch.object(music, "search_kugou", return_value=(live, True)),
                  patch.object(music, "_netease_lyrics", return_value=""),
                  patch.object(music, "fetch_kugou_lyrics", return_value="[00:03]wrong") as backup):
                top, *_ = music.query_song_multi_source("Song", Mock(), local_duration_ms=120000, sources=sources)
            backup.assert_not_called()
            self.assertFalse(top.synced_lyrics or top.plain_lyrics)
            self.assertEqual(top.source_ids, {"ne": "1"})
