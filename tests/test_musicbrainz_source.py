"""MusicBrainz 搜索和 CAA 发行对应关系的离线测试。"""

import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from musicbrainz_source import search_musicbrainz
from organize_music import query_song_multi_source
from scrape_pool import ScrapePool
from scrape_sources import PROVIDERS

SOURCE = {"url": "https://musicbrainz.org/ws/2/recording/", "fields": ["cover"]}
RECORDING = "f1111111-1111-1111-1111-111111111111"
RELEASE = "f2222222-2222-2222-2222-222222222222"
OTHER = "f3333333-3333-3333-3333-333333333333"
FRONT = f"http://coverartarchive.org/release/{RELEASE}/12345-500.jpg"


def response(data, status=200):
    return SimpleNamespace(json=lambda: data, status_code=status)


def hit(**changes):
    record = {
        "id": RECORDING,
        "title": "Song",
        "length": 185000,
        "artist-credit": [{"artist": {"name": "Band"}}],
        "first-release-date": "1998-08-01",
        "releases": [
            {"title": "Mix", "status": "Official", "date": "1998", "id": OTHER,
             "release-group": {"secondary-types": ["Compilation"]}},
            {"title": "Album", "status": "Official", "date": "1999-06-20", "id": RELEASE},
        ],
    }
    record.update(changes)
    return record


def gallery(release=RELEASE, url=FRONT, **changes):
    picture = {"front": True, "approved": True, "id": "12345", "thumbnails": {"500": url}}
    picture.update(changes)
    return {"release": f"https://musicbrainz.org/release/{release}", "images": [picture]}


class MusicBrainzTests(unittest.TestCase):
    def lookup(self, records, art=None, *, first="Song", second="Band", source=SOURCE, **kwargs):
        self.session = Mock()
        self.session.get.side_effect = [response({"recordings": records}), art or response(gallery())]
        return search_musicbrainz(f"{first} {second}".strip(), first, second, self.session,
                                  source=source, **kwargs)

    def test_official_release_cover_and_recording_id(self):
        meta, ok = self.lookup([hit()], first="Band", second="Song", local_duration_ms=185000)
        self.assertTrue(ok)
        self.assertEqual((meta.title, meta.artist, meta.source, meta.source_id),
                         ("Song", "Band", "MusicBrainz", RECORDING))
        self.assertEqual((meta.album, meta.release_year), ("Album", "1999"))
        self.assertEqual(meta.cover_url, FRONT.replace("http:", "https:"))
        search, art = self.session.get.call_args_list
        self.assertEqual(search.args[0], SOURCE["url"])
        self.assertIn("github.com/RyanAndArthur/Music-Synth", search.kwargs["headers"]["User-Agent"])
        self.assertEqual(art.args[0], f"https://coverartarchive.org/release/{RELEASE}/")

    def test_literal_search_and_artist_credits(self):
        title = 'Song "(Live)" + A/B: *'
        credits = [{"name": "Band", "joinphrase": " feat. "}, {"artist": {"name": "Solo"}}]
        meta, ok = self.lookup([hit(**{"title": title, "artist-credit": credits})],
                               first=title, second="Band feat. Solo", source=dict(SOURCE, fields=[]))
        self.assertTrue(ok)
        self.assertEqual((meta.artist, meta.primary_artist), ("Band feat. Solo", "Band"))
        self.assertFalse(meta.cover_url)
        self.session.get.assert_called_once()
        q = self.session.get.call_args.kwargs["params"]["query"]
        self.assertIn(r'recording:"Song \"\(Live\)\" \+ A\/B\: \*"', q)
        self.assertIn('artist:"Band feat. Solo"', q)

    def test_duration_artist_and_version_before_cover(self):
        rejected = []
        records = [
            hit(title="Song (Live)"), hit(disambiguation="live, 2018"), hit(video=True),
            hit(**{"artist-credit": [{"name": "Other"}]}), hit(length=None), hit(length=120000),
        ]
        meta, ok = self.lookup(records, local_duration_ms=185000, rejections=rejected)
        self.assertTrue(ok)
        self.assertIsNone(meta)
        self.assertEqual([r.diff_ms for r in rejected], [65000])
        self.session.get.assert_called_once()

    def test_unknown_or_untrusted_art_preserves_metadata(self):
        for art in (
            response({}, 404), response(gallery(OTHER)), response(gallery(approved=False)),
            response(gallery(front=False)), response(gallery(url="https://untrusted.invalid/f.jpg")),
            response(gallery(id="../bad")), response({"images": [None]}),
        ):
            with self.subTest(art=art):
                meta, ok = self.lookup([hit()], art)
                self.assertTrue(ok)
                self.assertEqual(meta.album, "Album")
                self.assertFalse(meta.cover_url)

    def test_no_official_release_skips_cover(self):
        meta, ok = self.lookup([hit(releases=[{"title": "Unknown", "status": "Official", "id": "../"}])],
                               second="")
        self.assertTrue(ok)
        self.assertEqual((meta.album, meta.release_year, meta.cover_url), ("", "1998", ""))
        self.session.get.assert_called_once()

    def test_provider_failure_is_not_a_miss(self):
        for result in (requests.Timeout(), response({}, 503), response({}), response({"recordings": [{}]})):
            with self.subTest(result=result):
                session = Mock()
                session.get.side_effect = [result]
                self.assertEqual(search_musicbrainz("Song", "Song", "", session, source=SOURCE), (None, False))
                session.get.assert_called_once()
        self.assertEqual(self.lookup([]), (None, True))

    def test_malformed_neighbors_do_not_discard_a_good_match(self):
        meta, ok = self.lookup([{}, hit(), hit(length="bad")])
        self.assertTrue(ok)
        self.assertEqual(meta.source_id, RECORDING)

    def test_shared_search_checks_each_duration_and_treats_caa_404_as_no_art(self):
        source = dict(PROVIDERS["mb"], enabled=True)
        with (closing(ScrapePool(2, 0, None)) as pool,
              patch.object(requests.Session, "get", side_effect=[
                  response({"recordings": [hit()]}), response({}, 404),
              ]) as get):
            session = pool._session()
            matched, *_ = query_song_multi_source("Song", session, local_duration_ms=185000, sources=[source])
            self.assertEqual((matched.source_id, matched.cover_url), (RECORDING, ""))
            self.assertFalse(session.failed_hosts)
            wrong, _, network, reason = query_song_multi_source(
                "Song", session, local_duration_ms=320000, sources=[source],
            )
            self.assertIsNone(wrong)
            self.assertFalse(network)
            self.assertIn("时长", reason)
            self.assertEqual(get.call_count, 2)
