"""Deezer 曲目适配器离线测试。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import requests

from deezer_source import search_deezer
from scrape_sources import PROVIDERS


class DeezerSourceTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.source = {"url": "https://metadata.invalid/search", "fields": ["cover"]}
        self.item = {
            "id": 11,
            "type": "track",
            "title": "Song",
            "artist": {"name": "Band"},
            "duration": 180,
            "album": {
                "title": "Album",
                "cover_big": "https://images.invalid/500.jpg",
                "cover_medium": "https://images.invalid/250.jpg",
            },
        }

    def search(self, payload, a="Song", b="Band", status=200, **kwargs):
        self.session.get.return_value = SimpleNamespace(status_code=status, json=lambda: payload)
        return search_deezer(f"{a} {b}".strip(), a, b, self.session, source=self.source, **kwargs)

    def test_default_route(self):
        self.assertEqual(PROVIDERS["dz"]["url"], "https://api.deezer.com/search/track")
        self.assertEqual(PROVIDERS["dz"]["fields"], ["cover"])

    def test_single_lookup_selects_closest_and_only_uses_album_art(self):
        far = dict(self.item, id=10, duration=185)
        meta, reachable = self.search({"data": [far, self.item]}, "Band", "Song", local_duration_ms=179000)
        self.assertTrue(reachable)
        self.assertEqual((meta.source, meta.source_id, meta.duration_ms), ("Deezer", "11", 180000))
        self.assertEqual((meta.title, meta.artist, meta.album), ("Song", "Band", "Album"))
        self.assertEqual(meta.cover_url, self.item["album"]["cover_big"])
        self.assertFalse(meta.release_year or meta.synced_lyrics or meta.styles)
        self.session.get.assert_called_once()
        self.assertEqual(self.session.get.call_args.args[0], self.source["url"])
        self.assertEqual(self.session.get.call_args.kwargs["params"], {"q": "Band Song", "limit": 8})
        self.source["fields"] = []
        self.assertFalse(self.search({"data": [self.item]})[0].cover_url)

    def test_rejects_wrong_artist_and_version_even_if_same_duration(self):
        for row in (
            dict(self.item, artist={"name": "Other Band"}),
            dict(self.item, title="Song (Live)", title_short="Song"),
            dict(self.item, title_version="(Live)"),
            dict(self.item, title="Song (Remastered 2020)"),
        ):
            with self.subTest(row=row):
                self.assertEqual(self.search({"data": [row]}, local_duration_ms=180000), (None, True))
        version = dict(self.item, title_version="(Live)")
        tagged = dict(version, title="Song (Live)")
        for row in (version, tagged):
            meta, _ = self.search({"data": [row]}, "Song (Live)")
            self.assertEqual(meta.title, tagged["title"])

    def test_duration_rejection_preserves_reason(self):
        rejected = []
        result = self.search({"data": [self.item]}, local_duration_ms=195000, rejections=rejected)
        self.assertEqual(result, (None, True))
        self.assertEqual((rejected[0].source, rejected[0].diff_ms), ("Deezer", 15000))
        meta, _ = self.search({"data": [self.item]}, local_duration_ms=195000, verify_duration=False)
        self.assertEqual(meta.source_id, "11")

    def test_empty_response_is_distinct_from_invalid_metadata_or_quota(self):
        self.assertEqual(self.search({"data": []}), (None, True))
        for payload in (
            {"error": {"type": "QuotaException", "code": 4}},
            {"data": [dict(self.item, duration="NaN")]},
            {"data": [{"artist": "Band"}]},
            {"data": [None]},
            {"data": {}},
            [],
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.search(payload), (None, False))
        self.assertEqual(self.search({"data": []}, status=429), (None, False))
        self.session.get.side_effect = requests.Timeout()
        self.assertEqual(self.search(None), (None, False))
