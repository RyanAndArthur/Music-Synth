"""五源首次入库的端到端离线对照。传输层全部模拟，真实执行匹配、写入和回读。

python tools/benchmark_first_import.py --project ../v1.1.7 --compare . --songs 10000 --latency-ms 25
每 100 首中，40 首按专辑、30 首按歌手、30 首混放。QQ 首选，网易云和酷狗
交叉补充，LRCLIB 缺歌词时查询，iTunes 缺曲风时查询。每次使用独立进程、
空数据库和临时目录。计时仅含批处理，回读失败或对照结果不一致时退出非零。
"""

import argparse
import base64
import copy
import hashlib
import json
import math
import multiprocessing
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import requests


def need_genre(i):
    # 对照按原有 20 次/分钟限额执行，仅安排 10 首以内需要补查。
    return i < 1000 and i % 100 == 2


def auxiliary(rows, host, path, params):
    """返回请求类型和合成响应。每个来源均可为最终结果提供独有信息。"""
    if host == "music.163.com" and "detail" in path:
        ids = json.loads(params["ids"])
        songs = []
        for code in reversed(ids):
            album = rows[f"Tune{int(code) - 10000:05d}"]["album_name"]
            songs.append({"id": int(code), "album": {"name": album, "publishTime": 1614896000000}})
        return "ne.detail", {"songs": songs}
    query = next((params[k] for k in ("s", "keyword", "q", "term") if k in params), None)
    if query:
        i = int(re.search(r"Tune(\d+)", query)[1])
    elif "albumid" in params:
        i = (int(params["albumid"]) - 1) * 10
    else:
        i = int(params.get("id") or params["songid"]) - 10000
    title, code = f"Tune{i:05d}", 10000 + i
    row = rows[title]
    artist, album = row["singer_name"], row["album_name"]
    seconds = row["song_play_time"]
    lyric = "[00:00.50]Sample " + row["song_mid"]
    if host == "music.163.com":
        if "/search/" in path:
            item = {
                "id": code,
                "name": title,
                "artists": [{"name": artist}],
                "duration": seconds * 1000,
                "album": {"name": album},
            }
            return "ne.search", {"result": {"songs": [item]}}
        if "lyric" in path:
            return "ne.lyric", {"lrc": {"lyric": lyric if i % 10 else ""}}
        if "simiPlaylist" in path:
            return "ne.style", {"playlists": [{"tags": ["摇滚"] if i % 4 == 1 else []}]}
    if host == "mobilecdn.kugou.com":
        if "album" in path:
            return "kg.album", {"data": {"publishtime": "2021"}}
        item = {
            "songname": title,
            "singername": artist,
            "duration": seconds,
            "album_name": album,
            "hash": str(code),
            "album_id": row["album_id"],
            "trans_param": {"language": "EN"},
        }
        return "kg.search", {"data": {"info": [item]}}
    if host == "krcs.kugou.com":
        candidate = {"id": code, "accesskey": "dummy", "duration": seconds * 1000}
        return "kg.lyric_search", {"candidates": [candidate] if i % 20 else []}
    if host == "lyrics.kugou.com":
        return "kg.lyric_download", {"content": base64.b64encode(lyric.encode()).decode()}
    if host == "lrclib.net":
        return "lr.lyric", [
            {
                "trackName": title,
                "artistName": artist,
                "albumName": album,
                "duration": seconds,
                "id": code,
                "syncedLyrics": lyric,
            }
        ]
    if host == "itunes.apple.com":
        item = {
            "trackName": title,
            "artistName": artist,
            "collectionName": album,
            "trackId": code,
            "trackTimeMillis": seconds * 1000,
            "primaryGenreName": "Folk",
            "releaseDate": "2021-01",
        }
        return "it.genre", {"results": [item]}
    raise AssertionError(f"未模拟的来源 {host}{path}")


def transport(sim, rows, images, latency, calls):
    qq_send = sim.transport(rows, images, latency, calls)
    lock = Lock()

    def send(session, request, **kwargs):
        url = urlsplit(request.url)
        params = dict(parse_qsl(url.query))
        if url.hostname in ("qplaycloud.y.qq.com", "y.gtimg.cn"):
            response = qq_send(session, request, **kwargs)
            if params.get("opi_cmd") == sim.qq._LYRIC and int(params["song_mid"][1:]) % 5 == 0:
                response._content = b'{"ret":0,"song_lyric":""}'
            return response
        key, payload = auxiliary(rows, url.hostname, url.path, params)
        with lock:
            calls[key] += 1
        time.sleep(latency / 1000)
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(payload).encode()
        return response

    return send


def verify(sim, root, rows, images, filenames):
    digest = hashlib.sha256()
    lyrics = Counter()
    pending = set(rows)
    with closing(sqlite3.connect(root / "library.db")) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise AssertionError("SQLite 完整性检查失败")
        for record in db.execute("SELECT * FROM songs ORDER BY title"):
            title = record["title"]
            pending.remove(title)
            row = rows[title]
            i = int(title[4:])
            artist, album, mid = row["singer_name"], row["album_name"], row["song_mid"]
            audio = Path(record["audio_path"])
            tags = sim.read_embedded(audio)
            doc = json.loads(Path(record["info_path"]).read_text(encoding="utf-8"))
            lrc = Path(record["lrc_path"]).read_text(encoding="utf-8-sig").strip()
            code = str(i + 10000)
            ids = {"qq": mid, "ne": code, "kg": code}
            if i % 20 == 0:
                ids["lr"] = code
            if need_genre(i):
                ids["it"] = code
            source = "QQMusic" if i % 5 else "NetEase" if i % 10 else "Kugou" if i % 20 else "LRCLIB"
            lyrics[source] += 1
            styles = ["民谣"] if need_genre(i) else ["Folk", "摇滚" if i % 4 == 1 else "流行"]
            if not (
                doc["original_filename"] == filenames[title]
                and doc["source_id"] == mid
                and doc["source_ids"] == ids
                and doc["source"] == record["source"] == "QQMusic"
                and doc["title"] == tags.title == title
                and tags.artist == doc["artist"] == record["artist"] == artist
                and tags.album == doc["album"] == record["album"] == album
                and tags.year == doc["release_year"] == record["release_year"] == "2021"
                and record["language"] == doc["language"] == "EN"
                and styles == doc["styles"] == json.loads(record["styles"])
                and all(style in tags.genre for style in styles)
                and tags.duration_ms == record["duration_ms"] == doc["duration_ms"] == row["song_play_time"] * 1000
                and tags.cover == images[album] == audio.with_suffix(".jpg").read_bytes()
                and doc["lyric_source"] == record["lyric_source"] == source
                and doc["has_synced_lyrics"]
                and doc["plain_lyrics"] == record["plain_lyrics"] == "Sample " + mid
                and tags.lyrics.strip() == lrc == "[00:00.50]Sample " + mid
            ):
                raise AssertionError(f"身份、资料、来源 ID、封面或歌词不符 {title}: {doc}")
            # 排除系统时间、临时路径以及封装器的文件大小。两个进程仍独立核对每首预期值。
            for key in ("updated_at", "audio_size", "original_mtime_ns"):
                doc.pop(key, None)
            digest.update(json.dumps([doc, tags.genre, lrc], sort_keys=True).encode())
            digest.update(hashlib.sha256(tags.cover).digest())
    if pending:
        raise AssertionError(f"有 {len(pending)} 首未入库")
    return digest.hexdigest(), lyrics


def trial(project, args):
    sys.path.insert(0, str(project))
    from tools import benchmark_qq as sim
    from version import __version__

    cfg = copy.deepcopy(sim.DEFAULT_CONFIG)
    sources = [dict(sim.PROVIDERS[key], enabled=True) for key in ("qq", "ne", "kg", "lr", "it")]
    sources[3]["when"] = "lyrics"
    cfg["organize"].update(
        scrape_workers=args.workers, request_delay_sec=args.delay, save_cover_file=True, scrape_sources=sources
    )
    fake = SimpleNamespace(app_id="12345", app_key="dummy", device_id="local", client_ip="192.0.2.1")
    calls = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        rows, images, filenames = sim.create(root, args.songs)
        for i, row in enumerate(rows.values()):
            if need_genre(i):
                row["genre"] = ""
        with (
            patch.object(requests.Session, "send", transport(sim, rows, images, args.latency_ms, calls)),
            patch.object(sim.qq_credentials, "load_credentials", return_value=fake),
        ):
            start, cpu = time.perf_counter(), time.process_time()
            result = sim.run_organize_batch(cfg, root)
            elapsed, used = time.perf_counter() - start, time.process_time() - cpu
            peak = sim.peak_mib()
        if (
            result["ok"] != args.songs
            or result["http_requests"] != sum(calls.values())
            or result["catalog_hits"]
            or result["local_skips"]
        ):
            raise AssertionError((result["ok"], result["http_requests"], calls, result["issues"][:2]))
        digest, lyrics = verify(sim, root, rows, images, filenames)
        return {
            "version": __version__,
            "songs": args.songs,
            "workers": args.workers,
            "latency_ms": args.latency_ms,
            "delay": args.delay,
            "wall_s": round(elapsed, 4),
            "cpu_s": round(used, 4),
            "avg_cores": round(used / elapsed, 4),
            "peak_mib": round(peak, 2),
            "grouped": result["group_hits"],
            "verified": result["ok"],
            "sha256": digest,
            "lyric_sources": lyrics,
            "requests": sum(calls.values()),
            "calls": calls,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--songs", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--latency-ms", type=float, default=25)
    parser.add_argument("--delay", type=float, default=0.35)
    args = parser.parse_args()
    if (
        args.songs < 100
        or args.songs % 100
        or not 1 <= args.workers <= 64
        or not all(math.isfinite(v) and v >= 0 for v in (args.latency_ms, args.delay))
    ):
        parser.error("每组 100 首，歌曲数须为 100 的正整数倍，并发 1 至 64 路，延迟不能为负")
    reports = []
    for project in filter(None, (args.project, args.compare)):
        project = project.resolve()
        if not (project / "tools" / "benchmark_qq.py").is_file():
            parser.error(f"项目目录需要包含 tools/benchmark_qq.py：{project}")
        with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
            report = pool.submit(trial, project, args).result()
            print(json.dumps(report), flush=True)
            reports.append(report)
    if args.compare:
        before, after = reports
        if before["sha256"] != after["sha256"]:
            raise SystemExit("两版逐首资料摘要不同，不能计算等质量提速")
        print(
            json.dumps(
                {
                    "saved": before["requests"] - after["requests"],
                    "speedup": round(before["wall_s"] / after["wall_s"], 3),
                }
            )
        )
