"""离线验证批量预处理的并发上限、发布顺序、取消和单曲失败隔离。"""

import copy
import errno
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import audio_tools as audio
import organize_music as music
from app_config import DEFAULT_CONFIG
from scrape_pool import ScrapePool


class PipelineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.src = self.root / "input"
        self.src.mkdir()
        self.dest = self.root / "library"
        self.dest.mkdir()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["naming"].update(pattern="{title}", per_song_folder=False)
        self.cfg["organize"].update(
            compress_audio=True,
            scrape_workers=4,
            request_delay_sec=0,
            write_audio_tags=False,
            conflict_policy="rename",
        )

    def batch(self, names, transcode, verify=None, *, same_title=True, **kwargs):
        for name in names:
            (self.src / f"{name}.wav").write_bytes(name.encode())

        def query(name, session, **kwargs):
            title = "same" if same_title else name
            return music.SongMetadata(title, "band", duration_ms=1000, plain_lyrics=name), name, False, ""

        with (
            patch.object(music.os, "cpu_count", return_value=4),
            patch.object(music, "probe", return_value=audio.AudioInfo("pcm_s16le", 1, 0, 44100, 2, None)) as probe,
            patch.object(music, "read_audio_hints", return_value=("", "", 1000)),
            patch.object(music, "query_song_multi_source", query),
            patch.object(audio, "transcode", transcode),
            patch.object(audio, "verify_mp3", side_effect=verify),
        ):
            self.probe = probe
            result = music.run_organize_batch(self.cfg, self.root, **kwargs)
        self.assertEqual(list(self.dest.rglob(".music-*")), [])
        return result

    def indexed(self):
        with closing(sqlite3.connect(self.root / "library.db")) as conn:
            return [row[0] for row in conn.execute("SELECT unified_name FROM songs ORDER BY id")]

    def test_bounded_parallel_transcode_and_ordered_publication(self):
        paired = threading.Barrier(2, timeout=5)
        second_ready = threading.Event()
        callbacks = []
        threads = set()

        def encode(src, dest, *_):
            threads.add(threading.get_ident())
            paired.wait()
            if src.stem == "a":
                self.assertTrue(second_ready.wait(5))
                self.assertEqual(list(self.dest.glob("*.mp3")), [])
            dest.write_bytes(src.read_bytes())

        def verify(path, *_):
            if path.read_bytes() == b"b":
                second_ready.set()

        def progress(*_):
            callbacks.append(threading.get_ident())

        result = self.batch("abcd", encode, verify, on_progress=progress)
        self.assertEqual(result["transcoded"], 4, result)
        self.assertEqual(len(threads), 2)
        self.assertEqual(set(callbacks), {threading.get_ident()})
        self.assertNotIn(threading.get_ident(), threads)
        targets = ["same", "same (2)", "same (3)", "same (4)"]
        self.assertEqual(self.indexed(), targets)
        for name, target in zip("abcd", targets):
            self.assertEqual((self.dest / f"{target}.mp3").read_bytes(), name.encode())
            self.assertEqual((self.dest / f"{target}.lrc").read_text(encoding="utf-8").strip(), name)

    def test_stopping_during_encode_does_not_publish_prepared_files(self):
        stop = threading.Event()
        self.cfg["organize"]["conflict_policy"] = "overwrite"
        previous = self.dest / "same.mp3"
        previous.write_bytes(b"previous")

        def encode(src, dest, *_):
            dest.write_bytes(b"new")
            stop.set()

        result = self.batch("abcd", encode, stop_event=stop)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["rows"], [])
        self.assertEqual(self.indexed(), [])
        self.assertEqual(previous.read_bytes(), b"previous")
        self.assertEqual(len(list(self.src.iterdir())), 4)

    def test_stopping_single_track_during_encode_or_verification_preserves_old_copy(self):
        self.cfg["organize"]["conflict_policy"] = "overwrite"
        previous = self.dest / "same.mp3"
        previous.write_bytes(b"previous")

        for stage in ("encode", "verify"):
            with self.subTest(stage=stage):
                stop = threading.Event()

                def encode(src, dest, *_):
                    dest.write_bytes(b"new")
                    if stage == "encode":
                        stop.set()

                def verify(*_):
                    if stage == "verify":
                        stop.set()

                result = self.batch("a", encode, verify, stop_event=stop)
                self.assertTrue(result["stopped"])
                self.assertEqual((result["ok"], result["errors"], result["rows"]), (0, 0, []))
                self.assertEqual(self.indexed(), [])
                self.assertEqual(list(self.dest.iterdir()), [previous])
                self.assertEqual(previous.read_bytes(), b"previous")
                self.assertEqual((self.src / "a.wav").read_bytes(), b"a")

    def test_overwrite_protects_earlier_inputs_kept_in_place(self):
        self.cfg["organize"].update(compress_audio=False, save_to_source_dir=True, conflict_policy="overwrite")
        for name in "ab":
            (self.src / f"{name}.wav").write_bytes(name.encode())
        for first in ("network_error", "miss", "same_file"):

            def query(name, session, **kwargs):
                if name == "a" and first != "same_file":
                    return None, name, first == "network_error", ""
                return music.SongMetadata("a", "band", duration_ms=1000), name, False, ""

            with (
                self.subTest(first=first),
                patch.object(music, "read_audio_hints", return_value=("", "", 1000)),
                patch.object(music, "query_song_multi_source", query),
            ):
                result = music.run_organize_batch(self.cfg, self.root)
                self.assertEqual(result["ok"], int(first == "same_file"))
                self.assertEqual(result["issues"][-1]["orig"], "b.wav")
                self.assertIn("原件", result["issues"][-1]["reason"])
                for name in "ab":
                    self.assertEqual((self.src / f"{name}.wav").read_bytes(), name.encode())

    def test_failed_verification_and_changed_original_are_isolated(self):
        def encode(src, dest, *_):
            dest.write_bytes(src.read_bytes())
            if src.stem == "a":
                src.write_bytes(b"changed")

        def verify(path, *_):
            if path.read_bytes() == b"b":
                raise audio.AudioError("bad output")

        result = self.batch("abc", encode, verify)
        self.assertEqual((result["ok"], result["errors"], result["compression_errors"]), (1, 2, 1))
        self.assertEqual([row["orig"] for row in result["issues"]], ["a.wav", "b.wav"])
        self.assertEqual(self.indexed(), ["same"])
        self.assertEqual((self.dest / "same.mp3").read_bytes(), b"c")
        self.assertEqual((self.src / "a.wav").read_bytes(), b"changed")

    def test_skip_existing_audio_fills_sidecars_without_transcoding(self):
        self.cfg["organize"]["conflict_policy"] = "skip"
        previous = self.dest / "same.mp3"
        previous.write_bytes(b"previous")

        def encode(*_):
            self.fail("已有音频不应再次转码")

        result = self.batch("ab", encode)
        self.assertEqual(result["skipped"], 2, result)
        self.assertEqual(previous.read_bytes(), b"previous")
        self.assertTrue(previous.with_suffix(".lrc").is_file())

    def test_local_repeat_reuses_probe_only_for_same_input_and_target(self):
        self.cfg["organize"].update(conflict_policy="skip", bitrate_kbps=320)

        def encode(src, dest, *_):
            dest.write_bytes(src.read_bytes())

        self.assertEqual(self.batch("a", encode)["ok"], 1)
        self.probe.assert_called_once()
        self.assertEqual(self.batch("", encode)["local_skips"], 1)
        self.probe.assert_not_called()
        self.cfg["organize"]["bitrate_kbps"] = 128
        self.assertEqual(self.batch("", encode)["local_skips"], 1)
        self.probe.assert_called_once()
        self.cfg["organize"]["bitrate_kbps"] = 320
        info = self.dest / "same.json"
        data = json.loads(info.read_text(encoding="utf-8"))
        del data["archive_target_kbps"]
        info.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.batch("", encode)["local_skips"], 1)
        self.probe.assert_called_once()

    def test_fill_sidecars_of_previous_layout_without_transcoding(self):
        self.cfg["organize"]["conflict_policy"] = "skip"

        def encode(src, dest, *_):
            dest.write_bytes(src.read_bytes())

        self.assertEqual(self.batch("ab", encode, same_title=False)["ok"], 2)
        for name in "ab":
            (self.dest / f"{name}.lrc").unlink()
        self.cfg["naming"]["per_song_folder"] = True
        unexpected = Mock(side_effect=AssertionError)
        result = self.batch("", unexpected, same_title=False)
        unexpected.assert_not_called()
        self.assertEqual(result["skipped"], 2, result)
        self.assertTrue(all((self.dest / f"{name}.lrc").exists() for name in "ab"))
        self.assertEqual(len(list(self.dest.rglob("*.mp3"))), 2)

    def test_publish_to_separate_volume_under_library(self):
        replace = Path.replace
        attempted = []

        def separate_volume(path, destination):
            if path.parent.name.startswith(".music-batch-"):
                attempted.append(destination)
                raise OSError(errno.EXDEV, "different volume")
            return replace(path, destination)

        def encode(src, dest, *_):
            dest.write_bytes(src.read_bytes())

        with patch.object(Path, "replace", separate_volume):
            result = self.batch("ab", encode, same_title=False)
        self.assertEqual(result["ok"], 2, result)
        self.assertEqual(attempted, [self.dest / "a.mp3", self.dest / "b.mp3"])
        self.assertEqual([p.read_bytes() for p in attempted], [b"a", b"b"])


class ParallelMetadataTests(unittest.TestCase):
    def test_independent_fields_use_distinct_sessions_and_share_rate_limit(self):
        ready = threading.Barrier(3, timeout=5)
        sessions = {}

        def get(session, url, **_):
            if url.endswith("/search/get/web"):
                data = {"result": {"songs": [{"id": 1, "name": "Demo", "artists": [{"name": "Test"}]}]}}
            else:
                sessions[url] = session
                ready.wait()
                if url.endswith("/song/lyric"):
                    data = {"lrc": {"lyric": "[00:00.00]sample"}}
                elif url.endswith("/song/detail/"):
                    data = {"songs": [{"album": {"name": "album"}}]}
                else:
                    return SimpleNamespace(status_code=429, headers={"Retry-After": "2"})
            return SimpleNamespace(status_code=200, json=lambda: data)

        def query(name, session):
            meta, _ = music.search_netease(name, name, "", session)
            return meta, session.limited_hosts

        with patch.object(requests.Session, "get", get), closing(ScrapePool(3, 0, None)) as pool:
            _, job = next(pool.ordered(query, ["Demo"]))
            meta, limited = job.result(timeout=10)
        self.assertEqual(len(set(sessions.values())), 3)
        self.assertEqual(limited, {"music.163.com"})
        self.assertEqual((meta.album, meta.synced_lyrics, meta.styles), ("album", "[00:00.00]sample", []))
