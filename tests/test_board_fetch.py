import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "skills", "job-pipeline", "scripts"))
import fetch_jobs as fj  # noqa: E402

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)


def http_err(code, retry_after=None):
    hdrs = {"Retry-After": retry_after} if retry_after else {}
    return urllib.error.HTTPError("http://x", code, "err", hdrs, None)


class Resp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return io.BytesIO(json.dumps(self.body).encode())

    def __exit__(self, *a):
        pass


class RetryTests(unittest.TestCase):
    def test_retries_429_then_succeeds_and_honours_retry_after(self):
        calls, sleeps = [], []

        def opener(req, timeout):
            calls.append(1)
            if len(calls) < 3:
                raise http_err(429, "7")
            return Resp({"ok": True})

        self.assertEqual(fj.http_json("http://x", opener=opener, sleep=sleeps.append), {"ok": True})
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [7.0, 7.0])

    def test_404_is_not_retried(self):
        calls = []

        def opener(req, timeout):
            calls.append(1)
            raise http_err(404)

        with self.assertRaises(urllib.error.HTTPError):
            fj.http_json("http://x", opener=opener, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)

    def test_gives_up_after_retries(self):
        calls = []

        def opener(req, timeout):
            calls.append(1)
            raise http_err(429)

        with self.assertRaises(urllib.error.HTTPError):
            fj.http_json("http://x", retries=2, opener=opener, sleep=lambda s: None)
        self.assertEqual(len(calls), 3)

    def test_network_error_retried(self):
        calls = []

        def opener(req, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise TimeoutError("slow")
            return Resp([1])

        self.assertEqual(fj.http_json("http://x", opener=opener, sleep=lambda s: None), [1])


class CollectTests(unittest.TestCase):
    def cfg(self, state_path):
        return {"companies": [{"name": "good", "ats": "ashby"}, {"name": "gone", "ats": "ashby"},
                              {"name": "busy", "ats": "ashby"}],
                "title_include": [], "board_state_file": state_path}

    def fetcher(self, url):
        if "/gone" in url:
            raise http_err(404)
        if "/busy" in url:
            raise http_err(429)
        return {"jobs": [{"id": "1", "title": "SRE", "location": "Remote", "isRemote": True, "isListed": True}]}

    def run_collect(self, state_path, now=NOW):
        log = io.StringIO()
        jobs = fj.collect(self.cfg(state_path), fetcher=self.fetcher, now=now, log=log)
        return jobs, log.getvalue().strip()

    def test_classifies_dead_vs_transient(self):
        with tempfile.TemporaryDirectory() as d:
            jobs, line = self.run_collect(os.path.join(d, "s.json"))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(line, "boards dead=1 transient=1 (http429:1) skipped=0 dormant=0")

    def test_dead_board_skipped_after_three_misses_then_rechecked_weekly(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "s.json")
            for i in range(3):
                self.run_collect(sp, NOW + timedelta(hours=i))
            _, line = self.run_collect(sp, NOW + timedelta(hours=4))
            self.assertEqual(line, "boards dead=0 transient=1 (http429:1) skipped=1 dormant=0")
            _, line = self.run_collect(sp, NOW + timedelta(days=8))
            self.assertEqual(line, "boards dead=1 transient=1 (http429:1) skipped=0 dormant=0")

    def test_transient_never_marks_board_dead(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "s.json")
            for i in range(5):
                self.run_collect(sp, NOW + timedelta(hours=i))
            with open(sp) as f:
                state = json.load(f)
            self.assertNotIn("ashby:busy", state)

    def test_recovered_board_clears_state(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "s.json")
            self.run_collect(sp)
            with open(sp) as f:
                self.assertIn("ashby:gone", json.load(f))
            self.fetcher = lambda url: {"jobs": []}
            self.run_collect(sp, NOW + timedelta(hours=1))
            with open(sp) as f:
                st = json.load(f)
            self.assertNotIn('misses', st['ashby:gone'])  # recovered: miss counter reset


class PacingTests(unittest.TestCase):
    def test_rate_limiter_spaces_calls(self):
        t = [0.0]
        sleeps = []

        def sleep(d):
            sleeps.append(round(d, 3))
            t[0] += d

        rl = fj.RateLimiter(10, clock=lambda: t[0], sleep=sleep)
        for _ in range(4):
            rl.acquire()
        self.assertEqual(sleeps, [0.1, 0.1, 0.1])  # first call immediate, then 10/s

    def test_provider_of(self):
        self.assertEqual(fj.provider_of("https://boards-api.greenhouse.io/v1/boards/x/jobs"), "greenhouse")
        self.assertEqual(fj.provider_of("https://api.eu.lever.co/v0/postings/x"), "lever")
        self.assertEqual(fj.provider_of("https://api.ashbyhq.com/posting-api/job-board/x"), "ashby")

    def test_is_dormant(self):
        old = (NOW - timedelta(days=40)).isoformat()
        recent = (NOW - timedelta(days=2)).isoformat()
        checked = (NOW - timedelta(hours=3)).isoformat()
        stale_check = (NOW - timedelta(hours=30)).isoformat()  # past even the longest jittered interval (18h)
        self.assertTrue(fj.is_dormant({"newest": old, "last_check": checked}, NOW))
        self.assertFalse(fj.is_dormant({"newest": old, "last_check": stale_check}, NOW))  # due for recheck
        self.assertFalse(fj.is_dormant({"newest": recent, "last_check": checked}, NOW))
        self.assertTrue(fj.is_dormant({"newest": None, "count": 0, "last_check": checked}, NOW))  # empty board
        self.assertFalse(fj.is_dormant({"newest": None, "count": 5, "last_check": checked}, NOW))  # undated postings
        self.assertFalse(fj.is_dormant({"newest": None, "count": 0, "last_check": stale_check}, NOW))
        self.assertFalse(fj.is_dormant({"misses": 1, "last_check": checked}, NOW))  # failing boards are retried
        self.assertFalse(fj.is_dormant(None, NOW))

    def test_recheck_interval_is_jittered_per_board(self):
        old = (NOW - timedelta(days=40)).isoformat()
        e = {"newest": old, "last_check": (NOW - timedelta(hours=9)).isoformat()}  # 12h default
        due = [fj.is_dormant(e, NOW, key="ashby:b%d" % i) is False for i in range(200)]
        self.assertTrue(0 < sum(due) < 200)  # some boards due at 9h (factor<0.75), some not
        e2 = {"newest": old, "last_check": (NOW - timedelta(hours=1)).isoformat()}
        self.assertTrue(all(fj.is_dormant(e2, NOW, key="ashby:b%d" % i) for i in range(200)))

    def test_fetch_company_reports_newest_posting(self):
        raw = {"jobs": [{"id": "a", "title": "x", "location": "Remote", "isListed": True, "publishedAt": "2026-10-01T00:00:00Z"},
                        {"id": "b", "title": "x", "location": "Remote", "isListed": True, "publishedAt": "2026-11-20T00:00:00Z"}]}
        meta = {}
        fj.fetch_company({"name": "co", "ats": "ashby"}, {"title_include": ["zzz"]}, fetcher=lambda u: raw, now=NOW, meta=meta)
        self.assertTrue(meta["newest"].startswith("2026-11-20"))

    def test_collect_skips_dormant_board_without_fetching(self):
        calls = []

        def fetcher(url):
            calls.append(url)
            return {"jobs": [{"id": "a", "title": "x", "location": "Remote", "isListed": True,
                              "publishedAt": (NOW - timedelta(days=90)).isoformat()}]}

        with tempfile.TemporaryDirectory() as d:
            cfg = {"companies": [{"name": "sleepy", "ats": "ashby"}], "title_include": [], "board_state_file": os.path.join(d, "s.json")}
            fj.collect(cfg, fetcher=fetcher, now=NOW, log=io.StringIO(), limiters={"ashby": fj.RateLimiter(1000)})
            log = io.StringIO()
            fj.collect(cfg, fetcher=fetcher, now=NOW + timedelta(hours=2), log=log, limiters={"ashby": fj.RateLimiter(1000)})
        self.assertEqual(len(calls), 1)
        self.assertIn("dormant=1", log.getvalue())


if __name__ == "__main__":
    unittest.main()
