"""空库散曲合并只使用内存中的假响应，仍走实际签名、候选与网络队列。"""
import json
import unittest
from concurrent.futures import CancelledError, Future
from contextlib import closing
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import requests

import qq_source as qq
from request_batches import batch_lookup
from scrape_pool import ScrapePool


def track(mid, **other):
    return {"song_mid": mid, "song_name": "Tune" + mid, "singer_name": "Artist", "album_name": "Record",
            "song_play_time": 150, "public_time": "2024-01-01", **other}


class ScatterTests(unittest.TestCase):
    def setUp(self):
        self.client = qq.QQClient("123", "dummy", "device", "192.0.2.1")
        self.calls = []

    def query(self, mids, reply):
        pool = self.enterContext(closing(ScrapePool(len(mids), 0, None)))
        barrier = Barrier(len(mids), timeout=5)

        def send(session, request, **kwargs):
            self.assertIn("X-QYOPI-Sign", request.headers)
            params = dict(parse_qsl(urlsplit(request.url).query))
            if params["opi_cmd"] == qq._SEARCH:
                mid = params["w"].split()[0].removeprefix("Tune")
                # 故意混合缺少时长和缺少年份的曲目，二者可共用同一个详情接口。
                result = {"list": [track(mid, public_time="", song_play_time=0 if mid == "A" else 150)]}
            else:
                self.assertEqual(params["opi_cmd"], qq._DETAIL)
                batch = params["song_mid"].split(",")
                self.calls.append(batch)
                result = reply(batch)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = json.dumps({"ret": 0, **result}).encode()
            return resp

        def together(*args, **kwargs):
            # 让线程到齐再测试，不能依赖系统在默认的毫秒级窗口内调度完全部线程。
            barrier.wait()
            kwargs.update(limit=len(mids), window=.5)
            return batch_lookup(*args, **kwargs)

        def search(mid, session):
            meta, ok = qq.search_qq("Tune" + mid + " Artist", "Tune" + mid, "Artist", session,
                                    local_duration_ms=150000, client=self.client, source={"fields": []})
            return meta, ok, session.failed_hosts, session.limited_hosts

        with patch.object(requests.Session, "send", send), patch.object(qq, "batch_lookup", together):
            jobs = [pool.submit(search, mid) for mid in mids]
            return [f.result(timeout=8) for f in jobs]

    def test_scattered_order_and_incomplete_search_fields(self):
        mids = ["A", "B", "C", "B", "D"]
        outcomes = self.query(mids, lambda batch: {"songlist": [track("other")] + [track(x) for x in reversed(batch)]})
        self.assertEqual(len(self.calls), 1)
        self.assertCountEqual(self.calls[0], set(mids))
        for mid, (meta, ok, failed, limited) in zip(mids, outcomes):
            self.assertTrue(ok and not failed and not limited)
            self.assertEqual((meta.source_id, meta.release_year, meta.duration_ms), (mid, "2024", 150000))

    def test_missing_retried_ambiguous_isolated_and_identity_rechecked(self):
        def reply(batch):
            if len(batch) > 1:
                return {"songlist": [track("A"), track("A", singer_name="Other"), track("B"),
                                      track("C", singer_name="Other"), track("E", song_play_time=260)]}
            self.assertEqual(batch, ["D"])
            return {"songlist": [track("D")]}

        results = self.query("ABCDE", reply)
        self.assertEqual([item[0].source_id if item[0] else None for item in results], [None, "B", None, "D", None])
        self.assertEqual([item[1] for item in results], [False, True, False, True, True])
        self.assertEqual(len(self.calls), 2)

    def test_one_bad_mid_cannot_prevent_others_from_resolving(self):
        def reply(batch):
            if "B" in batch:
                return {"ret": 100001}
            return {"songlist": [track(batch[0])]}

        results = self.query("ABC", reply)
        self.assertEqual([item[1] for item in results], [True, False, True])
        self.assertEqual([bool(item[2]) for item in results], [False, True, False])
        self.assertEqual(len(self.calls), 4)

    def test_permission_or_backoff_is_not_retried_by_each_song(self):
        for code in (10204, 10200):
            self.calls.clear()
            with self.subTest(code=code):
                results = self.query("ABC", lambda batch, code=code: {"ret": code})
                self.assertEqual(len(self.calls), 1)
                for meta, ok, failed, limited in results:
                    self.assertEqual((meta, ok), (None, False))
                    self.assertIn(qq._HOST, failed)
                    self.assertEqual(qq._HOST in limited, code == 10204)

    def test_existing_groups_do_not_wait_for_scattered_results(self):
        with patch.object(qq, "batch_lookup", return_value={}) as lookup:
            for workers, count, expected in ((32, 1000, .040), (32, 8, .012), (8, 1000, .012)):
                with closing(ScrapePool(workers, 0, None, song_count=count)) as pool:
                    self.client.details(pool._session(), ["A"], coalesce=True)
                    self.assertEqual(lookup.call_args.kwargs["window"], expected)
                    self.client.details(pool._session(), ["A", "B"])
                    self.assertEqual(lookup.call_args.kwargs["window"], 0)

    def test_shared_search_counts_backoff_once_but_notifies_all_songs(self):
        ready = Barrier(3, timeout=5)

        class Waiting(Future):
            def result(self, timeout=None):
                ready.wait()
                return super().result(timeout)

        def query(_, session):
            with self.assertRaises(qq.QQError):
                self.client.search(session, "same")
            return session.failed_hosts, session.limited_hosts

        def send(*args, **kwargs):
            # 只有两个等待者都复用到了这个请求，才模拟收到限流响应。
            ready.wait()
            return response

        for status in (200, 429):
            response = requests.Response()
            response.status_code = status
            response._content = b'{"ret":10204}'
            with (self.subTest(status=status), closing(ScrapePool(3, 0, None)) as pool,
                  patch("scrape_pool.Future", Waiting), patch.object(requests.Session, "send", send)):
                jobs = [pool.submit(query, n) for n in range(3)]
                for job in jobs:
                    self.assertEqual(job.result(timeout=8), ({qq._HOST}, {qq._HOST}))
                self.assertEqual(pool.host_stats[qq._HOST]["requests"], 1)
                self.assertEqual(pool.host_stats[qq._HOST]["throttles"], 1)


class WindowTests(unittest.TestCase):
    def test_single_song_or_worker_never_waits(self):
        for workers, count in ((1, 9), (6, 1)):
            with (closing(ScrapePool(workers, 0, None, song_count=count)) as pool,
                  patch("request_batches._join", side_effect=AssertionError)):
                result = batch_lookup(pool._session(), "test", ["A", "A"],
                                      lambda _, keys: {k: k for k in keys}, host="test")
                self.assertEqual(result, {"A": "A"})

    def test_batch_limits_and_scopes(self):
        calls = []
        barrier = Barrier(4, timeout=5)

        def work(n, session):
            def load(_, keys):
                calls.append((scope, keys))
                return {key: (scope, key) for key in keys}

            scope = n % 2
            ids = list(range(26)) if n < 2 else list(range(26, 51))
            barrier.wait()
            result = batch_lookup(session, scope, ids, load, host="test")
            self.assertEqual(result, {key: (scope, key) for key in ids})

        with closing(ScrapePool(4, 0, None)) as pool:
            jobs = [pool.submit(work, n) for n in range(4)]
            for future in jobs:
                future.result(timeout=8)
        self.assertTrue(all(len(ids) <= 50 for _, ids in calls))

    def test_stop_during_request_broadcasts_cancellation(self):
        with closing(ScrapePool(2, 0, None)) as pool:
            barrier = Barrier(2, timeout=5)

            def fetch(_, keys):
                pool.stop.set()
                return {}

            def work(n, session):
                barrier.wait()
                return batch_lookup(session, "test", [n], fetch, host="test", limit=2, window=.5)

            jobs = [pool.submit(work, n) for n in range(2)]
            for future in jobs:
                with self.assertRaises(CancelledError):
                    future.result(timeout=8)
