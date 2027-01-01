"""批量检索的线程池。每个线程独享连接，调用方按原顺序取结果。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from typing import Any, TypeVar
from urllib.parse import urlsplit

import requests

T = TypeVar("T")
R = TypeVar("R")
Cover = tuple[bytes, str]


class ScrapeSession(requests.Session):
    def __init__(self, pool: ScrapePool, ready_at: float):
        super().__init__()
        self.pool = pool
        self.ready_at = ready_at
        self.limited_hosts: set[str | None] = set()
        self.failed_hosts: set[str | None] = set()
        self.started = False
        self.requests_made = 0
        self.request_seconds = 0.0

    def begin_lookup(self) -> None:
        """本地查重不必排队，也不改变前一次联网检索留下的等待时间。"""
        if self.pool.stop.wait(max(0, self.ready_at - time.monotonic())):
            raise CancelledError
        self.started = True

    def get(self, url, **kwargs):
        host = urlsplit(url).hostname
        # 先排本站的队，再取全局名额。慢站、配额等待及重试均不占用其他站点的名额。
        gate = self.pool.host_gate(host)
        retry = True
        while True:
            with gate, self.pool.request_slots:
                if self.pool.stop.is_set():
                    raise requests.RequestException("已停止检索")
                with self.pool.lock:
                    now = time.monotonic()
                    if host in self.limited_hosts:
                        raise requests.RequestException("音源限流，本首跳过该站点")
                    wait = self.pool.cooldown.get(host, 0) - now
                    if wait <= 0:
                        wait = self.pool.quota_wait(host, now)
                if wait <= 0:
                    started = time.monotonic()
                    try:
                        response = super().get(url, **kwargs)
                    except requests.RequestException:
                        self.failed_hosts.add(host)
                        raise
                    finally:
                        self.requests_made += 1
                        self.request_seconds += time.monotonic() - started
                    headers = getattr(response, "headers", {})
                    if host == "coverartarchive.org" and response.status_code == 404:
                        return response
                    if response.status_code == 429:
                        self._back_off(host, headers.get("Retry-After", "3"))
                    if response.status_code in (502, 503, 504) and retry and not headers.get("Retry-After"):
                        retry = False
                        wait = 0.5
                    else:
                        if response.status_code >= 400:
                            self.failed_hosts.add(host)
                            if response.status_code == 503 and headers.get("Retry-After"):
                                self._back_off(host, headers["Retry-After"])
                        return response
            self.pool.stop.wait(wait)

    def get_json(self, url: str, **kwargs) -> Any:
        """只共享相同参数的原始响应。每个调用方仍独立评分、选版本并校验时长。"""
        host = urlsplit(url).hostname
        key = (url, tuple(sorted(kwargs.get("params", {}).items())))

        def load():
            response = self.get(url, **kwargs)
            if host == "coverartarchive.org" and response.status_code == 404:
                return {"images": []}, 0
            if response.status_code >= 400:
                raise requests.RequestException("检索请求未成功")
            try:
                # 优先按 JSON 的 Unicode 编码读取，避免为无字符集的响应逐字节猜测编码。
                if isinstance(response, requests.Response) and not response.encoding:
                    try:
                        data = json.loads(response.content)
                    except (UnicodeError, ValueError):
                        data = response.json()
                else:
                    data = response.json()
            except ValueError as exc:
                raise requests.RequestException("无法读取音源响应") from exc
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict) and (str(error.get("code")) == "4" or error.get("type") == "QuotaException"):
                self._back_off(host, "5")
                raise requests.RequestException("来源请求配额暂时用尽")
            if isinstance(data, dict) and str(data.get("code")) in ("405", "429"):
                self._back_off(host, "3")
                raise requests.RequestException("音源暂时限制检索")
            if not isinstance(data, (dict, list)) or (
                isinstance(data, dict) and isinstance(data.get("result"), str)
            ):
                raise requests.RequestException("音源响应异常")
            return data, len(getattr(response, "content", b""))

        try:
            return self.pool.shared_json(key, load)
        except requests.RequestException:
            # 一起等待同一检索的其他歌曲也不能被当作明确未匹配。
            self.failed_hosts.add(host)
            raise

    def _back_off(self, host: str | None, retry_after: str) -> None:
        try:
            delay = max(1, int(retry_after))
        except (ValueError, TypeError):
            delay = 3
        with self.pool.lock:
            self.limited_hosts.add(host)
            self.pool.cooldown[host] = max(self.pool.cooldown.get(host, 0), time.monotonic() + delay)


class ScrapePool:
    def __init__(self, workers: int, delay: float, stop: threading.Event | None, *,
                 song_count: int | None = None, parallel_sources: bool = True):
        self.workers = workers
        # 一首也能使用多个空闲名额，各来源和字段始终共用用户指定的请求上限。
        self.song_workers = min(workers, song_count) if song_count is not None else workers
        self.parallel_sources = parallel_sources and workers > 1
        self.delay = delay
        self.stop = stop if stop is not None else threading.Event()
        self._owns_stop = stop is None
        self.lock = threading.Lock()
        self.request_slots = threading.BoundedSemaphore(workers)
        self.cooldown: dict[str | None, float] = {}
        self._hosts: dict[str | None, threading.BoundedSemaphore] = {}
        self._itunes: deque[float] = deque()
        self._next_request: dict[str, float] = {}
        self._pending: dict[tuple, Future] = {}
        self._json: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
        self.cache_hits = 0
        self._executor = ThreadPoolExecutor(max_workers=self.song_workers, thread_name_prefix="scrape")
        # 单曲任务可以等待自己的整组查询，不能共用同一个执行队列。
        self._groups = ThreadPoolExecutor(max_workers=min(workers, 4), thread_name_prefix="catalog")
        # 来源任务可以等待独立字段，不能和字段共用一个线程池。
        self._sources = ThreadPoolExecutor(max_workers=min(workers, 32), thread_name_prefix="source")
        self._aux = ThreadPoolExecutor(max_workers=max(1, min(workers - 1, 32)), thread_name_prefix="metadata")
        self._local = threading.local()
        self._sessions: list[ScrapeSession] = []
        self._aux_sessions: list[ScrapeSession] = []
        self._covers: dict[str, Future[Cover | None]] = {}
        self.requests_made = 0
        self.request_seconds = 0.0

    def host_gate(self, host: str | None) -> threading.BoundedSemaphore:
        with self.lock:
            if host not in self._hosts:
                self._hosts[host] = threading.BoundedSemaphore(min(self.workers, 8))
            return self._hosts[host]

    def quota_wait(self, host: str | None, now: float) -> float:
        # 调用方持锁，等待时不得占住锁或请求名额。
        gap = {"musicbrainz.org": 1.05, "api.deezer.com": 0.25}.get(host)
        if gap is not None:
            remaining = self._next_request.get(host, 0) - now
            if remaining > 0:
                return remaining
            self._next_request[host] = now + gap
            return 0
        if host != "itunes.apple.com":
            return 0
        while self._itunes and now - self._itunes[0] >= 60:
            self._itunes.popleft()
        if len(self._itunes) >= 20:
            return self._itunes[0] + 60 - now
        self._itunes.append(now)
        return 0

    def shared_json(self, key: tuple, load: Callable[[], tuple[Any, int]]) -> Any:
        with self.lock:
            cached = self._json.get(key)
            if cached and cached[0] > time.monotonic():
                self._json.move_to_end(key)
                self.cache_hits += 1
                return cached[1]
            job = self._pending.get(key)
            if job is None:
                self._pending[key] = job = Future()
                owner = True
            else:
                self.cache_hits += 1
                owner = False
        if not owner:
            return job.result()
        try:
            data, size = load()
            # 只保留小型、有效的结果。失败和空候选不妨碍后续歌曲重试。
            if isinstance(data, dict):
                positive = any(data.get(k) for k in (
                    "results", "songs", "lrc", "playlists", "candidates", "content", "recordings", "images",
                ))
                if isinstance(data.get("data"), list):
                    positive |= bool(data["data"])
                for field, rows in (("data", "info"), ("result", "songs")):
                    body = data.get(field)
                    if isinstance(body, dict):
                        positive |= bool(body.get(rows) or body.get("publishtime") or body.get("imgurl"))
            else:
                positive = bool(data)
            if positive and size <= 64 * 1024:
                with self.lock:
                    self._json[key] = (time.monotonic() + 300, data)
                    self._json.move_to_end(key)
                    if len(self._json) > 256:
                        self._json.popitem(last=False)
            job.set_result(data)
            return data
        except BaseException as exc:
            job.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self._pending[key]

    def _session(self, *, auxiliary: bool = False) -> ScrapeSession:
        session = getattr(self._local, "session", None)
        if session is None:
            with self.lock:
                # 错开首批请求，避免同一时刻向同一个站点发出全部请求。
                offset = 0 if auxiliary else min(self.delay, 0.35) * len(self._sessions) / self.song_workers
                session = ScrapeSession(self, time.monotonic() + offset)
                sessions = self._aux_sessions if auxiliary else self._sessions
                sessions.append(session)
                self._local.session = session
        return session

    def submit_field(self, owner: ScrapeSession, request: Callable[[ScrapeSession], R],
                     *, source: bool = False) -> Future[R]:
        """并发读取独立字段。复用线程私有连接，与主请求共享本首歌的限流记录。"""
        def run() -> R:
            session = self._session(auxiliary=True)
            session.limited_hosts = owner.limited_hosts
            session.failed_hosts = owner.failed_hosts
            return request(session)

        return (self._sources if source else self._aux).submit(run)

    def _run(self, fn: Callable[[T, ScrapeSession], R], item: T, group: bool = False) -> R:
        session = self._session(auxiliary=group)
        if self.stop.is_set():
            raise CancelledError
        session.limited_hosts = set()
        session.failed_hosts = set()
        session.started = False
        try:
            return fn(item, session)
        finally:
            if session.started:
                session.ready_at = time.monotonic() + self.delay

    def ordered(self, fn: Callable[[T, ScrapeSession], R], items: Sequence[T]) -> Iterator[tuple[T, Future[R]]]:
        return self.scheduled(items, lambda item: self.submit(fn, item))

    def submit(self, fn: Callable[[T, ScrapeSession], R], item: T) -> Future[R]:
        return self._executor.submit(self._run, fn, item)

    def submit_group(self, fn: Callable[[T, ScrapeSession], R], item: T) -> Future[R]:
        return self._groups.submit(self._run, fn, item, True)

    def scheduled(self, items: Sequence[T], dispatch: Callable[[T], Future[R]]) -> Iterator[tuple[T, Future[R]]]:
        # 纯本地结果不用线程切换。慢检索尚未完成时让后面的独立任务先跑，写盘仍按序。
        window = min(96, 4 * self.song_workers) if self.song_workers > 1 else 1
        pending = deque()
        for idx, item in enumerate(items):
            while len(pending) < window and idx + len(pending) < len(items) and not self.stop.is_set():
                try:
                    pending.append(dispatch(items[idx + len(pending)]))
                except Exception as exc:
                    failed = Future()
                    failed.set_exception(exc)
                    pending.append(failed)
                if pending[0].done():
                    break
            if not pending:
                return
            yield item, pending.popleft()

    def prepared(
        self, jobs: Iterator[tuple[T, Future[R]]], slots: int, prepare: Callable[[int, T, R], R],
        skip: Callable[[R], bool] | None = None,
    ) -> Iterator[tuple[T, Future[R]]]:
        """独立的音频预处理队列。只预取 slots 首，临时文件和进程数量不随曲库增大。"""
        if not slots:
            yield from jobs
            return

        def run(index: int, item: T, lookup: Future[R]) -> R:
            result = lookup.result()
            if self.stop.is_set():
                raise CancelledError
            return prepare(index, item, result)

        pending = deque()
        with ThreadPoolExecutor(max_workers=slots, thread_name_prefix="archive") as executor:
            try:
                for index, (item, lookup) in enumerate(jobs):
                    if self.stop.is_set():
                        return
                    direct = (skip is not None and lookup.done() and not lookup.cancelled()
                              and lookup.exception() is None and skip(lookup.result()))
                    pending.append((item, lookup if direct else executor.submit(run, index, item, lookup)))
                    if len(pending) >= slots or pending[0][1].done():
                        yield pending.popleft()
                while pending:
                    yield pending.popleft()
            finally:
                for _, job in pending:
                    job.cancel()

    def cover(self, url: str, download: Callable[[], Cover | None]) -> Cover | None:
        # 同一专辑只下载一次。首个线程直接下载，其他线程复用结果。
        with self.lock:
            pending = self._covers.get(url)
            if pending is None:
                future = Future()
                self._covers[url] = future
        if pending is not None:
            return pending.result()
        try:
            data = download()
        except BaseException as exc:
            with self.lock:
                future.set_exception(exc)
                del self._covers[url]
            raise
        with self.lock:
            future.set_result(data)
            if data is None or len(data[0]) > 2 * 1024 * 1024:
                del self._covers[url]
            # 在途封面可能超过缓存上限。只淘汰已完成结果，避免并行下载时丢失等待者。
            limit = min(64, max(16, self.workers * 2))
            if len(self._covers) > limit:
                finished = [k for k, v in self._covers.items() if v.done()]
                for key in finished[:-limit]:
                    del self._covers[key]
        return data

    def close(self) -> None:
        if self._owns_stop:
            self.stop.set()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._groups.shutdown(wait=True, cancel_futures=True)
        self._sources.shutdown(wait=True, cancel_futures=True)
        self._aux.shutdown(wait=True, cancel_futures=True)
        for session in self._sessions + self._aux_sessions:
            self.requests_made += session.requests_made
            self.request_seconds += session.request_seconds
            session.close()
        self._sessions.clear()
        self._aux_sessions.clear()
        self._covers.clear()
        self._json.clear()
