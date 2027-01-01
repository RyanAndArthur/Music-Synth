"""只用模拟目录检查 QQ 音乐批量匹配的边界，不使用真实凭据。"""
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock

from qq_batch import AmbiguousAlbum, Hint, groups, identify, unknown_performer


def track(i, title="", artist="", album="", folder="input", number=0, *, mid="", filename=None):
    path = Path(folder) / f"{filename or title or i}.flac"
    return Hint(i, path, title, artist, album, number, (130 + i) * 1000, mid)


def row(i, title=None, artist="乐手", album="唱片", **changes):
    return dict({
        "song_mid": f"M{i:013d}", "song_name": title or f"作品{i}", "singer_name": artist,
        "album_name": album, "song_play_time": 130 + i, "song_version": 0,
    }, **changes)


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.stop = Event()
        self.songs = [row(i) for i in range(1, 7)]
        self.mids = {r["song_mid"]: r for r in self.songs}
        self.client.details.side_effect = lambda _, mids: [self.mids[m] for m in reversed(mids) if m in self.mids]
        self.client.singer.return_value = self.songs
        self.client.album.return_value = [self.songs]
        self.album = [track(i, folder="唱片", filename=f"{i:02d}. 作品{i}") for i in range(1, 7)]

    def match(self, hints, **opts):
        batch, = groups(hints)
        return identify(batch, self.client, None, self.stop, **opts)

    def test_known_ids_batched_by_50_and_merged_by_id(self):
        library = [row(i) for i in range(123)]
        self.mids = {r["song_mid"]: r for r in library}
        hints = [track(i, r["song_name"], "乐手", mid=r["song_mid"]) for i, r in enumerate(library)]
        batches = groups(hints)
        self.assertEqual([len(batch) for batch in batches], [50, 50, 23])
        result = {}
        for batch in batches:
            result.update(identify(batch, self.client, None, self.stop))
        self.assertEqual([result[i] for i in range(len(library))], library)
        self.assertEqual(self.client.details.call_count, 3)
        self.client.singer.assert_not_called()
        self.client.album.assert_not_called()

    def test_cached_mid_cannot_override_modified_identity_or_duration(self):
        hints = [track(i, r["song_name"], "乐手", mid=r["song_mid"]) for i, r in enumerate(self.songs, 1)]
        hints[0] = replace(hints[0], title="作品1 (Live)")
        hints[1] = replace(hints[1], artist="其他歌手")
        hints[2] = replace(hints[2], duration_ms=0)
        hints[3] = replace(hints[3], mid="invalid,mid")
        hints[4] = replace(hints[4], duration_ms=138000)
        self.assertEqual(set(self.match(hints, max_diff_ms=1000)), {6})
        self.assertNotIn("invalid,mid", self.client.details.call_args.args[1])

    def test_singer_directory_and_scattered_files_in_both_orders(self):
        directory = [track(i, folder="乐手", filename=f"作品{i}") for i in range(1, 7)]
        mixed = [track(i, filename=f"作品{i} - 乐手" if i % 2 else f"乐手 - 作品{i}") for i in range(1, 7)]
        tagged = [track(i, f"作品{i}", "乐手", folder=f"目录{i}") for i in range(1, 7)]
        lone = track(99, "孤例", "其他")
        for tracks in (directory, mixed, tagged):
            with self.subTest(folder=tracks[0].path):
                self.client.reset_mock()
                result = self.match(tracks + [lone])
                self.assertEqual([result[i]["song_mid"] for i in range(1, 7)], list(self.mids))
                self.assertEqual(self.client.singer.call_count, 1)
                self.assertEqual(self.client.singer.call_args.args, (None, "乐手"))
                self.client.album.assert_not_called()

    def test_singer_rejects_wrong_version_multiple_hits_and_missing_duration(self):
        hints = [track(i, f"作品{i}", "乐手") for i in range(1, 7)]
        self.client.singer.return_value = [
            row(1, "作品1 (Live)"), row(2, artist="其他"),
            row(3), row(3, song_mid="M9999999999999"),
            row(4, song_play_time=0), row(5), row(6),
        ]
        self.mids[row(5)["song_mid"]] = row(5, artist="不同演奏者")
        self.assertEqual(set(self.match(hints)), {6})

    def test_numbered_singer_directory_only_if_whole_catalog_matches(self):
        self.client.album.return_value = []
        hints = [track(i, folder="乐手", filename=f"{i:02d}.作品{i}") for i in range(1, 7)]
        self.assertEqual(set(self.match(hints)), set(range(1, 7)))
        self.client.singer.return_value = self.songs[:-1]
        self.assertFalse(self.match(hints))
        self.client.singer.reset_mock()
        self.assertFalse(self.match([replace(h, album="乐手") for h in hints]))
        self.client.singer.assert_not_called()

    def test_conflicting_duplicate_details_are_not_applied(self):
        self.client.details.side_effect = None
        self.client.details.return_value = [self.songs[0], row(1, artist="其他")]
        hint = track(1, "作品1", "乐手", mid=self.songs[0]["song_mid"])
        self.assertFalse(self.match([hint]))

    def test_conflicting_file_version_or_performer_prevents_batch_confirmation(self):
        hints = [track(i, f"作品{i}", "乐手") for i in range(1, 7)]
        for name in ("乐手 - 作品1 (Live)", "作品1 (Live)", "作品1（现场）", "另一个人 - 作品1", "作品1-其他乐手"):
            with self.subTest(name=name):
                conflict = replace(hints[0], path=Path(name + ".wav"))
                self.assertEqual(set(self.match([conflict] + hints[1:])), set(range(2, 7)))
                self.assertFalse(self.match([replace(conflict, mid=self.songs[0]["song_mid"])]))

    def test_folder_is_not_sufficient_when_only_some_songs_match_artist(self):
        plain = [track(i, folder="乐手", filename=f"作品{i}") for i in range(1, 7)]
        tagged = [track(i+6, f"作品{i}", "乐手", folder="另一个目录") for i in range(1, 7)]
        batches = groups(plain + tagged)
        self.assertEqual(len(batches), 2)
        self.assertEqual({tuple(h.index for h in batch) for batch in batches},
                         {tuple(range(1, 7)), tuple(range(7, 13))})
        self.client.singer.return_value = self.songs[:-1]
        self.assertFalse(self.match(plain))
        self.client.singer.return_value = self.songs
        self.mids[self.songs[0]["song_mid"]] = row(1, artist="不同歌手")
        self.assertFalse(self.match(plain))

    def test_album_without_artist_has_to_match_all_tracks_and_only_one_edition(self):
        self.client.album.return_value = [[row(i, song_play_time=200) for i in range(1, 7)], self.songs]
        result = self.match(self.album[::-1])
        self.assertEqual([result[i]["song_name"] for i in range(1, 7)], [f"作品{i}" for i in range(1, 7)])
        self.client.album.assert_called_once_with(None, "唱片")
        self.client.singer.assert_not_called()
        other = [row(i, artist="另一位演奏者", song_mid=f"N{i:013d}") for i in range(1, 7)]
        self.client.album.return_value = [other, self.songs]
        self.assertTrue(unknown_performer(groups(self.album)[0]))
        with self.assertRaises(AmbiguousAlbum):
            self.match(self.album)

    def test_inconsistent_verified_album_cannot_be_adopted_in_part(self):
        self.mids[row(3)["song_mid"]] = row(3, artist="其他人")
        with self.assertRaises(AmbiguousAlbum):
            self.match(self.album)

    def test_complete_per_track_fields_do_not_require_additional_detail_lookup(self):
        complete = [dict(item, public_time="2021-05-05", language="中文", genre="Folk",
                         album_pic="https://y.gtimg.cn/fake.jpg") for item in self.songs]
        self.client.album.return_value = [complete]
        self.assertEqual(list(self.match(self.album).values()), complete)
        self.client.details.assert_not_called()

    def test_reject_partial_album_swapped_order_duration_and_title_conflict(self):
        for edition in (
            self.songs[:-1], self.songs[::-1], [row(1, song_play_time=134), *self.songs[1:]],
            [row(1, title="作品1 伴奏"), *self.songs[1:]], [row(1, album="唱片2"), *self.songs[1:]],
        ):
            with self.subTest(edition=edition[0]["song_name"]):
                self.client.album.return_value = [edition]
                self.assertFalse(self.match(self.album))
        self.client.details.assert_not_called()

    def test_album_tag_unknown_artist_with_no_track_numbers_uses_unique_titles(self):
        hints = [track(i, f"作品{i}", "未知歌手", "唱片") for i in range(1, 7)]
        self.assertEqual(set(self.match(hints[::-1])), set(range(1, 7)))
        self.client.album.return_value = [[row(1, "作品2"), *self.songs[1:]]]
        self.assertFalse(self.match(hints))

    def test_do_not_treat_input_directory_as_artist_or_infer_a_performer_from_numbers(self):
        inputs = [track(i, f"作品{i}") for i in range(1, 8)]
        self.assertEqual(groups(inputs), [])
        self.assertEqual(groups([track(i, f"作品{i}", "乐手") for i in range(1, 4)]), [])
        anonymous = [track(i, f"Track {i}", album="唱片", number=i) for i in range(1, 7)]
        self.assertFalse(self.match(anonymous))

    def test_stop_prevents_lookup_and_detail_fanout(self):
        self.stop.set()
        self.assertFalse(self.match(self.album))
        self.client.album.assert_not_called()
        self.stop.clear()

        def stop_during_album(*_):
            self.stop.set()
            return [self.songs]

        self.client.album.side_effect = stop_during_album
        self.assertFalse(self.match(self.album))
        self.client.details.assert_not_called()
