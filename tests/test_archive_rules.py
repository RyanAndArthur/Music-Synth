"""目录规则和歌手升级集成测试。只使用临时曲库和构造的元数据。"""

import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import archive_rules as rules
import db
import organize_music as music
from app_config import DEFAULT_CONFIG


class LayoutTests(unittest.TestCase):
    def test_initial_and_legacy_modes(self):
        self.assertEqual(rules.archive_mode({}), "flat")
        self.assertEqual(rules.archive_mode({"artist_folder": True}), "artist")
        self.assertEqual(rules.archive_mode({"artist_folder": True, "archive_mode": "flat"}), "flat")
        with self.assertRaises(ValueError):
            rules.archive_mode({"archive_mode": "invalid"})
        for value, expected in (
            ("林屿", "L"),
            ("Aster", "A"),
            ("lady", "L"),
            ("Éloïse", "E"),
            ("五月天", "W"),
            ("５ive", "0-9"),
            ("123", "0-9"),
            ("", "其他"),
            ("未知歌手", "其他"),
            ("#乐团", "其他"),
        ):
            with self.subTest(value=value):
                self.assertEqual(rules.artist_initial(value), expected)

    def test_all_layouts(self):
        root = Path("library")
        meta = music.SongMetadata("海风", "林屿 / 安晴")
        for mode, folder in (
            ("flat", ""),
            ("artist", "林屿"),
            ("letter", "L"),
            ("both", "L/林屿"),
            ("smart", "L"),
        ):
            for nested in (False, True):
                expected = root / folder / ("海风" if nested else "") / "海风.wav"
                self.assertEqual(rules.archive_path(root, meta, "海风", ".wav", mode, nested), expected)
        self.assertEqual(
            rules.archive_path(root, meta, "海风", ".wav", "smart", False, promoted=True), root / "L/林屿/海风.wav"
        )


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.library = self.root / "library"
        self.inputs = self.root / "input"
        self.inputs.mkdir()
        self.db = self.root / "library.db"
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["naming"].update(archive_mode="smart", per_song_folder=False, artist_threshold=2)
        self.cfg["organize"].update(
            move_source=False, save_cover_file=True, write_audio_tags=False, request_delay_sec=0, scrape_workers=2
        )

    def batch(self, *titles, singer="林屿", primary="", suffix=".wav"):
        files = []
        for title in titles:
            source = self.inputs / (title + suffix)
            if not source.exists():
                source.write_bytes(("original-" + title).encode())
            files.append(source)

        def lookup(raw, session, **kwargs):
            meta = music.SongMetadata(
                raw,
                singer,
                primary_artist=primary,
                duration_ms=2000,
                synced_lyrics="[00:01]demo",
                cover_url="offline",
            )
            return meta, raw, False, ""

        with (
            patch.object(music, "query_song_multi_source", side_effect=lookup) as query,
            patch.object(music, "download_cover_bytes", return_value=(b"cover", "image/jpeg")),
            patch.object(music, "read_audio_hints", side_effect=lambda p: (p.stem, singer, 2000)),
        ):
            self.query = query
            return music.run_organize_batch(self.cfg, self.root, selected_files=files)

    def preview(self, threshold=2):
        return rules.preview_upgrades(self.db, self.library, threshold)

    def index(self):
        with closing(db.connect_db(self.db)) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM songs ORDER BY id")]

    def test_manual_preview_and_confirm_preserve_ids_and_sidecars(self):
        self.assertEqual(self.preview(), [])
        self.assertFalse(self.db.exists())
        self.assertEqual(self.batch("海风")["ok"], 1)
        self.assertEqual(self.preview(), [])
        self.assertEqual(self.batch("夜航", singer="林屿 / 安晴")["ok"], 1)
        before = self.index()
        self.assertEqual(len(before), 2)
        for row in before:
            self.assertEqual(Path(row["folder_path"]), self.library / "L")
        plans = self.preview()
        self.assertEqual([(p.artist, p.count, len(p.moves)) for p in plans], [("林屿", 2, 2)])
        self.assertEqual(self.index(), before)
        self.assertFalse(plans[0].target.exists())
        self.assertEqual(rules.apply_upgrades(self.db, self.library, plans), 2)
        self.assertEqual(self.preview(), [])
        after = self.index()
        self.assertEqual([r["id"] for r in before], [r["id"] for r in after])
        for record in after:
            audio = Path(record["audio_path"])
            self.assertEqual(audio.parent, plans[0].target)
            self.assertEqual(record["folder_path"], str(audio.parent))
            for field in ("audio_path", "info_path", "lrc_path"):
                self.assertTrue(Path(record[field]).is_file())
            self.assertEqual(json.loads(Path(record["info_path"]).read_text("utf-8"))["audio_file"], audio.name)
            self.assertEqual(audio.with_suffix(".jpg").read_bytes(), b"cover")
        # 调高门槛不触发已归档歌手降级。
        self.cfg["naming"]["artist_threshold"] = 20
        self.assertEqual(self.batch("晴空")["ok"], 1)
        self.assertTrue((plans[0].target / "林屿 - 晴空.wav").is_file())
        self.assertEqual(self.batch("海风")["local_skips"], 1)
        self.query.assert_not_called()

    def test_automatic_upgrade_across_batches_and_rebuild(self):
        self.cfg["naming"].update(upgrade_mode="auto", per_song_folder=True)
        self.assertEqual(self.batch("蓝天", singer="AC/DC", primary="AC/DC")["ok"], 1)
        self.assertTrue((self.library / "A/AC、DC - 蓝天/AC、DC - 蓝天.wav").is_file())
        self.assertEqual(self.batch("落日", singer="AC/DC", primary="AC/DC")["errors"], 0)
        self.assertFalse((self.library / "A/AC、DC - 蓝天").exists())
        target = self.library / "A/AC、DC"
        self.assertEqual(len(list(target.rglob("*.wav"))), 2)
        with closing(db.connect_db(self.db)) as conn:
            self.assertEqual(db.rebuild_index_from_library(conn, self.library), 2)
        for row in self.index():
            self.assertEqual(row["archive_artist"], "AC、DC")
            self.assertTrue(Path(row["audio_path"]).is_relative_to(target))
        self.assertEqual(self.batch("蓝天", singer="AC/DC", primary="AC/DC")["local_skips"], 1)
        self.query.assert_not_called()

    def test_previous_layout_is_still_found_even_with_many_matching_durations(self):
        self.cfg["naming"].update(archive_mode="artist", per_song_folder=True)
        titles = [f"作品{n}" for n in range(10)]
        self.assertEqual(self.batch(*titles)["ok"], len(titles))
        self.cfg["naming"].update(archive_mode="letter", per_song_folder=False)
        self.assertEqual(self.batch(*titles)["local_skips"], len(titles))
        self.query.assert_not_called()
        self.assertFalse((self.library / "L").exists())

    def test_missing_sidecars_are_filled_in_previous_layout(self):
        self.cfg["naming"].update(archive_mode="artist", per_song_folder=True)
        self.batch("夜航")
        previous = Path(self.index()[0]["audio_path"])
        self.cfg["naming"].update(archive_mode="letter", per_song_folder=False)
        for ext in (".lrc", ".jpg", ".json"):
            with self.subTest(ext=ext):
                companion = previous.with_suffix(ext)
                companion.unlink()
                self.assertEqual(self.batch("夜航")["skipped"], 1)
                self.query.assert_called_once()
                self.assertTrue(companion.is_file())
                self.assertEqual(len(self.index()), 1)
                self.assertFalse((self.library / "L").exists())

    def test_skip_same_letter_and_title_protects_old_artist_and_its_files(self):
        self.cfg["naming"].update(pattern="{title}", upgrade_mode="auto")
        self.batch("海风")
        self.batch("夜航", singer="凌萱")
        before = self.index()
        dest = self.library / "L/海风.wav"
        dest.with_suffix(".lrc").unlink()
        snapshot = {p: p.read_bytes() for p in dest.parent.iterdir()}
        incoming = self.inputs / "海风.wav"
        incoming.write_bytes(b"different recording")
        result = self.batch("海风", singer="凌萱")
        self.assertEqual((result["skipped"], result["local_skips"]), (1, 0))
        (issue,) = result["issues"]
        self.assertEqual((issue["status"], issue["path"]), ("同名冲突", str(incoming)))
        self.assertIn("林屿", issue["reason"])
        self.assertIn("凌萱", issue["reason"])
        self.assertEqual(incoming.read_bytes(), b"different recording")
        self.assertEqual({p: p.read_bytes() for p in dest.parent.iterdir()}, snapshot)
        self.assertEqual(self.index(), before)

    def test_skip_different_titles_with_only_index_or_only_json(self):
        self.cfg["naming"].update(pattern="{artist}")
        self.batch("海风")
        before = self.index()
        info = Path(before[0]["info_path"])
        original = info.read_bytes()
        info.unlink()
        self.assertEqual(self.batch("夜航")["issues"][0]["status"], "同名冲突")
        self.assertFalse(info.exists())
        self.assertEqual(self.index(), before)

        self.db.unlink()
        info.write_bytes(original)
        self.assertEqual(self.batch("夜航")["issues"][0]["status"], "同名冲突")
        self.assertEqual(info.read_bytes(), original)
        self.assertEqual(self.index(), [])

    def test_skip_verifies_tags_of_unindexed_destination(self):
        self.cfg["naming"].update(pattern="{title}")
        incoming = self.inputs / "海风.wav"
        incoming.write_bytes(b"new")
        existing = self.library / "L/海风.wav"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"old")
        meta = music.SongMetadata("海风", "林屿", duration_ms=2000, plain_lyrics="demo")
        with (
            patch.object(
                music,
                "read_audio_hints",
                side_effect=lambda p: ("海风", "凌萱" if p == existing else "林屿", 2000),
            ),
            patch.object(music, "query_song_multi_source", return_value=(meta, "", False, "")),
        ):
            result = music.run_organize_batch(self.cfg, self.root, selected_files=[incoming])
        self.assertEqual(result["issues"][0]["status"], "同名冲突")
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertEqual(list(existing.parent.iterdir()), [existing])
        self.assertEqual(self.index(), [])

    def test_multiple_formats_keep_own_json_and_shared_lyrics(self):
        self.cfg["naming"]["per_song_folder"] = True
        self.batch("海风", "夜航")
        self.batch("海风", suffix=".flac")
        self.assertEqual(rules.apply_upgrades(self.db, self.library, self.preview()), 3)
        rows = self.index()
        self.assertEqual(len({r["info_path"] for r in rows}), 3)
        self.assertEqual(len({r["lrc_path"] for r in rows}), 2)
        for row in rows:
            info = json.loads(Path(row["info_path"]).read_text(encoding="utf-8"))
            self.assertEqual(info["audio_file"], Path(row["audio_path"]).name)
            self.assertTrue(Path(row["lrc_path"]).is_file())
        for ext in (".wav", ".flac"):
            self.assertEqual(self.batch("海风", suffix=ext)["local_skips"], 1)
            self.query.assert_not_called()

    def test_upgrade_rejects_unrelated_indexed_sidecars(self):
        self.batch("海风", "夜航")
        plans = self.preview()
        audio = plans[0].moves[0][0]
        foreign = audio.with_name("无关的歌词.lrc")
        foreign.write_bytes(b"keep")
        with closing(db.connect_db(self.db)) as conn, conn:
            conn.execute("UPDATE songs SET lrc_path=? WHERE audio_path=?", (str(foreign), str(audio)))
        with self.assertRaisesRegex(ValueError, "非配套文件"):
            rules.apply_upgrades(self.db, self.library, plans)
        self.assertEqual(foreign.read_bytes(), b"keep")
        self.assertFalse(plans[0].target.exists())

    def test_moving_one_artist_cannot_remove_lyrics_for_another(self):
        self.cfg["naming"]["pattern"] = "{title}"
        self.batch("海风", "夜航")
        self.batch("海风", singer="凌萱", suffix=".flac")
        with self.assertRaisesRegex(ValueError, "共用配套"):
            rules.apply_upgrades(self.db, self.library, self.preview())
        self.assertTrue((self.library / "L/海风.lrc").is_file())
        self.assertTrue((self.library / "L/海风.wav").is_file())

    def test_index_failure_restores_files_and_does_not_leave_empty_directories(self):
        self.batch("海风", "夜航")
        plans = self.preview()
        before = self.index()
        with closing(db.connect_db(self.db)) as conn, conn:
            conn.execute(
                "CREATE TRIGGER failed_upgrade BEFORE UPDATE OF audio_path ON songs "
                "BEGIN SELECT RAISE(ABORT, 'failed'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            rules.apply_upgrades(self.db, self.library, plans)
        self.assertEqual(self.index(), before)
        self.assertFalse(plans[0].target.exists())
        for audio, _ in plans[0].moves:
            for ext in (".wav", ".lrc", ".jpg", ".json"):
                self.assertTrue(audio.with_suffix(ext).is_file())

    def test_rollback_stale_preview_and_foreign_files(self):
        self.batch("海风", "夜航")
        plans = self.preview()
        self.assertEqual(len(plans), 1)
        audio, target = plans[0].moves[0]
        target.parent.mkdir()
        conflict = target.with_suffix(".lrc")
        conflict.write_bytes(b"do not overwrite")
        before = self.index()
        with self.assertRaises(FileExistsError):
            rules.apply_upgrades(self.db, self.library, plans)
        self.assertEqual(conflict.read_bytes(), b"do not overwrite")
        self.assertEqual(self.index(), before)
        conflict.unlink()
        original = rules._rename_exclusive

        def fail_one(path, dest):
            if path == audio.with_suffix(".lrc"):
                raise PermissionError("locked")
            original(path, dest)

        with patch.object(rules, "_rename_exclusive", side_effect=fail_one), self.assertRaises(PermissionError):
            rules.apply_upgrades(self.db, self.library, plans)
        self.assertEqual(self.index(), before)
        self.assertTrue(audio.is_file())
        self.assertTrue(audio.with_suffix(".jpg").is_file())
        self.assertEqual(list(target.parent.iterdir()), [])
        audio.write_bytes(b"changed after preview")
        with self.assertRaisesRegex(ValueError, "曲库已变化"):
            rules.apply_upgrades(self.db, self.library, plans)
        self.assertEqual(audio.read_bytes(), b"changed after preview")

    def test_ignore_other_roots_missing_and_unrecognized_layouts(self):
        self.batch("海风")
        with closing(db.connect_db(self.db)) as conn:
            for folder in (self.root / "other", self.library / "private"):
                folder.mkdir()
                test = folder / "手动.mp3"
                test.write_bytes(b"keep")
                db.upsert_song(conn, {"audio_path": test, "artist": "林屿"})
            db.upsert_song(conn, {"audio_path": self.library / "L/gone.wav", "artist": "林屿"})
        self.assertEqual(self.preview(), [])

    def test_reject_symlink_destination(self):
        self.batch("海风", "夜航")
        plans = self.preview()
        try:
            plans[0].target.symlink_to(self.inputs, target_is_directory=True)
        except OSError:
            self.skipTest("需要系统的符号链接权限")
        with self.assertRaises(ValueError):
            rules.apply_upgrades(self.db, self.library, plans)
        self.assertTrue(all(path.exists() for path, _ in plans[0].moves))

    def test_auto_upgrade_failure_is_reported_without_overwrite(self):
        self.batch("海风", "夜航")
        self.cfg["naming"]["upgrade_mode"] = "auto"
        conflict = self.library / "L/林屿/林屿 - 海风.jpg"
        conflict.parent.mkdir()
        conflict.write_bytes(b"private")
        result = self.batch("新歌")
        self.assertEqual(result["issues"][0]["status"], "升级失败")
        self.assertEqual(conflict.read_bytes(), b"private")
        self.assertEqual(len(self.index()), 3)

    def test_source_dir_disables_upgrades(self):
        self.cfg["naming"]["upgrade_mode"] = "auto"
        self.cfg["organize"]["save_to_source_dir"] = True
        self.assertEqual(self.batch("海风", "夜航")["ok"], 2)
        self.assertFalse(self.library.exists())
        self.assertTrue((self.inputs / "林屿 - 海风.wav").is_file())

    def test_existing_schema_backfills_primary_artist_once(self):
        self.batch("海风", singer="林屿/安晴")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP INDEX idx_songs_archive")
            conn.execute("ALTER TABLE songs DROP COLUMN archive_artist")
        with closing(db.connect_db(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT archive_artist FROM songs").fetchone()[0], "林屿")
        with closing(db.connect_db(self.db)) as conn:
            self.assertEqual(conn.total_changes, 0)
