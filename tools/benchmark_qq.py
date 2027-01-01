"""QQ 音乐批量识别离线对照。拦截全部 requests 传输，不访问真实接口或本机凭据。

python tools/benchmark_qq.py --songs 1000 --workers 32 --latency-ms 20 --delay 0.35
每 100 首有 4 张未知演奏者专辑（每张 10 首）、30 首歌手目录、30 首混合目录。
两组均需补查年份，计时仅包含 run_organize_batch，报告通过逐首回读后输出。
"""
import argparse
import copy
import io
import json
import multiprocessing
import sqlite3
import sys
import tempfile
import time
import wave
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import requests
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import qq_batch
import qq_credentials
import qq_source as qq
from app_config import DEFAULT_CONFIG, MAX_SCRAPE_WORKERS
from audio_tags import read_embedded
from organize_music import run_organize_batch
from scrape_sources import PROVIDERS, QQ_URL
from tools.benchmark_live import peak_mib


def create(root, count):
    rows, images, filenames = {}, {}, {}
    for i in range(count):
        album = i // 10 + 1
        singer = album if i % 100 < 40 else i // 100 * 10 + (5 if i % 100 < 70 else 8)
        artist, title, record = f"Band{singer}", f"Tune{i:05d}", f"Record{album}"
        if i % 100 < 40:
            folder, name = record, f"{i % 10 + 1:02d}. {title}"
        elif i % 100 < 70:
            folder, name = artist, title
        else:
            folder, name = "Music", f"{artist} - {title}" if i % 2 else f"{title} - {artist}"
        path = root / "input" / folder / (name + ".wav")
        path.parent.mkdir(parents=True, exist_ok=True)
        seconds = 1 + i % 4
        with wave.open(str(path), "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", ""))
            f.writeframes(bytes(16000 * seconds))
        if record not in images:
            buf = io.BytesIO()
            Image.new("RGB", (256, 256), (album * 35171) % 2**24).save(buf, "JPEG")
            images[record] = buf.getvalue()
        filenames[title] = path.name
        rows[title] = {"song_name": title, "song_mid": f"Q{i:013d}", "singer_name": artist, "singer_id": singer,
                           "album_name": record, "album_id": album, "song_play_time": seconds, "genre": "Folk", "language": "EN",
                           "album_pic": f"https://y.gtimg.cn/{record}.jpg"}
    return rows, images, filenames


def transport(rows, images, latency, calls):
    albums, singers = defaultdict(list), defaultdict(list)
    by_mid = {r["song_mid"]: r for r in rows.values()}
    for row in rows.values():
        albums[row["album_id"]].append(row)
        singers[row["singer_id"]].append(row)
    lock = Lock()

    def send(session, request, **kwargs):
        url = urlsplit(request.url)
        params = dict(parse_qsl(url.query))
        cmd = params.get("opi_cmd", "cover")
        with lock:
            calls[cmd] += 1
        time.sleep(latency / 1000)
        response = requests.Response()
        response.status_code = 200
        if url.hostname == "y.gtimg.cn":
            response.headers["Content-Type"] = "image/jpeg"
            response._content = images[Path(url.path).stem]
            return response
        if request.url.partition("?")[0] != QQ_URL or "X-QYOPI-Sign" not in request.headers:
            raise AssertionError("模拟接口收到意外请求")
        if cmd == qq._SEARCH:
            query = params["w"]
            item = (albums[int(query.removeprefix("Record"))][0] if params["t"] == "8"
                    else next(rows[token] for token in query.split() if token in rows))
            data = {"list": [item]}
        elif cmd == qq._SINGERS:
            data = {"singer_list": [singers[int(params["query"].removeprefix("Band"))][0]]}
        elif cmd == qq._SINGER:
            data = {"songlist": singers[int(params["singer_id"])]}
        elif cmd == qq._ALBUM:
            data = {"songlist": albums[int(params["album_id"])]}
        elif cmd == qq._DETAIL:
            mids = params["song_mid"].split(",")
            if len(mids) > 50:
                raise AssertionError("详情请求超过 50 首")
            data = {"songlist": [dict(by_mid[m], public_time="2021-03-04") for m in reversed(mids)]}
        elif cmd == qq._LYRIC:
            data = {"song_lyric": "[00:00.50]Sample " + params["song_mid"]}
        else:
            raise AssertionError("模拟接口收到未知命令")
        response._content = json.dumps(dict(ret=0, **data)).encode()
        return response

    return send


def verify(root, rows, images, filenames):
    with closing(sqlite3.connect(root / "library.db")) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise AssertionError("SQLite 完整性检查失败")
        pending = set(rows)
        for record in db.execute("SELECT * FROM songs"):
            title = record["title"]
            pending.remove(title)
            row = rows[title]
            name, album, mid = row["singer_name"], row["album_name"], row["song_mid"]
            audio = Path(record["audio_path"])
            tags = read_embedded(audio)
            info = json.loads(Path(record["info_path"]).read_text(encoding="utf-8"))
            lyric = "[00:00.50]Sample " + mid
            if not (info["original_filename"] == filenames[title] and info["source_id"] == mid
                    and info["title"] == tags.title == title and tags.artist == record["artist"] == name
                    and tags.album == record["album"] == album and tags.year == record["release_year"] == "2021"
                    and record["language"] == "EN" and "Folk" in tags.genre
                    and tags.duration_ms == record["duration_ms"] == row["song_play_time"] * 1000
                    and tags.cover == images[album] == audio.with_suffix(".jpg").read_bytes()
                    and tags.lyrics.strip() == lyric == Path(record["lrc_path"]).read_text(encoding="utf-8-sig").strip()):
                raise AssertionError(f"标签、封面、歌词或索引不符 {title}")
        if pending:
            raise AssertionError("曲目未全部入库")


def trial(args, grouped):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["organize"].update(scrape_workers=args.workers, request_delay_sec=args.delay, save_cover_file=True,
                           scrape_sources=[dict(PROVIDERS["qq"], enabled=True)])
    fake = SimpleNamespace(app_id="12345", app_key="dummy", device_id="local", client_ip="192.0.2.1")
    calls = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        rows, images, filenames = create(root, args.songs)
        with (patch.object(requests.Session, "send", transport(rows, images, args.latency_ms, calls)),
              patch.object(qq_credentials, "load_credentials", return_value=fake),
              nullcontext() if grouped else patch.object(qq_batch, "groups", return_value=[])):
            start, cpu = time.perf_counter(), time.process_time()
            result = run_organize_batch(cfg, root)
            elapsed, used = time.perf_counter() - start, time.process_time() - cpu
            peak = peak_mib()
        if result["ok"] != args.songs or result["http_requests"] != sum(calls.values()):
            raise AssertionError((result["ok"], result["http_requests"], calls, result["rows"][:2]))
        verify(root, rows, images, filenames)
        return dict(grouped=grouped, **vars(args), wall_s=round(elapsed, 4), cpu_s=round(used, 4),
                    avg_cores=round(used / elapsed, 4), peak_mib=round(peak, 2), matched=result["group_hits"],
                    verified=result["ok"], requests=sum(calls.values()), calls=calls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--songs", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--latency-ms", type=float, default=20)
    parser.add_argument("--delay", type=float, default=.35)
    args = parser.parse_args()
    if args.songs < 1 or not 1 <= args.workers <= MAX_SCRAPE_WORKERS or min(args.latency_ms, args.delay) < 0:
        parser.error("歌曲数、并发数或延迟参数无效")
    reports = []
    for grouped in (False, True):
        with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
            report = pool.submit(trial, args, grouped).result()
            print(json.dumps(report), flush=True)
            reports.append(report)
    before, after = reports
    print(json.dumps({"saved": before["requests"] - after["requests"],
                          "speedup": round(before["wall_s"] / after["wall_s"], 3)}))
