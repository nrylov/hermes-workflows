#!/usr/bin/env python3
"""Fetch postings from public ATS APIs (Greenhouse, Lever, Ashby) at scale, newest first.

Stdlib only. Only public job-board endpoints are used; nothing is applied to or posted.
Dedupes against the tracker CSV (jobs are "seen" once scored, so a crashed run loses nothing).
"""
import argparse
import csv
import html
import json
import random
import re
import sys
import threading
import time
import urllib.error
import zlib
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

UA = "hermes-workflows-job-pipeline/0.2"


RETRY_STATUS = (429, 500, 502, 503, 504)


def http_json(url, timeout=25, retries=3, opener=urllib.request.urlopen, sleep=time.sleep):
    """GET JSON. Retries rate limits (429), 5xx and network errors with backoff, honouring
    Retry-After. 404 and other client errors raise immediately (the board is gone)."""
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with opener(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS or attempt == retries:
                raise
            ra = (e.headers.get("Retry-After") if e.headers else None) or ""
            delay = float(ra) if ra.replace(".", "", 1).isdigit() else 2 ** attempt + random.random()
            sleep(min(delay, 30))
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if attempt == retries:
                raise
            sleep(2 ** attempt + random.random())


class PacedFetcher:
    """Shared rate limiter plus 429 retry for ATS APIs.

    Greenhouse answers bursts (~24 parallel workers) with HTTP 429 on thousands of boards.
    One shared slot schedule keeps all workers under `requests_per_second`; 429s are retried
    after Retry-After (or exponential backoff) and only then counted as failures.
    """

    def __init__(self, requests_per_second=20.0, max_retries=3, timeout=25):
        self.interval = 1.0 / float(requests_per_second)
        self.max_retries = int(max_retries)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._next = 0.0
        self.stats = {"requests": 0, "retries_429": 0, "gave_up": 0}

    def _slot(self):
        with self._lock:
            at = max(time.time(), self._next)
            self._next = at + self.interval
        delay = at - time.time()
        if delay > 0:
            time.sleep(delay)

    def __call__(self, url):
        for attempt in range(self.max_retries + 1):
            self._slot()
            with self._lock:
                self.stats["requests"] += 1
            try:
                return http_json(url, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                if e.code != 429 or attempt >= self.max_retries:
                    if e.code == 429:
                        with self._lock:
                            self.stats["gave_up"] += 1
                    raise
                with self._lock:
                    self.stats["retries_429"] += 1
                try:
                    wait = float(e.headers.get("Retry-After") or 5.0 * (2 ** attempt))
                except ValueError:
                    wait = 5.0 * (2 ** attempt)
                time.sleep(min(wait, 60))


def strip_html(text):
    text = html.unescape(text or "")  # Greenhouse double-encodes its HTML
    text = re.sub(r"<[^>]+>", " ", html.unescape(text))
    return re.sub(r"\s+", " ", text).strip()


def parse_dt(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---- normalisers: each returns dicts with the same keys ---------------------------------

def norm_greenhouse(company, j):
    return {"id": "gh:%s:%s" % (company, j["id"]), "company": company, "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""), "remote": None,
            "url": j.get("absolute_url", ""), "posted": j.get("first_published") or j.get("updated_at"),
            "description": strip_html(j.get("content", ""))}


def norm_lever(company, j):
    cat = j.get("categories") or {}
    ts = j.get("createdAt")
    posted = datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat() if ts else None
    return {"id": "lv:%s:%s" % (company, j["id"]), "company": company, "title": j.get("text", ""),
            "location": cat.get("location", "") or "", "remote": (j.get("workplaceType") == "remote") or None,
            "url": j.get("hostedUrl", ""), "posted": posted,
            "description": (j.get("descriptionPlain") or strip_html(j.get("description", "")))}


def norm_ashby(company, j):
    return {"id": "ab:%s:%s" % (company, j["id"]), "company": company, "title": j.get("title", ""),
            "location": j.get("location", "") or "", "remote": j.get("isRemote"),
            "url": j.get("jobUrl", ""), "posted": j.get("publishedAt"),
            "description": j.get("descriptionPlain") or strip_html(j.get("descriptionHtml", ""))}


# ---- filtering --------------------------------------------------------------------------

def title_class(title, cfg):
    """'match' (title clearly fits), 'generic' (plausible, needs description evidence), or None."""
    t = title.lower()
    if any(re.search(p, t) for p in cfg.get("title_exclude", [])):
        return None
    inc = cfg.get("title_include", [])
    if not inc or any(re.search(p, t) for p in inc):
        return "match"
    if any(re.search(p, t) for p in cfg.get("title_generic", [])):
        return "generic"
    return None


def title_ok(title, include, exclude):  # kept for simple callers/tests
    return title_class(title, {"title_include": include, "title_exclude": exclude}) == "match"


REMOTE_HINTS = ("united states", "usa", "u.s.", "(us)", " us", "us-", "anywhere", "north america", "americas",
                "no preference")
# a bare country-wide label means "anywhere in the US", which is how boards list remote roles
US_WIDE = ("united states", "us", "usa", "u.s.", "united states of america", "remote - no preference")


def location_ok(job, keywords, exclude=(), remote_hints=REMOTE_HINTS):
    """Accept by location. Remote counts only when the location text is empty/plain "Remote"
    or looks US/anywhere, so "Sweden (Remote)" or isRemote=true + "Ho Chi Minh" are rejected."""
    loc = (job.get("location") or "").lower()
    # an excluded region only rejects the posting when it does not also list a US location
    if any(x.lower() in loc for x in exclude) and not any(h in (" " + loc) for h in remote_hints):
        return False
    if not keywords:
        return True
    kws = [k.lower() for k in keywords]
    if any(k != "remote" and k in loc for k in kws):
        return True
    if "remote" in kws and (job.get("remote") or "remote" in loc or loc.strip() in US_WIDE):
        return loc.strip() in ("", "remote", "remote only") or loc.strip() in US_WIDE \
            or any(h in (" " + loc) for h in remote_hints)
    return False


def age_ok(job, cfg, now):
    days = cfg.get("max_age_days")
    dt = parse_dt(job.get("posted"))
    if not days or dt is None:  # undated postings are kept; scoring can judge
        return True
    return dt >= now - timedelta(days=days)


def keyword_hits(text, cfg):
    t = text.lower()
    return sum(1 for k in cfg.get("description_keywords", []) if k.lower() in t)


def cheap_ok(job, cfg, now):
    """Filters that need only list-view fields. Returns the title class or None."""
    if not age_ok(job, cfg, now) or not location_ok(job, cfg.get("locations_include", []), cfg.get("locations_exclude", [])):
        return None
    return title_class(job["title"], cfg)


def accept(job, cls, cfg):
    if cls == "match":
        return True
    return cls == "generic" and keyword_hits(job["description"], cfg) >= cfg.get("min_keyword_hits", 3)


# ---- fetching ---------------------------------------------------------------------------

def newest_posted(stubs):
    """Latest posting date among normalised stubs (None if the board has no dated postings)."""
    dates = [d for d in (parse_dt(x.get("posted")) for x in stubs) if d]
    return max(dates) if dates else None


def fetch_company(c, cfg, fetcher=http_json, now=None, meta=None):
    """Return filtered, normalised jobs for one company entry {name, ats[, region]}.
    `meta`, if given, receives {"newest": iso date of the board's newest posting} so callers can
    learn which boards are dormant."""
    now = now or datetime.now(timezone.utc)
    name, ats = c["name"], c["ats"]
    out = []
    if ats == "greenhouse":
        base = "https://boards-api.greenhouse.io/v1/boards/%s/jobs" % name
        raw = fetcher(base)["jobs"]
        stubs = [norm_greenhouse(name, j) for j in raw]
        if meta is not None:
            nw = newest_posted(stubs)
            meta["newest"] = nw.isoformat() if nw else None
        for j, stub in zip(raw, stubs):
            cls = cheap_ok(stub, cfg, now)
            if cls:  # the list view has no description: fetch detail only for survivors
                full = norm_greenhouse(name, fetcher("%s/%s" % (base, j["id"])))
                if accept(full, cls, cfg):
                    out.append(full)
        return out
    if ats == "lever":
        host = "api.eu.lever.co" if c.get("region") == "eu" else "api.lever.co"
        norm = norm_lever
        raw = fetcher("https://%s/v0/postings/%s?mode=json" % (host, name))
    elif ats == "ashby":
        norm = norm_ashby
        raw = [j for j in fetcher("https://api.ashbyhq.com/posting-api/job-board/%s" % name)["jobs"]
               if j.get("isListed", True)]
    else:
        raise ValueError("unknown ats %r for %s" % (ats, name))
    normed = [norm(name, j) for j in raw]
    if meta is not None:
        nw = newest_posted(normed)
        meta["newest"] = nw.isoformat() if nw else None
    for n in normed:
        cls = cheap_ok(n, cfg, now)
        if cls and accept(n, cls, cfg):
            out.append(n)
    return out


def load_companies(cfg):
    """Merge inline `companies` with the JSON list at `companies_file`, de-duplicated."""
    items = list(cfg.get("companies", []))
    if cfg.get("companies_file"):
        with open(cfg["companies_file"]) as f:
            items += json.load(f)
    blocked = {c.lower() for c in cfg.get("companies_exclude", [])}
    seen, out = set(), []
    for c in items:
        key = (c["ats"], c["name"].lower())
        if key not in seen and c["name"].lower() not in blocked:
            seen.add(key)
            out.append(c)
    return out


def tracked_ids(path):
    try:
        with open(path, newline="") as f:
            return {r["id"] for r in csv.DictReader(f)}
    except FileNotFoundError:
        return set()


DEAD_AFTER_MISSES = 3      # consecutive 404s before a board is skipped
RECHECK_DAYS = 7           # skipped boards are retried this often


def err_label(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return "http%d" % exc.code
    return type(exc).__name__


class RateLimiter:
    """Spaces calls at most `rate` per second across threads (a steady pace, not bursts)."""

    def __init__(self, rate, clock=time.monotonic, sleep=time.sleep):
        self.interval, self.clock, self.sleep = 1.0 / rate, clock, sleep
        self.next = 0.0
        self.lock = threading.Lock()

    def acquire(self):
        with self.lock:
            now = self.clock()
            slot = max(now, self.next)
            self.next = slot + self.interval
        if slot > now:
            self.sleep(slot - now)


# Requests per second per provider. Greenhouse returns HTTP 429 when sustained load passes
# roughly 15/s, so it is paced well under that.
PROVIDER_RATE = {"greenhouse": 8, "lever": 20, "ashby": 25}
DORMANT_DAYS = 7           # a board whose newest posting is older than this is "dormant"
DORMANT_RECHECK_HOURS = 12  # dormant boards are fetched about this often (jittered 0.5x-1.5x)


def provider_of(url):
    return "greenhouse" if "greenhouse" in url else "lever" if "lever.co" in url else "ashby"


def is_dormant(entry, now, dormant_days=DORMANT_DAYS, recheck_hours=DORMANT_RECHECK_HOURS, key=""):
    """True when the board has no recent postings (or none at all) and was checked recently.
    With a `key`, the recheck interval is jittered between 0.5x and 1.5x so dormant boards do not
    all come due in the same scan."""
    if not entry or not entry.get("last_check"):
        return False
    last = parse_dt(entry["last_check"])
    if last is None:
        return False
    if key:
        recheck_hours = recheck_hours * (0.5 + (zlib.crc32(key.encode()) % 100) / 100.0)
    if now - last >= timedelta(hours=recheck_hours):
        return False
    newest = parse_dt(entry.get("newest"))
    return newest is None or now - newest > timedelta(days=dormant_days)


def err_label(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return "http%d" % exc.code
    return type(exc).__name__


class RateLimiter:
    """Spaces calls at most `rate` per second across threads (a steady pace, not bursts)."""

    def __init__(self, rate, clock=time.monotonic, sleep=time.sleep):
        self.interval, self.clock, self.sleep = 1.0 / rate, clock, sleep
        self.next = 0.0
        self.lock = threading.Lock()

    def acquire(self):
        with self.lock:
            now = self.clock()
            slot = max(now, self.next)
            self.next = slot + self.interval
        if slot > now:
            self.sleep(slot - now)


# Requests per second per provider. Greenhouse returns HTTP 429 when sustained load passes
# roughly 15/s, so it is paced well under that.
PROVIDER_RATE = {"greenhouse": 8, "lever": 20, "ashby": 25}
DORMANT_DAYS = 14          # a board whose newest posting is older than this is "dormant"
DORMANT_RECHECK_HOURS = 12  # dormant boards are fetched about this often (jittered 0.5x-1.5x)


def provider_of(url):
    return "greenhouse" if "greenhouse" in url else "lever" if "lever.co" in url else "ashby"


def is_dormant(entry, now, dormant_days=DORMANT_DAYS, recheck_hours=DORMANT_RECHECK_HOURS):
    """True when the board's newest posting is old and it was checked recently."""
    if not entry or not entry.get("newest"):
        return False
    newest, last = parse_dt(entry["newest"]), parse_dt(entry.get("last_check"))
    return bool(newest and last and now - newest > timedelta(days=dormant_days)
                and now - last < timedelta(hours=recheck_hours))


def is_dead(exc):
    return isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 410)


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return {}


def should_skip(entry, now):
    if not entry or entry.get("misses", 0) < DEAD_AFTER_MISSES:
        return False
    last = parse_dt(entry.get("last_check"))
    return bool(last and now - last < timedelta(days=RECHECK_DAYS))


def collect(cfg, workers=24, fetcher=http_json, now=None, log=sys.stderr, limiters=None):
    """Fetch every board, paced per provider. Dead boards (404 x3) are skipped and rechecked
    weekly; dormant boards (no posting for DORMANT_DAYS) are fetched once a day; rate-limited or
    timed-out boards are retried with backoff.
    Logs `boards dead=A transient=B (labels) skipped=C dormant=D`."""
    now = now or datetime.now(timezone.utc)
    state_path = cfg.get("board_state_file")
    state = load_state(state_path) if state_path else {}
    rates = dict(PROVIDER_RATE, **cfg.get("provider_rate", {}))
    limiters = limiters or {k: RateLimiter(v) for k, v in rates.items()}

    def paced(url):
        limiters[provider_of(url)].acquire()
        return fetcher(url)

    def one(c):
        key = "%s:%s" % (c["ats"], c["name"])
        entry = state.get(key)
        if should_skip(entry, now):
            return key, [], "skipped", None
        if is_dormant(entry, now, cfg.get("dormant_days", DORMANT_DAYS), key=key):
            return key, [], "dormant", None
        meta = {}
        try:
            return key, fetch_company(c, cfg, fetcher=paced, now=now, meta=meta), "ok", meta
        except Exception as exc:  # one broken board must not sink the run
            return key, [], ("dead" if is_dead(exc) else "transient", err_label(exc)), None

    found, counts, labels = [], {"ok": 0, "dead": 0, "transient": 0, "skipped": 0, "dormant": 0}, {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for key, jobs, kind, meta in ex.map(one, load_companies(cfg)):
            if isinstance(kind, tuple):
                kind, label = kind
                if kind == "transient":
                    labels[label] = labels.get(label, 0) + 1
            found.extend(jobs)
            counts[kind] += 1
            if kind == "ok":
                state[key] = {"newest": (meta or {}).get("newest"), "last_check": now.isoformat()}
            elif kind == "dead":
                state[key] = {"misses": state.get(key, {}).get("misses", 0) + 1, "last_check": now.isoformat()}
    if state_path:
        with open(state_path, "w") as f:
            json.dump(state, f)
    detail = " (%s)" % ", ".join("%s:%d" % kv for kv in sorted(labels.items())) if labels else ""
    print("boards dead=%d transient=%d%s skipped=%d dormant=%d"
          % (counts["dead"], counts["transient"], detail, counts["skipped"], counts["dormant"]), file=log)
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("config")
    ap.add_argument("--tracker", help="tracker.csv; jobs already in it are skipped")
    ap.add_argument("--max", type=int, help="override config max_per_run")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args(argv)

    with open(args.config) as f:
        cfg = json.load(f)
    done = tracked_ids(args.tracker) if args.tracker else set()
    found = [j for j in collect(cfg, args.workers) if j["id"] not in done]
    found.sort(key=lambda j: parse_dt(j["posted"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    total = len(found)
    found = found[: args.max or cfg.get("max_per_run", 40)]
    now = datetime.now(timezone.utc)
    for j in found:
        dt = parse_dt(j["posted"])
        j["age_days"] = (now - dt).days if dt else None
        j["description"] = j["description"][: cfg.get("description_chars", 3000)]
    print("unscored matches: %d, returning %d (newest first)" % (total, len(found)), file=sys.stderr)
    json.dump(found, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
