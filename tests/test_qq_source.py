"""只用虚构凭据、构造的 API 响应和 requests 已编码的请求对象，不向服务发送数据。"""
import hmac
import io
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from PIL import Image

from qq_source import QQ_URL, QQClient, QQError, from_row, search_qq
from scrape_pool import ScrapePool
from scrape_sources import PROVIDERS


def item(mid="Song123", **fields):
    row = {
        "song_mid": mid, "song_name": "Title", "singer_name": "Group", "album_name": "Record", "song_play_time": 185,
        "album_pic": "http://y.gtimg.cn/music/art.jpg", "genre": "Pop 流行", "language": "英语", "public_time": "2020-08-01",
    }
    return dict(row, **fields)


def response(status=200, **fields):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(dict({"ret": 0}, **fields)).encode()
    return result


def params(call):
    return parse_qs(urlsplit(call.args[0].url).query)


class QQTests(unittest.TestCase):
    def setUp(self):
        self.client = QQClient("1234567", "dummy", "device", "192.0.2.1")
        self.pool = ScrapePool(4, 0, None)
        self.addCleanup(self.pool.close)
        self.session = self.pool._session()
        self.send = self.enterContext(patch.object(self.session, "send"))

    def lookup(self, title="Title", artist="Group", fields=(), **opts):
        return search_qq(f"{title} {artist}".strip(), title, artist, self.session, client=self.client,
                         source={"fields": list(fields)}, local_duration_ms=185000, **opts)

    def test_get_signature_from_public_request_example(self):
        # 开放平台第 2.3 节的占位参数。固定测试密钥为 dummy。
        query = ("opi_cmd=fcg_music_custom_get_radio_list.fcg&app_id=0000&timestamp=1632813351&"
                 "qqmusic_open_appid=2&qqmusic_open_id=0000&qqmusic_access_token=0000&login_type=6&device_id=test")
        self.assertEqual(self.client._signature(query),
                         "49442a506e646b263f54ef0cd3d7c36fd064945cf65cc3ab9e06dd5e675f280a")

    def test_signs_prepared_query_with_cookie_and_never_transmits_key(self):
        self.session.cookies.set("example", "cookie")
        self.send.return_value = response(list=[item(song_play_url="private", try_30s_url="private")])
        with patch("qq_source.time.time", return_value=1632813351):
            songs = self.client.search(self.session, "中文 & + ? 歌")
        request = self.send.call_args.args[0]
        self.assertEqual(request.url.partition("?")[0], QQ_URL)
        self.assertFalse(self.send.call_args.kwargs["allow_redirects"])
        query = urlsplit(request.url).query
        self.assertEqual(parse_qs(query)["w"], ["中文 & + ? 歌"])
        self.assertEqual(parse_qs(query)["timestamp"], ["1632813351"])
        self.assertEqual(request.headers["Cookie"], "example=cookie")
        signed = (query + "&cookie=example=cookie").encode()
        self.assertEqual(request.headers["X-QYOPI-Sign"], hmac.digest(b"dummy", signed, "sha256").hex())
        self.assertNotIn("dummy", str((request.url, request.headers, self.client, self.pool._json)))
        self.assertNotIn("app_key", query)
        self.assertNotIn("private", str((songs, self.pool._json)))
        self.assertEqual(songs, self.client.search(self.session, "中文 & + ? 歌"))
        self.send.assert_called_once()

    def test_malformed_errors_empty_and_auth_failure(self):
        self.send.side_effect = [
            response(ret=100500, sub_ret=-8), response(status=302), response(list=[None]),
            requests.Timeout("private URL"), response(ret=10203, msg="private echoed credential"),
        ]
        self.assertEqual(self.lookup(), (None, True))
        for _ in range(5):
            self.assertEqual(self.lookup(), (None, False))
        self.assertEqual(self.send.call_count, 5)
        self.assertIn("qplaycloud.y.qq.com", self.session.failed_hosts)
        self.assertIn("10203", self.client.last_error)
        self.assertNotIn("private", self.client.last_error)

    def test_limits_and_wrong_destinations(self):
        with self.assertRaises(ValueError):
            QQClient("123", "dummy", "device", "")
        with self.assertRaises(QQError):
            self.client._sign(requests.Request("GET", "https://example.invalid/").prepare())
        self.send.return_value = response(ret=10204)
        self.assertEqual(self.lookup(), (None, False))
        self.assertIn("qplaycloud.y.qq.com", self.session.limited_hosts)
        self.assertIn("qplaycloud.y.qq.com", self.pool.cooldown)
        self.assertFalse(self.pool._json)

    def test_batch_splits_by_unique_mid_and_filters_unrelated_rows(self):
        mids = [f"Q{num}" for num in range(105)]
        self.send.side_effect = [response(songlist=[item(mid) for mid in mids[i:i+50]] + [item("wrong")])
                                 for i in range(0, len(mids), 50)]
        rows = self.client.details(self.session, mids + mids[:5])
        self.assertEqual([r["song_mid"] for r in rows], mids)
        calls = self.send.call_args_list
        self.assertEqual([len(params(c)["song_mid"][0].split(",")) for c in calls], [50, 50, 5])
        with self.assertRaises(QQError):
            self.client.details(self.session, ["untrusted,list"])
        self.assertEqual(self.send.call_count, 3)

    def test_singer_exact_lookup_requires_complete_pages(self):
        self.send.side_effect = [
            response(singer_list=[{"singer_name": "Group", "singer_id": 21}]),
            response(songlist=[item("S1")], song_sum=2, has_more=1),
            response(songlist=[item("S2")], song_sum=2, has_more=0),
            response(singer_list=[{"singer_name": "Other", "singer_id": 25, "song_num": 51}]),
            response(singer_list=[{"singer_name": "Name", "singer_id": 26}, {"singer_name": "Name", "singer_id": 27}]),
        ]
        rows = self.client.singer(self.session, "Group")
        self.assertEqual([r["song_mid"] for r in rows], ["S1", "S2"])
        self.assertEqual([params(c)["page_index"] for c in self.send.call_args_list[1:]], [["0"], ["1"]])
        self.assertFalse(self.client.singer(self.session, "Other", max_pages=1))
        self.assertFalse(self.client.singer(self.session, "Name"))
        self.assertEqual(self.send.call_count, 5)

    def test_album_original_order_and_ambiguous_or_truncated_rows(self):
        self.send.side_effect = [
            response(list=[{"album_name": "Record", "album_id": 42}]),
            response(songlist=[item("S1", album_pic="")], album_pic="http://y.gtimg.cn/art.jpg", has_more=1),
            response(songlist=[item("S2")], has_more=0),
            response(list=[{"album_name": "Second", "album_id": 43}]),
            response(songlist=[item("S1")], total_num=3, has_more=0),
        ]
        records, = self.client.album(self.session, "Record")
        self.assertEqual([r["song_mid"] for r in records], ["S1", "S2"])
        self.assertEqual(from_row(records[0]).cover_url, "https://y.gtimg.cn/art.jpg")
        self.assertEqual(params(self.send.call_args_list[0])["t"], ["8"])
        self.assertEqual(params(self.send.call_args_list[1])["sort_by"], ["-3"])
        self.assertEqual(params(self.send.call_args_list[2])["page"], ["1"])
        self.assertFalse(self.client.album(self.session, "Second"))

    def test_search_full_data_does_not_request_details_and_honors_selected_fields(self):
        self.send.side_effect = [response(list=[item()]), response(song_lyric="[00:10.00]sample")]
        meta, ok = self.lookup("Group", "Title", fields=["lyrics", "genre", "language", "cover"])
        self.assertTrue(ok)
        self.assertEqual((meta.title, meta.artist, meta.album, meta.release_year), ("Title", "Group", "Record", "2020"))
        self.assertEqual((meta.source, meta.source_id, meta.duration_ms), ("QQMusic", "Song123", 185000))
        self.assertEqual((meta.lyric_source, meta.plain_lyrics, meta.language), ("QQMusic", "sample", "英语"))
        self.assertTrue(meta.synced_lyrics)
        self.assertEqual(meta.styles, ["Pop 流行"])
        self.assertEqual(self.send.call_count, 2)
        basic, _ = self.lookup("Group", "Title")
        self.assertFalse(basic.cover_url or basic.plain_lyrics or basic.styles or basic.language)
        self.assertEqual(self.send.call_count, 2)

    def test_batch_trusted_row_only_checks_duration_and_gets_lyrics(self):
        self.send.return_value = response(song_lyric="[06:00.00]late")
        meta, ok = self.lookup("Track01", "", fields=["lyrics"], row=item())
        self.assertTrue(ok)
        self.assertFalse(meta.synced_lyrics or meta.plain_lyrics)
        self.assertEqual(params(self.send.call_args)["song_mid"], ["Song123"])
        rejected = []
        self.assertEqual(self.lookup(row=item(song_play_time=250), rejections=rejected), (None, True))
        self.assertEqual(rejected[0].diff_ms, 65000)
        self.send.assert_called_once()

    def test_rechecks_detail_identity_and_restricted_durations(self):
        self.send.side_effect = [
            response(list=[item(song_play_time=0)]),
            response(songlist=[item(singer_name="Wrong")]),
            response(list=[item("Other", song_name="OtherTitle", song_play_time=0)]),
            response(songlist=[item("Other", song_name="OtherTitle", song_play_time=0)]),
        ]
        self.assertEqual(self.lookup(), (None, False))
        self.assertEqual(self.lookup("OtherTitle"), (None, False))
        self.assertIn("qplaycloud.y.qq.com", self.session.failed_hosts)
        self.assertEqual(self.send.call_count, 4)

    def test_rejects_versions_ambiguous_performers_and_unknown_cover_host(self):
        self.assertIsNone(from_row(item(song_version=7)))
        self.assertFalse(from_row(item(album_pic="https://untrusted.invalid/art.jpg")).cover_url)
        self.send.side_effect = [
            response(list=[item(song_version=3), item("S2", song_version=8), item("S3", title_suffix="Remix")]),
            response(list=[item(), item("S4", singer_name="Other")]),
        ]
        self.assertEqual(self.lookup(), (None, True))
        self.assertEqual(self.lookup("Title", ""), (None, False))

    def test_partial_catalog_cannot_establish_a_unique_artist(self):
        self.send.side_effect = [
            response(singer_list=[{"singer_name": "Group", "singer_id": 21}], has_more=1),
            response(singer_list=[{"singer_name": "Another", "singer_id": 22}], has_more=1),
            response(list=[item()], has_more=1),
            response(list=[item(song_name="Second")], total_num=32),
        ]
        self.assertFalse(self.client.singer(self.session, "Group"))
        self.assertEqual(self.lookup("Title", ""), (None, False))
        self.assertEqual(self.lookup("Second", ""), (None, False))
        self.assertEqual(self.send.call_count, 4)
        self.assertIn("无法唯一确定", self.client.last_error)

    def test_lyric_outage_is_visible_to_pipeline(self):
        self.send.return_value = response(ret=10200)
        meta, ok = self.lookup(row=item(), fields=["lyrics"])
        self.assertFalse(ok)
        self.assertEqual(meta.source_id, "Song123")
        self.assertIn("qplaycloud.y.qq.com", self.session.failed_hosts)
        self.assertNotIn("dummy", self.client.last_error)

    def test_invalid_or_conflicting_track_data_is_not_a_miss(self):
        self.send.side_effect = [
            response(list=[{}]), response(list=[item(song_name="Test", public_time="")]),
            response(songlist=[item(song_name="Test"), item(song_name="Test", singer_name="Wrong")]),
        ]
        self.assertEqual(self.lookup(), (None, False))
        self.assertEqual(self.lookup("Test"), (None, False))
        self.assertIn("qplaycloud.y.qq.com", self.session.failed_hosts)


class QQArchiveTests(unittest.TestCase):
    """从静音文件到产物回读，保留真实签名、分组、目录校验、封面去重和入库流程。"""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = self.root / "input" / "Record"
        folder.mkdir(parents=True)
        self.tracks = []
        for i in range(1, 4):
            title = f"Example{i}"
            self.tracks.append(item(f"Mid{i}", song_name=title, song_play_time=i))
            with wave.open(str(folder / f"{i:02d}. {title}.wav"), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", ""))
                wav.writeframes(bytes(i * 16000))
        output = io.BytesIO()
        Image.new("RGB", (400, 400), color="navy").save(output, "JPEG")
        self.cover = output.getvalue()
        self.calls = []
        self.hosts = []

    def batch(self, *, invalid_album=False, selected_files=None):
        import organize_music as music
        from qq_credentials import QQCredentials

        def send(session, request, **kwargs):
            url = urlsplit(request.url)
            self.hosts.append(url.hostname)
            if url.hostname == "y.gtimg.cn":
                self.assertNotIn("X-QYOPI-Sign", request.headers)
                result = response()
                result.headers["Content-Type"] = "image/jpeg"
                result._content = self.cover
                return result
            self.assertEqual(request.url.partition("?")[0], QQ_URL)
            self.assertEqual(request.headers["X-QYOPI-Sign"],
                             hmac.digest(b"test-key", (url.query + "&cookie=").encode(), "sha256").hex())
            args = parse_qs(url.query)
            command = args["opi_cmd"][0]
            self.calls.append(command)
            if command == "fcg_music_custom_search.fcg":
                self.assertEqual((args["t"], args["w"]), (["8"], ["Record"]))
                return response(list=[{"album_name": "Record", "album_id": 15}])
            if command == "fcg_music_custom_get_album_detail.fcg":
                if invalid_album:
                    return response(ret=10200)
                return response(songlist=self.tracks, total_num=3)
            self.assertEqual(command, "fcg_music_custom_get_lyric.fcg")
            return response(song_lyric="[00:00.25]" + args["song_mid"][0])

        cfg = {"organize": {"scrape_sources": [dict(PROVIDERS["qq"], enabled=True), PROVIDERS["it"]],
                            "request_delay_sec": 0, "scrape_workers": 4}}
        with (patch.object(requests.Session, "send", send),
              patch.object(music.qq_credentials, "load_credentials", return_value=QQCredentials(
                  "12345678", "test-key", client_ip="1.2.3.4"))):
            return music.run_organize_batch(cfg, self.root, selected_files=selected_files)

    def test_retry_unknown_performer_does_not_silently_drop_album_context(self):
        single = next((self.root / "input").rglob("*.wav"))
        result = self.batch(selected_files=[single])
        self.assertEqual((result["ok"], result["errors"]), (0, 1))
        self.assertIn("整张专辑", str(result["issues"]))
        self.assertTrue(single.is_file())
        self.assertFalse(self.calls)

    def test_album_signature_and_genre_skip_itunes(self):
        from audio_tags import read_embedded

        result = self.batch()
        self.assertEqual((result["group_hits"], result["ok"]), (3, 3), result)
        self.assertNotIn("itunes.apple.com", self.hosts)
        self.assertEqual(self.calls.count("fcg_music_custom_search.fcg"), 1)
        self.assertEqual(self.calls.count("fcg_music_custom_get_album_detail.fcg"), 1)
        self.assertEqual(self.calls.count("fcg_music_custom_get_lyric.fcg"), 3)
        self.assertEqual(self.hosts.count("y.gtimg.cn"), 1)
        files = sorted((self.root / "library").rglob("*.wav"))
        self.assertEqual(len(files), 3)
        for i, path in enumerate(files, 1):
            tags = read_embedded(path)
            self.assertEqual((tags.title, tags.artist, tags.album, tags.year), (f"Example{i}", "Group", "Record", "2020"))
            self.assertEqual(tags.cover, self.cover)
            self.assertIn("Pop", tags.genre)
            self.assertIn(f"Mid{i}", tags.lyrics)
            info = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            self.assertEqual(info["source_id"], f"Mid{i}")
            self.assertNotIn("test-key", str(info))

    def test_album_service_error_preserves_unknown_performers(self):
        result = self.batch(invalid_album=True)
        self.assertEqual((result["ok"], result["errors"]), (0, 3), result)
        self.assertEqual(len(list((self.root / "input").rglob("*.wav"))), 3)
        self.assertFalse(list((self.root / "library").rglob("*.wav")))
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("test-key", str(result))

    def test_restricted_and_ambiguous_singles_do_not_move_originals(self):
        import organize_music as music
        from qq_credentials import QQCredentials

        singles = []
        for i, path in enumerate(sorted((self.root / "input" / "Record").glob("*.wav")), 1):
            singles.append(path.rename(self.root / "input" / f"Title{i} - Group{i}.wav"))

        def send(session, request, **kwargs):
            args = parse_qs(urlsplit(request.url).query)
            if "song_mid" in args:
                return response(songlist=[item(song_name="Title1", singer_name="Group1", song_play_time=0)])
            if args["w"] == ["Title1 Group1"]:
                return response(list=[item(song_name="Title1", singer_name="Group1", song_play_time=0)])
            if args["w"] == ["Title2 Group2"]:
                return response(list=[item(mid, song_name="Title2", singer_name="Group2", song_play_time=2)
                                      for mid in ("M1", "M2")])
            return response(ret=10200)

        cfg = {"organize": {"scrape_sources": [dict(PROVIDERS["qq"], enabled=True)],
                            "request_delay_sec": 0, "scrape_workers": 1, "move_unmatched": True}}
        with (patch.object(requests.Session, "send", send),
              patch.object(music.qq_credentials, "load_credentials", return_value=QQCredentials(
                  "12345678", "test-key", client_ip="1.2.3.4"))):
            result = music.run_organize_batch(cfg, self.root)
        self.assertEqual((result["errors"], result["missed"]), (3, 0), result)
        self.assertTrue(all(p.is_file() for p in singles))
