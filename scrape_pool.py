"""批量检索的线程池。每个线程独享连接，调用方按原顺序取结果。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar
from urllib.parse import urlsplit

import requests

from scrape_sources import PROVIDERS

T = TypeVar("T")
R = TypeVar("R")
Cover = tuple[bytes, str]


def _retry_seconds(value: str) -> float:
    """Retry-After 既可以是秒数，也可以是 HTTP 日期。"""
    try:
        return max(1, float(int(value)))
    except OverflowError:
        # 异常长的秒数不应让当前线程在计算截止时间时溢出。
        return float("inf")
    except (TypeError, ValueError):
        try:
            return max(1, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            return 3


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
        if self.pool.pause(max(0, self.ready_at - time.monotonic())):
            raise CancelledError
        self.started = True

    def get(self, url, **kwargs):
        host = urlsplit(url).hostname
        # 先排本站的队，再取全局名额。慢站、配额等待及重试均不占用其他站点的名额。
        gate = self.pool.host_gate(host)
        retry = True
        while True:
            with gate, self.pool.request_slots:
                if self.pool.stopped():
                    raise requests.RequestException("已停止检索")
                with self.pool.lock:
                    now = time.monotonic()
                    if host in self.limited_hosts:
                        raise requests.RequestException("音源限流，本首跳过该站点")
                    wait = self.pool.cooldown.get(host, 0) - now
                    if wait <= 0:
                        wait = self.pool.quota_wait(host, now)
                if wait <= 0:
                    # Windows 上短请求可能在同一个系统时钟刻度内完成，耗时用高分辨率计数器。
                    started = time.perf_counter()
                    try:
                        response = super().get(url, **kwargs)
                    except requests.RequestException:
                        self.failed_hosts.add(host)
                        raise
                    finally:
                        elapsed = time.perf_counter() - started
                        self.requests_made += 1
                        self.request_seconds += elapsed
                        with self.pool.lock:
                            stats = self.pool._stats(host)
                            stats["requests"] += 1
                            stats["network_s"] += elapsed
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
            before = time.perf_counter()
            stopped = self.pool.pause(wait)
            with self.pool.lock:
                self.pool._stats(host)["quota_wait_s"] += time.perf_counter() - before
            if stopped:
                raise requests.RequestException("已停止检索")

    def get_json(self, url: str, **kwargs) -> Any:
        """只共享相同参数的原始响应。每个调用方仍独立评分、选版本并校验时长。"""
        parts = urlsplit(url)
        host = parts.hostname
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
            album = host == "mobilecdn.kugou.com" and parts.path == "/api/v3/album/info"
            return self.pool.shared_json(key, load, album=album)
        except requests.RequestException:
            # 一起等待同一检索的其他歌曲也不能被当作明确未匹配。
            self.failed_hosts.add(host)
            raise

    def _back_off(self, host: str | None, retry_after: str) -> None:
        delay = _retry_seconds(retry_after)
        with self.pool.lock:
            self.limited_hosts.add(host)
            self.pool._stats(host)["throttles"] += 1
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
        # 调用方传入的停止事件可能属于下一阶段，关闭线程池不能修改该事件。
        self._closing = threading.Event()
        self.lock = threading.Lock()
        self.request_slots = threading.BoundedSemaphore(workers)
        self.cooldown: dict[str | None, float] = {}
        self._hosts: dict[str | None, threading.BoundedSemaphore] = {}
        self.host_stats: dict[str, dict[str, int | float]] = {}
        self._itunes: deque[float] = deque()
        self._next_request: dict[str, float] = {}
        self._pending: dict[tuple, Future] = {}
        self._json: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
        # 分散在不同目录的同专辑曲目共享资料，避免被大量单曲搜索和歌词挤出。
        self._albums: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
        self.cache_hits = 0
        self._executor = ThreadPoolExecutor(max_workers=self.song_workers, thread_name_prefix="scrape")
        # 单曲任务可以等待自己的整组查询，不能共用同一个执行队列。
        self._groups = ThreadPoolExecutor(max_workers=min(workers, 4), thread_name_prefix="catalog")
        # 按内置接口类型和任务层级懒建队列，用户自定义同类来源也共用队列。
        self._queues: dict[tuple[bool, str], tuple[ThreadPoolExecutor, threading.BoundedSemaphore]] = {}
        self._local = threading.local()
        self._sessions: list[ScrapeSession] = []
        self._aux_sessions: list[ScrapeSession] = []
        self._covers: dict[str, Future[Cover | None]] = {}
        self.requests_made = 0
        self.request_seconds = 0.0

    def stopped(self) -> bool:
        return self._closing.is_set() or self.stop.is_set()

    def pause(self, delay: float) -> bool:
        """等待退避或间隔时同时响应用户停止和线程池关闭，包括长时间的站点冷却。"""
        until = time.monotonic() + delay
        while delay > 0 and not self.stopped():
            if self.stop.wait(min(delay, .25)):
                return True
            delay = until - time.monotonic()
        return self.stopped()

    def _stats(self, host: str | None) -> dict[str, int | float]:
        # 在 self.lock 内调用。各线程分别累加用时，不能和批次墙钟耗时直接相加。
        return self.host_stats.setdefault(host or "", {
            "requests": 0, "network_s": 0.0, "quota_wait_s": 0.0, "throttles": 0,
        })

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

    def shared_json(self, key: tuple, load: Callable[[], tuple[Any, int]], *, album: bool = False) -> Any:
        cache, capacity, max_size = (self._albums, 512, 16 * 1024) if album else (self._json, 256, 64 * 1024)
        with self.lock:
            cached = cache.get(key)
            if cached and cached[0] > time.monotonic():
                cache.move_to_end(key)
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
            if positive and size <= max_size:
                with self.lock:
                    cache[key] = (time.monotonic() + 300, data)
                    cache.move_to_end(key)
                    if len(cache) > capacity:
                        cache.popitem(last=False)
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

    def _queue(self, source: bool, provider: str) -> tuple[ThreadPoolExecutor, threading.BoundedSemaphore]:
        with self.lock:
            key = (source, provider)
            if self.stopped():
                raise CancelledError
            if key not in self._queues:
                # 单曲可等来源，来源可等字段。两个层级要分开，即使同一个站点也不能互等。
                # QQ 和网易云可以合并一批 ID 查询详情，留出足够参与合并的来源任务。
                width = min(self.workers, 32 if source and provider in {"qq", "ne"} else 8)
                prefix = ("source-" if source else "metadata-") + (provider or "other")
                executor = ThreadPoolExecutor(max_workers=width, thread_name_prefix=prefix)
                # 覆盖每个在途曲目向同一站点同时补词和补风格，避免自定义来源无限堆积。
                capacity = threading.BoundedSemaphore(2 * self.workers + width)
                self._queues[key] = executor, capacity
            return self._queues[key]

    def submit_field(self, owner: ScrapeSession, request: Callable[[ScrapeSession], R],
                     *, source: bool = False, provider: str = "") -> Future[R]:
        """并发读取独立字段。复用线程私有连接，与主请求共享本首歌的限流记录。"""
        provider = provider or getattr(self._local, "provider", "")
        if provider not in PROVIDERS:
            provider = ""
        # 入队时绑定本首的记录。主任务异常退出后，工作线程可能已经开始下一首。
        limited, failed = owner.limited_hosts, owner.failed_hosts

        def run() -> R:
            if self.stopped():
                raise CancelledError
            self._local.provider = provider
            session = self._session(auxiliary=True)
            session.limited_hosts = limited
            session.failed_hosts = failed
            return request(session)

        executor, capacity = self._queue(source, provider)
        while not capacity.acquire(timeout=.1):
            if self.stopped():
                raise CancelledError
        try:
            if self.stopped():
                raise CancelledError
            job = executor.submit(run)
        except BaseException:
            capacity.release()
            raise
        job.add_done_callback(lambda _: capacity.release())
        return job

    def _run(self, fn: Callable[[T, ScrapeSession], R], item: T, group: bool = False) -> R:
        session = self._session(auxiliary=group)
        if self.stopped():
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
        # 检索可前推至多 8 轮，长尾任务不会让其余线程在首轮后闲置。
        # 大批曲库也只保留有界的待交付结果。音频副本仍单独受下方 slots 限制。
        window = min(256, 8 * self.song_workers) if self.song_workers > 1 else 1
        pending = deque()
        for idx, item in enumerate(items):
            while len(pending) < window and idx + len(pending) < len(items) and not self.stopped():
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
            if self.stopped():
                raise CancelledError
            return prepare(index, item, result)

        pending = deque()
        with ThreadPoolExecutor(max_workers=slots, thread_name_prefix="archive") as executor:
            try:
                for index, (item, lookup) in enumerate(jobs):
                    if self.stopped():
                        return
                    direct = (skip is not None and lookup.done() and not lookup.cancelled()
                              and lookup.exception() is None and skip(lookup.result()))
                    pending.append((item, lookup if direct else executor.submit(run, index, item, lookup)))
                    if len(pending) >= slots or pending[0][1].done():
                        yield pending.popleft()
                while pending:
                    yield pending.popleft()
            except BaseException:
                # 提前关闭迭代器时，预处理线程可能正在等一首处于长时间冷却的检索。
                # 先打断退避，再退出预处理线程池，否则外层 close 无法执行。
                self._closing.set()
                raise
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
        self._closing.set()
        if self._owns_stop:
            self.stop.set()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._groups.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            queues = list(self._queues.values())
            self._queues.clear()
        for executor, _ in queues:
            executor.shutdown(wait=True, cancel_futures=True)
        for session in self._sessions + self._aux_sessions:
            self.requests_made += session.requests_made
            self.request_seconds += session.request_seconds
            session.close()
        self._sessions.clear()
        self._aux_sessions.clear()
        self._covers.clear()
        self._json.clear()
        self._albums.clear()
