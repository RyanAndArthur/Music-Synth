"""仅使用模拟响应和临时目录，不向真实服务发出请求。"""

import copy
import gc
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import organize_music as music
from app_config import DEFAULT_CONFIG, load_or_init_config, save_config
from scrape_sources import DEFAULT_SOURCES, PROVIDERS, normalize_sources, preview_route


def response(data, code=200):
    return SimpleNamespace(status_code=code, json=lambda: data)


ITUNES = {
    "results": [
        {
            "trackId": 1,
            "trackName": "Demo",
            "artistName": "Test",
            "trackTimeMillis": 120000,
            "primaryGenreName": "Rock",
            "artworkUrl100": "cover",
        }
    ]
}
LRCLIB = [{"id": 2, "trackName": "Demo", "artistName": "Test", "duration": 120, "plainLyrics": "sample"}]


class SourceTests(unittest.TestCase):
    def test_default_order_and_scenarios(self):
        sources = normalize_sources()
        names = [s["name"] for s in sources if s["enabled"]]
        self.assertEqual(names, ["网易云音乐", "酷狗音乐", "iTunes", "LRCLIB"])
        self.assertEqual([s["kind"] for s in sources if not s["enabled"]], ["dz", "mb", "qq"])
        self.assertEqual(preview_route(sources, "all"), names[:2])
        self.assertEqual(preview_route(sources, "genre"), names[:3])
        self.assertEqual(preview_route(sources, "empty"), names)
        sources[3]["when"] = "lyrics"
        self.assertEqual(preview_route(sources, "lyrics"), names[:2] + names[3:])
        sources[0]["enabled"] = False
        self.assertEqual(preview_route(sources, "all"), names[1:3])
        self.assertEqual(DEFAULT_SOURCES[3]["when"], "empty")

    def test_reject_invalid_configuration_before_scan(self):
        source = PROVIDERS["it"]
        invalid = [
            [],
            [dict(source, enabled=False)],
            [dict(source, kind="custom")],
            [dict(source, when="lyrics")],
            [dict(source, fields=["lyrics"])],
            [dict(source, name=" ")],
            [dict(source, enabled="False")],
            [source, dict(source, key="extra", name="重复来源")],
            [source, dict(source, key="extra", url="https://example.org/")],
            *(
                [dict(source, url=url)]
                for url in (
                    " ",
                    "https://",
                    "file:///tmp/foo",
                    "https://example.org/?key=123",
                    "https://user@example.org/",
                    "https://example.org:99999/",
                    "http://example.org#frag",
                )
            ),
        ]
        with tempfile.TemporaryDirectory() as temp:
            for sources in invalid:
                with self.subTest(sources=sources), self.assertRaises(ValueError):
                    music.run_organize_batch({"organize": {"scrape_sources": sources}}, Path(temp))
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_search_uses_default_fallbacks_and_skips_disabled_services(self):
        # 每种服务都有调用记录，默认查询在 iTunes 找到候选时不应再查 LRCLIB。
        session = Mock()
        session.get.side_effect = lambda url, **_: response(ITUNES if url == PROVIDERS["it"]["url"] else {})
        meta, *_ = music.query_song_multi_source("Demo", session)
        self.assertEqual(meta.source, "iTunes")
        self.assertEqual([c.args[0] for c in session.get.call_args_list], [s["url"] for s in DEFAULT_SOURCES[:3]])
        session.get.reset_mock()
        session.get.side_effect = lambda url, **_: response([])
        music.query_song_multi_source("Demo", session, sources=[PROVIDERS["lr"]])
        self.assertEqual([c.args[0] for c in session.get.call_args_list], [PROVIDERS["lr"]["url"]])

    def test_custom_search_and_cross_source_plain_lyrics(self):
        url = "https://example.org/search"
        sources = normalize_sources(
            [
                dict(PROVIDERS["ne"], enabled=False),
                dict(PROVIDERS["it"], url=url, key="extra1", name="自定义检索", when="always"),
                dict(PROVIDERS["lr"], when="lyrics"),
                dict(PROVIDERS["kg"], when="cover"),
            ]
        )
        session = Mock()
        session.get.side_effect = [response(ITUNES), response(LRCLIB)]
        meta, *_ = music.query_song_multi_source("Demo", session, sources=sources)
        self.assertEqual([c.args[0] for c in session.get.call_args_list], [url, PROVIDERS["lr"]["url"]])
        self.assertEqual(meta.source, "自定义检索")
        self.assertEqual(meta.lyric_source, "LRCLIB")
        self.assertEqual(meta.plain_lyrics, "sample")
        self.assertEqual(meta.cover_url, "cover")
        self.assertIn("摇滚", meta.styles)

    def test_sync_lyrics_require_same_artist_and_version(self):
        sources = normalize_sources([PROVIDERS["ne"], dict(PROVIDERS["lr"], when="lyrics")])
        for title, artist, accepted in (
            ("Demo", "Other", False),
            ("Demo", "Band Two", False),
            ("Demo (Live)", "Band One", False),
            ("Demo", "band one", True),
        ):
            with self.subTest(title=title, artist=artist):
                main = music.SongMetadata("Demo", "Band One", duration_ms=120000, match_score=0.95)
                alt = music.SongMetadata(
                    title,
                    artist,
                    duration_ms=120000,
                    match_score=0.8 if accepted else 1.0,
                    synced_lyrics="[00:05]demo",
                    plain_lyrics="demo",
                    lyric_source="LRCLIB",
                )
                with (
                    patch.object(music, "search_netease", side_effect=[(main, True), (None, True)]),
                    patch.object(music, "search_lrclib", return_value=(alt, True)) as lookup,
                ):
                    meta, *_ = music.query_song_multi_source(
                        "Demo - Band One", Mock(), sources=sources, local_duration_ms=120000
                    )
                self.assertEqual(lookup.call_count, 1 if accepted else 2)
                self.assertIs(meta, main)
                self.assertEqual(meta.synced_lyrics, alt.synced_lyrics if accepted else "")
                self.assertEqual(meta.plain_lyrics, alt.plain_lyrics if accepted else "")
                self.assertEqual(meta.lyric_source, alt.lyric_source if accepted else "")

    def test_sync_lyrics_cannot_outweigh_a_better_artist_match(self):
        sources = normalize_sources([PROVIDERS["ne"], dict(PROVIDERS["lr"], when="always")])
        main = music.SongMetadata("Demo", "Band One", duration_ms=120000, match_score=0.95)
        alt = music.SongMetadata(
            "Demo",
            "Band Two",
            duration_ms=120000,
            match_score=0.94,
            synced_lyrics="[00:05]demo",
            plain_lyrics="demo",
            lyric_source="LRCLIB",
        )
        with (
            patch.object(music, "search_netease", side_effect=[(main, True), (None, True)]),
            patch.object(music, "search_lrclib", return_value=(alt, True)) as lookup,
        ):
            meta, *_ = music.query_song_multi_source(
                "Demo - Band One", Mock(), sources=sources, local_duration_ms=120000
            )
        self.assertEqual(lookup.call_count, 2)
        self.assertIs(meta, main)
        self.assertFalse(meta.synced_lyrics or meta.plain_lyrics or meta.lyric_source)

    def test_fields_control_requests_and_candidate_data(self):
        def basic(kind):
            return dict(PROVIDERS[kind], fields=[], when="always")

        for query, kind, replies in (
            (
                music.search_netease,
                "ne",
                [
                    {"result": {"songs": [{"id": 1, "name": "Demo", "artists": [{"name": "Test"}]}]}},
                    {"songs": [{"album": {"name": "album", "picUrl": "cover"}}]},
                ],
            ),
            (
                music.search_kugou,
                "kg",
                [
                    {
                        "data": {
                            "info": [
                                {
                                    "songname": "Demo",
                                    "singername": "Test",
                                    "trans_param": {"language": "国语", "union_cover": "cover"},
                                }
                            ]
                        }
                    },
                ],
            ),
            (music.search_itunes_genre_and_meta, "it", [ITUNES]),
            (music.search_lrclib, "lr", [LRCLIB]),
        ):
            with self.subTest(kind=kind):
                session = Mock()
                session.get.side_effect = [response(data) for data in replies]
                meta, reachable = query("Demo", "Demo", "", session, source=basic(kind))
                self.assertTrue(reachable)
                self.assertEqual(meta.title, "Demo")
                self.assertFalse(meta.plain_lyrics or meta.synced_lyrics or meta.lyric_source)
                self.assertFalse(meta.cover_url or meta.styles or meta.language)
                self.assertEqual(session.get.call_count, len(replies))

    def test_custom_source_respects_duration_and_http_failures(self):
        session = Mock()
        source = dict(PROVIDERS["it"], url="https://example.org/custom")
        session.get.return_value = response(ITUNES)
        meta, _, network, reason = music.query_song_multi_source(
            "Demo", session, sources=[source], local_duration_ms=240000
        )
        self.assertIsNone(meta)
        self.assertFalse(network)
        self.assertIn("时长不匹配", reason)
        session.get.return_value = response({}, 403)
        self.assertTrue(music.query_song_multi_source("Demo", session, sources=[source])[2])

    def test_batch_uses_saved_settings_and_can_skip_without_lyrics_or_cover(self):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        config_source = dict(PROVIDERS["it"], url="https://example.org/meta", fields=[], when="always")
        cfg["organize"].update(
            scrape_sources=[config_source],
            move_source=False,
            save_cover_file=True,
            write_audio_tags=False,
            request_delay_sec=0,
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = save_config(cfg, root / "config.yaml")
            saved, _ = load_or_init_config(path)
            self.assertEqual(saved["organize"]["scrape_sources"], [config_source])
            (root / "input").mkdir()
            (root / "input" / "Test - Demo.mp3").write_bytes(b"dummy")
            with (
                patch.object(music, "read_audio_hints", return_value=("", "", 120000)),
                patch.object(requests.Session, "get", return_value=response(ITUNES)) as get,
            ):
                first = music.run_organize_batch(saved, root)
                second = music.run_organize_batch(saved, root)
            self.assertEqual(first["ok"], 1, first)
            self.assertEqual(second["local_skips"], 1, second)
            self.assertEqual(second["rows"][0]["lrc"], "无")
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.args[0], config_source["url"])


@unittest.skipUnless(sys.platform == "win32" or os.getenv("DISPLAY"), "需要桌面环境")
class SourceEditorTests(unittest.TestCase):
    def test_list_edit_preview_and_validation(self):
        import customtkinter as ctk
        from source_editor import SourceEditor

        app = ctk.CTk()
        # 让 Tk 的循环引用留在界面线程结束，避免后续并发测试触发 Tk 析构。
        self.addCleanup(gc.collect)
        self.addCleanup(app.destroy)
        self.addCleanup(lambda: [app.tk.call("after", "cancel", timer) for timer in app.tk.call("after", "info")])
        changed = Mock()
        editor = SourceEditor(app, DEFAULT_SOURCES, changed)
        editor.pack(fill="both", expand=True)
        app.update()
        editor._move(2, -1)
        editor._rows[0]["enabled"].toggle()
        self.assertEqual(changed.call_count, 2)
        self.assertFalse(editor.get_sources()[0]["enabled"])
        self.assertTrue(DEFAULT_SOURCES[0]["enabled"])
        editor._edit(1)
        self.assertEqual(editor._fields["lyrics"].cget("state"), "disabled")
        editor._fields["genre"].toggle()
        editor._finish()
        self.assertTrue(editor.editing)
        self.assertIn("风格", editor._error.cget("text"))
        editor._cancel()
        editor._edit()
        editor._kind.set("LRCLIB")
        editor._change_kind("LRCLIB")
        editor._name.insert(0, "歌词备用接口")
        editor._url.insert(0, "https://example.org/lyrics")
        editor._when.set("缺少歌词时")
        editor._finish()
        self.assertFalse(editor.editing)
        self.assertEqual(len(editor.get_sources()), len(DEFAULT_SOURCES) + 1)
        editor._preview("缺少歌词")
        self.assertIn("歌词备用接口", editor._route.cget("text"))
        editor._edit(len(DEFAULT_SOURCES))
        editor._remove()
        self.assertEqual(len(editor.get_sources()), len(DEFAULT_SOURCES))
        editor.set_sources(DEFAULT_SOURCES)
        self.assertEqual(editor.get_sources(), DEFAULT_SOURCES)
