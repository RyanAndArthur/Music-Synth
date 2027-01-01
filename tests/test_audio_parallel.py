"""并行预处理资源上限和转码校验路径。"""
import unittest
from pathlib import Path
from unittest.mock import patch

import audio_tools as audio


class AudioParallelTests(unittest.TestCase):
    def test_auto_scales_with_cpu_and_reserves_capacity(self):
        for cores, encode, copy in ((None, 1, 1), (1, 1, 1), (4, 2, 2), (8, 6, 4),
                                    (12, 9, 6), (16, 12, 6), (64, 16, 6)):
            with self.subTest(cores=cores), patch.object(audio.os, "cpu_count", return_value=cores):
                self.assertEqual(audio.audio_worker_count(10000), encode)
                self.assertEqual(audio.audio_worker_count(10000, copying=True), copy)
                self.assertEqual(audio.audio_worker_count(1), 1)
                self.assertEqual(audio.audio_worker_count(0), 0)

    def test_manual_limits_are_independent_but_never_exceed_queue_length(self):
        with patch.object(audio.os, "cpu_count", return_value=4):
            self.assertEqual(audio.audio_worker_count(500, 16), 16)
            self.assertEqual(audio.audio_worker_count(500, 1), 1)
            self.assertEqual(audio.audio_worker_count(5, 16, copying=True), 5)
        for bad in (-1, 17, 3.5, "8", False, None):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                audio.audio_worker_count(20, bad)

    def test_encoder_and_decode_check_limit_nested_threads_without_changing_quality(self):
        source = audio.AudioInfo("flac", 60, 0, 48000, 2, 1)
        with (patch.object(audio, "tool_path", side_effect=Path),
              patch.object(audio.subprocess, "run") as run):
            run.return_value.returncode = 0
            audio.transcode(Path("source.flac"), Path("track.mp3"), source, 320)
            audio.verify_decode(Path("track.mp3"), source)
            audio._run("ffprobe", "-version")
        encode, verify, probe = [call.args[0] for call in run.call_args_list]
        for cmd in (encode, verify):
            self.assertIn("-xerror", cmd)
            self.assertEqual(cmd[cmd.index("-filter_threads") + 1], "1")
            boundary = cmd.index("-i")
            for args in (cmd[:boundary], cmd[boundary + 1:]):
                self.assertEqual(args[args.index("-threads:a") + 1], "1")
        self.assertIn("libmp3lame", encode)
        self.assertIn("320k", encode)
        self.assertIn("48000", encode)
        self.assertIn("0:1", encode)
        self.assertNotIn("-filter_threads", probe)
        self.assertNotIn("-threads:a", probe)
