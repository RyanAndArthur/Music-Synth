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
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app_config import DEFAULT_CONFIG
from audio_tags import read_embedded
from organize_music import run_organize_batch


def benchmark(root, args):
    src = root / "input"
    src.mkdir()
    covers = {}
    for i in range(args.songs):
        title = f"Sample{i:05d}"
        with wave.open(str(src / f"{title} - Test.wav"), "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", ""))
            f.writeframes(bytes(16000))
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
            song = {"id": title, "name": title, "duration": 1000, "artists": [{"name": "Test"}]}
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
    cfg["organize"].update(scrape_workers=args.workers, request_delay_sec=args.delay, save_cover_file=True)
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
        rows = db.execute("SELECT title FROM songs WHERE has_cover AND has_lrc AND duration_ms=1000").fetchall()
    if sorted(r[0] for r in rows) != sorted(covers):
        raise RuntimeError("SQLite 索引不完整")
    for title, image in covers.items():
        name = f"Test - {title}"
        path = root / "library" / name / (name + ".wav")
        tags = read_embedded(path)
        lyric = f"[00:00.50]{title}"
        info = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        if (tags.title != title or tags.artist != "Test" or tags.lyrics != lyric or tags.cover != image
                or info["title"] != title or path.with_suffix(".jpg").read_bytes() != image
                or path.with_suffix(".lrc").read_text(encoding="utf-8").strip() != lyric):
            raise RuntimeError(f"输出内容不符：{title}")
    if args.repeat:
        print(f"Repeat: {result['skipped']} skipped, {http_calls} HTTP requests")
    return elapsed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--songs", type=int, default=48)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--latency-ms", type=float, default=40)
    parser.add_argument("--delay", type=float, default=0.35)
    parser.add_argument("--repeat", action="store_true", help="保留原文件，仅计时第二次整理并统计模拟请求")
    args = parser.parse_args()
    if args.songs < 1 or not 1 <= args.workers <= 16 or min(args.latency_ms, args.delay) < 0:
        parser.error("歌曲数须为正整数，并发数为 1～16，延迟与间隔须非负")
    with tempfile.TemporaryDirectory() as tmp:
        elapsed = benchmark(Path(tmp), args)
    print(f"{args.songs} songs verified in {elapsed:.3f}s ({args.songs / elapsed:.2f} songs/s)")
