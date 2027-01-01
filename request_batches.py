"""合并并发的详情请求。调用方只拿到自己的 ID，仍需逐条核对录音身份。"""
from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field
from threading import Event, Lock
from typing import TypeVar

import requests

from scrape_pool import ScrapeSession

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


@dataclass
class _Window:
    ids: dict = field(default_factory=dict)
    ready: Event = field(default_factory=Event)
    result: Future = field(default_factory=Future)
    limited: bool = False
    failed: bool = False


_lock = Lock()
_waiting: dict[tuple, _Window] = {}


def batch_lookup(
    session: requests.Session, namespace: Hashable, keys: Iterable[K],
    fetch: Callable[[requests.Session, list[K]], dict[K, V]], *,
    host: str, limit: int = 50, window: float = 0.012,
) -> dict[K, V]:
    """仅同一池、主机和授权范围内共享请求。fetch 接收去重 ID，返回按 ID 索引的结果。

    首个调用者自己执行网络请求，不向已有工作队列再提交任务。等待者不持有网络名额。
    多首合并后服务漏掉的条目按原任务单独补查一次，明确空值或有歧义的 ID 应由 fetch
    返回对应键，由各自的调用者判断。
    """
    if limit < 1:
        raise ValueError("每批至少需要一个 ID")
    unique = list(dict.fromkeys(keys))
    result = {}
    for i in range(0, len(unique), limit):
        part = unique[i:i + limit]
        if isinstance(session, ScrapeSession) and session.pool.stopped():
            raise CancelledError
        if (isinstance(session, ScrapeSession) and session.pool.song_workers > 1
                and host not in session.limited_hosts and host not in session.failed_hosts
                and len(part) < limit and window > 0):
            rows = _join(session, namespace, part, fetch, host, limit, window)
        else:
            rows = fetch(session, part)
        result.update((k, rows[k]) for k in part if k in rows)
    return result


def _join(session, namespace, part, fetch, host, limit, window):
    pool = session.pool
    token = (pool, host, namespace, limit)
    with _lock:
        group = _waiting.get(token)
        if group and len(group.ids.keys() | set(part)) > limit:
            group.ready.set()
            group = None
        first = group is None
        if first:
            _waiting[token] = group = _Window()
        group.ids.update(dict.fromkeys(part))
        if len(group.ids) == limit:
            group.ready.set()

    if first:
        try:
            try:
                group.ready.wait(window)
            finally:
                # 满批时另一个调用者可能已开启下一批。发送之前必须先封闭本批。
                with _lock:
                    if _waiting.get(token) is group:
                        del _waiting[token]
            if pool.stopped():
                raise CancelledError
            rows = fetch(session, list(group.ids))
        except BaseException as exc:
            group.failed = isinstance(exc, requests.RequestException) or host in session.failed_hosts
            group.limited = host in session.limited_hosts
            group.result.set_exception(exc)
            raise
        group.failed = host in session.failed_hosts
        group.limited = host in session.limited_hosts
        group.result.set_result(rows)
    else:
        try:
            rows = group.result.result()
        finally:
            if group.failed:
                session.failed_hosts.add(host)
            if group.limited:
                session.limited_hosts.add(host)

    if pool.stopped():
        raise CancelledError
    if len(group.ids) > len(part) and not (group.failed or group.limited):
        missing = [key for key in part if key not in rows]
        if missing:
            # 不修改共享结果，避免将补查期间的失败或新增数据传给其他歌曲。
            return {**rows, **fetch(session, missing)}
    return rows
