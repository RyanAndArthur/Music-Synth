"""批量检索的线程池。每个线程独享连接，调用方按原顺序取结果。"""
from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from typing import TypeVar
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
        self.started = False

    def begin_lookup(self) -> None:
        """本地查重不必排队，也不改变前一次联网检索留下的等待时间。"""
        if self.pool.stop.wait(max(0, self.ready_at - time.monotonic())):
            raise CancelledError
        self.started = True

    def get(self, url, **kwargs):
        host = urlsplit(url).hostname
        if host in self.limited_hosts:
            raise requests.RequestException("音源限流，本首跳过该站点")
        # 某一音源限流时，所有线程一起退避，其他音源仍可正常使用。
        while True:
            with self.pool.lock:
                wait = self.pool.cooldown.get(host, 0) - time.monotonic()
            if self.pool.stop.is_set():
                raise requests.RequestException("已停止检索")
            if wait <= 0:
                break
            self.pool.stop.wait(wait)
        response = super().get(url, **kwargs)
        if response.status_code == 429:
            self.limited_hosts.add(host)
            try:
                delay = min(60, max(1, int(response.headers.get("Retry-After", "3"))))
            except ValueError:
                delay = 3
            with self.pool.lock:
                self.pool.cooldown[host] = max(self.pool.cooldown.get(host, 0), time.monotonic() + delay)
        return response


class ScrapePool:
    def __init__(self, workers: int, delay: float, stop: threading.Event | None):
        self.workers = workers
        self.delay = delay
        self.stop = stop if stop is not None else threading.Event()
        self._owns_stop = stop is None
        self.lock = threading.Lock()
        self.cooldown: dict[str | None, float] = {}
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scrape")
        self._local = threading.local()
        self._sessions: list[ScrapeSession] = []
        self._covers: dict[str, Future[Cover | None]] = {}

    def _run(self, fn: Callable[[T, ScrapeSession], R], item: T) -> R:
        session = getattr(self._local, "session", None)
        if session is None:
            with self.lock:
                # 错开首批请求，避免同一时刻向同一个站点发出全部请求。
                offset = min(self.delay, 0.35) * len(self._sessions) / self.workers
                session = ScrapeSession(self, time.monotonic() + offset)
                self._sessions.append(session)
                self._local.session = session
        if self.stop.is_set():
            raise CancelledError
        session.limited_hosts.clear()
        session.started = False
        try:
            return fn(item, session)
        finally:
            if session.started:
                session.ready_at = time.monotonic() + self.delay

    def ordered(self, fn: Callable[[T, ScrapeSession], R], items: Sequence[T]) -> Iterator[tuple[T, Future[R]]]:
        # 限制等待写盘的结果数量，避免大曲库一次排队、缓存成千上万张封面。
        window = 2 * self.workers if self.workers > 1 else 1
        pending = deque()
        for idx, item in enumerate(items):
            while len(pending) < window and idx + len(pending) < len(items) and not self.stop.is_set():
                pending.append(self._executor.submit(self._run, fn, items[idx + len(pending)]))
            if not pending:
                return
            yield item, pending.popleft()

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
            while len(self._covers) > 16:
                key = next(k for k, v in self._covers.items() if v.done())
                del self._covers[key]
        return data

    def close(self) -> None:
        if self._owns_stop:
            self.stop.set()
        self._executor.shutdown(wait=True, cancel_futures=True)
        for session in self._sessions:
            session.close()
        self._sessions.clear()
        self._covers.clear()
