"""首次整理的队列隔离、站点配额与停止回归。全部使用本地模拟。"""

import threading
import time
import unittest
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import closing
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import patch

import requests

from scrape_pool import ScrapePool


class FirstImportPoolTests(unittest.TestCase):
    def test_slow_source_and_its_fields_do_not_block_other_providers(self):
        running = threading.Barrier(3, timeout=5)
        release = threading.Event()

        def blocked(_):
            running.wait()
            self.assertTrue(release.wait(5))

        with closing(ScrapePool(2, 0, None)) as pool:
            owner = pool._session()

            def slow(client):
                return pool.submit_field(client, blocked).result(5)

            def fast(client):
                return pool.submit_field(client, lambda _: "ok").result(5)

            try:
                # 同一来源的两个来源线程及两个字段线程都在等待。
                jobs = [pool.submit_field(owner, slow, source=True, provider="ne") for _ in range(2)]
                running.wait()
                independent = pool.submit_field(owner, fast, source=True, provider="kg")
                self.assertEqual(independent.result(3), "ok")
            finally:
                release.set()
            for job in jobs:
                job.result(5)

    def test_multiple_queues_still_obey_global_and_host_limits(self):
        self._check_limits(workers=3, expected=3)
        self._check_limits(workers=12, expected=8)

    def _check_limits(self, workers, expected):
        with closing(ScrapePool(workers, 0, None)) as pool:
            lock = threading.Lock()
            ready, release = threading.Event(), threading.Event()
            active = peak = 0
            def get(_session, _url, **_kwargs):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                    if active == expected:
                        ready.set()
                self.assertTrue(release.wait(5))
                with lock:
                    active -= 1
                return SimpleNamespace(status_code=200, headers={})
            def fetch(client):
                return client.get("https://same.invalid/test?q=secret")
            with patch.object(requests.Session, "get", get):
                try:
                    jobs = [
                        pool.submit_field(pool._session(), fetch, provider=provider, source=source)
                        for _ in range(3)
                        for provider in ("ne", "kg", "qq")
                        for source in (False, True)
                    ]
                    self.assertTrue(ready.wait(5))
                finally:
                    release.set()
                for job in jobs:
                    self.assertEqual(job.result(5).status_code, 200)
            self.assertEqual(peak, expected)
            self.assertEqual(list(pool.host_stats), ["same.invalid"])
            self.assertEqual(pool.host_stats["same.invalid"]["requests"], len(jobs))
            self.assertGreater(pool.host_stats["same.invalid"]["network_s"], 0)
    def test_cancellation_releases_producers_and_does_not_run_waiting_jobs(self):
        stop = threading.Event()
        entered, release = threading.Event(), threading.Event()

        def occupy(_):
            entered.set()
            self.assertTrue(release.wait(5))

        with closing(ScrapePool(1, 0, stop)) as pool, ThreadPoolExecutor(1) as producer:
            owner = pool._session()
            try:
                first = pool.submit_field(owner, occupy, provider="ne")
                self.assertTrue(entered.wait(5))
                pending = [pool.submit_field(owner, lambda _: self.fail("停止后仍在运行"), provider="ne")
                           for _ in range(2)]
                blocked = producer.submit(pool.submit_field, owner, occupy, provider="ne")
                stop.set()
                with self.assertRaises(CancelledError):
                    blocked.result(3)
            finally:
                release.set()
            first.result(5)
            for job in pending:
                with self.assertRaises(CancelledError):
                    job.result(5)

    def test_retry_after_http_date_and_close_keep_caller_event_clear(self):
        stop = threading.Event()
        pool = ScrapePool(2, 0, stop)
        now = 1800000000
        reply = SimpleNamespace(status_code=429, headers={"Retry-After": formatdate(now + 120, usegmt=True)})
        before = time.monotonic()
        waiting = threading.Event()
        wait = stop.wait

        def pause(seconds):
            waiting.set()
            return wait(seconds)

        def fetch(session):
            return session.get("https://one.invalid/")

        with patch.object(requests.Session, "get", return_value=reply) as get:
            try:
                with patch("scrape_pool.time.time", return_value=now):
                    self.assertIs(fetch(pool._session()), reply)
                self.assertGreaterEqual(pool.cooldown["one.invalid"], before + 120)
                self.assertEqual(pool.host_stats["one.invalid"]["throttles"], 1)
                with patch.object(stop, "wait", pause):
                    # 新曲目在同一主机退避。即使外部停止事件为空，close 也能中断退避。
                    future = pool.submit(lambda _, client: fetch(client), 0)
                    self.assertTrue(waiting.wait(5))
                    pool.close()
            finally:
                pool.close()
            self.assertFalse(stop.is_set())
            with self.assertRaises(requests.RequestException):
                future.result(1)
            self.assertEqual(get.call_count, 1)
            self.assertEqual(pool.requests_made, 1)
            self.assertGreater(pool.host_stats["one.invalid"]["quota_wait_s"], 0)

    def test_bounded_prefetch_survives_one_stalled_song_and_keeps_order(self):
        release, prefetched = threading.Event(), threading.Event()
        queued = []
        with closing(ScrapePool(32, 0, None)) as pool:
            def run(index, _session):
                if index == 0:
                    self.assertTrue(release.wait(5))
                elif index == 255:
                    prefetched.set()
                return index

            def dispatch(index):
                queued.append(index)
                return pool.submit(run, index)

            jobs = pool.scheduled(range(500), dispatch)
            try:
                _, first = next(jobs)
                self.assertTrue(prefetched.wait(5))
                self.assertEqual(queued, list(range(256)))
            finally:
                release.set()
            self.assertEqual(first.result(5), 0)
            self.assertEqual([f.result(5) for _, f in jobs], list(range(1, 500)))

    def test_album_cache_is_bounded_and_independent_of_song_requests(self):
        small = SimpleNamespace(status_code=200, headers={}, content=b"x" * (16 * 1024),
                                json=lambda: {"data": {"publishtime": "2020"}})
        large = SimpleNamespace(status_code=200, headers={}, content=small.content+b"x", json=small.json)
        url = "http://mobilecdn.kugou.com/api/v3/album/info"
        with (closing(ScrapePool(4, 0, None)) as pool,
              patch.object(requests.Session, "get", return_value=small) as get):
            client = pool._session()
            for i in range(513):
                client.get_json(url, params={"albumid": i})
            for i in range(400):
                client.get_json("https://other.invalid/search", params={"song": i})
            self.assertEqual((len(pool._albums), len(pool._json)), (512, 256))
            get.reset_mock()
            client.get_json(url, params={"albumid": 1})
            get.assert_not_called()
            client.get_json(url, params={"albumid": 0})
            get.assert_called_once()
            get.return_value = large
            for _ in range(2):
                client.get_json(url, params={"albumid": 999})
            self.assertEqual(get.call_count, 3)
            with patch("scrape_pool.time.monotonic", return_value=time.monotonic() + 301):
                client.get_json(url, params={"albumid": 1})
            self.assertEqual(get.call_count, 4)
        self.assertFalse(pool._albums)

    def test_early_close_interrupts_archive_worker_waiting_for_cooled_source(self):
        stop = threading.Event()
        with closing(ScrapePool(2, 0, stop)) as pool, ThreadPoolExecutor(1) as closer:
            pool.cooldown["cool.invalid"] = time.monotonic() + 120
            waiting = threading.Event()
            first = Future()
            later = pool.submit(lambda _, session: session.get("https://cool.invalid"), 1)
            real_result = later.result

            def wait_for_lookup():
                waiting.set()
                return real_result()

            jobs = pool.prepared(iter([(0, first), (1, later)]), 2, lambda _i, _song, value: value)
            with patch.object(later, "result", wait_for_lookup):
                _, ready = next(jobs)
                first.set_result("done")
                try:
                    self.assertTrue(waiting.wait(5))
                    self.assertEqual(ready.result(5), "done")
                    closer.submit(jobs.close).result(3)
                    self.assertFalse(stop.is_set())
                finally:
                    stop.set()
