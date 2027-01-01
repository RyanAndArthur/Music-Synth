"""真实接口小批量对照，默认不联网。每次使用独立临时曲库，除明确指定的参数外沿用项目默认配置。

python tools/benchmark_live.py --live --project ../baseline --compare . --rounds 2 > results.jsonl

每轮交换先后顺序（A/B、B/A）。冷启动使用无标签静音 WAV，复查前还原完全相同的原件，
最后移走本批生成的 LRC 再补缺。每阶段使用独立进程，时间不含造样本和回读。
报告仅含元数据、校验摘要及计数，不含歌词正文、图片、原始响应或认证信息。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import multiprocessing
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import wave
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import requests
from PIL import Image

# 歌手是预期值。第四列决定文件名中是否给出歌手提示。
TRACKS = [
    ("晴天", "周杰伦", 269, True),
    ("七里香", "周杰伦", 299, False),
    ("江南", "林俊杰", 267, True),
    ("遇见", "孙燕姿", 210, False),
    ("后来", "刘若英", 341, True),
    ("童话", "光良", 243, False),
    ("稻香", "周杰伦", 223, True),
    ("演员", "薛之谦", 261, False),
    ("十年", "陈奕迅", 205, False),
    ("同桌的你", "老狼", 221, False),
    ("Yesterday", "The Beatles", 125, True),
    ("Jolene", "Dolly Parton", 162, True),
]


def make_input(folder):
    folder.mkdir()
    expected = {}
    for title, artist, seconds, hint in TRACKS:
        name = (f"{title} - {artist}" if hint else title) + ".wav"
        expected[name] = title, artist, seconds
        with wave.open(str(folder / name), "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", ""))
            f.writeframes(bytes(16000 * seconds))
    return expected


def peak_mib():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD),
                ("faults", wintypes.DWORD),
                ("peak", ctypes.c_size_t),
                ("rest", ctypes.c_size_t * 7),
            ]

        info = Counters()
        info.size = ctypes.sizeof(info)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(-1), ctypes.byref(info), info.size):
            raise ctypes.WinError()
        return info.peak / 2**20
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 1024)


def inspect_library(root, expected, durations, library="library"):
    from audio_tags import read_embedded
    from organize_music import (
        is_lrc_compatible_with_duration,
        parse_lrc_max_timestamp_ms,
    )

    songs = {}
    with closing(sqlite3.connect(root / "library.db")) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise RuntimeError("SQLite 完整性检查失败")
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT * FROM songs ORDER BY title"):
            if not Path(row["audio_path"]).is_relative_to(root / library):
                continue
            info = json.loads(Path(row["info_path"]).read_text(encoding="utf-8"))
            name = info["original_filename"]
            title, artist, seconds = expected[name]
            if name in songs:
                raise RuntimeError("同一输入被重复入库")
            tags = read_embedded(Path(row["audio_path"]))
            if tags.cover:
                with Image.open(io.BytesIO(tags.cover)) as image:
                    image.verify()
            path = Path(row["lrc_path"] or "")
            lrc = path.read_text(encoding="utf-8-sig").strip() if path.is_file() else ""
            source_ms = durations.get((row["source"], info["source_id"]))
            songs[name] = {
                "title": row["title"],
                "artist": row["artist"],
                "duration_ms": row["duration_ms"],
                "source_duration_ms": source_ms,
                "identity": (
                    tags.title == info["title"] == row["title"] == title
                    and tags.artist == info["artist"] == row["artist"] == artist
                    and tags.duration_ms == row["duration_ms"] == seconds * 1000
                    and source_ms is not None
                    and abs(source_ms - seconds * 1000) <= 10000
                ),
                "album": tags.album,
                "genre": tags.genre,
                "year": tags.year,
                "language": row["language"],
                "source": row["source"],
                "source_id": info["source_id"],
                "source_ids": info.get("source_ids", {}),
                "lyric_source": row["lyric_source"],
                "cover_sha256": hashlib.sha256(tags.cover).hexdigest() if tags.cover else "",
                "lrc_sha256": hashlib.sha256(lrc.encode()).hexdigest() if lrc else "",
                "embedded_lyrics": bool(lrc and tags.lyrics.removeprefix("\ufeff").strip() == lrc),
                "synced": bool(
                    lrc
                    and parse_lrc_max_timestamp_ms(lrc) > 0
                    and is_lrc_compatible_with_duration(lrc, tags.duration_ms, True, 10000)
                ),
            }
    return songs


@contextmanager
def mock_qq(options):
    """只模拟 QQ 的目录响应。没有歌词和封面，必须由真正的后备来源补齐。"""
    import qq_credentials
    import qq_source as qq

    sources = options["scrape_sources"]
    first = next(s for s in sources if s["kind"] == "qq")
    sources.remove(first)
    first.update(enabled=True, when="always")
    sources.insert(0, first)
    next(s for s in sources if s["kind"] == "lr")["when"] = "lyrics"
    creds = SimpleNamespace(app_id="12345", app_key="mock", device_id="offline", client_ip="192.0.2.1")
    rows = {}
    for i, (title, artist, seconds, _) in enumerate(TRACKS):
        row = dict(song_mid=f"Mock{i:03d}", song_name=title, singer_name=artist, song_play_time=seconds)
        # 保留部分缺风格的曲目，覆盖条件补查。仅有曲名、歌手、时长与模拟 ID。
        if i % 2:
            row["genre"] = "Pop"
        rows[row["song_mid"]] = row

    network = requests.Session.send

    def send(client, request, **kwargs):
        if urlsplit(request.url).hostname != urlsplit(qq.QQ_URL).hostname:
            return network(client, request, **kwargs)
        if request.url.partition("?")[0] != qq.QQ_URL or "X-QYOPI-Sign" not in request.headers:
            raise AssertionError("QQ 签名或接口地址不正确")
        params = parse_qs(urlsplit(request.url).query)
        cmd = params["opi_cmd"][0]
        if cmd == qq._SEARCH:
            term = params["w"][0].casefold()
            data = {"list": [r for r in rows.values() if r["song_name"].casefold() in term]}
        elif cmd == qq._DETAIL:
            data = {"songlist": [rows[mid] for mid in reversed(params["song_mid"][0].split(","))]}
        elif cmd == qq._LYRIC:
            data = {"song_lyric": ""}
        else:
            raise AssertionError("样本未预期的 QQ 接口")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(dict(ret=0, **data)).encode()
        return response

    with (patch.object(qq_credentials, "load_credentials", return_value=creds),
          patch.object(requests.Session, "send", send)):
        yield


def run_stage(project, root, expected, durations, workers=None, parallel_sources=None, include_deezer=False,
              library="library", simulate_qq=False):
    sys.path.insert(0, str(project))
    from app_config import DEFAULT_CONFIG
    from organize_music import SongMetadata, run_organize_batch

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["paths"]["library"] = library
    options = cfg["organize"]
    if workers is not None:
        options["scrape_workers"] = workers
    if parallel_sources is not None:
        if "parallel_sources" not in options:
            raise ValueError("此版本不支持切换多源并行")
        options["parallel_sources"] = parallel_sources
    if include_deezer:
        provider = next((s for s in options["scrape_sources"] if s["kind"] == "dz"), None)
        if not provider:
            raise ValueError("此版本不支持 Deezer")
        provider.update(enabled=True, when="always")
    original = requests.Session.get
    calls = Counter()
    elapsed_by_host = Counter()
    status = Counter()
    active = peak_http = 0
    lock = threading.Lock()
    apple = "itunes.apple.com"
    init = SongMetadata.__init__

    def observe(meta, *args, **kwargs):
        # 入库时 duration_ms 会被替换成本地时长，先按来源和 ID 记录候选原始时长。
        init(meta, *args, **kwargs)
        if meta.source and meta.source_id:
            with lock:
                durations[meta.source, meta.source_id] = meta.duration_ms

    def measured(session, url, **kwargs):
        nonlocal active, peak_http
        host = urlsplit(url).hostname
        with lock:
            calls[host] += 1
            if host == apple and calls[host] > 20:
                raise requests.RequestException("本轮 iTunes 请求超过测试预算")
            active += 1
            peak_http = max(peak_http, active)
        try:
            started = time.perf_counter()
            response = original(session, url, **kwargs)
        except requests.RequestException:
            with lock:
                status["network_error"] += 1
            raise
        finally:
            with lock:
                elapsed_by_host[host] += time.perf_counter() - started
                active -= 1
        with lock:
            status[response.status_code] += 1
        return response

    with (patch.object(requests.Session, "get", measured), patch.object(SongMetadata, "__init__", observe),
          mock_qq(options) if simulate_qq else nullcontext()):
        start, cpu = time.perf_counter(), time.process_time()
        result = run_organize_batch(cfg, root)
        elapsed, used = time.perf_counter() - start, time.process_time() - cpu
    peak = peak_mib()
    if calls[apple] > 20:
        raise RuntimeError("请求超过本轮 iTunes 测试预算，结果无效")
    songs = inspect_library(root, expected, durations, library)
    fields = (
        "identity",
        "album",
        "genre",
        "year",
        "language",
        "cover_sha256",
        "lrc_sha256",
        "embedded_lyrics",
        "synced",
    )
    return {
        "wall_s": round(elapsed, 5),
        "cpu_s": round(used, 5),
        "avg_cores": round(used / elapsed, 4),
        "peak_mib": round(peak, 2),
        "workers": options.get("scrape_workers"),
        "parallel_sources": options.get("parallel_sources"),
        "include_deezer": include_deezer,
        "mock_qq": simulate_qq,
        "peak_http": peak_http,
        "catalog_hits": result.get("catalog_hits", 0),
        "calls": sum(calls.values()),
        "hosts": calls,
        "host_seconds": {host: round(total, 4) for host, total in elapsed_by_host.items()},
        "host_stats": result.get("host_stats", {}),
        "http_status": status,
        "batch": {k: result[k] for k in ("total", "ok", "local_skips", "skipped", "missed", "errors")},
        "coverage": {key: sum(bool(song[key]) for song in songs.values()) for key in fields},
        "songs": songs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="允许调用默认元数据、歌词和封面接口")
    parser.add_argument("--cold-only", action="store_true", help="仅测试首次入库，省略复查和补缺")
    parser.add_argument("--reimport", action="store_true", help="首次入库后保留原数据库，将同一批原件导入空目标")
    parser.add_argument("--workers", type=int, help="覆盖测试项目的联网并发数")
    parser.add_argument("--parallel-sources", action=argparse.BooleanOptionalAction, default=None,
                        help="覆盖测试项目的多源并行设置")
    parser.add_argument("--include-deezer", action="store_true", help="额外对每首曲目查询 Deezer")
    parser.add_argument("--mock-qq", action="store_true", help="QQ 目录和签名用本地模拟，其他来源仍真实联网")
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--compare", type=Path, help="可选的 B 版项目根目录")
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    if not args.live:
        parser.error("联网测试需显式指定 --live")
    if args.cold_only and args.reimport:
        parser.error("--cold-only 和 --reimport 不能同时指定")
    projects = {"A": args.project.resolve()}
    if args.compare:
        projects["B"] = args.compare.resolve()
    for project in projects.values():
        if not (project / "organize_music.py").is_file():
            parser.error(f"未找到项目代码 {project}")
    # 按 Apple 参考配额，每批最多 20 次。批间冷却在计时之外。
    next_start = 0
    for trial in range(1, args.rounds + 1):
        for label in projects if trial % 2 else reversed(projects):
            project = projects[label]
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                expected = make_input(root / "originals")
                durations = {}
                stages = ("cold",) if args.cold_only else ("cold", "repeat", "refill")
                if args.reimport:
                    stages = ("cold", "reimport")
                for stage in stages:
                    shutil.copytree(root / "originals", root / "input", dirs_exist_ok=True)
                    removed = 0
                    if stage == "refill":
                        for lyric in (root / "library").rglob("*.lrc"):
                            lyric.rename(root / f"missing-{removed}.lrc")
                            removed += 1
                    time.sleep(max(0, next_start - time.monotonic()))
                    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
                        report = pool.submit(
                            run_stage, project, root, expected, durations,
                            args.workers, args.parallel_sources, args.include_deezer,
                            "new-library" if stage == "reimport" else "library",
                            args.mock_qq,
                        ).result()
                    for song in report["songs"].values():
                        durations[song["source"], song["source_id"]] = song["source_duration_ms"]
                    if report["hosts"].get("itunes.apple.com"):
                        next_start = time.monotonic() + 61
                    print(
                        json.dumps(
                            dict(round=trial, version=label, stage=stage, removed=removed, **report),
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )


if __name__ == "__main__":
    main()
