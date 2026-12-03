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
        self.assertEqual(line, "boards dead=1 transient=1 skipped=0")

    def test_dead_board_skipped_after_three_misses_then_rechecked_weekly(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "s.json")
            for i in range(3):
                self.run_collect(sp, NOW + timedelta(hours=i))
            _, line = self.run_collect(sp, NOW + timedelta(hours=4))
            self.assertEqual(line, "boards dead=0 transient=1 skipped=1")
            _, line = self.run_collect(sp, NOW + timedelta(days=8))
            self.assertEqual(line, "boards dead=1 transient=1 skipped=0")

    def test_transient_never_marks_board_dead(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "s.json")
            for i in range(5):
                self.run_collect(sp, NOW + timedelta(hours=i))
            state = json.load(open(sp))
            self.assertNotIn("ashby:busy", state)

    def test_recovered_board_clears_state(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "s.json")
            self.run_collect(sp)
            self.assertIn("ashby:gone", json.load(open(sp)))
            self.fetcher = lambda url: {"jobs": []}
            self.run_collect(sp, NOW + timedelta(hours=1))
            self.assertEqual(json.load(open(sp)), {})


if __name__ == "__main__":
    unittest.main()
