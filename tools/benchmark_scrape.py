"""离线测量批量刮削。仅模拟 HTTP，输入、输出和 SQLite 均使用临时目录。"""
import argparse
import copy
import io
import json
import sqlite3
import sys
import tempfile
import time
import wave
from contextlib import closing
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch

import requests
from mutagen.id3 import ID3
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app_config import DEFAULT_CONFIG, MAX_SCRAPE_WORKERS
from audio_tags import read_embedded
from audio_tools import MAX_AUDIO_WORKERS
from organize_music import run_organize_batch


def benchmark(root, args):
    src = root / "input"
    src.mkdir()
    covers = {}
    duration = args.seconds * 1000
    channels, rate = (2, 44100) if args.compress else (1, 8000)
    silence = bytes(channels * 2 * rate)
    for i in range(args.songs):
        title = f"Sample{i:05d}"
        with wave.open(str(src / f"{title} - Test.wav"), "wb") as f:
            f.setparams((channels, 2, rate, 0, "NONE", ""))
            for _ in range(args.seconds):
                f.writeframesraw(silence)
        img = io.BytesIO()
        Image.new("RGB", (256, 256), (i * 53) % 2**24).save(img, "JPEG")
        covers[title] = img.getvalue()

    http_calls = 0
    counter_lock = Lock()

    def fake_get(session, url, params=None, **kwargs):
        nonlocal http_calls
        with counter_lock:
            http_calls += 1
        time.sleep(args.latency_ms / 1000)
        if url.endswith("/search/get/web"):
            title = params["s"].split()[0]
            song = {"id": title, "name": title, "duration": duration, "artists": [{"name": "Test"}]}
            data = {"result": {"songs": [song]}}
        elif url.endswith("/song/detail/"):
            data = {"songs": [{"album": {"picUrl": f"https://cover.invalid/{params['id']}"}}]}
        elif url.endswith("/song/lyric"):
            data = {"lrc": {"lyric": f"[00:00.50]{params['id']}"}}
        elif url.endswith("/discovery/simiPlaylist"):
            data = {"playlists": [{"tags": ["流行"]}]}
        elif url.endswith("/search/song"):
            data = {"data": {"info": []}}
        elif url.startswith("https://cover.invalid/"):
            return SimpleNamespace(status_code=200, headers={"Content-Type": "image/jpeg"},
                                   content=covers[url.rsplit("/", 1)[1]])
        else:
            raise AssertionError(url)
        return SimpleNamespace(status_code=200, json=lambda: data)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["organize"].update(scrape_workers=args.workers, request_delay_sec=args.delay,
                           audio_workers=args.audio_workers, parallel_sources=args.parallel_sources,
                           save_cover_file=True, compress_audio=args.compress)
    with patch.object(requests.Session, "get", fake_get):
        if args.repeat:
            cfg["organize"]["move_source"] = False
            first = run_organize_batch(cfg, root)
            if first["ok"] != args.songs:
                raise RuntimeError(first["rows"])
            http_calls = 0
        start = time.perf_counter()
        result = run_organize_batch(cfg, root)
        elapsed = time.perf_counter() - start

    expected = "skipped" if args.repeat else "ok"
    if result["total"] != args.songs or result[expected] != args.songs:
        raise RuntimeError(result["rows"])
    with closing(sqlite3.connect(root / "library.db")) as db:
        rows = db.execute("SELECT title FROM songs WHERE has_cover AND has_lrc AND duration_ms=?", (duration,)).fetchall()
    if sorted(r[0] for r in rows) != sorted(covers):
        raise RuntimeError("SQLite 索引不完整")
    for title, image in covers.items():
        name = f"Test - {title}"
        path = root / "library" / name / (name + (".mp3" if args.compress else ".wav"))
        lyric = f"[00:00.50]{title}"
        info = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        if args.compress:
            tags = ID3(path)
            actual = str(tags["TIT2"]), str(tags["TPE1"]), tags.getall("USLT")[0].text, tags.getall("APIC")[0].data
        else:
            tags = read_embedded(path)
            actual = tags.title, tags.artist, tags.lyrics, tags.cover
        if (actual != (title, "Test", lyric, image) or info["title"] != title or path.with_suffix(".jpg").read_bytes() != image
                or path.with_suffix(".lrc").read_text(encoding="utf-8").strip() != lyric):
            raise RuntimeError(f"输出内容不符：{title}")
    if args.repeat and (http_calls or result["local_skips"] != args.songs):
        raise RuntimeError("本地复查未命中全部曲目")
    if args.compress and not args.repeat and result["transcoded"] != args.songs:
        raise RuntimeError("未转码全部曲目")
    print(f"Local skips: {result['local_skips']}, transcoded: {result['transcoded']}, simulated HTTP: {http_calls}")
    return elapsed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--songs", type=int, default=48)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--audio-workers", type=int, default=0, choices=range(MAX_AUDIO_WORKERS + 1))
    parser.add_argument("--parallel-sources", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--latency-ms", type=float, default=40)
    parser.add_argument("--delay", type=float, default=0.35)
    parser.add_argument("--seconds", type=int, default=1, help="每首静音样本的秒数")
    parser.add_argument("--compress", action="store_true", help="生成双声道 WAV 并实际转码、回读校验 MP3，需 FFmpeg")
    parser.add_argument("--repeat", action="store_true", help="保留原文件，仅计时第二次整理并统计模拟请求")
    args = parser.parse_args()
    if min(args.songs, args.seconds) < 1 or not 1 <= args.workers <= MAX_SCRAPE_WORKERS or min(args.latency_ms, args.delay) < 0:
        parser.error(f"歌曲数和时长须为正整数，并发数为 1～{MAX_SCRAPE_WORKERS}，延迟与间隔须非负")
    with tempfile.TemporaryDirectory() as tmp:
        elapsed = benchmark(Path(tmp), args)
    print(f"{args.songs} songs verified in {elapsed:.3f}s ({args.songs / elapsed:.2f} songs/s)")
