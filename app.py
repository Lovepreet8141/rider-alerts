"""Quickzi ops platform — server.

API mode:     truth comes from MotionTools' API every SYNC_SECONDS (all active orders + all riders), 24/7;
              the MotionTools webhook only wakes the sync early.
Webhook mode: the account is in "restricted API mode" — orders are rebuilt from the events MotionTools pushes,
              and every endpoint that is still open (booking detail, rider detail, restaurant detail) is used
              to fill in what the events do not carry.  The server probes the endpoints itself, every hour.
Everything is written to SQLite on the Railway volume, so nothing is lost while nobody is watching.

Env:  MT_API_TOKEN, DASHBOARD_PASSWORD, WEBHOOK_PATH_SECRET, DATA_DIR (/data),
      MUNICH_SERVICE_AREA_ID (comma-separated area ids to keep; empty = all), SYNC_SECONDS (30), CITY_NAME
Run:  uvicorn app:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

try:                                   # one malloc arena per worker thread kept memory that never came back:
    import ctypes as _ct               # 2 arenas are plenty for this app (same as MALLOC_ARENA_MAX=2)
    _ct.CDLL("libc.so.6").mallopt(-8, 2)
except Exception:
    pass

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta
from datetime import date as _date, time as _dtime
from collections import Counter
from pathlib import Path
from statistics import mean

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from events import DISPATCHED, SEEN_MAX, Projector, event_key
from mt import ACTIVE_STATUSES, LIST_PATHS, PLACE_PATH, USER_PATH, MotionTools
import brain
from replies import RiderFlows, QUERIES, QUERY_DEFAULT, INTENT_LABEL, TEXTS_VERSION, DEFAULT_OFF, classify, classify_burst, render_query
from orders import BERLIN, UTC, RiderTracker, Rules, evaluate, hhmm, iso, leg_stillness, mins, on_time, parse_booking, phase_from, phase_minutes, planned_at, restaurant_waits, ts
import store as store_mod
import lite
from store import Store, day_key, day_start

log = logging.getLogger("quickzi")
logging.basicConfig(level=logging.INFO)


def env(name, default=""):
    val = os.environ.get(name)
    if val is None:
        for k, v in os.environ.items():
            if k.strip(" `'\"") == name:
                val = v
                break
    return (val if val is not None else default).strip().strip("`'\"").strip()


MT_TOKEN = env("MT_API_TOKEN")
PATH_SECRET = env("WEBHOOK_PATH_SECRET", "change-me")
MT_WEB_URL = (env("MT_WEB_URL", "https://quickzii.motiontools.io") or "https://quickzii.motiontools.io").rstrip("/")


def mt_link(o) -> str:
    """The order in the MotionTools dashboard: its tour when we know the tour id (tour.created webhook), else the booking."""
    if not o or not o.get("id"):
        return ""
    tid = o.get("tour_id") or projector.tour_of.get(o["id"])        # tour.created may arrive before the booking
    if tid:
        o["tour_id"] = tid
        return f"{MT_WEB_URL}/tours/{tid}"
    return f"{MT_WEB_URL}/bookings/{o['id']}"
DASH_PASSWORD = env("DASHBOARD_PASSWORD")
DATA_DIR = Path(env("DATA_DIR", ".") or ".")
DATA_DIR.mkdir(parents=True, exist_ok=True)
AREAS = [a.strip() for a in env("MUNICH_SERVICE_AREA_ID").split(",") if a.strip()]
GPS_EVENTS = ("driver_location_updated",)        # 90 % of all events; processed live, never written to disk
EVENT_FILE_DAYS = 2                               # daily raw-event files kept on the volume
LITE = env("LITE", "1") not in ("0", "off", "no", "false")   # small version: Intercom bot, live orders, Slack alerts — no reports
HISTORY_KEEP_DAYS = 7                             # the full history set aside by the small version is deleted after this
KEEP_DAYS = int(env("KEEP_DAYS", "") or (3 if LITE else 35))     # days of orders kept in the database: this month + last week
ARCHIVE_DAYS = int(env("ARCHIVE_DAYS", "") or 7) # after this, an order keeps its numbers but not its raw details
MEM_RESTART_MB = int(env("MEM_RESTART_MB", "") or (600 if LITE else 1500))   # safety net: restart at night above this memory


def event_file(now: datetime) -> Path:
    return DATA_DIR / f"events-{now.astimezone(BERLIN).strftime('%Y-%m-%d')}.jsonl"


def event_files() -> list:
    """Today's and the previous days' event files, oldest first (plus the legacy single file if still present)."""
    files = sorted(DATA_DIR.glob("events-*.jsonl"))
    legacy = DATA_DIR / "events.jsonl"
    return ([legacy] if legacy.exists() else []) + files


def tail_lines(path: Path, n: int, max_bytes: int = 80 * 1024 * 1024) -> list:
    """Last n lines of a file without loading all of it (the legacy file can be hundreds of MB)."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            data = f.read()
        lines = data.decode("utf-8", "ignore").splitlines()
        if size > max_bytes and lines:
            lines = lines[1:]                     # the first line is probably cut in half
        return lines[-n:]
    except Exception:
        return []


def recent_event_lines(n: int = 60000) -> list:
    out = []
    for p in reversed(event_files()):
        out = tail_lines(p, n - len(out)) + out
        if len(out) >= n:
            break
    return out[-n:]


# event-log bytes written BEFORE this process started: those events were handled by the previous run (or by the
# startup repair), so a repeated delivery of one of them must change nothing. Bytes after the mark are this run's.
LOG_MARK = {}
try:
    LOG_MARK = {str(p): p.stat().st_size for p in event_files()[-2:]}
except Exception:
    pass


def seen_keys_from_log() -> list:
    """Event keys of the events logged before this start (yesterday's + today's file), oldest first."""
    keys = []
    for path, size in LOG_MARK.items():
        try:
            with open(path, "rb") as f:
                start = max(0, size - 80 * 1024 * 1024)
                f.seek(start)
                if start:
                    f.readline()                  # probably cut in half
                todo = lambda: iter(lambda: f.readline() if f.tell() < size else b"", b"")   # line by line: never 80 MB in memory
                for line in todo():
                  try:
                    k = event_key(json.loads(line))
                  except Exception:
                    continue
                  if k is not None:
                    keys.append(k)
        except Exception as e:
            log.warning("could not read %s for repeat protection: %s", path, e)
    return keys[-SEEN_MAX:]


def disk_report() -> dict:
    try:
        u = shutil.disk_usage(str(DATA_DIR))
        total, used, free = u.total, u.used, u.free
    except Exception:
        total = used = free = 0
    files = {p.name: p.stat().st_size for p in DATA_DIR.glob("*") if p.is_file()}
    return {"total_mb": round(total / 1e6), "used_mb": round(used / 1e6), "free_mb": round(free / 1e6),
            "pct": round(100 * used / total) if total else None,
            "db_mb": round(store.db_size_bytes() / 1e6, 1),
            "files_mb": {k: round(v / 1e6, 1) for k, v in sorted(files.items(), key=lambda x: -x[1])[:8]}}


def housekeeping(now: datetime, startup: bool = False):
    """Keep the volume small: drop old daily event files, shrink the legacy event file (GPS lines out, last 60k
    kept), purge old GPS points, and give the space back with VACUUM when the disk has room for it."""
    freed = 0
    keep = {event_file(now - timedelta(days=i)).name for i in range(EVENT_FILE_DAYS)}
    for p in DATA_DIR.glob("events-*.jsonl"):
        age_days = (now.timestamp() - p.stat().st_mtime) / 86400
        if p.name not in keep and age_days > EVENT_FILE_DAYS:
            freed += p.stat().st_size
            p.unlink(missing_ok=True)
    legacy = DATA_DIR / "events.jsonl"
    if legacy.exists():
        size = legacy.stat().st_size
        kept = []
        try:
            from collections import deque
            dq = deque(maxlen=60000)
            with open(legacy, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"driver_location_updated"' in line:
                        continue
                    dq.append(line.rstrip("\n"))
            kept = list(dq)
            tmp = DATA_DIR / "events-legacy.jsonl.tmp"
            tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
            legacy.unlink()
            tmp.rename(DATA_DIR / "events-0000-legacy.jsonl")
            freed += size - sum(len(x) + 1 for x in kept)
        except Exception as e:
            log.warning("could not shrink the legacy event file: %s", e)
    night = 3 <= now.astimezone(BERLIN).hour < 6                # big deletes and VACUUM lock the database: quietest hours
    deleted = store.cleanup(now, KEEP_DAYS, None if night else 20000)   # by day at most 20 000 rows an hour
    try:
        store.archive_old(now, ARCHIVE_DAYS)
    except Exception as e:
        log.warning("archive failed: %s", e)
    forgot = tracker.prune(now) + prune_memory(now)
    if LITE and lite.drop_history(DATA_DIR, HISTORY_KEEP_DAYS):
        store.log("info", "the old full history was deleted (7 days after the change to the small version)")
    rep = disk_report()
    # never at startup: a VACUUM can take minutes and every request waits on the lock. Run it when the volume is filling
    # up, or when deleted rows left a lot of empty space inside the file (after old days were removed).
    unused = store.free_space_bytes() / 1e6
    if night and not startup and rep["free_mb"] > rep["db_mb"] * 1.3 + 20 and \
            ((rep["pct"] and rep["pct"] >= 70) or (unused > 300 and unused > rep["db_mb"] * 0.25)):
        if store.vacuum():
            rep = disk_report()
    store.log("info", f"housekeeping: deleted {deleted} rows older than {KEEP_DAYS} days · forgot {forgot} cached items · memory {rss_mb()} MB")
    if night and not startup and rss_mb() > MEM_RESTART_MB:
        store.log("warning", f"memory {rss_mb()} MB is over {MEM_RESTART_MB} MB — restarting in the quiet hours to give it back")
        threading.Timer(5, lambda: os._exit(3)).start()   # Railway starts the app again by itself (restart on failure)
    store.log("info", f"housekeeping: freed {freed / 1e6:.0f} MB of event files · DB {rep['db_mb']} MB · volume {rep['used_mb']}/{rep['total_mb']} MB ({rep['pct']}%)")
    return rep
SYNC_SECONDS = int(env("SYNC_SECONDS", "30") or 30)
CITY = env("CITY_NAME", "Munich") or "Munich"
VERSION = "10.0.0" + (" small" if LITE else "")
STARTED = datetime.now(UTC)

mt = MotionTools(MT_TOKEN)
LITE_NOTE = lite.shrink_database(DATA_DIR, KEEP_DAYS) if LITE else ""
store = Store(str(DATA_DIR / "quickzi.db"), lite=LITE)
if LITE_NOTE:
    log.info(LITE_NOTE)
    store.log("info", LITE_NOTE)
rules = Rules()
rules.apply(store.get_settings())
store_mod.set_day_start(rules.day_start_hour)
store.plan_grace = rules.plan_grace_min
store.wait_restaurant_min = rules.wait_restaurant_min
tracker = RiderTracker()
app = FastAPI()


LITE_OFF = ("/api/v2/performance", "/api/v2/restaurant", "/api/v2/riders", "/api/v2/review", "/api/v2/twins", "/api/v2/staffing",
            "/api/v2/under30", "/api/v2/evidence", "/export/", "/export-plan.csv", "/api/insights", "/api/staffing", "/api/daily",
            "/api/fleets", "/api/riders-page", "/api/report/", "/api/slack/weekly", "/api/shifts")


@app.middleware("http")
async def _slow_request_log(request: Request, call_next):
    """Anything slower than 2 s is written to the system log with its path — Settings → System shows it."""
    t0 = time.monotonic()
    if LITE and request.url.path.startswith(LITE_OFF):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "This page is switched off in the small version."}, status_code=410)
    if request.method != "GET" and request.url.path.startswith("/api/") \
            and not request.url.path.startswith(("/api/intercom", "/api/automations", "/api/alerts", "/api/login")):
        _RCACHE.clear()                                   # data behind the reports changed (reasons, fleets, shifts…)
    try:
        resp = await call_next(request)
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        STATE["last_500"] = {"at": iso(datetime.now(UTC)), "path": request.url.path, "query": str(request.url.query)[:120],
                             "error": f"{type(e).__name__}: {e}"[:300], "where": [l.strip()[-140:] for l in tb.splitlines() if l.strip().startswith("File") and "site-packages" not in l][-4:] + tb.splitlines()[-1:]}
        try:
            store.log("error", f"{request.url.path} crashed: {type(e).__name__}: {e}"[:400])
        except Exception:
            pass
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": f"server error: {type(e).__name__}: {str(e)[:120]}"}, status_code=500)
    dt = time.monotonic() - t0
    if resp.status_code >= 500 and request.url.path.startswith("/api/"):
        STATE.setdefault("slow", []).append({"at": iso(datetime.now(UTC)), "path": request.url.path, "s": round(dt, 1), "error": resp.status_code})
        del STATE["slow"][:-30]
    if dt > 2 and not request.url.path.startswith("/mt/"):
        STATE.setdefault("slow", []).append({"at": iso(datetime.now(UTC)), "path": request.url.path, "s": round(dt, 1)})
        del STATE["slow"][:-30]
        try:
            store.log("warning", f"slow request: {request.url.path} took {dt:.1f} s")
        except Exception:
            pass
    return resp
app.add_middleware(GZipMiddleware, minimum_size=2000)      # /api/state at peak is ~150 KB -> ~15 KB on the wire
basic = HTTPBasic()

STATE = {"orders": {}, "riders": {}, "open_alerts": {}, "sev": {}, "heads": {}, "hidden": {}, "stack": {}, "raw_samples": {},
         "sync": {"mode": "api", "last_ok": None, "last_error": None, "orders_seen": 0, "riders_seen": 0, "runs": 0,
                  "webhook_events": 0, "last_webhook": None, "backfilled": 0, "last_snapshot": None,
                  "api_retry_at": None, "events": {}, "enriched": 0, "probe_at": None,
                  "silent_min": 0, "webhook_silent": False, "silent_logged": False}}
WAKE = asyncio.Event()
projector = Projector(STATE, store, tracker, AREAS)
projector.lead_min = rules.release_lead_min
ENRICHED_RIDERS: dict = {}          # rider_id -> when we last read it through the API
DISK_CACHE: dict = {}
PULSE_CACHE: dict = {}              # today's delivered/within/on-time numbers, recomputed at most every 20 s
INSIGHTS_CACHE: dict = {}           # period -> (computed_at, data); 30 s — the Riders/Insights tabs poll every minute
DIRTY = {"events": 0}               # webhook events since the last alert evaluation
EVENT_QUEUE: asyncio.Queue = asyncio.Queue(maxsize=100000)   # the webhook only queues; event_worker() processes
WEBHOOK_STATS = {"rejected": 0, "dropped": 0, "worker_errors": 0, "repeats": 0, "last_rejected_path": ""}
ENRICH_LOCK = asyncio.Lock()


def cached_insights(period: str, now: datetime, city: str = "") -> dict:
    """Shared by Insights, the rider panel and the reports: one cached computation per (period, city)."""
    return _insights_cached(period=period, city=city)


def city_of(o: dict) -> str:
    return o.get("city") or store.city_of(o)


def live_orders(city: str = "") -> list:
    return [o for o in list(STATE["orders"].values()) if not city or city_of(o) == city]


NETWORK_CACHE: dict = {}


def network_now(now: datetime) -> dict:
    """Every city on one page: live counts from memory, today's results from SQL, a status per city."""
    nc_at, nc_data = NETWORK_CACHE.get("at"), NETWORK_CACHE.get("data")      # read once: another thread may clear it
    if nc_at and nc_data is not None and (now - nc_at).total_seconds() < 15:
        return nc_data
    today = store.network_today(now, rules.plan_grace_min)
    cities = {}
    for o in list(STATE["orders"].values()):
        c = cities.setdefault(city_of(o), {"live": 0, "waiting": 0, "on_hold": 0, "riders": set(), "red": 0, "amber": 0, "last_event": None})
        if o["phase"] == "on_hold":
            c["on_hold"] += 1
            continue
        if o["phase"] in ("delivered", "cancelled", "closed"):
            continue
        c["live"] += 1
        if o["phase"] == "unassigned":
            c["waiting"] += 1
        if o.get("rider_id"):
            c["riders"].add(o["rider_id"])
        le = o.get("last_event_at")
        if le and (c["last_event"] is None or le > c["last_event"]):
            c["last_event"] = le
    sev_by_order = {}
    for (oid, kind), sev in list(STATE["sev"].items()):
        sev_by_order.setdefault(oid, set()).add(sev)
    for o in list(STATE["orders"].values()):
        sv = sev_by_order.get(o["id"])
        if sv:
            c = cities.get(city_of(o))
            if c:
                c["red" if "red" in sv else "amber"] += 1
    names = set(cities) | set(today) | {a["name"] or a["shown_as"] for a in store.areas_seen()}
    out = []
    for name in names:
        if not name:
            continue
        c = cities.get(name, {"live": 0, "waiting": 0, "on_hold": 0, "riders": set(), "red": 0, "amber": 0, "last_event": None})
        t = today.get(name, {"delivered": 0, "cancelled": 0, "orders": 0, "avg_ptod": None, "on_time_pct": None, "late": 0, "hours": {}})
        silent = int((now - c["last_event"]).total_seconds() // 60) if c["last_event"] else None
        if (c["waiting"] >= 3 and not c["riders"]) or c["red"] >= 3 or (silent is not None and silent >= 15 and c["live"]):
            status = "critical"
        elif c["waiting"] >= 2 or c["amber"] >= 4 or c["red"] >= 1 or (t["on_time_pct"] is not None and t["on_time_pct"] < 80 and t["delivered"] >= 10):
            status = "strained"
        else:
            status = "ok"
        out.append({"city": name, "status": status, "live": c["live"], "waiting": c["waiting"], "on_hold": c["on_hold"], "riders_on_orders": len(c["riders"]),
                    "red": c["red"], "amber": c["amber"], "silent_min": silent, **{k: t[k] for k in ("delivered", "cancelled", "orders", "avg_ptod", "on_time_pct", "late")},
                    "hours": [t["hours"].get(h, 0) for h in range(24)],
                    "issue": ("no MotionTools events for %d min" % silent) if silent is not None and silent >= 15 and c["live"] else
                             (f"{c['waiting']} waiting · no rider on an order" if c["waiting"] >= 3 and not c["riders"] else
                              f"{c['waiting']} waiting for a rider" if c["waiting"] else f"{c['red']} urgent alerts" if c["red"] else
                              f"on time {t['on_time_pct']}% today" if t["on_time_pct"] is not None and t["on_time_pct"] < 80 and t["delivered"] >= 10 else "on plan")})
    rank = {"critical": 0, "strained": 1, "ok": 2}
    out.sort(key=lambda c: (rank[c["status"]], -c["live"], c["city"]))
    data = {"cities": out, "totals": {"cities": len(out), "critical": sum(1 for c in out if c["status"] == "critical"), "strained": sum(1 for c in out if c["status"] == "strained"),
                                      "live": sum(c["live"] for c in out), "waiting": sum(c["waiting"] for c in out), "riders_on_orders": sum(c["riders_on_orders"] for c in out),
                                      "delivered": sum(c["delivered"] for c in out), "cancelled": sum(c["cancelled"] for c in out),
                                      "on_time_pct": (round(100 * sum(c["on_time_pct"] * c["delivered"] / 100 for c in out if c["on_time_pct"] is not None) / max(1, sum(c["delivered"] for c in out if c["on_time_pct"] is not None))) if any(c["on_time_pct"] is not None for c in out) else None),
                                      "avg_ptod": (round(sum(c["avg_ptod"] * c["delivered"] for c in out if c["avg_ptod"] is not None) / max(1, sum(c["delivered"] for c in out if c["avg_ptod"] is not None)), 1) if any(c["avg_ptod"] is not None for c in out) else None),
                                      "red": sum(c["red"] for c in out), "amber": sum(c["amber"] for c in out)}}
    NETWORK_CACHE.update(at=now, data=data)
    return data


def api_restricted() -> bool:
    return "restricted_endpoint" in (mt.stats.get("last_error") or "")

PHASE_LABEL = {"on_hold": "On hold (not dispatched yet)", "unassigned": "Waiting for rider", "accepted": "Accepted, not started",
               "to_restaurant": "Riding to restaurant", "at_restaurant": "At restaurant", "to_customer": "Delivering",
               "at_customer": "At customer", "delivered": "Delivered", "cancelled": "Cancelled", "closed": "Closed (no events)"}


def require_login(creds: HTTPBasicCredentials = Depends(basic)):
    typed = creds.password.strip()
    if not DASH_PASSWORD or not secrets.compare_digest(typed.encode(), DASH_PASSWORD.encode()):
        raise HTTPException(401, "Wrong password", headers={"WWW-Authenticate": "Basic"})



# ---------------------------------------------------------------- fast JSON
# FastAPI turns a returned dict into JSON with jsonable_encoder ON THE EVENT LOOP, and the gzip middleware compresses
# on the loop too. A week of orders for 25 cities is >10 MB: the loop froze for seconds, MotionTools' webhook calls
# timed out meanwhile, and after 250 of those MotionTools switched the webhook off. These endpoints now build and
# compress their JSON in the worker thread; the loop only hands over finished bytes.
import functools as _functools
import gzip as _gzip
import inspect as _inspect
from fastapi.responses import Response as _Response
try:
    import starlette.middleware.gzip as _sgz
    _GZ_OK = "content_encoding_set" in _inspect.getsource(_sgz)     # middleware leaves pre-compressed bodies alone
except Exception:
    _GZ_OK = False


def _jdefault(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (set, frozenset, tuple)):
        return list(v)
    if isinstance(v, Path):
        return str(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


try:
    import orjson as _orjson
except Exception:
    _orjson = None


def json_bytes_response(obj) -> _Response:
    body = None
    if _orjson is not None:
        try:
            body = _orjson.dumps(obj, default=_jdefault, option=_orjson.OPT_NON_STR_KEYS)
        except Exception:
            body = None
    if body is None:
        body = json.dumps(obj, default=_jdefault, ensure_ascii=False, separators=(",", ":")).encode()
    headers = {"Cache-Control": "no-store"}
    if _GZ_OK and len(body) > 4096:
        body = _gzip.compress(body, compresslevel=5)
        headers.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return _Response(content=body, media_type="application/json", headers=headers)


_RCACHE: dict = {}
_RLOCKS: dict = {}
_HEAVY = threading.Semaphore(2)
import gc as _gc
_gc.set_threshold(20000, 20, 50)     # young collections less often (each one pauses the event loop too)
_LAST_TRIM = [0.0]


def _trim_memory():
    """A month report builds hundreds of thousands of order dicts; Python frees them but keeps the memory. Hand it
    back to the system (at most every 30 s) so Railway's memory stays low."""
    if time.monotonic() - _LAST_TRIM[0] < 30:
        return
    _LAST_TRIM[0] = time.monotonic()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)       # releases the GIL; a full gc.collect() here froze the loop for 5 s
    except Exception:
        pass
import sys as _sys
_sys.setswitchinterval(0.002)        # worker threads crunching a report hand the CPU back to the event loop every 2 ms
_RGUARD = threading.Lock()


def report_cache(ttl_live: float = 30, ttl_past: float = 300, stale: bool = True, live_if=None):
    """Reports over many orders (week, month, fleets, riders…) are computed once and served from memory; several
    dispatchers opening the same page share ONE computation. When a cached report is older than its ttl it is still
    served at once (stale-while-revalidate) and a fresh one is computed in the background — so after the first
    computation nobody waits for a month of orders again. Any change (POST) clears the cache."""
    def deco(fn):
        @_functools.wraps(fn)
        def wrapper(*a, **kw):
            key = (fn.__name__, a, tuple(sorted(kw.items())))
            period = str(kw.get("period") or kw.get("day") or "")
            lv = live_if(kw) if live_if else period in ("", "today")
            live = bool(lv)
            ttl = (float(lv) if not isinstance(lv, bool) and lv else ttl_live) if live else ttl_past
            max_stale = (ttl * 4 if live else 1800) if stale else ttl
            hit = _RCACHE.get(key)
            age = time.monotonic() - hit[0] if hit else None
            if hit and age < ttl:
                return hit[1]
            with _RGUARD:
                lk = _RLOCKS.setdefault(key, threading.Lock())
            if hit and age < max_stale:
                if lk.acquire(blocking=False):            # nobody refreshing yet → refresh in the background
                    def refresh():
                        try:
                            with _HEAVY:
                                _RCACHE[key] = (time.monotonic(), fn(*a, **kw))
                                _trim_memory()
                        except Exception as e:
                            log.warning("background refresh of %s failed: %s", fn.__name__, e)
                        finally:
                            lk.release()
                    threading.Thread(target=refresh, daemon=True).start()
                return hit[1]
            with lk:
                hit = _RCACHE.get(key)
                if hit and time.monotonic() - hit[0] < ttl:
                    return hit[1]
                with _HEAVY:                                 # at most two big computations at once — the loop keeps its CPU share
                    out = fn(*a, **kw)
                    _trim_memory()
                _RCACHE[key] = (time.monotonic(), out)
                if len(_RCACHE) > 150:
                    for k, _ in sorted(_RCACHE.items(), key=lambda kv: kv[1][0])[:50]:
                        _RCACHE.pop(k, None)
                return out
        return wrapper
    return deco


@report_cache(60, 600)
def _insights_cached(period: str = "today", city: str = "") -> dict:
    return store.insights(period, datetime.now(UTC), rules, sessions_ok=STATE['sync']['mode'] == 'api', city=city)


def fast_json(fn):
    @_functools.wraps(fn)
    def wrapper(*a, **kw):
        out = fn(*a, **kw)
        return out if isinstance(out, _Response) else json_bytes_response(out)
    return wrapper


# ====================================================================== sync
def rider_name(u: dict) -> str:
    p = u.get("profile") or {}
    return " ".join(x for x in [p.get("first_name"), p.get("last_name")] if x).strip() or u.get("email") or "Rider"


MT_USER: dict = {k[8:]: v for k, v in store.get_settings().items() if k.startswith("mt_user:")}


def remember_mt_user(rid: str, u: dict, batch: dict = None):
    """The rider's MotionTools login (the part of the email before @) — tells apart riders with the same name."""
    email = str(u.get("email") or (u.get("profile") or {}).get("email") or "").strip()
    user = email.split("@")[0].strip()[:60] if "@" in email else ""
    if rid and user and MT_USER.get(rid) != user:
        MT_USER[rid] = user
        if batch is None:
            store.set_settings({f"mt_user:{rid}": user})
        else:
            batch[f"mt_user:{rid}"] = user


def login_of(rid: str) -> str:
    """@login without the @: the Intercom username, else the MotionTools login."""
    return (INTERCOM_USER.get(rid) or MT_USER.get(rid) or "") if rid else ""


def full_name(rid: str, fallback: str = "") -> str:
    """The name as MotionTools has it (first + last) — an order often only carries the first name."""
    n = ((STATE["riders"].get(rid) or {}).get("name") or "") if rid else ""
    ok = n and n != "Rider" and "@" not in n
    return n if ok and len(n) >= len(fallback or "") else (fallback or (n if ok else ""))


def handle(rid: str) -> str:
    """What tells this rider apart from others with the same name: "@login", else the end of his phone number, else the
    start of his MotionTools id."""
    u = login_of(rid)
    if u:
        return "@" + u
    ph = "".join(ch for ch in ((STATE["riders"].get(rid) or {}).get("phone") or projector.phones.get(rid) or "") if ch.isdigit()) if rid else ""
    return f"☎ …{ph[-4:]}" if len(ph) >= 6 else (f"#{rid[:6]}" if rid else "")


async def sync_riders(now: datetime):
    rows = await mt.list_drivers(AREAS)
    if rows is None:
        return
    if rows and "rider" not in STATE["raw_samples"]:
        STATE["raw_samples"]["rider"] = rows[0]
    busy_order = {o["rider_id"]: o["id"] for o in list(STATE["orders"].values()) if o["rider_id"]}
    logins = {}
    for u in rows:
        rid = u.get("id")
        if not rid:
            continue
        remember_mt_user(rid, u, logins)
        loc = u.get("location") or {}
        online = u.get("status") == "online"
        mt_phone = (u.get("profile") or {}).get("phone_number") or ""
        info = {"id": rid, "name": rider_name(u), "phone": projector.phone_for(rid, mt_phone), "mt_phone": mt_phone,
                "online": online, "lat": loc.get("lat"), "lng": loc.get("lng"),
                "active_ids": [u["active_tour_id"]] if u.get("active_tour_id") else []}   # docs 2026-03-11: active_hailing_booking_ids is deprecated
        STATE["riders"][rid] = info
        store.upsert_rider(rid, info["name"], info["phone"], online, info["lat"], info["lng"], info["active_ids"], now)
        if online:
            tracker.push(rid, info["lat"], info["lng"], now)
            if rid in busy_order or info["active_ids"]:
                store.record_position(rid, info["lat"], info["lng"], busy_order.get(rid), now)
    if logins:
        store.set_settings(logins)
    STATE["sync"]["riders_seen"] = len(rows)


async def sync_orders(now: datetime):
    rows = await mt.list_bookings(AREAS, ACTIVE_STATUSES)
    if rows is None:
        STATE["sync"]["last_error"] = mt.stats["last_error"]
        return False
    if rows and "booking" not in STATE["raw_samples"]:
        STATE["raw_samples"]["booking"] = rows[0]
    parsed = [parse_booking(b) for b in rows]
    per_rider = {}
    for o in parsed:
        if o["rider_id"]:
            per_rider[o["rider_id"]] = per_rider.get(o["rider_id"], 0) + 1
    seen = set()
    for o in parsed:
        if not o["id"]:
            continue
        seen.add(o["id"])
        prev = STATE["orders"].get(o["id"]) or {}
        o["promised_at"] = prev.get("promised_at") or o.get("promised_at") or o.get("eta_customer")   # first ETA = the plan
        STATE["orders"][o["id"]] = o
        store.upsert_order(o, now, stacked=per_rider.get(o["rider_id"], 0) >= 2)
        if o["rider_id"] and o["rider_lat"] is not None:
            tracker.push(o["rider_id"], o["rider_lat"], o["rider_lng"], now)
            store.record_position(o["rider_id"], o["rider_lat"], o["rider_lng"], o["id"], now)
    for oid in [k for k in list(STATE["orders"]) if k not in seen]:
        b = await mt.get_booking(oid)
        o = parse_booking(b) if b else None
        if o and o["id"]:
            o["promised_at"] = STATE["orders"][oid].get("promised_at") or o.get("promised_at")   # keep the plan it had
            if o["phase"] not in ("delivered", "cancelled"):
                o["phase"] = "delivered" if o["delivered_at"] else "cancelled"
            store.upsert_order(o, now, stacked=False)
            why = "delivered" if o["phase"] == "delivered" else "cancelled"
        else:
            why = "order closed"
        for key in [k for k in STATE["open_alerts"] if k[0] == oid]:
            store.resolve_alert(STATE["open_alerts"].pop(key), why, now)
            STATE["sev"].pop(key, None)
            STATE["heads"].pop(key, None)
        STATE["orders"].pop(oid, None)
    store.close_missing(seen, now)
    STATE["sync"]["orders_seen"] = len(seen)
    STATE["sync"]["last_ok"] = iso(now)
    STATE["sync"]["last_error"] = None
    return True


async def backfill_done(day: datetime) -> int:
    """Pull every finished order of one (Berlin) day, so reports are complete even after downtime."""
    date = day.astimezone(BERLIN).strftime("%Y-%m-%d")
    n = 0
    for statuses in (["done", "paid", "processing_payment"], ["cancelled"]):
        rows = await mt.list_bookings(AREAS, statuses, extra={"local_done_at": date}, history=True)
        if rows is None:
            rows = await mt.list_bookings(AREAS, statuses, extra={"date": date}, history=True)
        for b in rows or []:
            o = parse_booking(b)
            if o["id"] and (o["delivered_at"] or o["phase"] == "cancelled"):
                store.upsert_order(o, datetime.now(UTC), stacked=False)
                n += 1
    STATE["sync"]["backfilled"] += n
    return n


# ====================================================================== webhook mode: use whatever the API still allows
async def probe_endpoints(now: datetime, quiet: bool = False):
    """Test every MotionTools endpoint once (startup + hourly). Restricted ones are skipped until the next probe."""
    if not mt.enabled:
        return
    sample_order = next(iter(list(STATE["orders"].values())), None) or next(iter(store.orders_in("week", now, limit=1)), None)
    sample_place = next((o.get("place_id") for o in [sample_order] if o and o.get("place_id")), None) \
        or next(iter(projector.places), None)
    sample_rider = (sample_order or {}).get("rider_id") or next(iter(STATE["riders"]), None)
    await mt.probe(booking_id=(sample_order or {}).get("id"), place_id=sample_place, user_id=sample_rider)
    STATE["sync"]["probe_at"] = iso(now)
    if not quiet:
        store.log("info", "MotionTools endpoint check: " + mt.endpoint_summary())


ENRICH_BG_PER_HOUR = int(env("ENRICH_BG_PER_HOUR", "30") or 30)
ENRICH_LOG: list = []


async def enrich_order(bid: str, now: datetime = None, bg: bool = True) -> bool:
    """Webhook mode: read one booking through the API (if the detail endpoint is open) and fill the gaps.
    MotionTools allows only a small number of detail reads per hour in restricted mode — background enrichment
    (new orders, alerts) gets ENRICH_BG_PER_HOUR of them, so a rider asking for the customer's number always
    finds quota left (bg=False skips the budget)."""
    if not mt.enabled or not mt.detail_available():
        return False
    t = time.time()
    ENRICH_LOG[:] = [x for x in ENRICH_LOG if t - x < 3600]
    if bg and len(ENRICH_LOG) >= ENRICH_BG_PER_HOUR:
        return False
    if bg:
        ENRICH_LOG.append(t)
    b = await mt.get_booking(bid)
    if not b:
        return False
    now = now or datetime.now(UTC)
    if "booking" not in STATE["raw_samples"]:
        STATE["raw_samples"]["booking"] = b
    async with ENRICH_LOCK:
        o = STATE["orders"].get(bid) or store.order(bid)
        if o is None:
            return False
        o.setdefault("stop_types", {})
        p = parse_booking(b)
        if AREAS and p.get("area") and p["area"] not in AREAS:
            return False
        projector.merge_api(o, p, now)
        STATE["sync"]["enriched"] += 1
        if p.get("area") and p.get("area_name") and p["area"] not in store.city_map:
            store.set_city_name(p["area"], p["area_name"])        # the API told us the city's name — keep it for every order of that area
            NETWORK_CACHE.clear()
        if p.get("rider_id"):
            r = STATE["riders"].get(p["rider_id"])
            if r is not None and p.get("rider") and not r.get("name"):
                r["name"] = p["rider"]
    return True


def org_of(u: dict) -> str:
    """The rider's MotionTools organization = the fleet. The field name differs between tenants, so several are tried;
    a dict becomes its name / code / id."""
    for src in (u, u.get("profile") or {}, u.get("user") or {}):
        for key in ("organization", "organisation", "organization_name", "organisation_name", "org", "company", "fleet", "team", "organization_id"):
            v = src.get(key)
            if isinstance(v, dict):
                v = v.get("name") or v.get("code") or v.get("title") or v.get("id")
            if isinstance(v, (str, int)) and str(v).strip():
                return str(v).strip()[:60]
    return ""


FLEET_FILL = {"running": False, "done": 0, "skipped": 0}


async def fleet_fill_loop():
    """After a start: read the organization of every rider that has none yet, one call every 2 s — 600 riders in
    20 minutes, nothing to type.  Riders whose fleet was typed in Settings are left alone."""
    if FLEET_FILL["running"] or not mt.enabled:
        return
    FLEET_FILL["running"] = True
    try:
        known = {r["id"] for r in store.riders()} | set(STATE["riders"])
        todo = [rid for rid in known if not store.fleet_map.get(rid)]
        for rid in todo:
            if mt.blocked(USER_PATH):
                await asyncio.sleep(600)
                continue
            try:
                if await enrich_rider(rid, force=True):
                    FLEET_FILL["done"] += 1
                else:
                    FLEET_FILL["skipped"] += 1
            except Exception as e:
                log.warning("fleet fill %s: %s", rid, e)
            await asyncio.sleep(2)
        if todo:
            found = sum(1 for rid in todo if store.fleet_map.get(rid))
            store.log("info", f"fleets read from MotionTools organizations: {found} of {len(todo)} riders" + ("" if found else " — no organization field found in the rider profile (see Settings → System → raw samples)"))
            INSIGHTS_CACHE.clear()
    finally:
        FLEET_FILL["running"] = False


async def enrich_rider(rid: str, now: datetime = None, force: bool = False) -> bool:
    """Webhook mode: name, phone and organization (= fleet) of a rider through /api/users/{id} (once a day per rider)."""
    if not rid or not mt.enabled or mt.blocked(USER_PATH):
        return False
    now = now or datetime.now(UTC)
    last = ENRICHED_RIDERS.get(rid)
    if last and now - last < timedelta(hours=24) and not force:
        return False
    ENRICHED_RIDERS[rid] = now
    u = await mt.get_user(rid)
    if not u:
        return False
    r = projector.rider(rid)
    remember_mt_user(rid, u)
    name = rider_name(u)
    if name and name != "Rider":
        r["name"] = name
    mt_phone = (u.get("profile") or {}).get("phone_number") or u.get("phone_number") or ""
    if mt_phone:
        r["mt_phone"] = mt_phone
        r["phone"] = projector.phone_for(rid, mt_phone)
    org = org_of(u)
    if org and store.fleet_map.get(rid) != org and not store.get_settings().get(f"fleet_manual:{rid}"):
        store.set_fleet(rid, org)                                 # organization in MotionTools = fleet (typed names win)
        INSIGHTS_CACHE.clear()
    if u.get("status") in ("online", "offline", "busy", "available"):
        r["online"] = u["status"] != "offline"
        r["api_status_at"] = iso(now)
        if r["online"]:
            r["last_seen"] = iso(now)
    loc = u.get("location") or {}
    if loc.get("lat") is not None:
        r["lat"], r["lng"] = loc.get("lat"), loc.get("lng")
    if "rider" not in STATE["raw_samples"]:
        STATE["raw_samples"]["rider"] = u
    store.upsert_rider(rid, r["name"] or "Rider", r["phone"], r["online"], r.get("lat"), r.get("lng"),
                       [o["id"] for o in list(STATE["orders"].values()) if o["rider_id"] == rid], now)
    for o in list(STATE["orders"].values()):
        if o["rider_id"] == rid and not o["rider"]:
            o["rider"] = r["name"]
    return True


async def enrich_place(pid: str) -> bool:
    """Webhook mode: restaurant name through /api/places/{id} (if open) — otherwise typed in Settings."""
    if not pid or projector.places.get(pid) or not mt.enabled or mt.blocked(PLACE_PATH):
        return False
    p = await mt.get_place(pid)
    if not p:
        return False
    name = p.get("name") or p.get("title") or ""
    loc = p.get("location") if isinstance(p.get("location"), dict) else {}
    lat, lng = p.get("lat", loc.get("lat")), p.get("lng", loc.get("lng"))
    if lat is not None and lng is not None:
        projector.set_place_ll(pid, lat, lng)
    # docs (ShowPlace): street, number, zip_code, city
    addr = " ".join(str(x) for x in [p.get("street"), p.get("number"), p.get("zip_code"), p.get("city")] if x)
    if name:
        projector.set_place(pid, name)
        store.log("info", f"restaurant named from MotionTools: {name}" + (f" ({addr})" if addr else ""))
        return True
    return False


async def enrich_after_event(p: dict):
    """Runs in the background after each webhook event so the webhook answers MotionTools immediately."""
    d = p.get("data") or {}
    rtype, ev = str(p.get("resource_type") or ""), str(p.get("event") or "")
    try:
        if rtype == "booking" and ev == "created":
            pids = d.get("place_ids") or []
            await enrich_place(pids[0] if isinstance(pids, list) and pids else (pids if isinstance(pids, str) else ""))
            # the hourly quota goes to dispatched orders only — a pre-order on hold for 3 hours can wait
            if (d.get("status") or "") in DISPATCHED and await enrich_order(d.get("booking_id")):
                evaluate_all(datetime.now(UTC))
        elif rtype == "booking" and ev == "transition" and str(d.get("to") or "") in DISPATCHED:
            if await enrich_order(d.get("booking_id")):
                evaluate_all(datetime.now(UTC))
        elif rtype == "booking" and d.get("driver_id"):
            await enrich_rider(d.get("driver_id"))
        elif rtype == "driver" and d.get("driver_id"):
            await enrich_rider(d.get("driver_id"))
        elif rtype == "tour" and ev == "transition" and d.get("to") == "claimed":
            users = d.get("affected_user_ids") or []
            await enrich_rider(users[0] if isinstance(users, list) and users else users if isinstance(users, str) else "")
    except Exception as e:
        log.exception("enrichment failed: %s", e)


SWEEP_POS = {"i": 0}


async def sweep_rider_status(now: datetime):
    """Every 2 min, 2 riders: round-robin through every rider known today and ask MotionTools whether they are
    online — the only way to count riders who are online but had no order and no online event. ~60 calls/hour;
    if the hourly quota ends, the client stops by itself until the next hour."""
    if mt.blocked(USER_PATH):
        return
    cutoff = iso(now - timedelta(minutes=30))
    rids = sorted(rid for rid, r in list(STATE["riders"].items()) if (r.get("last_seen") or "") < cutoff and (r.get("api_status_at") or "") < cutoff)
    if not rids:
        return
    changed = False
    for _ in range(2):
        rid = rids[SWEEP_POS["i"] % len(rids)]
        SWEEP_POS["i"] += 1
        if await enrich_rider(rid, now, force=True):
            changed = True
    if changed:
        evaluate_all(datetime.now(UTC))


async def recheck_offline_riders(now: datetime):
    """Every 10 min: riders we show as OFFLINE while they hold an order — ask MotionTools (rider detail is open)
    whether that is still true, at most 6 per run. A wrong 'offline' would otherwise raise a red alert for nothing."""
    if mt.blocked(USER_PATH):
        return
    holding = {o["rider_id"] for o in list(STATE["orders"].values()) if o["rider_id"] and o["phase"] not in ("on_hold",)}
    todo = [rid for rid in holding if STATE["riders"].get(rid, {}).get("online") is False][:6]
    changed = False
    for rid in todo:
        if await enrich_rider(rid, now, force=True):
            changed = True
    if changed:
        evaluate_all(datetime.now(UTC))


async def refresh_live_orders(now: datetime):
    """Webhook mode, every 5 min: re-read a few live orders through the detail endpoint if it is open.
    MotionTools gives restricted accounts a small HOURLY quota per endpoint, so the budget goes to the
    orders that matter: those with open alerts, oldest first, at most 5 per run."""
    tpl = mt.stats.get("detail_path")
    if not tpl or mt.blocked(tpl):
        return
    with_alerts = {k[0] for k in STATE["open_alerts"]}
    todo = sorted((o for o in list(STATE["orders"].values()) if o["id"] in with_alerts and o["phase"] != "on_hold"),
                  key=lambda o: o.get("dispatched_at") or now)[:5]
    changed = False
    for o in todo:
        if mt.blocked(tpl):
            break
        if await enrich_order(o["id"], now):
            changed = True
    if changed:
        evaluate_all(datetime.now(UTC))


class _NullStore:
    """Store stand-in for replays: the projector's side effects go nowhere."""
    def get_settings(self): return {}
    def set_settings(self, v): pass
    def order(self, bid): return None
    def upsert_order(self, *a, **k): pass
    def record_position(self, *a, **k): pass
    def upsert_rider(self, *a, **k): pass
    def resolve_alert(self, *a, **k): pass
    def log(self, *a, **k): pass


def replay_events(max_lines: int = 3000000) -> dict:
    """Rebuild every order of the stored raw events from scratch (same rules as live), finished ones included.
    Streams through the daily event files (oldest first) so a 25-city week never has to fit in memory as text."""
    state = {"orders": {}, "riders": {}, "open_alerts": {}, "sev": {}, "heads": {}}
    pj = Projector(state, _NullStore(), RiderTracker(), AREAS, keep_finished=True)
    pj.places = dict(projector.places)
    pj.lead_min = rules.release_lead_min
    n = 0
    for path in event_files():
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    n += 1
                    if n > max_lines:
                        break
                    try:
                        pj.apply(json.loads(line))
                    except Exception as e:            # one bad event must not stop the replay
                        if n % 1000 == 0:
                            log.warning("replay skipped an event: %s", e)
        except Exception as e:
            log.warning("could not read %s: %s", path, e)
    if not n:
        return {}
    pj.release_due(datetime.now(UTC))
    return state["orders"]


COPY_TIMES = ("created_at", "dispatched_at", "accepted_at", "started_at", "at_restaurant_at", "picked_up_at",
              "at_customer_at", "delivered_at", "scheduled_at", "last_event_at", "eta_at", "promised_at")


def repair_from_events(now: datetime, replayed: dict = None) -> int:
    """At startup: replay the stored events and give every order of the last 7 days the full, correct story —
    real dispatch moment (on hold until pickable), every rider who had it (accepted / handed back / arrived / ...),
    and the timestamps of the rider who actually delivered.  Enrichment (names, addresses, phones) is kept."""
    replayed = replay_events() if replayed is None else replayed
    if not replayed:
        return 0
    targets = {o["id"]: o for o in store.orders_in("week", now)}
    targets.update(STATE["orders"])
    n = 0
    WATCH = tuple(COPY_TIMES) + ("history", "reassigned", "tour_id", "stop_types", "eta_restaurant", "eta_customer", "status", "rider_id", "rider",
                                 "place_id", "restaurant", "cancelled", "cancel_reason", "phase")
    store.begin_batch()
    for bid, o in targets.items():
        r = replayed.get(bid)
        if r is None:
            continue
        before = repr([o.get(k) for k in WATCH])
        finished = o["phase"] in ("delivered", "cancelled", "closed")
        if r.get("partial") and not r.get("history"):
            continue                                        # we saw almost nothing of this order — leave it
        for k in COPY_TIMES:
            if r.get(k) is not None or (not r.get("partial") and not finished and k in ("dispatched_at", "accepted_at", "started_at")):
                o[k] = r.get(k)                             # a finished order never loses a timestamp to a gap in the event log
        for k in ("history", "reassigned", "tour_id", "stop_types", "eta_restaurant", "eta_customer", "status"):
            if r.get(k) not in (None, [], {}):
                o[k] = r[k]
        if r.get("rider_id") or (r.get("reassigned") and not finished):
            o["rider_id"], o["rider"] = r.get("rider_id"), r.get("rider") or ""
        if r.get("place_id") and not o.get("place_id"):
            o["place_id"] = r["place_id"]
            o["restaurant"] = projector.restaurant_name(r["place_id"])
        if r.get("cancelled"):
            o["cancelled"] = True
            o["cancel_reason"] = o.get("cancel_reason") or r.get("cancel_reason") or ""
        if not finished or r["phase"] in ("delivered", "cancelled"):
            o["phase"] = phase_from(r) if not finished else r["phase"]
        if repr([o.get(k) for k in WATCH]) == before:
            continue                                        # nothing new for this order — no write
        store.upsert_order(o, now, stacked=bool(o.get("stacked")), force=True)
        n += 1
        if n % 500 == 0:
            store.end_batch(); time.sleep(0.05); store.begin_batch()     # commit in chunks, let readers through
    # orders whose events reached the log but never the live board (server died in between): add them now
    recent = now - timedelta(hours=36)
    for bid, r in replayed.items():
        if bid in targets or r.get("partial"):
            continue
        last = r.get("last_event_at") or r.get("created_at")
        if not last or last < recent:
            continue
        r["phase"] = phase_from(r)
        store.upsert_order(r, now, stacked=False, force=True)
        if r["phase"] not in ("delivered", "cancelled", "closed"):
            STATE["orders"].setdefault(bid, r)
        n += 1
    store.end_batch()
    return n


def alert_payload(o: dict, c: dict) -> dict:
    r = STATE["riders"].get(o["rider_id"] or "", {})
    lat, lng = (r.get("lat"), r.get("lng")) if r.get("lat") is not None else (o["rider_lat"], o["rider_lng"])
    return {"order_id": o["id"], "order_ref": o["ref"], "rider_id": o["rider_id"], "rider": o["rider"] or r.get("name", ""),
            "kind": c["kind"], "severity": c["severity"], "headline": c["headline"], "action": c["action"],
            "restaurant": o["restaurant"], "phone": r.get("phone") or "", "restaurant_phone": o["restaurant_phone"],
            "map_url": f"https://maps.google.com/?q={lat:.5f},{lng:.5f}" if lat is not None else ""}


PROGRESS = {"accepted": 0, "to_restaurant": 1, "at_restaurant": 2, "to_customer": 3, "at_customer": 4}


def compute_stacks(now: datetime):
    """Double orders: the rider works one order at a time. The order whose next stop has the earliest ETA is the
    'current' one (fallback: the one further along, then the earlier dispatched); the others are queued behind it."""
    by_rider = {}
    for o in list(STATE["orders"].values()):
        if o["rider_id"] and o["phase"] in PROGRESS:
            by_rider.setdefault(o["rider_id"], []).append(o)
    stack = {}
    for rid, rs in by_rider.items():
        if len(rs) < 2:
            continue

        def rank(o):
            eta = o.get("eta_customer") if o.get("picked_up_at") else o.get("eta_restaurant")
            return (0 if eta else 1, eta or now, -PROGRESS.get(o["phase"], 0), o.get("dispatched_at") or now)
        active = sorted(rs, key=rank)[0]
        for o in rs:
            stack[o["id"]] = {"with": [x["ref"] for x in rs if x is not o], "queued": o is not active,
                              "behind": active["ref"] if o is not active else ""}
    STATE["stack"] = stack


def evaluate_all(now: datetime):
    t0 = time.monotonic()
    store.begin_batch()
    try:
        _evaluate_all(now)
    finally:
        store.end_batch()
        STATE["eval_ms"] = int((time.monotonic() - t0) * 1000)


def _evaluate_all(now: datetime):
    compute_stacks(now)
    by_order: dict = {}
    for oid, kind in list(STATE["open_alerts"]):
        by_order.setdefault(oid, []).append(kind)
    for key in [k for k in list(STATE["open_alerts"]) if k[0] not in STATE["orders"]]:
        store.resolve_alert(STATE["open_alerts"].pop(key), "order completed", now)
        STATE["sev"].pop(key, None)
        STATE["heads"].pop(key, None)
    for o in list(STATE["orders"].values()):
        r = STATE["riders"].get(o["rider_id"] or "")
        queued = STATE["stack"].get(o["id"], {}).get("queued", False)
        conds = {c["kind"]: c for c in evaluate(o, now, rules, tracker, r["online"] if r else None, queued=queued)}
        for kind, c in conds.items():
            key = (o["id"], kind)
            payload = alert_payload(o, c)
            STATE["sev"][key] = c["severity"]
            STATE["heads"][key] = c["headline"]
            if key in STATE["open_alerts"]:
                store.update_alert(STATE["open_alerts"][key], payload, now)
            else:
                STATE["open_alerts"][key] = store.open_alert(payload, now)
        for key in [(o["id"], kind) for kind in by_order.get(o["id"], ()) if kind not in conds and (o["id"], kind) in STATE["open_alerts"]]:
            store.resolve_alert(STATE["open_alerts"].pop(key), PHASE_LABEL.get(o["phase"], o["phase"]).lower(), now)
            STATE["sev"].pop(key, None)
            STATE["heads"].pop(key, None)


def webhook_watch(now: datetime):
    """Webhook mode: MotionTools pauses a webhook when our server answered with errors for a while (it happened when the
    volume was full). Nothing then arrives — the board would silently freeze. So: no event for 15 min while there are
    live orders (or riders online during opening hours) = a warning banner + a log line."""
    s = STATE["sync"]
    last = ts(s["last_webhook"]) if s["last_webhook"] else None
    ref = max(STARTED, last) if last else STARTED
    s["silent_min"] = int((now - ref).total_seconds() // 60)
    live = sum(1 for o in list(STATE["orders"].values()) if o["phase"] not in ("on_hold", "delivered", "cancelled", "closed"))
    online = sum(1 for r in list(STATE["riders"].values()) if r.get("online"))
    hour = now.astimezone(BERLIN).hour
    matters = live > 0 or (online > 0 and 11 <= hour < 23)
    limit = 5 if live >= 10 else 15                      # busy evening: 5 silent minutes already means the webhook is blocked
    s["webhook_silent"] = s["mode"] == "webhook" and s["silent_min"] >= limit and matters
    if s["webhook_silent"] and not s["silent_logged"]:
        s["silent_logged"] = True
        store.log("error", f"no MotionTools events for {s['silent_min']} min while {live} orders are live / {online} riders online — "
                           "is the webhook still active in MotionTools (Settings → Webhooks)?")
    elif not s["webhook_silent"] and s["silent_logged"] and s["silent_min"] < limit:
        s["silent_logged"] = False
        store.log("info", "MotionTools events are arriving again")


def snapshot_yesterday(now: datetime):
    """Freeze yesterday's report once per day (5 min after the operating day rolls over)."""
    if LITE:
        return
    local = now.astimezone(BERLIN)
    yday = day_key(now - timedelta(days=1))
    if STATE["sync"]["last_snapshot"] == yday or (local.hour == store_mod.DAY_STARTS_AT and local.minute < 5):
        return
    if store.daily(yday) is None or STATE["sync"]["last_snapshot"] is None:
        data = store.insights(yday, now, rules, sessions_ok=STATE['sync']['mode'] == 'api')
        data["day"] = yday
        store.save_daily(yday, data)
        for c in store.cities_on(yday):
            dc = store.insights(yday, now, rules, sessions_ok=STATE['sync']['mode'] == 'api', city=c)
            dc["day"] = yday
            store.save_daily(yday, dc, city=c)
        store.log("info", f"daily report frozen for {yday}: {data['delivered']} delivered, {data['within_pct']}% within target")
    STATE["sync"]["last_snapshot"] = yday


async def evaluate_loop():
    """Alerts are re-evaluated at most every 2 s, not after every single webhook event (at peak MotionTools sends
    several GPS events per second; evaluating ~100 alerts for each of them kept the server busy with nothing new)."""
    while True:
        try:
            if DIRTY["events"]:
                DIRTY["events"] = 0
                t0 = time.monotonic()
                evaluate_all(datetime.now(UTC))
                STATE["eval_ms"] = int((time.monotonic() - t0) * 1000)
        except Exception as e:
            log.exception("evaluate failed: %s", e)
        await asyncio.sleep(2)


def _gc_freeze():
    """Everything loaded at start-up (today's orders, riders, caches) lives for hours: move it out of the garbage
    collector's view, so its full collections — which pause every thread, the event loop included — stay short."""
    try:
        import gc
        gc.freeze()
    except Exception:
        pass


def prewarm_v2():
    """/v2 after a start: the index for one restaurant's orders, the day cube of the last 9 weeks (each finished day
    once, then kept on disk), and the three first views — so nobody waits for the first numbers."""
    time.sleep(8)
    try:
        store._exec("CREATE INDEX IF NOT EXISTS ix_orders_rest_day ON orders(restaurant, day)")
    except Exception as e:
        log.warning("restaurant index: %s", e)
    try:
        analytics.warm(store, rules, datetime.now(UTC))
        _t = day_key(datetime.now(UTC))                 # rider busy time of the last 5 weeks, for the staffing forecast
        for i in range(1, 36):
            analytics.rider_busy_day(store, (_date.fromisoformat(_t) - timedelta(days=i)).isoformat(), _t)
        _v2_performance_data(period="today", city="", frm="", to="")
        _v2_restaurants_data(period="today", city="", minutes=10, frm="", to="")
        _v2_rider_stats(period="today", city="", fleet="", frm="", to="")
        _v2_review_data(city="", fleet="")              # weekly review + accounts that move together (Riders page)
        analytics.gps_pairs_ensure(store, datetime.now(UTC))
        _v2_twins_data(city="", days=14)
    except Exception as e:
        log.warning("v2 prewarm: %s", e)
    while True:                                        # weather for the staffing forecast: every hour
        try:                                           # GPS of yesterday → kept as a daily summary before the raw points go
            analytics.gps_pairs_ensure(store, datetime.now(UTC))
        except Exception as e:
            log.warning("gps pairs: %s", e)
        try:
            now = datetime.now(UTC)
            n = analytics.refresh_weather(analytics.city_coords(store, projector.place_ll, now), day_key(now))
            STATE["weather"] = {"at": iso(now), "cities": n}
            if n:                                      # the forecast changes with the weather: don't serve the old one
                for k in [k for k in list(_RCACHE) if k[0] == "api_v2_staffing"]:
                    _RCACHE.pop(k, None)
        except Exception as e:
            log.warning("weather refresh: %s", e)
        time.sleep(3600)


def prewarm_reports():
    """After a start, compute the reports people open first (all cities + the default city), one after another."""
    _gc_freeze()
    for c in ("", CITY):
        for call in (lambda: api_fleets(period="week", city=c), lambda: api_insights(period="today", city=c),
                     lambda: api_insights(period="week", city=c), lambda: api_riders_page(period="today", city=c, fleet=""),
                     lambda: api_riders_page(period="week", city=c, fleet="")):
            try:
                call()
            except Exception as e:
                log.warning("prewarm failed: %s", e)
            time.sleep(1)


async def post_start(now: datetime):
    """The slow parts of a start (housekeeping, DB backup, replaying the event log) run AFTER the server is already
    answering — a restart at peak must not take the dashboard down for a minute."""
    loop = asyncio.get_event_loop()
    try:
        projector.seed_seen(await loop.run_in_executor(None, seen_keys_from_log))   # repeat protection across restarts
    except Exception as e:
        log.warning("repeat protection seed failed: %s", e)
    if LITE:                                      # no backup copy, no replay, no report warm-up: that was most of the memory
        await asyncio.sleep(60)
        asyncio.create_task(fleet_fill_loop())
        return
    # housekeeping (old files, GPS purge, vacuum) is NOT done at startup any more — the hourly run at :30 does it.
    # the first minutes after a deploy belong to the people opening the dashboard, so the heavy repair waits too.
    await asyncio.sleep(90)
    try:
        backup = DATA_DIR / f"quickzi-backup-{now.strftime('%Y%m%d-%H%M')}.db"
        recent = [b for b in DATA_DIR.glob("quickzi-backup-*.db") if now.timestamp() - b.stat().st_mtime < 6 * 3600]
        if recent:
            raise RuntimeError("skipped — a backup from the last 6 h exists (restarts must not copy the DB every time)")
        free = shutil.disk_usage(str(DATA_DIR)).free
        if free < store.db_size_bytes() * 1.5:
            raise RuntimeError("skipped — not enough free space on the volume for a copy of the database")
        for old_b in sorted(DATA_DIR.glob("quickzi-backup-*.db")):
            old_b.unlink(missing_ok=True)                # ONE backup is kept: at 10 000 orders a day the DB is GBs
        await loop.run_in_executor(None, store.backup_to, str(backup))
    except Exception as e:
        log.warning("backup failed: %s", e)
    try:
        replayed = await loop.run_in_executor(None, replay_events)          # pure CPU/file work, off the event loop
        n = await loop.run_in_executor(None, repair_from_events, now, replayed)   # thousands of rows with all cities — never on the loop
        if n:
            on_hold = sum(1 for o in list(STATE["orders"].values()) if o["phase"] == "on_hold")
            for o in [x for x in list(STATE["orders"].values()) if x["phase"] in ("delivered", "cancelled")]:
                projector.finish(o, now)              # finished while we were down -> out of the live board
            store.log("info", f"rebuilt {n} orders of the last 7 days from the stored events ({on_hold} live orders on hold)")
            INSIGHTS_CACHE.clear(); PULSE_CACHE.clear(); _RCACHE.clear()
            evaluate_all(datetime.now(UTC))
    except Exception as e:
        log.exception("repair failed: %s", e)
    loop.run_in_executor(None, prewarm_reports)        # in the background: the first visitor after a deploy doesn't wait
    threading.Thread(target=prewarm_v2, daemon=True).start()
    try:
        total = 0
        while True:
            n = await loop.run_in_executor(None, store.backfill_columns)
            total += n
            if n < 2000:
                break
        if total:
            store.log("info", f"{total} older orders received their city / day columns")
        archived = await loop.run_in_executor(None, store.archive_old, now, ARCHIVE_DAYS)
        if archived:
            store.log("info", f"{archived} orders older than {ARCHIVE_DAYS} days archived (numbers kept, details dropped)")
        INSIGHTS_CACHE.clear(); PULSE_CACHE.clear(); NETWORK_CACHE.clear()
    except Exception as e:
        log.exception("backfill failed: %s", e)
    try:
        hb = await loop.run_in_executor(None, store.backfill_handbacks, now)
        if hb:
            store.log("info", f"hand-backs of {hb} stored orders indexed for the Riders / Fleets pages")
        linked = await loop.run_in_executor(None, store.shifts_relink, rider_names())
        if linked:
            store.log("info", f"{linked} shift-sheet names linked to riders seen on orders")
    except Exception as e:
        log.exception("6.3 backfill failed: %s", e)
    asyncio.create_task(fleet_fill_loop())


async def sync_loop():
    first = True
    last_backfill = None
    last_refresh = None
    last_sweep = None
    while True:
        now = datetime.now(UTC)
        STATE["sync"]["runs"] += 1
        try:
            if mt.enabled and first:
                await probe_endpoints(now)                 # learn what this token may read before doing anything
            mode = STATE["sync"]["mode"]
            if mt.enabled and mode == "webhook":
                # every 30 min: re-check endpoints not known yet + close orders that finished while we were down.
                # Webhooks stay the source of truth (MotionTools: subscribe instead of polling lists) — no switch to polling.
                retry_at = STATE["sync"]["api_retry_at"]
                if retry_at is None or now >= datetime.fromisoformat(retry_at):
                    STATE["sync"]["api_retry_at"] = iso(now + timedelta(minutes=30))
                    if not first:
                        await probe_endpoints(now, quiet=True)
                    if mt.stats.get("detail_path"):
                        # finished while we were down? only the oldest few — reading every order burned the hourly quota
                        stale = sorted((o for o in list(STATE["orders"].values()) if o.get("dispatched_at") and (now - o["dispatched_at"]).total_seconds() > 90 * 60),
                                       key=lambda o: o["dispatched_at"])[:10]
                        for o in stale:
                            await enrich_order(o["id"], now)
                if last_sweep is None or (now - last_sweep) >= timedelta(minutes=2):
                    await sweep_rider_status(now)
                    last_sweep = now
                if last_refresh is None or (now - last_refresh) >= timedelta(minutes=5):
                    await refresh_live_orders(now)
                    if int(now.timestamp() // 300) % 2 == 0:
                        await recheck_offline_riders(now)
                    last_refresh = now
                    n = projector.expire(now)
                    if n:
                        store.log("info", f"{n} order(s) closed automatically — no MotionTools events for hours")
                if projector.release_due(now):
                    evaluate_all(now)
                webhook_watch(now)
                STATE["sync"]["orders_seen"] = len(STATE["orders"])
                STATE["sync"]["riders_seen"] = len({o["rider_id"] for o in list(STATE["orders"].values()) if o["rider_id"] and o["phase"] not in ("on_hold", "delivered", "cancelled", "closed")})
                STATE["sync"]["last_ok"] = iso(now)       # webhook mode is healthy as long as we run
            if mt.enabled and STATE["sync"]["mode"] == "api":
                await sync_riders(now)
                ok = await sync_orders(now)
                if not ok and (api_restricted() or all(mt.blocked(p) for p in LIST_PATHS)):
                    set_mode("webhook")
                    STATE["sync"]["last_error"] = None
                    STATE["sync"]["api_retry_at"] = iso(now + timedelta(minutes=30))
                    store.log("error", "MotionTools has this account in restricted API mode — running in WEBHOOK mode "
                                       "(orders rebuilt from events; open endpoints: " + mt.endpoint_summary() + ")")
                    ok = False
                    first = False
                if first and ok:
                    # first run on an empty database: pull the last 7 days so week/month views are populated
                    days = 7 if not store.orders_in("week", now, limit=1) else 2
                    total = 0
                    for i in range(days):
                        total += await backfill_done(now - timedelta(days=i))
                    store.log("info", f"backfilled {total} finished orders from the last {days} days")
                    last_backfill = now
                elif last_backfill is None or (now - last_backfill) > timedelta(minutes=10):
                    await backfill_done(now)
                    last_backfill = now
                if not ok and STATE["sync"]["mode"] == "api":
                    store.log("error", f"MotionTools sync failed: {mt.stats['last_error']}")
            evaluate_all(datetime.now(UTC))
            snapshot_yesterday(now)
            if now.minute == 30 and now.second < SYNC_SECONDS:
                await asyncio.get_event_loop().run_in_executor(None, housekeeping, now, False)
            first = False
        except Exception as e:
            log.exception("sync failed: %s", e)
            STATE["sync"]["last_error"] = str(e)[:300]
            store.log("error", f"sync exception: {e}"[:300])
        try:
            await asyncio.wait_for(WAKE.wait(), timeout=SYNC_SECONDS)
            await asyncio.sleep(2)
        except asyncio.TimeoutError:
            pass
        WAKE.clear()


@app.on_event("shutdown")
def shutdown():
    """Railway stops the old server on every deploy: finish what is queued first (all of it is in the event log
    anyway, this just keeps the live board exact)."""
    t0 = time.monotonic()
    while not EVENT_QUEUE.empty() and time.monotonic() - t0 < 15:
        try:
            process_event(EVENT_QUEUE.get_nowait())
        except Exception:
            pass
    try:
        intercom.ic._flush()                     # the debounced thread file: nothing lost on a restart
    except Exception:
        pass


@app.on_event("startup")
async def startup():
    now = datetime.now(UTC)
    # webhooks (through the relay) are the source of truth; the API only fills gaps (names, phones, addresses).
    # MotionTools' docs: subscribe to webhooks instead of polling the bookings list — so no polling mode any more.
    STATE["sync"]["mode"] = "webhook"
    if store.get_settings().get("sync_mode") not in (None, "webhook"):
        store.set_settings({"sync_mode": "webhook"})
    try:
        import anyio.to_thread
        anyio.to_thread.current_default_thread_limiter().total_tokens = 6 if LITE else 16   # 40 worker threads × a DB reader each was memory for nothing
    except Exception:
        pass
    store.close_stale_sessions(now)
    for o in store.open_orders():
        STATE["orders"][o["id"]] = o
    for a in store.open_alerts():
        STATE["open_alerts"][(a["order_id"], a["kind"])] = a["id"]
        STATE["sev"][(a["order_id"], a["kind"])] = a["severity"]
        STATE["heads"][(a["order_id"], a["kind"])] = a["headline"]
        if a.get("dismissed_at"):
            STATE["hidden"][a["id"]] = True
        elif a.get("snoozed_until") and ts(a["snoozed_until"]) and ts(a["snoozed_until"]) > now:
            STATE["hidden"][a["id"]] = ts(a["snoozed_until"])
    for r in store.riders():
        STATE["riders"][r["id"]] = {"id": r["id"], "name": r["name"], "phone": projector.phone_for(r["id"], r["phone"]),
                                    "mt_phone": r["phone"] if r["phone"] != projector.phones.get(r["id"]) else "",
                                    "online": bool(r["online"]), "lat": r["lat"], "lng": r["lng"], "active_ids": r["active_ids"],
                                    "persisted": True}
    for o in list(STATE["orders"].values()):                 # a rider holding a live order is on the road, whatever the DB says
        if o.get("rider_id"):
            r = projector.rider(o["rider_id"], o.get("rider") or "", now)
            if not r.get("online") and o["phase"] not in ("on_hold",):
                r["online"] = True
    store.log("info", f"server started — {len(STATE['orders'])} open orders, {len(STATE['open_alerts'])} open alerts restored")
    asyncio.create_task(post_start(now))
    asyncio.create_task(evaluate_loop())
    asyncio.create_task(event_worker())
    if not DASH_PASSWORD:
        store.log("error", "DASHBOARD_PASSWORD not set — dashboard refuses all logins")
    if not mt.enabled:
        store.log("error", "MT_API_TOKEN not set — no data will be pulled from MotionTools")
    asyncio.create_task(sync_loop())
    asyncio.create_task(automation_loop())
    asyncio.create_task(city_names_loop())
    asyncio.create_task(intercom_match_loop())
    asyncio.create_task(loop_lag_monitor())
    asyncio.create_task(slack_loop())
    if not LITE:
        asyncio.create_task(weekly_report_loop())


def set_mode(m: str):
    """Webhook vs API mode, remembered across restarts: right after a restart the relay hands over everything it
    kept — those events must be applied at once, not ignored until the first API probe has finished."""
    STATE["sync"]["mode"] = m
    try:
        if store.get_settings().get("sync_mode") != m:
            store.set_settings({"sync_mode": m})
    except Exception:
        pass


# ====================================================================== webhook (wakes the sync)
def _log_events(items: list):
    """Write-ahead: every order event is on disk BEFORE MotionTools / the relay gets its 200 — if the server dies a
    second later, the start-up repair rebuilds the order from this file. GPS points are not logged (90 % of the
    traffic, and a lost position is replaced by the next one)."""
    lines = [json.dumps(p, separators=(",", ":")) for p in items if isinstance(p, dict) and str(p.get("event") or "") not in GPS_EVENTS]
    if not lines:
        return
    try:
        with open(event_file(datetime.now(UTC)), "a") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:                                        # a full disk must never cost a delivery
        log.warning("could not write the event log: %s", e)


def _accept(items: list, via: str):
    s = STATE["sync"]
    now_iso = iso(datetime.now(UTC))
    for p in items:
        if isinstance(p, dict):
            p["_logged"] = True
            try:
                EVENT_QUEUE.put_nowait(p)
            except asyncio.QueueFull:
                WEBHOOK_STATS["dropped"] += 1
    s["webhook_events"] += len(items)
    s["last_webhook"] = now_iso
    s["silent_min"], s["webhook_silent"] = 0, False
    WEBHOOK_STATS[f"{via}_last"] = now_iso
    WEBHOOK_STATS[f"{via}_events"] = WEBHOOK_STATS.get(f"{via}_events", 0) + len(items)


def _secret_ok(secret: str) -> bool:
    if secrets.compare_digest(secret, PATH_SECRET):
        return True
    WEBHOOK_STATS["rejected"] += 1
    WEBHOOK_STATS["last_rejected_path"] = secret[:12] + "…"
    if WEBHOOK_STATS["rejected"] in (1, 10, 100, 1000):
        store.log("error", f"{WEBHOOK_STATS['rejected']} webhook call(s) with a wrong URL secret were ignored — fix the URL in MotionTools")
    return False


@app.api_route("/mt/{secret}", methods=["GET", "HEAD"])
def webhook_probe(secret: str):
    return {"ok": True}                                          # MotionTools / Railway checks: never an error


@app.post("/mt/{secret}")
async def webhook(secret: str, request: Request):
    """MotionTools calls this directly (without the relay). ALWAYS answers 200 at once: MotionTools blocks a webhook
    after 250 failed deliveries in a row, and a wrong secret or a broken body must never count as one."""
    if not _secret_ok(secret):
        return {"ok": True}
    try:
        p = await request.json()
    except Exception:
        return {"ok": True}
    items = p if isinstance(p, list) else [p]
    _log_events(items)
    _accept(items, "direct")
    return {"ok": True}


@app.post("/mt/{secret}/batch")
async def webhook_batch(secret: str, request: Request):
    """Events forwarded by relay.py (the always-on webhook catcher), in MotionTools' order. The 200 comes only after
    the events are written to the event log, so a crash right after loses nothing. 503 (queue full) or 404 (wrong
    secret) → the relay keeps them and retries."""
    if not secrets.compare_digest(secret, PATH_SECRET):
        WEBHOOK_STATS["rejected"] += 1
        raise HTTPException(404)
    try:
        items = await request.json()
    except Exception:
        raise HTTPException(400, "not json")
    if not isinstance(items, list):
        items = [items]
    if EVENT_QUEUE.qsize() + len(items) > EVENT_QUEUE.maxsize - 1000:
        raise HTTPException(503, "busy — retry")
    _log_events(items)
    _accept(items, "relay")
    WEBHOOK_STATS["relay_batches"] = WEBHOOK_STATS.get("relay_batches", 0) + 1
    return {"ok": True, "queued": len(items), "queue": EVENT_QUEUE.qsize()}


def process_event(p: dict):
    """One queued webhook event: raw log, projector, enrichment."""
    if not p.pop("_logged", False):
        _log_events([p])                                          # (already on disk when it came through a webhook)
    if len(STATE["raw_samples"].get("events", [])) < 12:
        STATE["raw_samples"].setdefault("events", []).append(p)
    if STATE["sync"]["mode"] == "webhook" or not mt.stats.get("bookings_path"):   # until the API is PROVEN to work, events are the truth
        name = projector.apply(p)
        STATE["sync"]["events"][name] = STATE["sync"]["events"].get(name, 0) + 1
        if name == "repeat":
            WEBHOOK_STATS["repeats"] = WEBHOOK_STATS.get("repeats", 0) + 1
            return                                                # delivered twice by MotionTools: already done
        DIRTY["events"] += 1                                      # alerts are re-evaluated by evaluate_loop (every 2 s)
        if str(p.get("event") or "") == "transition" and str((p.get("data") or {}).get("to") or "") in ("done", "completed", "finished", "paid", "processing_payment", "cancelled") \
                or str(p.get("event") or "") == "stop_completed":
            PULSE_CACHE["changed_at"] = datetime.now(UTC)         # an order finished — today's numbers are recomputed (max every 15 s)
        if mt.enabled and name != "other area":
            asyncio.create_task(enrich_after_event(p))          # fill names / phones / GPS through open endpoints
    else:
        WAKE.set()


async def event_worker():
    """Processes queued webhook events one by one; a bad event is logged and skipped, never retried, never fatal."""
    while True:
        p = await EVENT_QUEUE.get()
        try:
            process_event(p)                      # on the loop (every reader may iterate STATE safely) …
        except Exception as e:
            WEBHOOK_STATS["worker_errors"] += 1
            log.exception("event failed: %s", e)
            try:
                store.log("error", f"event {p.get('resource_type')}.{p.get('event')} failed: {e}"[:300])
            except Exception:
                pass
        finally:
            EVENT_QUEUE.task_done()
        await asyncio.sleep(0)                    # … but HTTP requests get a turn after EVERY event, also in a burst


# ====================================================================== API
def hm(dt):
    return dt.astimezone(BERLIN).strftime("%H:%M") if dt else None


from slack_notify import SlackNotifier  # noqa: E402
slack = SlackNotifier(store, mt_link, city_of, hm)


async def slack_loop():
    """Priority restaurants → Slack (new order · no rider after N min · cancelled), checked every 20 seconds."""
    await asyncio.sleep(30)
    while True:
        try:
            await slack.tick(list(STATE["orders"].values()), datetime.now(UTC))
        except Exception as e:
            log.warning("slack loop: %s", e)
        await asyncio.sleep(20)


@app.get("/api/slack", dependencies=[Depends(require_login)])
def api_slack():
    return {**slack.status(list(STATE["orders"].values())), **_report_cfg()}


@app.post("/api/slack", dependencies=[Depends(require_login)])
async def api_slack_save(request: Request):
    b = await request.json() or {}
    names = "\n".join(n.strip() for n in str(b.get("restaurants") or "").splitlines() if n.strip())[:4000]
    try:
        mins = str(max(1, min(120, int(b.get("no_rider_min") or 5))))
    except (TypeError, ValueError):
        mins = "5"
    try:
        rest = str(max(1, min(120, int(b.get("rest_min") or 10))))
    except (TypeError, ValueError):
        rest = "10"
    ev = ",".join(e for e in ("new", "norider", "rest", "cancel", "weekly", "daily") if e in (b.get("events") or []))
    upd = {"slack_restaurants": names, "slack_no_rider_min": mins, "slack_rest_min": rest, "slack_events": ev}
    if "report_time" in b and re.fullmatch(r"\d{1,2}:\d{2}", str(b.get("report_time") or "").strip()):
        upd["report_time"] = str(b["report_time"]).strip()
    store.set_settings(upd)
    return {**slack.status(list(STATE["orders"].values())), **_report_cfg()}


@app.post("/api/slack/test", dependencies=[Depends(require_login)])
async def api_slack_test():
    if not slack_notify_webhook():
        return {"ok": False, "error": "SLACK_WEBHOOK_URL is not set in Railway (web service → Variables)"}
    ok = await slack.send("✅ Quickzi dashboard is connected — orders of your priority restaurants will appear here.")
    return {"ok": ok, "error": "" if ok else slack.stats.get("last_error", "")}


def _public_url() -> str:
    """The dashboard's own address for links in Slack (Railway sets RAILWAY_PUBLIC_DOMAIN by itself)."""
    d = env("PUBLIC_URL") or env("RAILWAY_PUBLIC_DOMAIN")
    return "" if not d else (d.rstrip("/") if d.startswith("http") else "https://" + d.rstrip("/"))


def _fmt_n(n) -> str:
    return "–" if n is None else f"{n:,}"


def _hrs(h) -> str:
    return "–" if h is None else (f"{round(h):,}" if abs(h) >= 10 else f"{h:g}")


def _rc(restaurant: str, city: str) -> str:
    """'Vapiano Hamburg' stays as it is; 'McDonald's®' becomes 'McDonald's® (Münster)'."""
    first = (city or "").replace("/", " ").replace("-", " ").split()
    return restaurant if not first or first[0].lower() in (restaurant or "").lower() else f"{restaurant} ({city})"


def _arrow(cur, prev, unit="", better_down=True, digits=0):
    if cur is None or prev is None:
        return ""
    d = round(cur - prev, digits)
    if not d:
        return " (±0 vs the week before)"
    good = (d < 0) == better_down
    if unit == " pts" and abs(d) == 1:
        unit = " pt"
    return f" ({'▲' if d > 0 else '▼'} {abs(d):g}{unit} {'✅' if good else '⚠️'})"


def weekly_report(now: datetime = None) -> dict:
    """The Monday report: last week's restaurant waiting, for the internal Slack channel."""
    now = now or datetime.now(UTC)
    P = analytics.resolve("lastweek", now)
    w = analytics.weekly_waits(store, rules, now, P["a"], P["b"], P["pa"], P["pb"])
    ev = analytics.evidence(store, rules, now, P["a"], P["b"])
    W, PW, base = w["week"], w["prev"], _public_url()
    span = P["label"].split(" · ", 1)[-1]
    link = lambda path, text: f"<{base}{path}|{text}>" if base else text
    L = [f"*📊 Weekly waiting report · {span}*",
         f"Riders waited *{W['avg_wait']}′ per order* at restaurants{_arrow(W['avg_wait'], PW['avg_wait'], '′', digits=1)}",
         f"*{_fmt_n(W['lost_h'])} rider-hours* lost beyond a normal {w['normal']}′ hand-over{_arrow(W['lost_h'], PW['lost_h'], ' h')}",
         f"*{_fmt_n(W['long'])} orders* waited 10+ min ({W['long_pct']} %) · {_fmt_n(W['delivered'])} delivered · "
         f"avg delivery {W['avg_ptod']}′ · within {rules.ptod_target_min}′ *{W['within_pct']} %*{_arrow(W['within_pct'], PW['within_pct'], ' pts', better_down=False)}",
         "", "*Restaurants that cost the most rider-time*"]
    for i, r in enumerate(w["top"], 1):
        delta = f" · {'▲' if r['lost_h'] > (r['prev_lost_h'] or 0) else '▼'} {abs(round(r['lost_h'] - (r['prev_lost_h'] or 0)))} h" if r["prev_lost_h"] is not None else ""
        slow = f" · slowest ~{r['slow_hour']}:00 ({r['slow_avg']}′)" if r["slow_hour"] is not None else ""
        L.append(f"{i}. *{_rc(r['restaurant'], r['city'])}* — {_hrs(r['lost_h'])} h lost · avg {r['avg']}′ · {_fmt_n(r['long'])} long waits{slow}{delta}")
    if w["worse"]:
        L.append("*Getting worse:* " + " · ".join(f"{_rc(x['restaurant'], x['city'])} +{_hrs(x['delta_h'])} h" for x in w["worse"]))
    if w["better"]:
        L.append("*Getting better:* " + " · ".join(f"{_rc(x['restaurant'], x['city'])} −{_hrs(-x['delta_h'])} h" for x in w["better"]))
    if w["cities"]:
        L.append("*Cities with the longest waits:* " + " · ".join(f"{c['city']} {c['avg']}′" for c in w["cities"]))
    L += ["", f"*Evidence for Lieferando:* {_fmt_n(ev['n'])} late orders were late because of the restaurant"
              + (f" ({ev['late_share']} % of the late ones)" if ev["late_share"] is not None else "")
              + (f" — within {ev['target']}′ would be *{ev['within_if_excused']} %* instead of {ev['within_pct']} %." if ev["within_pct"] is not None else ".")
              + " " + link(f"/v2#evidence?wk={P['a']}", "Open the evidence pack")]
    try:                                                   # 9.6: the three fixes that bring the most "within 30′"
        u = analytics.under30(store, rules, now, frm=P["a"], to=P["b"])
        FXN = {"wt": ("🍳", "Kitchens not ready"), "tc": ("📍", "Long rides to the customer"), "acc": ("⏱️", "Orders wait for a rider"),
               "tr": ("🛵", "Riders far from the restaurant"), "ho": ("🚪", "Slow hand-over at the door")}
        fx = [f for f in u["fixes"] if f["saved"]][:3]
        if fx:
            L += ["", f"*To stay under {rules.ptod_target_min}′ — the 3 biggest fixes* (points of \"within {rules.ptod_target_min}′\" each would add on its own)"]
            for f in fx:
                ic, name = FXN[f["key"]]
                if f.get("restaurants"):
                    where = " — start with " + ", ".join(_rc(x["restaurant"], x["city"]) for x in f["restaurants"][:2])
                elif f.get("hours"):
                    where = " — worst: " + ", ".join(f"{x['city']} {x['hour']}:00" for x in f["hours"][:3])
                elif f.get("riders"):
                    where = f" — {len(f['riders'])} riders to coach (names in the dashboard)"
                else:
                    where = ""
                L.append(f"{ic} *{name}*: +{f['pts']} pts ({_fmt_n(f['saved'])} late orders){where}")
            L.append(link(f"/v2#under30?from={P['a']}&to={P['b']}", "Open PTOD under 30"))
    except Exception as e:
        log.warning("weekly report, under-30 part: %s", e)
    acts = []
    if w["top"]:
        t = w["top"][0]
        acts.append(f"Call *{_rc(t['restaurant'], t['city'])}*: {_hrs(t['lost_h'])} rider-hours waiting last week"
                    + (f", worst around {t['slow_hour']}:00." if t["slow_hour"] is not None else "."))
    slow = sorted((r for r in w["top"] if r["slow_hour"] is not None), key=lambda r: -(r["slow_avg"] or 0))
    if slow:
        s0 = slow[0]
        acts.append(f"Send riders a few minutes later to *{_rc(s0['restaurant'], s0['city'])}* around {s0['slow_hour']}:00 (avg wait {s0['slow_avg']}′ then).")
    if ev["n"]:
        acts.append(f"Send the evidence pack ({_fmt_n(ev['n'])} orders) to Lieferando.")
    if acts:
        L += ["", "*This week:*"] + [f"• {a}" for a in acts]
    L += ["", link(f"/v2#restaurants?period=lastweek", "Restaurants · last week") + "  ·  " + link("/v2#staffing", "Staffing forecast")]
    return {"text": "\n".join(L), "week": P["a"]}


def _report_time(st: dict) -> tuple:
    """When the morning reports go out (Settings → Slack), Berlin time. Default 10:00."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (st.get("report_time") or "10:00").strip())
    h, mi = (int(m.group(1)), int(m.group(2))) if m else (10, 0)
    return (h, mi) if 0 <= h < 24 and 0 <= mi < 60 else (10, 0)


def _report_url() -> str:
    import slack_notify
    return slack_notify.report_url()


_DAILY_TRY = {"day": "", "n": 0, "next": 0.0}


async def weekly_report_loop():
    """Every morning at the report time (default 10:00 Berlin) a message with @here in the team's own channel:
    yesterday's long restaurant waits and the link to download the sheet (Excel — opens in Google Sheets). Mondays the
    file also has last week, and the Monday waiting report follows. Each once per day / week. A restart up to 8 hours
    after the time still sends what is due; later (e.g. a deploy at night) it waits for the next morning."""
    from starlette.concurrency import run_in_threadpool
    await asyncio.sleep(90)
    while True:
        try:
            now = datetime.now(UTC)
            loc = now.astimezone(BERLIN)
            st = store.get_settings()
            events = set((st.get("slack_events") or "new,norider,rest,cancel,weekly,daily").split(","))
            rt = _report_time(st)
            mins_late = (loc.hour * 60 + loc.minute) - (rt[0] * 60 + rt[1])
            in_window = 0 <= mins_late < 8 * 60
            today = loc.date().isoformat()
            url = _report_url()
            if "daily" in events and url and in_window and st.get("daily_report_sent") != today \
                    and not (_DAILY_TRY["day"] == today and time.time() < _DAILY_TRY["next"]):
                rep = await run_in_threadpool(daily_report, now)          # also makes the file, so the link opens at once
                ok = await slack.send(rep["text"], url=url)
                if _DAILY_TRY["day"] != today:
                    _DAILY_TRY.update(day=today, n=0)
                _DAILY_TRY["n"] += 1
                store.set_settings({"daily_report_last": json.dumps({"at": iso(now), "slack": ok, "orders": rep["n"],
                                                                     "error": "" if ok else slack.stats.get("last_error", "")})})
                if ok or _DAILY_TRY["n"] >= 3:                           # a failure is retried twice, 10 minutes apart
                    store.set_settings({"daily_report_sent": today})
                    log.info("daily long-waits report sent: %s", ok)
                else:
                    _DAILY_TRY["next"] = time.time() + 600
            monday = (loc - timedelta(days=loc.weekday())).date().isoformat()
            if url and "weekly" in events and loc.weekday() in (0, 1) and in_window and st.get("slack_weekly_sent") != monday \
                    and ("daily" not in events or store.get_settings().get("daily_report_sent") == today or loc.weekday() == 1):
                rep = await run_in_threadpool(weekly_report, now)
                if await slack.send(rep["text"], url=url):
                    store.set_settings({"slack_weekly_sent": monday})
                    log.info("weekly waiting report posted to Slack")
        except Exception as e:
            log.warning("morning reports: %s", e)
        await asyncio.sleep(60)


# ---------------------------------------------------------------- 9.7: the daily long-waits sheet (an Excel file)
import gsheet  # noqa: E402


def _long_wait_rows(a, b, now: datetime) -> list:
    """Every order of the days a..b whose rider waited 10+ min at the restaurant — the same orders as the long-waits
    PDF/CSV — with a real date, times, PTOD and the MotionTools link. No customer data."""
    data, orders = _waits_data("today", "", 10, a.isoformat(), b.isoformat(), now=now, with_orders=True)
    by_ref = {(o.get("ref") or ""): o for o in orders}
    hm = lambda x: _dtime(int(x[:2]), int(x[3:5])) if isinstance(x, str) and re.fullmatch(r"\d{2}:\d{2}", x) else None
    out = []
    for g in data["groups"]:
        for r in g["rows"]:
            o = by_ref.get(r[1]) or {}
            try:
                dd, mm = (int(x) for x in str(r[0]).split()[1].strip(".").split(".")[:2])
                d = _date(a.year, mm, dd)
                if d < a:
                    d = _date(a.year + 1, mm, dd)
            except (ValueError, IndexError):
                d = a
            try:
                w = int(str(r[7]).split()[0])
            except (ValueError, IndexError):
                continue
            ptod = (o.get("phases") or {}).get("ptod") if o.get("phase") == "delivered" else None
            if ptod is None and str(r[9]).split()[0].isdigit():
                ptod = int(str(r[9]).split()[0])
            out.append({"date": d, "city": g["city"] or "?", "rest": g["restaurant"], "ref": r[1], "rider": r[2] if r[2] != "–" else "",
                        "disp": hm(r[3]), "arr": hm(r[5]), "pick": hm(r[6]), "wait": w, "deliv": hm(r[8]),
                        "ptod": round(ptod) if ptod is not None else None, "note": r[10] or "", "link": mt_link(o) if o else ""})
    return out


def _delivered_by_city(a, b, now: datetime) -> dict:
    today, out = day_key(now), {}
    for d in analytics._days(a.isoformat(), b.isoformat()):
        for c, v in analytics.perf_day(store, rules, d, today)["tot"].items():
            if c and c != "?":
                out[c] = out.get(c, 0) + int(v[analytics.I["delivered"]] or 0)
    return {c: n for c, n in out.items() if n}


def _book_parts(day, week, now: datetime) -> tuple:
    """The data of the file: one day (the 'Yesterday' tabs) and/or one Monday–Sunday week."""
    y = now.astimezone(BERLIN).date() - timedelta(days=1)
    this_mon = y + timedelta(days=1) - timedelta(days=(y + timedelta(days=1)).weekday())
    D = W = None
    if day is not None:
        D = {"rows": _long_wait_rows(day, day, now), "delivered": _delivered_by_city(day, day, now),
             "title": "Yesterday" if day == y else "Day",
             "label": ("Yesterday · " if day == y else "") + f"{day:%A} {day.day} {day:%B %Y}"}
    if week is not None:
        end = min(week + timedelta(days=6), y)
        W = {"rows": _long_wait_rows(week, end, now), "delivered": _delivered_by_city(week, end, now),
             "title": "Last week" if week == this_mon - timedelta(days=7) else "Week",
             "label": f"Monday {week.day} {week:%B} – {end:%A} {end.day} {end:%B %Y}"}
    return D, W


_BOOK_LOCK = threading.Lock()


def _book_name(day, week) -> str:
    return "quickzi-long-waits" + (f"-{day.isoformat()}" if day else "") + (f"-week-{week.isoformat()}" if week else "") + ".xlsx"


def waits_book(day, week, now: datetime, parts: tuple = None) -> tuple:
    """(bytes, file name) of the long-waits sheet. Finished days are kept on the volume for 14 days (a click is instant)."""
    folder = DATA_DIR / "exports"
    today = now.astimezone(BERLIN).date()
    name = _book_name(day, week)
    tag = "y" if day == today - timedelta(days=1) else "d"                 # "Yesterday" tabs vs. a dated "Day" tab
    path = folder / (name[:-5] + f".{tag}.xlsx")
    finished = (day is None or day < today) and (week is None or week + timedelta(days=6) < today)
    with _BOOK_LOCK:
        if finished and path.exists():
            return path.read_bytes(), name
        D, W = parts or _book_parts(day, week, now)
        data = gsheet.to_xlsx(gsheet.build(D, W))
        if finished:
            try:
                folder.mkdir(exist_ok=True)
                path.write_bytes(data)
                for old in folder.glob("quickzi-long-waits-*.xlsx"):
                    if time.time() - old.stat().st_mtime > 14 * 86400:
                        old.unlink()
            except OSError as e:
                log.warning("long-waits file cache: %s", e)
        return data, name


def _waits_line(part: dict) -> tuple:
    rows, tot = part["rows"], sum(part["delivered"].values())
    ws = [r["wait"] for r in rows]
    lost = sum(max(0, w - 5) for w in ws) / 60
    pct = round(len(ws) / tot * 100) if tot else 0
    return ws, tot, lost, pct


def daily_report(now: datetime = None, make_file: bool = True) -> dict:
    """The morning message: yesterday's long restaurant waits (Mondays also last week) + the link to the file."""
    now = now or datetime.now(UTC)
    today = now.astimezone(BERLIN).date()
    y = today - timedelta(days=1)
    is_monday = today.weekday() == 0
    lwa = today - timedelta(days=today.weekday() + 7)
    D, W = _book_parts(y, lwa if is_monday else None, now)
    if make_file:
        try:
            waits_book(y, lwa if is_monday else None, now, parts=(D, W))
        except Exception as e:
            log.warning("long-waits file: %s", e)
    base = _public_url()
    link = lambda path, text: f"<{base}{path}|{text}>" if base else text
    ws, tot, lost, pct = _waits_line(D)
    L = [f"<!here> ⏱️ *Long restaurant waits · {y:%a} {y.day} {y:%b}*"]
    if not ws:
        L.append("No rider waited 10+ min at a restaurant yesterday. 🎉")
    else:
        L.append(f"*{_fmt_n(len(ws))} orders* waited 10+ min ({pct} % of {_fmt_n(tot)} delivered) · *{_hrs(lost)} rider-hours* lost · "
                 f"avg wait {round(sum(ws) / len(ws), 1)}′")
        L.append("Most: " + " · ".join(f"{c} {_fmt_n(n)}" for c, n in Counter(r["city"] for r in D["rows"]).most_common(3)))
        (rest, city), n = Counter((r["rest"], r["city"]) for r in D["rows"]).most_common(1)[0]
        rw = [r["wait"] for r in D["rows"] if r["rest"] == rest and r["city"] == city]
        L.append(f"Worst restaurant: *{_rc(rest, city)}* — {n} orders, avg {round(sum(rw) / len(rw))}′")
    if W is not None:
        w2, _t2, l2, p2 = _waits_line(W)
        L.append(f"*Last week ({lwa.day}–{(lwa + timedelta(days=6)).day} {(lwa + timedelta(days=6)):%b}):* {_fmt_n(len(w2))} orders waited 10+ min "
                 f"({p2} %) · {_hrs(l2)} rider-hours lost — the call list per city is in the file.")
    q = f"day={y.isoformat()}" + (f"&week={lwa.isoformat()}" if W is not None else "")
    dl = link(f"/export/long-waits.xlsx?{q}", "⬇️ Download the sheet (Excel — opens in Google Sheets)")
    L.append(dl + "  ·  " + link(f"/v2#restaurants?period={y.isoformat()}", "Restaurants in the dashboard"))
    return {"text": "\n".join(L), "n": len(ws)}


def _report_cfg() -> dict:
    import slack_notify
    st = store.get_settings()
    try:
        last = json.loads(st.get("daily_report_last") or "{}")
    except ValueError:
        last = {}
    h, m = _report_time(st)
    today = datetime.now(UTC).astimezone(BERLIN).date()
    lwa = today - timedelta(days=today.weekday() + 7)
    return {"report_time": f"{h:02d}:{m:02d}",
            "report_channel": "SLACK_REPORT_WEBHOOK_URL" if slack_notify.REPORT_WEBHOOK else ("SLACK_WEBHOOK_URL" if slack_notify.WEBHOOK else ""),
            "file_yesterday": f"/export/long-waits.xlsx?day={(today - timedelta(days=1)).isoformat()}",
            "file_last_week": f"/export/long-waits.xlsx?week={lwa.isoformat()}",
            "daily_sent": st.get("daily_report_sent", ""), "daily_last": last}


@app.get("/export/long-waits.xlsx", dependencies=[Depends(require_login)])
async def export_long_waits(day: str = "", week: str = ""):
    """The long-waits sheet as an Excel file (opens in Google Sheets): ?day=YYYY-MM-DD and/or ?week=<Monday>.
    Without both: yesterday. No customer data."""
    from starlette.concurrency import run_in_threadpool
    now = datetime.now(UTC)
    today = now.astimezone(BERLIN).date()
    try:
        d = _date.fromisoformat(day) if day else None
        w = _date.fromisoformat(week) if week else None
    except ValueError:
        raise HTTPException(400, "day and week must be YYYY-MM-DD")
    if d is None and w is None:
        d = today - timedelta(days=1)
    if (d and d > today) or (w and w > today):
        raise HTTPException(400, "that day is still to come")
    if w is not None:
        w = w - timedelta(days=w.weekday())                                 # any day of the week → its Monday
    data, name = await run_in_threadpool(lambda: waits_book(d, w, now))
    return _Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/report/daily", dependencies=[Depends(require_login)])
def api_report_daily_preview():
    """The message the team will get (nothing is sent)."""
    rep = daily_report(make_file=False)
    return {"text": rep["text"], **_report_cfg()}


@app.post("/api/report/daily", dependencies=[Depends(require_login)])
async def api_report_daily_run():
    """Send the message now (does not replace the automatic one of the day)."""
    from starlette.concurrency import run_in_threadpool
    url = _report_url()
    if not url:
        return {"ok": False, "error": "No Slack webhook in Railway (SLACK_REPORT_WEBHOOK_URL or SLACK_WEBHOOK_URL)"}
    rep = await run_in_threadpool(daily_report)
    ok = await slack.send(rep["text"], url=url)
    return {"ok": ok, "orders": rep["n"], "error": "" if ok else slack.stats.get("last_error", "")}


@app.get("/api/slack/weekly", dependencies=[Depends(require_login)])
def api_slack_weekly_preview():
    rep = weekly_report()
    return {"text": rep["text"], "sent_week": store.get_settings().get("slack_weekly_sent", "")}


@app.post("/api/slack/weekly", dependencies=[Depends(require_login)])
async def api_slack_weekly_send():
    if not _report_url():
        return {"ok": False, "error": "SLACK_WEBHOOK_URL is not set in Railway (web service → Variables)"}
    from starlette.concurrency import run_in_threadpool
    rep = await run_in_threadpool(weekly_report)
    ok = await slack.send(rep["text"], url=_report_url())
    return {"ok": ok, "error": "" if ok else slack.stats.get("last_error", "")}


def slack_notify_webhook() -> bool:
    import slack_notify
    return bool(slack_notify.WEBHOOK)


PHASE_START = {"unassigned": "dispatched_at", "accepted": "accepted_at", "to_restaurant": "started_at", "at_restaurant": "at_restaurant_at",
               "to_customer": "picked_up_at", "at_customer": "at_customer_at", "on_hold": "created_at"}


def alerts_index() -> dict:
    """order id -> [alert kinds] — built once per request instead of scanning every alert for every order."""
    idx = {}
    for (oid, kind) in STATE["open_alerts"]:
        idx.setdefault(oid, []).append(kind)
    return idx


def order_view(o: dict, now: datetime, idx: dict = None) -> dict:
    r = STATE["riders"].get(o["rider_id"] or "", {})
    live = o["phase"] not in ("delivered", "cancelled", "closed")
    end = o["delivered_at"] or o.get("cancelled_at") or now
    elapsed = mins(o["dispatched_at"], end if not live else now) if o.get("dispatched_at") and o["phase"] != "closed" else None
    stage_since = o.get(PHASE_START.get(o["phase"], "")) or (o.get("accepted_at") if o["phase"] == "to_restaurant" else None) or o.get("dispatched_at")
    in_stage = mins(stage_since, now) if (live and stage_since) else None
    def shown(key):                      # "Handled" / snoozed alerts disappear from the card
        until = STATE["hidden"].get(STATE["open_alerts"][key])
        return until is None or (until is not True and until < now)
    kinds = [k for k in (idx.get(o["id"], []) if idx is not None else [key[1] for key in STATE["open_alerts"] if key[0] == o["id"]]) if shown((o["id"], k))] if live else []
    sevs = [STATE["sev"].get((o["id"], k)) for k in kinds]
    heads = [STATE["heads"].get((o["id"], k), "") for k in kinds]
    lat, lng = (r.get("lat"), r.get("lng")) if r.get("lat") is not None else (o.get("rider_lat"), o.get("rider_lng"))
    fix = tracker.last_fix(o["rider_id"]) if o.get("rider_id") else None
    if o.get("pick_lat") is None and o.get("place_id") in projector.place_ll:
        o["pick_lat"], o["pick_lng"] = projector.place_ll[o["place_id"]]
    # stops: MotionTools counts pickup + dropoff(s); the events tell us which ones are done
    stops_total = o.get("stops") or max(2, len(o.get("stop_types") or {}))
    stops_done = (1 if o.get("picked_up_at") else 0) + (1 if o.get("delivered_at") else 0)
    last_eta = o.get("eta_customer")
    to_last = mins(now, last_eta) if (live and last_eta and o["phase"] not in ("unassigned", "on_hold")) else None
    return {"id": o["id"], "ref": o["ref"], "mt_url": mt_link(o), "rider": o["rider"] or r.get("name") or "", "rider_id": o["rider_id"], "city": city_of(o), "fleet": o.get("fleet") or store.fleet_map.get(o["rider_id"] or "", ""),
            "dispatched_iso": iso(o.get("dispatched_at")), "stops_total": int(stops_total), "stops_done": stops_done, "to_last_stop_min": int(round(to_last)) if to_last is not None else None,
            "rider_lat": lat if live else None, "rider_lng": lng if live else None, "pick_lat": o.get("pick_lat"), "pick_lng": o.get("pick_lng"),
            "drop_lat": o.get("drop_lat"), "drop_lng": o.get("drop_lng"), "km": round(o["est_distance_m"] / 1000, 1) if isinstance(o.get("est_distance_m"), (int, float)) else None,
            "rider_fix_min": (int((now - fix[0]).total_seconds() // 60) if fix else None),
            "rider_moving": tracker.stationary_minutes(o["rider_id"], now, rules.stationary_radius_m) if (o.get("rider_id") and live) else None,
            "phone": r.get("phone") or "", "restaurant": o["restaurant"], "restaurant_phone": o.get("restaurant_phone", ""),
            "customer_addr": o["customer_addr"], "customer_zip": o.get("customer_zip", ""), "phase": o["phase"],
            "phase_label": PHASE_LABEL.get(o["phase"], o["phase"]), "elapsed": int(elapsed) if elapsed is not None else None,
            "target": rules.ptod_target_min, "eta_customer": hm(o.get("eta_customer")), "eta_restaurant": hm(o.get("eta_restaurant")),
            "timeline": {k: hm(o.get(k + "_at")) for k in ("dispatched", "accepted", "started", "at_restaurant", "picked_up", "at_customer", "delivered", "cancelled")},
            "phases": phase_minutes(o), "alerts": kinds, "severity": "red" if "red" in sevs else ("amber" if kinds else ""),
            "stacked": bool(o.get("stacked")), "cancel_reason": o.get("cancel_reason", ""),
            "map_url": f"https://maps.google.com/?q={lat:.5f},{lng:.5f}" if lat is not None and live else "",
            "rider_online": r.get("online"), "live": live, "in_stage": int(in_stage) if in_stage is not None else None,
            "alert_heads": [h for h in heads if h], "stack": STATE["stack"].get(o["id"]) if live else None,
            "reason": o.get("reason") or "", "note": o.get("note") or "", "query_flag": o.get("query_flag") or "", "excuse": o.get("excuse") or "", "customer_name": o.get("customer_name") or "", "warn": rules.ptod_warn_min,
            "history": [dict(h, rider=full_name(h.get("rider_id"), h.get("rider"))) for h in o.get("history") or []], "reassigned": o.get("reassigned") or 0,
            "created": hm(o.get("created_at")), "scheduled": hm(o.get("scheduled_at")),
            "planned": hm(o.get("eta_customer") or o.get("scheduled_at")),
            "plan": hm(planned_at(o)), "plan_grace": rules.plan_grace_min, "on_time": on_time(o, rules.plan_grace_min),
            "release": hm((o.get("eta_customer") or o.get("scheduled_at")) - timedelta(minutes=rules.release_lead_min)) if (o.get("eta_customer") or o.get("scheduled_at")) and o["phase"] == "on_hold" else None,
            "waiting_min": int(mins(o.get("created_at"), now) or 0) if o["phase"] == "on_hold" else None}


@app.get("/api/state", dependencies=[Depends(require_login)])
@fast_json
@report_cache(4, 4, stale=False)
def api_state(city: str = "", done: int = 0):
    now = datetime.now(UTC)
    idx = alerts_index()
    mine = live_orders(city)
    ids = {o["id"] for o in mine}
    alerts = [a for a in store.alerts_for_ui(now) if not city or a["order_id"] in ids]
    t0 = time.monotonic()
    views = []
    for o in mine:
        try:
            views.append(order_view(o, now, idx))
        except Exception as e:                                   # one broken order must never blank the whole board
            log.warning("order_view failed for %s: %s", o.get("id"), e)
    orders = sorted(views, key=lambda v: (v["phase"] == "on_hold", -(v["elapsed"] or 0)))
    by_city = PULSE_CACHE.setdefault("by_city", {})          # local ref: the webhook may clear PULSE_CACHE meanwhile
    pc = by_city.get(city)
    age = (now - pc["at"]).total_seconds() if pc else None
    changed = PULSE_CACHE.get("changed_at")
    if pc is None or age > (600 if LITE else 120) or (changed and changed > pc["at"] and age > (180 if LITE else 15)):
        today = store.delivered("today", now, city=city)
        done_by, last_by = {}, {}
        for o in today:
            if o.get("rider_id"):
                done_by[o["rider_id"]] = done_by.get(o["rider_id"], 0) + 1
                if o.get("delivered_at") and (o["rider_id"] not in last_by or o["delivered_at"] > last_by[o["rider_id"]]):
                    last_by[o["rider_id"]] = o["delivered_at"]
        recent = sorted(today, key=lambda o: o["delivered_at"], reverse=True)[:40]
        pc = by_city[city] = dict(at=now, n=len(today), ptods=[o["phases"]["ptod"] for o in today if o["phases"]["ptod"] is not None],
                                                 plan=[o["phases"]["vs_plan"] for o in today if o["phases"]["vs_plan"] is not None], done_by=done_by, last_by=last_by,
                                                 recent=recent, cancelled=store.cancelled_today(now, city))
    ptods, plan = pc["ptods"], pc["plan"]
    # Riders are counted from ORDERS only: holding a live order = on an order; delivered today = worked today.
    # "Online" is never used — MotionTools does not tell us reliably, and other fleets' riders share the account.
    live_by, last_ev = {}, {}
    for o in mine:
        if o["rider_id"] and o["phase"] not in ("on_hold", "delivered", "cancelled", "closed"):
            live_by[o["rider_id"]] = live_by.get(o["rider_id"], 0) + 1
            le = o.get("last_event_at")
            if le and (o["rider_id"] not in last_ev or le > last_ev[o["rider_id"]]):
                last_ev[o["rider_id"]] = le
    riders = []
    for rid in set(live_by) | set(pc["done_by"]):
      try:
        r = STATE["riders"].get(rid) or projector.rider(rid, "", now)
        n = live_by.get(rid, 0)
        last = max([t for t in (last_ev.get(rid), pc["last_by"].get(rid)) if t], default=None)
        last_min = int((now - last).total_seconds() // 60) if last else None
        status = "on_order" if n else ("free" if last_min is not None and last_min <= 30 else "done")
        fix = tracker.last_fix(rid)
        riders.append({"id": rid, "name": r["name"] or "Rider", "user": login_of(rid), "phone": r["phone"], "online": r.get("online"), "orders": n, "lat": r.get("lat"), "lng": r.get("lng"),
                       "fleet": store.fleet_map.get(rid, ""), "done_today": pc["done_by"].get(rid, 0), "last_min": last_min, "status": status,
                       "stale": bool(n and last_min is not None and last_min >= 60),
                       "map_url": f"https://maps.google.com/?q={r['lat']:.5f},{r['lng']:.5f}" if r.get("lat") is not None and n else "",
                       "still_min": tracker.stationary_minutes(rid, now, rules.stationary_radius_m) if n else None,
                       "last_fix_min": int((now - fix[0]).total_seconds() // 60) if fix else None})
      except Exception as e:
        log.warning("rider row %s failed: %s", rid, e)
    riders.sort(key=lambda x: ({"on_order": 0, "free": 1, "done": 2}[x["status"]], -x["orders"], x["last_min"] if x["last_min"] is not None else 9999, x["name"]))
    open_alerts = [a for a in alerts if a["resolved_at"] is None]
    last_ok = STATE["sync"]["last_ok"]
    stale = (not last_ok) or (now - datetime.fromisoformat(last_ok)).total_seconds() > max(180, SYNC_SECONDS * 4)
    pulse = {"delivered": pc["n"],
             "within_pct": round(100 * sum(1 for p in ptods if p <= rules.ptod_target_min) / len(ptods)) if ptods else None,
             "target_within_pct": rules.target_within_pct, "target": rules.ptod_target_min,
             "avg_ptod": round(mean(ptods)) if ptods else None,
             "on_time_pct": round(100 * sum(1 for v in plan if v <= rules.plan_grace_min) / len(plan)) if plan else None,
             "plan_known": len(plan), "late_vs_plan": sum(1 for v in plan if v > rules.plan_grace_min), "plan_grace": rules.plan_grace_min,
             "live_orders": sum(1 for o in orders if o["phase"] != "on_hold"), "on_hold": sum(1 for o in orders if o["phase"] == "on_hold"),
             "unassigned": sum(1 for o in orders if o["phase"] == "unassigned"),
             "riders_on_orders": sum(1 for r in riders if r["status"] == "on_order"), "riders_stale": sum(1 for r in riders if r["stale"]),
             "riders_free": sum(1 for r in riders if r["status"] == "free"), "riders_today": sum(1 for r in riders if r["done_today"] or r["orders"]),
             "red": sum(1 for a in open_alerts if a["severity"] == "red"), "amber": sum(1 for a in open_alerts if a["severity"] == "amber"),
             "cancelled": pc.get("cancelled", 0), "p90_ptod": round(sorted(ptods)[int(len(ptods) * 0.9) - 1]) if len(ptods) >= 5 else None,
             "per_rider": round(pc["n"] / len(pc["done_by"]), 1) if pc["done_by"] else None}
    disk = DISK_CACHE.get("rep") if (now - DISK_CACHE.get("at", now - timedelta(hours=1))) < timedelta(minutes=2) else None
    if disk is None:
        disk = DISK_CACHE["rep"] = disk_report()
        DISK_CACHE["at"] = now
    return {"now": iso(now), "city": city or CITY, "selected_city": city, "cities": [c["city"] for c in network_now(now)["cities"]],
            "pulse": pulse, "alerts": alerts, "orders": orders, "took_ms": int((time.monotonic() - t0) * 1000), "riders": riders, "reasons": REASONS,
            "done": [order_view(o, now, idx) for o in pc["recent"][:done]] if done else [],
            "disk": {"pct": disk["pct"], "free_mb": disk["free_mb"], "total_mb": disk["total_mb"]},
            "sync": {**STATE["sync"], "stale": stale and mt.enabled, "api": mt.stats, "areas": AREAS, "started": iso(STARTED),
                     "webhook": {**WEBHOOK_STATS, "queue": EVENT_QUEUE.qsize()}}}


@app.get("/api/network", dependencies=[Depends(require_login)])
@fast_json
@report_cache(20, 20)
def api_network():
    """The Overview page: every city, ranked by trouble."""
    now = datetime.now(UTC)
    data = network_now(now)
    s = STATE["sync"]

    def riders_summary():
        rs = store.rider_stats("today", now, rules)
        live_by = live_by_rider()
        hhmm_now = now.astimezone(BERLIN).strftime("%H:%M")
        by = {"no_show": [], "first_late": [], "working_less": [], "left_early": [], "usual": 0, "with_orders": 0, "in_sheet": 0}
        for r in rs["riders"]:
            live = live_by.get(r["rider_id"], 0)
            last = ts(r.get("last_at")); last_min = int((now - last).total_seconds() // 60) if last else None
            if r["in_sheet"]:
                by["in_sheet"] += 1
            if r["delivered"] or live:
                by["with_orders"] += 1
            if r["in_sheet"] and not r["delivered"] and not live and not (r["shift_start"] and hhmm_now < r["shift_start"]):
                by["no_show"].append(r["city"])
            elif r["first_late_days"]:
                by["first_late"].append(r["city"])
            elif r.get("usual") and r["delivered"] < 0.6 * r["usual"] and not live and (last_min or 0) >= 60:
                by["working_less"].append(r["city"])
            elif r["in_sheet"] and r.get("shift_end") and last and not live and (last_min or 0) >= 60 and hhmm_now < r["shift_end"]:
                by["left_early"].append(r["city"])
            elif r["delivered"] or live:
                by["usual"] += 1
        def top(cities):
            c = {}
            for x in cities:
                c[x or "?"] = c.get(x or "?", 0) + 1
            return " · ".join(f"{k} {v}" for k, v in sorted(c.items(), key=lambda kv: -kv[1])[:3])
        return {"sheet": rs["sheet"], "in_sheet": by["in_sheet"], "with_orders": by["with_orders"], "usual": by["usual"],
                "no_show": len(by["no_show"]), "no_show_where": top(by["no_show"]), "first_late": len(by["first_late"]), "first_late_where": top(by["first_late"]),
                "working_less": len(by["working_less"]), "working_less_where": top(by["working_less"]), "left_early": len(by["left_early"]), "left_early_where": top(by["left_early"])}

    extra = cached(("network-extra",), 60, now, lambda: {"forecast": store.hourly_forecast(now), "riders": riders_summary(),
                                                           "trend": store.daily_trend(14), "target_within_pct": rules.target_within_pct})
    return {**data, **extra, "now": iso(now), "sync": {"mode": s["mode"], "last_webhook": s["last_webhook"], "silent_min": s["silent_min"], "webhook_silent": s["webhook_silent"]}}


@app.get("/api/cities", dependencies=[Depends(require_login)])
@fast_json
def api_cities():
    """Service areas seen on orders, with the name given in Settings (webhook events only carry the area id)."""
    return {"areas": store.areas_seen(), "names": store.city_map}


@app.post("/api/cities", dependencies=[Depends(require_login)])
async def api_cities_set(request: Request):
    body = await request.json()
    for area, name in (body or {}).items():
        if area and isinstance(name, str) and name.strip():
            store.set_city_name(area, name.strip())
            for o in list(STATE["orders"].values()):
                if o.get("area") == area:
                    o["city"] = name.strip()
    INSIGHTS_CACHE.clear(); PULSE_CACHE.clear(); NETWORK_CACHE.clear()
    return {"ok": True, "names": store.city_map}


@app.get("/api/places", dependencies=[Depends(require_login)])
@fast_json
def api_places():
    """Restaurants seen as MotionTools place ids (webhook mode) with the names given in Settings."""
    seen = store.place_counts(datetime.now(UTC) - timedelta(days=30))    # SQL count (was: a month of orders parsed)
    for o in list(STATE["orders"].values()):
        if o.get("place_id"):
            seen.setdefault(o["place_id"], 0)
    return {"places": [{"id": pid, "name": projector.places.get(pid, ""), "orders": n}
                       for pid, n in sorted(seen.items(), key=lambda x: -x[1])]}


@app.post("/api/places", dependencies=[Depends(require_login)])
async def api_places_set(request: Request):
    body = await request.json()
    for pid, name in (body or {}).items():
        if pid and isinstance(name, str):
            projector.set_place(pid, name.strip())
    INSIGHTS_CACHE.clear()
    evaluate_all(datetime.now(UTC))
    return {"ok": True}


@app.get("/api/riders", dependencies=[Depends(require_login)])
@fast_json
@report_cache(10, 10)
def api_riders():
    """Known riders with their phone numbers — MotionTools' number if it sent one, otherwise the one typed in Settings."""
    rows = {r["id"]: r for r in store.riders()}
    for rid, r in list(STATE["riders"].items()):
        rows.setdefault(rid, r)
    manual = store.get_settings()
    out = []
    for rid, r in rows.items():
        live = STATE["riders"].get(rid, {})
        mt_phone = live.get("mt_phone") or ""
        out.append({"id": rid, "name": live.get("name") or r.get("name") or "Rider", "mt_phone": mt_phone, "intercom": manual.get(f"intercom:{rid}", ""), "intercom_user": INTERCOM_USER.get(rid, ""),
                    "phone": projector.phones.get(rid, ""), "fleet": store.fleet_map.get(rid, ""), "city": r.get("city") or "",
                    "fleet_source": "typed" if manual.get(f"fleet_manual:{rid}") else ("MotionTools" if store.fleet_map.get(rid) else "")})
    out.sort(key=lambda x: (x["city"], x["name"]))
    return {"riders": out, "fleets": sorted({f for f in store.fleet_map.values() if f}), "fleet_fill": FLEET_FILL}


@app.post("/api/riders", dependencies=[Depends(require_login)])
async def api_riders_set(request: Request):
    body = await request.json()
    for rid, val in (body or {}).items():
        if rid and isinstance(val, dict):
            if isinstance(val.get("intercom"), str):
                cur = store.get_settings().get(f"intercom:{rid}", "")
                if val["intercom"].strip() != cur:
                    store.set_settings({f"intercom:{rid}": val["intercom"].strip()})
                    intercom.ic.relink(rid)                       # next message looks the contact up again
            if isinstance(val.get("fleet"), str) and val["fleet"].strip() != store.fleet_map.get(rid, ""):
                store.set_fleet(rid, val["fleet"].strip())
                store.set_settings({f"fleet_manual:{rid}": "1" if val["fleet"].strip() else ""})   # typed by hand: never overwritten by the API
            val = val.get("phone")
        phone = val
        if rid and isinstance(phone, str):
            projector.set_phone(rid, phone.strip())
            r = STATE["riders"].get(rid)
            if r is not None:
                store.upsert_rider(rid, r["name"] or "Rider", r["phone"], r["online"], r.get("lat"), r.get("lng"),
                                   r.get("active_ids") or [], datetime.now(UTC))
    INSIGHTS_CACHE.clear()
    evaluate_all(datetime.now(UTC))                     # open alerts pick up the new numbers immediately
    return {"ok": True}


def rider_names() -> dict:
    return {rid: (r.get("name") or "") for rid, r in list(STATE["riders"].items())}


def live_by_rider(city: str = "") -> dict:
    out = {}
    for o in list(STATE["orders"].values()):
        if o["rider_id"] and o["phase"] not in ("on_hold", "delivered", "cancelled", "closed") and (not city or city_of(o) == city):
            out[o["rider_id"]] = out.get(o["rider_id"], 0) + 1
    return out


def rider_status_now(r: dict, live: int, now: datetime, is_today: bool) -> tuple:
    """What the rider is doing right now — from orders (and the shift sheet when one is loaded). (text, tone)."""
    last = ts(r.get("last_at"))
    last_min = int((now - last).total_seconds() // 60) if last else None
    slow = (r.get("delivered") or 0) >= 3 and ((r.get("on_time_pct") is not None and r["on_time_pct"] < 75) or (r.get("avg_accept") or 0) >= 4)
    local = now.astimezone(BERLIN).strftime("%H:%M")
    if not is_today:
        if not r.get("delivered"):
            if r.get("live"):
                return ("on an order now", "green")
            return ("no order on planned days" if r.get("in_sheet") else "no order", "red" if r.get("in_sheet") else "grey")
        return (("slow · " if slow else "") + f"{r['delivered']} deliveries", "amber" if slow else "green")
    if live:
        return ("delivering · slow" if slow else "delivering", "amber" if slow else "green")
    if not r.get("delivered") and not r.get("cancelled"):
        if r.get("shift_start") and local < r["shift_start"]:
            return (f"shift starts {r['shift_start']}", "grey")
        return ("no order today", "red" if r.get("in_sheet") else "grey")
    if r.get("first_late_days") and (r.get("delivered") or 0) < 3:
        return ("first order late", "amber")
    if last_min is not None and last_min >= 45:
        if r.get("shift_end") and local >= r["shift_end"]:
            return (f"finished {last.astimezone(BERLIN).strftime('%H:%M')}", "grey")
        return (f"no order for {last_min}′", "amber")
    return ("between orders", "green")


AUTOMATIONS = [
    # order rules (from the live events — no shift sheet needed)
    ("not_started", "Accepted, not started 3′", "{ref} ist angenommen, aber die Tour läuft noch nicht – bitte jetzt starten. / {ref} is accepted but not started – please start now."),
    ("alert:stationary", "Not moving after pickup (on the way to the customer)", "{ref}: seit {min} Min. keine Bewegung – alles ok? Bitte weiter zum {next_de}. / No movement for {min} min – all good? Please continue to the {next}."),
    ("alert:late_restaurant", "Behind the ETA to the restaurant", "{ref}: du liegst hinter der Zeit – bitte direkt zu {restaurant}. / You are behind schedule – please head straight to {restaurant}."),
    ("handback_quick", "Handed back without going to the restaurant", "{name}, du hast {ref} zurückgegeben, ohne beim Restaurant zu sein. Bitte nur annehmen, was du auch lieferst. / You handed back {ref} without going to the restaurant – please only accept what you will deliver."),
    ("redispatch_late", "Took over an order that is already late", "{ref} ist schon {min} Min. alt – bitte zuerst zu {restaurant} und diese Bestellung direkt ausliefern. Danke! / {ref} is already {min} min old – please go to {restaurant} first and deliver this one straight away."),
    ("double_wrong", "Double order: the older one is late and queued", "{ref} wurde zuerst angenommen und ist spät – bitte vor {other} ausliefern. / {ref} was accepted first and is late – please deliver it before {other}."),
    ("alert:wait_restaurant", "Waiting at the restaurant (threshold)", "Wartest du noch bei {restaurant} auf {ref}? Frag bitte nach einer Zeit. / Still waiting at {restaurant} for {ref}? Please ask the staff for a time."),
    ("wait_restaurant_15", "Waiting at the restaurant 15′", "{ref}: über 15 Min. Wartezeit – wenn es länger als 10 Min. dauert, schreib uns, dann entscheiden wir. / Over 15 min waiting – if it takes more than 10 more min, tell us and we decide."),
    ("late_plan", "Behind the planned delivery time (not when the kitchen was late)", "{ref}: der Kunde erwartet die Lieferung bis {plan}, ETA ist {eta} – bitte direkt fahren. / Customer expects {ref} by {plan}, ETA is {eta} – please go direct."),
    ("alert:off_route", "Moving away from the customer after pickup", "{ref}: du entfernst dich vom {next_de} – bitte Adresse in der App prüfen. / You are moving away from the {next} – please check the address in the app."),
    ("alert:ptod", "PTOD at risk / breached", "{ref} muss innerhalb von {target} Min. geliefert sein – bitte ohne Umweg zum Kunden. / {ref} must be delivered within {target} min – no detours please."),
    ("alert:wait_customer", "At the customer, no handover (threshold)", "{ref}: Übergabe dauert – bitte den Kunden anrufen (Nummer in der App). / Handover is taking long – please call the customer (number in the app)."),
    ("wait_customer_10", "At the customer 10′", "{ref}: Kunde nicht erreichbar? Einmal anrufen, dann uns schreiben – nicht länger warten. / Customer not reachable? Call once, then message us – don't wait longer."),
    ("idle_waiting", "No order for 45′ while orders are waiting", "{name}, bei {restaurant} warten Bestellungen – kannst du eine übernehmen? / Orders are waiting at {restaurant} – can you take one?"),
    ("scorecard", "Morning scorecard 10:00", "Guten Morgen {name}! Gestern: {deliveries} Lieferungen · {on_time} % pünktlich · Score {score}. Tipp: {tip}. / Good morning! Yesterday: {deliveries} deliveries · {on_time}% on time · score {score}. Tip: {tip}."),
    # app-data hygiene (GPS vs what the rider pressed in the app)
    ("gps_arrived", "At the restaurant by GPS, not marked arrived", "{ref}: du bist laut GPS bei {restaurant} – bitte 'Angekommen' in der App drücken. / You are at {restaurant} by GPS – please mark arrived in the app."),
    ("gps_left", "Left the customer without marking delivered", "{ref}: bitte als geliefert markieren, die Bestellung ist noch offen. / Please mark {ref} as delivered – it is still open in the app."),
    ("no_gps", "No GPS position for 10′ after pickup", "{ref}: wir sehen keinen Standort von dir – bitte GPS/Standort in der App prüfen. / We see no position from you – please check GPS/location in the app."),
    # taking orders
    ("nearby_offer", "Order waiting near a free rider (≤ 1.5 km)", "Bei {restaurant} wartet eine Bestellung, {km} km von dir – nimmst du sie? / An order is waiting at {restaurant}, {km} km from you – can you take it?"),
    ("slow_restaurant", "Riding to a restaurant where others wait 15′+", "Bei {restaurant} gibt es gerade Wartezeit – bitte trotzdem hinfahren, wir beobachten es. / {restaurant} is slow right now – please still go, we are watching it."),
    # positive
    ("streak", "10 on-time deliveries in a row today", "{name}, 10 pünktliche Lieferungen am Stück – stark! / 10 on-time deliveries in a row – great work!"),
    ("thanks_excused", "Thanks after a hand-back caused by the kitchen", "Danke fürs Warten bei {restaurant}, wir haben es notiert – das zählt nicht gegen dich. / Thanks for waiting at {restaurant}, we noted it – it does not count against you."),
    ("end_of_day", "End of day: 60′ after the last delivery", "Danke für heute, {name}: {deliveries} Lieferungen, {on_time} % pünktlich. / Thanks for today: {deliveries} deliveries, {on_time}% on time."),
    # replies from riders (Intercom → dashboard): answered automatically
    # shift-sheet rules (only do something once a shift sheet is uploaded)
    ("no_start", "Shift sheet: no order 30′ after shift start", "Hallo {name}, deine Schicht hat um {start} begonnen – bist du unterwegs? / Hi {name}, your shift started at {start} – are you on the road?"),
]
ALERT_NEXT = {"to_restaurant": "restaurant", "at_restaurant": "restaurant", "to_customer": "customer", "at_customer": "customer", "accepted": "restaurant"}
ALERT_NEXT_DE = {"restaurant": "Restaurant", "customer": "Kunden"}
# movement rules message the rider only once the food is on board — before the pickup a rider may be parking,
# looking for the entrance or waiting outside; the board still shows those alerts for the dispatcher
AFTER_PICKUP_ONLY = {"alert:stationary", "alert:off_route", "no_gps"}
PAGE_CACHE: dict = {}


def cached(key: tuple, ttl: int, now: datetime, build):
    hit = PAGE_CACHE.get(key)
    if hit and (now - hit[0]).total_seconds() < ttl:
        return hit[1]
    data = build()
    PAGE_CACHE[key] = (now, data)
    if len(PAGE_CACHE) > 60:                            # old periods and days are never asked again: drop them
        for k in [k for k, v in PAGE_CACHE.items() if (now - v[0]).total_seconds() > 3600] or \
                 sorted(PAGE_CACHE, key=lambda k: PAGE_CACHE[k][0])[:20]:
            PAGE_CACHE.pop(k, None)
    return data


def rss_mb() -> int:
    """Memory the app holds right now (what Railway bills)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


def prune_memory(now: datetime) -> int:
    """Hourly: forget what is only needed for a while (old page results, riders asked once, chats long over)."""
    n = 0
    for k in [k for k, v in PAGE_CACHE.items() if (now - v[0]).total_seconds() > 3600]:
        PAGE_CACHE.pop(k, None); n += 1
    for rid in [r for r, t in ENRICHED_RIDERS.items() if now - t > timedelta(hours=24)]:
        ENRICHED_RIDERS.pop(rid, None); n += 1
    for cid in [c for c, t in UNKNOWN_ASKED.items() if time.time() - t > 6 * 3600]:
        UNKNOWN_ASKED.pop(cid, None); n += 1
    _trim_memory()
    return n


@app.get("/api/riders-page", dependencies=[Depends(require_login)])
@fast_json
@report_cache(60, 300)
def api_riders_page(period: str = "today", city: str = "", fleet: str = ""):
    """The Riders page: every rider from orders + the shift sheet, status now, usual, per working hour, score."""
    _check_period(period)
    now = datetime.now(UTC)
    rs = cached(("riders", period, city, fleet), 30, now, lambda: store.rider_stats(period, now, rules, city=city, fleet=fleet))
    rs = json.loads(json.dumps(rs))                       # the cache stays untouched by the per-request decoration
    live_by = live_by_rider(city)
    is_today = period == "today"
    riders = rs["riders"]
    for r in riders:
        if is_today:
            r["live"] = live_by.get(r["rider_id"], 0)
        r["status"], r["tone"] = rider_status_now(r, r["live"] if is_today else 0, now, is_today)
        st = STATE["riders"].get(r["rider_id"], {})
        r["phone"] = st.get("phone") or projector.phones.get(r["rider_id"], "")
        r["user"] = login_of(r["rider_id"])
        last = ts(r.get("last_at"))
        r["last_min"] = int((now - last).total_seconds() // 60) if last else None
        r["first"] = hm(ts(r.get("first_at"))); r["last"] = hm(last)
        r["working_less"] = bool(r.get("usual") and r["delivered"] < 0.6 * r["usual"] * max(1, r["days"]) and (not is_today or (not r["live"] and (r["last_min"] or 0) >= 60)))
        if r["status"].startswith("shift starts"):
            r["score"] = None                                 # not judged before the shift has begun
    delivered_total = sum(r["delivered"] for r in riders)
    with_orders = [r for r in riders if r["delivered"]]
    otn = [r for r in riders if r["on_time_pct"] is not None and r["delivered"]]
    tiles = {"in_sheet": sum(1 for r in riders if r["in_sheet"]), "with_orders": len(with_orders), "riders": len(riders),
             "no_order_yet": sum(1 for r in riders if r["in_sheet"] and not r["delivered"] and not r["live"] and not (r["shift_start"] and is_today and now.astimezone(BERLIN).strftime("%H:%M") < r["shift_start"])),
             "first_late": sum(1 for r in riders if r["first_late_days"]), "working_less": sum(1 for r in riders if r["working_less"]),
             "per_rider": round(delivered_total / len(with_orders), 1) if with_orders else None, "delivered": delivered_total,
             "on_time_pct": round(sum(r["on_time_pct"] * r["delivered"] for r in otn) / sum(r["delivered"] for r in otn)) if otn else None,
             "sheet": rs["sheet"], "avg_per_hour": rs["avg_per_hour"]}
    settings = store.get_settings()
    autos = [{"key": k, "trigger": t, "message": m, "on": settings.get(f"auto:{k}") == "1"} for k, t, m in AUTOMATIONS]
    return {**rs, "tiles": tiles, "week": store.rider_week_grid(now, city, fleet), "by_city": store.reliability_by_city(period, now),
            "automations": autos, "target_within_pct": rules.target_within_pct, "shifts": store.shifts_status(), "is_today": is_today}


@app.get("/api/automations", dependencies=[Depends(require_login)])
async def api_automations_get(recheck: int = 0):
    st = intercom.ic.status
    if intercom.ic.enabled and (recheck or not st.get("checked")):
        try:
            await intercom.ic.check(force=True)                 # an error is re-checked on every visit, so a fix shows at once
        except Exception as e:
            log.warning("intercom check failed: %s", e)
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_automations_payload)     # DB reads + flows off the event loop (it froze 74 s here)


def _automations_payload() -> dict:
    settings = store.get_settings()
    now = datetime.now(UTC)
    counts = store.auto_counts(now)
    st = intercom.ic.status
    return {"rules": [{"key": k, "trigger": t, "message": settings.get(f"auto_text:{k}") or m, "default": m, "on": settings.get(f"auto:{k}") == "1",
                       "cities": sorted(rule_cities_enabled(k, settings)), **counts.get(k, {"today": 0, "sent": 0})} for k, t, m in AUTOMATIONS],
            "intercom": {"enabled": intercom.ic.enabled, "ok": st.get("ok"), "admin": st.get("admin_name"), "error": st.get("error"), "region": intercom.ic.region,
                         "host": intercom.ic.base, "token_len": len(intercom.ic.token), "token_hint": (intercom.ic.token[:4] + "…") if intercom.ic.token else "", "admin_id": intercom.ic.admin, "link_attr": intercom.ic._link_attr or "", "auto_team": (intercom.ic._auto_team or ("", ""))[1], "auto_team_name": intercom.ic.auto_team_name, "auto_close": intercom.ic.auto_close},
            "queries": [{"key": k, "trigger": t, "message": settings.get(f"auto_text:{k}") or m, "default": m, "on": settings.get(f"auto:{k}", "0" if k in DEFAULT_OFF else "1") == "1",
                         **counts.get(k, {"today": 0, "sent": 0})} for k, t, m in QUERIES],
            "cities": {"all": sorted({city_of(o) for o in list(STATE["orders"].values()) if city_of(o)} | set(store.city_map.values()) if hasattr(store, "city_map") else set()),
                       "on": sorted(auto_cities_enabled(settings))},
            "flows": [dict(f, rider=STATE["riders"].get(f["rider_id"], {}).get("name") or f["rider_id"], user=login_of(f["rider_id"])) for f in flows.active()],
            "forwarded_today": counts.get("reply:forwarded", {}).get("today", 0),
            "master": ic_master(settings),
            "bot": {"wait_more": settings.get("bot_wait_more") or "10", "wait_total": settings.get("bot_wait_total") or "20",
                    "unreach_min": settings.get("bot_unreach_min") or "10", "translate": settings.get("bot_translate", "1") == "1",
                    "notes": settings.get("bot_notes", "0") == "1",
                    "ai_notes": settings.get("ai_notes") or "", "ai": brain.stats()},
            "received": list(intercom.ic.webhooks)[:60],
            "mode": "live" if intercom.ic.enabled else "dry-run", "recent": store.auto_recent(200), "quiet_hours": "", "daily_cap": 0}


@app.get("/api/automations/diag", dependencies=[Depends(require_login)])
def api_automations_diag():
    """'Why was nothing sent?' — the facts every rule needs, per live order, plus plain-language findings."""
    now = datetime.now(UTC)
    settings = store.get_settings()
    on = {k: settings.get(f"auto:{k}") == "1" for k, _, _ in AUTOMATIONS}
    riders = STATE["riders"]
    rows, findings = [], []
    live = [o for o in list(STATE["orders"].values()) if o["phase"] not in ("on_hold", "unassigned", "delivered", "cancelled", "closed") and o.get("rider_id")]
    feed = {rid: tracker.has_feed(rid, now) for rid in {o["rider_id"] for o in live}}
    for o in live:
        rid = o["rider_id"]
        fix = tracker.last_fix(rid)
        gps_age = round((now - fix[0]).total_seconds() / 60) if fix else None
        alerts = [k for (oid, k) in STATE["sev"] if oid == o["id"]]
        rows.append({"ref": o.get("ref"), "rider": o.get("rider") or riders.get(rid, {}).get("name"), "phase": o.get("phase_label") or o["phase"],
                     "accepted_min": round((now - o["accepted_at"]).total_seconds() / 60) if o.get("accepted_at") else None,
                     "started": bool(o.get("started_at")), "gps_age": gps_age, "gps_feed": feed.get(rid, False),
                     "still_min": leg_stillness(o, tracker, now, rules)[0] if feed.get(rid) else None,
                     "alerts": alerts, "intercom": INTERCOM_USER.get(rid) or ("link" if settings.get(f"intercom:{rid}") else ""),
                     "msgs_today": store.auto_today(now).get(rid, 0)})
    n_r = len(feed)
    with_feed = sum(1 for v in feed.values() if v)
    tick = STATE.get("auto_last_tick")
    tick_age = round((now - datetime.fromisoformat(tick)).total_seconds()) if tick else None
    if tick_age is None or tick_age > 180:
        findings.append(("red", "The rule loop has not run" + (f" for {tick_age // 60} min" if tick_age else " yet (starts 90 s after deploy)") + "."))
    else:
        findings.append(("ok", f"Rule loop ran {tick_age} s ago."))
    if STATE["sync"].get("webhook_silent"):
        findings.append(("red", "MotionTools webhook is silent — rules never message on stale data. Check the webhook in MotionTools."))
    if n_r and with_feed == 0:
        findings.append(("red", f"No GPS feed: 0 of {n_r} riders on the road send positions. 'Not moving', 'no GPS' and 'wrong direction' can never fire. In MotionTools → Webhooks tick booking.driver_location_updated and tour.driver_location_updated."))
    elif n_r and with_feed < n_r:
        findings.append(("amber", f"GPS feed for {with_feed} of {n_r} riders on the road — the others get no movement rules."))
    unmatched = sorted({r["rider"] for r in rows if not r["intercom"] and r["rider"]})
    if unmatched:
        findings.append(("red", f"{len(unmatched)} rider(s) on the road are not matched with Intercom — their messages fail: {', '.join(unmatched[:6])}. Settings → Riders → Match all."))
    if not intercom.ic.enabled:
        findings.append(("red", "Intercom not connected — everything is dry-run."))
    if not any(on.values()):
        findings.append(("amber", "No rule is switched on."))
    if not live:
        findings.append(("amber", "No live order with a rider right now — nothing to evaluate."))
    if o_acc := [r for r in rows if r["accepted_min"] is not None and not r["started"] and r["accepted_min"] >= rules.start_limit_min]:
        findings.append(("amber", f"{len(o_acc)} order(s) accepted ≥ {rules.start_limit_min} min and not started — 'Accepted, not started' should fire on the next loop unless already sent/capped."))
    elif rows and all(r["started"] for r in rows):
        findings.append(("ok", "Every live order already has a 'started' event — 'Accepted, not started' has nothing to catch (MotionTools starts most tours together with the accept)."))
    if STATE.get("auto_last_error"):
        findings.insert(0, ("red", f"The rule loop crashes every minute — nothing can be sent: {STATE['auto_last_error']}"))
    trace = []
    try:
        automation_tick(now, trace=trace)
    except Exception as e:
        findings.insert(0, ("red", f"Rule evaluation crashes: {type(e).__name__}: {e}"[:300]))
    if not trace and live:
        findings.append(("amber", "No rule condition is met on any live order right now."))
    return {"findings": findings, "orders": rows, "trace": trace, "loop_age_s": tick_age, "webhook_silent": STATE["sync"].get("webhook_silent"), "last_webhook": STATE["sync"].get("last_webhook")}


@app.post("/api/automations/flow/{rid}/clear", dependencies=[Depends(require_login)])
async def api_flow_clear(rid: str):
    """Intercom page: a person takes over — the flow stops and the conversation goes to the main inbox."""
    st = flows.state.get(rid)
    if st and st.get("conv"):
        await _flow_forward(rid, st["conv"], "a person took over from the dashboard", o=_rider_live_order(rid))
    flows.clear(rid)
    return {"ok": True}


@app.get("/api/debug/booking-shape", dependencies=[Depends(require_login)])
def api_booking_shape():
    """Which fields a MotionTools booking detail has (values masked) — to see where the customer's phone lives."""
    b = STATE["raw_samples"].get("booking")
    def shape(x, d=0):
        if d > 5:
            return "…"
        if isinstance(x, dict):
            return {k: shape(v, d + 1) for k, v in x.items()}
        if isinstance(x, list):
            return [shape(x[0], d + 1)] if x else []
        if isinstance(x, str):
            return f"str({len(x)})" if x else "''"
        return type(x).__name__
    o = next((x for x in list(STATE["orders"].values()) if x.get("customer_addr")), None)
    return {"have_sample": bool(b), "shape": shape(b) if b else None,
            "example_order_fields": {k: bool(o.get(k)) for k in ("customer_phone", "customer_name", "customer_notes", "customer_addr")} if o else None,
            "orders_with_phone": sum(1 for x in list(STATE["orders"].values()) if x.get("customer_phone")), "orders_live": len(STATE["orders"])}


@app.post("/api/automations/classify", dependencies=[Depends(require_login)])
async def api_classify(request: Request):
    """Intercom page: 'what would the dashboard understand?' — type a rider message, see the intent."""
    body = await request.json() or {}
    text = str(body.get("text") or "")
    msgs = [m.strip() for m in re.split(r"\n| \| ", text) if m.strip()] or [text]
    i, via, ai = classify_burst(msgs, bool(body.get("photo"))), "keywords", {}
    if brain.enabled():
        ai = await _understand(msgs, "", "")
        if ai.get("situation") and ai.get("confidence", 0) >= brain.MIN_CONFIDENCE:
            i, via = ai["situation"], f"AI {round(ai['confidence'] * 100)}%"
        elif not ai:
            via += f" (AI not reachable: {brain.STATS.get('last_error') or 'no answer'})"
    extra = f" · {ai['summary']}" if ai.get("summary") else ""
    extra += f" · answers in {ai['reply_language']}" if ai.get("reply_language") and ai["reply_language"] != "English" else ""
    return {"intent": i, "label": f"{INTENT_LABEL.get(i, i)} — via {via}{extra}"}


@app.post("/api/automations", dependencies=[Depends(require_login)])
async def api_automations_set(request: Request):
    body = await request.json() or {}
    keys = {a[0] for a in AUTOMATIONS} | {q[0] for q in QUERIES}
    vals = {}
    for k, v in (body.get("on") or {}).items():
        if k in keys:
            vals[f"auto:{k}"] = "1" if v else ""
    for k, v in (body.get("text") or {}).items():
        if k in keys and isinstance(v, str):
            vals[f"auto_text:{k}"] = v.strip()[:900]            # "" = back to the default text
    if isinstance(body.get("cities"), list):
        vals["auto_cities"] = json.dumps([str(c)[:60] for c in body["cities"]][:60])
    for k, v in (body.get("rule_cities") or {}).items():
        if k in keys and isinstance(v, list):
            vals[f"auto_cities:{k}"] = json.dumps([str(c)[:60] for c in v][:60]) if v else ""
    for k, v in (body.get("master") or {}).items():
        if k in ("bot", "rules"):
            vals[f"ic_{k}"] = "1" if v else "0"
    bot = body.get("bot") or {}
    for k, lo, hi in (("wait_more", 1, 30), ("wait_total", 5, 60), ("unreach_min", 3, 30)):
        if k in bot:
            try:
                vals[f"bot_{k}"] = str(max(lo, min(hi, int(bot[k]))))
            except Exception:
                pass
    if "translate" in bot:
        vals["bot_translate"] = "1" if bot["translate"] else "0"
    if "notes" in bot:
        vals["bot_notes"] = "1" if bot["notes"] else "0"
    if isinstance(bot.get("ai_notes"), str):
        vals["ai_notes"] = bot["ai_notes"].strip()[:1500]
    if "close" in body:
        vals["intercom_auto_close"] = "1" if body.get("close") else ""
        intercom.ic.auto_close = bool(body.get("close"))
    if isinstance(body.get("inbox"), str):
        vals["intercom_auto_team"] = body["inbox"].strip()[:80]
        intercom.ic.auto_team_name = vals["intercom_auto_team"]
        intercom.ic._auto_team = None
        intercom.ic.status["checked"] = 0
    if vals:
        store.set_settings(vals)
        store.log("info", "automation rules changed: " + ", ".join(f"{k}={'on' if v == '1' else 'off' if v in ('', '0') else v}" for k, v in vals.items()))
    return {"ok": True}


@app.get("/api/automations/order/{oid}", dependencies=[Depends(require_login)])
def api_automations_order(oid: str):
    return {"messages": list(reversed(store.auto_recent(20, order_id=oid)))}


@app.post("/api/automations/test", dependencies=[Depends(require_login)])
async def api_automations_test(request: Request):
    """'Send a test to me': the rule's text with sample values to one rider id (yours)."""
    body = await request.json() or {}
    key, rid = body.get("rule"), str(body.get("rider_id") or "").strip()
    rule = next((a for a in AUTOMATIONS if a[0] == key), None)
    if not rule or not rid:
        raise HTTPException(400, "rule and rider_id required")
    text = (store.get_settings().get(f"auto_text:{key}") or rule[2]).format_map(SafeDict(start="17:00", ref="TEST01", restaurant="Burger King", deliveries=12, on_time=83, score=78, tip="restaurant wait", name="Rider", min=7, next="customer", target=rules.ptod_target_min, plan="19:12", eta="19:20", other="TEST02", end="23:00"))
    r = STATE["riders"].get(rid, {})
    if not intercom.ic.enabled:
        return {"ok": False, "dry": True, "text": text, "error": "Intercom not configured — would have sent this"}
    m = await intercom.ic.send(rid, r.get("name") or "Rider", r.get("phone") or "", "[TEST] " + text, "TEST01", auto=True)   # same path as the rules -> automation inbox
    return {"ok": m["status"] == "sent", "text": text, "error": m.get("error", "") or m.get("note", ""), "routing": m.get("routing", "")}


class SafeDict(dict):
    def __missing__(self, k):
        return "{" + k + "}"


AUTO_DAILY_CAP = 3


def automation_tick(now: datetime, trace: list = None) -> list:
    """Evaluate the rider rules once. Returns the messages to send (already logged as dry-run or pending).
    With trace=[] nothing is logged or sent: every decision is appended to the list instead (the diagnostics button)."""
    settings = store.get_settings()
    on = {k: settings.get(f"auto:{k}") == "1" for k, _, _ in AUTOMATIONS}
    text_of = {k: (settings.get(f"auto_text:{k}") or m) for k, _, m in AUTOMATIONS}
    live_mode = intercom.ic.enabled
    local = now.astimezone(BERLIN)
    hhmm = local.strftime("%H:%M")
    quiet = hhmm >= "23:30" or hhmm < "09:00"
    if STATE["sync"].get("webhook_silent"):
        return []                                           # stale data — never message riders on it
    today = day_key(now)
    sent_keys = store.auto_keys_since(now - timedelta(hours=26))
    cap = store.auto_today(now)
    cities_on = auto_cities_enabled(settings)
    rule_cities = {k: rule_cities_enabled(k, settings) for k, _, _ in AUTOMATIONS}
    master = ic_master(settings)
    out = []

    def auto_city(oid: str, rid: str) -> str:
        o = STATE["orders"].get(oid) or STATE["orders"].get(str(oid).split(":")[0]) or STATE["orders"].get(str(oid).split(":")[-1])
        if o:
            return city_of(o) or ""
        live = [x for x in list(STATE["orders"].values()) if x.get("rider_id") == rid]
        return city_of(live[0]) if live else ""

    def fire(rule: str, rid: str, name: str, oid: str, ref: str, **vals):
        why = ""
        if (rule, rid, oid) in sent_keys:
            why = "already sent for this order"            # the only guard left: the same text never repeats on one order
        elif not (rule_cities.get(rule) or cities_on):
            why = "no city selected (Intercom → Cities)"
        elif "*" not in (rule_cities.get(rule) or cities_on) and auto_city(oid, rid) not in (rule_cities.get(rule) or cities_on):
            why = f"city not enabled for this rule ({auto_city(oid, rid) or '?'})"
        elif not master["rules"]:
            why = "rule messages switched off (Intercom → master switch)"
        elif not on.get(rule):
            why = "rule switched off"
        elif not live_mode:
            why = "Intercom not connected"
        if trace is not None:
            trace.append({"rule": rule, "rider": name, "ref": ref, "result": why or "WOULD SEND NOW"})
            return
        if why and why not in ("rule switched off", "Intercom not connected"):
            return
        text = text_of[rule].format_map(SafeDict(name=name, ref=ref, **vals))
        mode = "pending" if (live_mode and on.get(rule)) else ("dry" if not on.get(rule) else "dry-nointercom")
        aid = store.auto_log(now, rule, rid, name, oid, ref, text, mode)
        sent_keys.add((rule, rid, oid)); cap[rid] = cap.get(rid, 0) + 1
        if mode == "pending":
            out.append((aid, rid, name, text, ref))

    riders = STATE["riders"]
    grace, start_limit = rules.plan_grace_min, rules.start_limit_min
    live_by = live_by_rider()
    done_by = store.delivered_by_rider(today)
    # R2 late for the customer · R3 accepted, not started
    for o in list(STATE["orders"].values()):
        if o["phase"] in ("on_hold", "unassigned", "delivered", "cancelled", "closed") or not o.get("rider_id"):
            continue
        rid, name, ref = o["rider_id"], o.get("rider") or riders.get(o["rider_id"], {}).get("name") or "Rider", o.get("ref") or ""
        plan = planned_at(o)
        kitchen_slow = (restaurant_waits(o)[0] or 0) >= rules.wait_restaurant_min or o.get("kitchen_reported")
        if plan and not kitchen_slow:
            late = (o.get("eta_customer") and o["eta_customer"] > plan + timedelta(minutes=grace)) or now > plan + timedelta(minutes=grace)
            if late:
                fire("late_plan", rid, name, o["id"], ref, plan=hm(plan), eta=hm(o.get("eta_customer")) or "?")
        if o["phase"] == "accepted" and o.get("accepted_at") and not o.get("started_at") and (now - o["accepted_at"]).total_seconds() >= start_limit * 60:
            fire("not_started", rid, name, o["id"], ref)
        age = (now - o["dispatched_at"]).total_seconds() / 60 if o.get("dispatched_at") else 0
        # took over an order that is already late (hand-back / redispatch) -> the new rider, once per rider
        if (o.get("reassigned") or 0) >= 1 and age >= rules.ptod_warn_min and not o.get("picked_up_at"):
            fire("redispatch_late", rid, name, f"{o['id']}:{rid}", ref, min=int(age), restaurant=o.get("restaurant") or "the restaurant")
        # double order: this (older) one is queued behind a fresher one and already late
        st = STATE["stack"].get(o["id"])
        if st and st.get("queued") and age >= rules.ptod_warn_min:
            fire("double_wrong", rid, name, o["id"], ref, other=st.get("behind") or "the other order")
        # long waits beyond the alert thresholds
        if o["phase"] == "at_restaurant" and o.get("at_restaurant_at") and (now - o["at_restaurant_at"]).total_seconds() >= 15 * 60:
            fire("wait_restaurant_15", rid, name, o["id"], ref, restaurant=o.get("restaurant") or "the restaurant")
        if o["phase"] == "at_customer" and o.get("at_customer_at") and (now - o["at_customer_at"]).total_seconds() >= 10 * 60:
            fire("wait_customer_10", rid, name, o["id"], ref)
    # handed back without ever arriving at the restaurant (today's hand-backs with no wait recorded)
    for h in store.handbacks_today(now):
        if h.get("waited") is None and h.get("rider_id"):
            o = STATE["orders"].get(h["order_id"]) or {}
            fire("handback_quick", h["rider_id"], riders.get(h["rider_id"], {}).get("name") or "Rider", f"hb:{h['order_id']}", o.get("ref") or store.ref_of(h["order_id"]))
    # alert-driven rules: every open alert of a kind that has a rule messages the rider once per order
    for (oid, kind), sev in list(STATE["sev"].items()):
        rule = f"alert:{kind}"
        if rule not in text_of:
            continue
        o = STATE["orders"].get(oid)
        if not o or not o.get("rider_id") or o["phase"] in ("delivered", "cancelled", "closed", "on_hold"):
            continue
        hidden = STATE["hidden"].get(STATE["open_alerts"].get((oid, kind)))
        if hidden is True:
            continue                                            # the dispatcher marked it handled — no message
        if rule in AFTER_PICKUP_ONLY and not o.get("picked_up_at"):
            continue                                            # before the pickup: alert on the board only
        still = leg_stillness(o, tracker, now, rules)[0] if kind == "stationary" else None
        fire(rule, o["rider_id"], o.get("rider") or riders.get(o["rider_id"], {}).get("name") or "Rider", oid, o.get("ref") or "",
             restaurant=o.get("restaurant") or "the restaurant", next=ALERT_NEXT.get(o["phase"], "next stop"), next_de=ALERT_NEXT_DE.get(ALERT_NEXT.get(o["phase"], ""), "nächsten Stopp"), min=int(still) if still else "a few",
             target=rules.ptod_target_min, plan=hm(planned_at(o)) or "", eta=hm(o.get("eta_customer")) or "")
    # GPS hygiene · nearby offers · slow restaurants
    from orders import haversine_m
    slow_rests = {o.get("place_id") or o.get("restaurant") for o in list(STATE["orders"].values())
                  if o["phase"] == "at_restaurant" and o.get("at_restaurant_at") and (now - o["at_restaurant_at"]).total_seconds() >= 15 * 60}
    for o in list(STATE["orders"].values()):
        rid = o.get("rider_id")
        if not rid or o["phase"] in ("on_hold", "unassigned", "delivered", "cancelled", "closed"):
            continue
        name, ref = o.get("rider") or riders.get(rid, {}).get("name") or "Rider", o.get("ref") or ""
        fix = tracker.last_fix(rid)
        age_fix = (now - fix[0]).total_seconds() / 60 if fix else None
        if o["phase"] == "to_restaurant" and fix and age_fix < 5 and o.get("pick_lat") is not None and haversine_m(fix[1], fix[2], o["pick_lat"], o["pick_lng"]) <= 80 \
                and (tracker.stationary_minutes(rid, now, 80) or 0) >= 3:
            fire("gps_arrived", rid, name, o["id"], ref, restaurant=o.get("restaurant") or "the restaurant")
        if o["phase"] == "at_customer" and fix and age_fix < 5 and o.get("drop_lat") is not None and o.get("at_customer_at") and (now - o["at_customer_at"]).total_seconds() >= 5 * 60 \
                and haversine_m(fix[1], fix[2], o["drop_lat"], o["drop_lng"]) > 300:
            fire("gps_left", rid, name, o["id"], ref)
        if o.get("picked_up_at") and (now - o["picked_up_at"]).total_seconds() >= 10 * 60 and (fix is None or age_fix >= 10):
            fire("no_gps", rid, name, o["id"], ref)
        if o["phase"] in ("accepted", "to_restaurant") and (o.get("place_id") or o.get("restaurant")) in slow_rests:
            fire("slow_restaurant", rid, name, o["id"], ref, restaurant=o.get("restaurant") or "the restaurant")
    free = []
    for rid, d in done_by.items():
        if live_by.get(rid) or not d.get("last"):
            continue
        last = ts(d["last"]); fix = tracker.last_fix(rid)
        if last and (now - last).total_seconds() <= 30 * 60 and fix and (now - fix[0]).total_seconds() < 15 * 60:
            free.append((rid, d.get("name") or riders.get(rid, {}).get("name") or "Rider", fix))
    for o in list(STATE["orders"].values()):
        if o["phase"] == "unassigned" and o.get("dispatched_at") and (now - o["dispatched_at"]).total_seconds() >= 180 and o.get("pick_lat") is not None:
            near = sorted(((haversine_m(f[1], f[2], o["pick_lat"], o["pick_lng"]), rid, nm) for rid, nm, f in free), key=lambda x: x[0])
            for dist_m, rid, nm in [x for x in near if x[0] <= 1500][:2]:
                fire("nearby_offer", rid, nm, f"{o['id']}:{rid}", o.get("ref") or "", restaurant=o.get("restaurant") or "the restaurant", km=f"{dist_m / 1000:.1f}")
    # positive: streaks, excused hand-backs, end of day
    for rid, streak in store.on_time_streaks(now).items():
        if streak == 10:
            fire("streak", rid, done_by.get(rid, {}).get("name") or riders.get(rid, {}).get("name") or "Rider", f"streak:{today}", "")
    for h in store.handbacks_today(now):
        if h.get("excused") and h.get("rider_id"):
            o = STATE["orders"].get(h["order_id"]) or {}
            fire("thanks_excused", h["rider_id"], riders.get(h["rider_id"], {}).get("name") or "Rider", f"thx:{h['order_id']}", o.get("ref") or store.ref_of(h["order_id"]),
                 restaurant=o.get("restaurant") or store.restaurant_of(h["order_id"]) or "the restaurant")
    if hhmm >= "20:00":
        stats = None
        for rid, d in done_by.items():
            last = ts(d.get("last"))
            if live_by.get(rid) or not last or (now - last).total_seconds() < 60 * 60:
                continue
            if stats is None:
                stats = {r["rider_id"]: r for r in store.rider_stats("today", now, rules)["riders"]}
            r = stats.get(rid) or {}
            fire("end_of_day", rid, d.get("name") or riders.get(rid, {}).get("name") or "Rider", f"eod:{today}", "", deliveries=d.get("n", 0), on_time=r.get("on_time_pct") if r.get("on_time_pct") is not None else "–")
    # R1 in the sheet, no order 30′ after the shift start (reminder after 60′)
    for sh in store.shifts_between(today, today):
        rid = sh["rider_id"]
        if rid.startswith("?") or not sh.get("start") or live_by.get(rid) or done_by.get(rid):
            continue
        try:
            st = datetime.strptime(f"{today} {sh['start']}", "%Y-%m-%d %H:%M").replace(tzinfo=BERLIN)
        except ValueError:
            continue
        waited = (now - st).total_seconds() / 60
        if waited >= 30:
            fire("no_start", rid, sh.get("rider") or riders.get(rid, {}).get("name") or "Rider", f"shift:{today}:1", "", start=sh["start"])
        if waited >= 90:
            fire("no_start", rid, sh.get("rider") or riders.get(rid, {}).get("name") or "Rider", f"shift:{today}:2", "", start=sh["start"])
    # R4 idle 45′ while an order waits ≥3′ for a rider in the same city
    waiting = {}
    for o in list(STATE["orders"].values()):
        if o["phase"] == "unassigned" and o.get("dispatched_at") and (now - o["dispatched_at"]).total_seconds() >= 180:
            waiting.setdefault(city_of(o), []).append(o)
    if waiting:
        shifts_today = {s["rider_id"]: s for s in store.shifts_between(today, today)}
        for rid, d in done_by.items():
            if live_by.get(rid) or not d.get("last"):
                continue
            last = ts(d["last"])
            if not last or (now - last).total_seconds() < 45 * 60:
                continue
            sh = shifts_today.get(rid)
            if sh and sh.get("end") and hhmm >= sh["end"]:
                continue                                        # shift is over — not idle, finished
            city = store._rider_city.get(rid) or ""
            ws = waiting.get(city) or (next(iter(waiting.values())) if not city else [])
            if not ws:
                continue
            fire("idle_waiting", rid, d.get("name") or riders.get(rid, {}).get("name") or "Rider", f"idle:{today}:{local.hour * 60 + local.minute // 45}", "",
                 restaurant=ws[0].get("restaurant") or "the restaurant", n=len(ws))
    # R5 scorecard at 10:00
    if hhmm >= "10:00" and hhmm < "12:00":
        yday = day_key(now - timedelta(days=1))
        rs = cached(("auto-scorecard", yday), 3600, now, lambda: store.rider_stats(yday, now, rules))
        for r in rs["riders"]:
            if not r["delivered"]:
                continue
            worst = None                                   # 9.8: only what the rider himself can change (kitchen waits are not his)
            lost = ((r.get("score_parts") or {}).get("lost") or {})
            tips = {"accept": "accept faster", "handbacks": "no hand-backs", "handover": "quick hand-over at the door",
                    "sheet": "start your shift on time", "productivity": "take the next order quickly", "on_time": "go straight to the customer",
                    "ptod": "go straight to the customer"}
            big = max(lost.items(), key=lambda kv: kv[1]) if lost else None
            if big and big[1] >= 2:
                worst = tips.get(big[0])
            ot = r.get("on_time_fair_pct", r.get("on_time_pct"))
            fire("scorecard", r["rider_id"], r["rider"], f"scorecard:{yday}", "", deliveries=r["delivered"], on_time=ot if ot is not None else "–",
                 score=r["score"] if r["score"] is not None else "–", tip=worst or "keep it up")
    return out


def _rider_live_order(rid: str):
    mine = [o for o in list(STATE["orders"].values()) if o.get("rider_id") == rid and o["phase"] not in ("on_hold", "delivered", "cancelled", "closed")]
    rank = {"at_customer": 0, "to_customer": 1, "at_restaurant": 2, "to_restaurant": 3, "accepted": 4}
    mine.sort(key=lambda o: rank.get(o["phase"], 9))
    return mine[0] if mine else None


def _rider_recent_order(rid: str):
    """The order a rider is most likely talking about: his live one, else the one he finished in the last 90 min
    (a rider who 'forgot to finish' or whose photo won't upload is often already marked delivered)."""
    o = _rider_live_order(rid)
    if o:
        return o
    cut = datetime.now(UTC) - timedelta(minutes=90)
    mine = [x for x in list(STATE["orders"].values()) if x.get("rider_id") == rid and (x.get("delivered_at") or x.get("at_customer_at") or x.get("picked_up_at") or cut) >= cut]
    if not mine:
        try:
            mine = [x for x in store.rider_recent(rid, cut) if (x.get("delivered_at") or x.get("at_customer_at") or x.get("picked_up_at") or cut) >= cut]
        except Exception:
            mine = []
    mine.sort(key=lambda x: x.get("delivered_at") or x.get("at_customer_at") or x.get("dispatched_at") or cut, reverse=True)
    return mine[0] if mine else None


ANTHROPIC_KEY = brain.API_KEY          # the bot's AI (brain.py): Claude Haiku reads rider messages, translates the answers


def _ai_ctx(o) -> str:
    """What the AI may know about the order: status and timing only — never the customer's name, phone or address."""
    if not o:
        return ""
    bits = [f"order {o.get('ref') or '?'}", PHASE_LABEL.get(o.get("phase"), o.get("phase") or "")]
    now = datetime.now(UTC)
    if o.get("at_restaurant_at") and not o.get("picked_up_at"):
        bits.append(f"rider at the restaurant for {int((now - o['at_restaurant_at']).total_seconds() // 60)} min")
    if o.get("at_customer_at") and not o.get("delivered_at"):
        bits.append(f"rider at the customer for {int((now - o['at_customer_at']).total_seconds() // 60)} min")
    if o.get("restaurant"):
        bits.append(f"restaurant: {o['restaurant']}")
    return ", ".join(b for b in bits if b)


async def _understand(msgs: list, ctx: str, asked: str) -> dict:
    return await brain.understand(msgs, ctx, asked, extra=store.get_settings().get("ai_notes") or "")


def ic_master(settings: dict = None) -> dict:
    """Intercom page → master switches. bot = the dashboard answers rider queries; rules = automatic rule messages."""
    st = settings or store.get_settings()
    return {"bot": st.get("ic_bot", "0") == "1", "rules": st.get("ic_rules", "1") == "1"}   # a new install: the bot is OFF until switched on


def auto_cities_enabled(settings: dict = None) -> set:
    """Cities that receive automatic rule messages (Intercom page → Cities). Empty = NO city (nothing is sent);
    "*" = every city. An empty list must never mean "everyone" — one wrong click would message riders everywhere."""
    raw = (settings or store.get_settings()).get("auto_cities") or ""
    try:
        return {c for c in json.loads(raw) if c} if raw.startswith("[") else {c.strip() for c in raw.split(",") if c.strip()}
    except Exception:
        return set()


def rule_cities_enabled(key: str, settings: dict = None) -> set:
    """Cities for one rule (Intercom page → Rules → city picker); empty = the global list / all cities."""
    raw = (settings or store.get_settings()).get(f"auto_cities:{key}") or ""
    try:
        return {c for c in json.loads(raw) if c} if raw.startswith("[") else set()
    except Exception:
        return set()


def _query_text(key: str, settings: dict = None) -> str:
    return (settings or store.get_settings()).get(f"auto_text:{key}") or QUERY_DEFAULT.get(key, "")


def _order_ctx(o) -> str:
    if not o:
        return "no live order"
    at = o.get("at_restaurant_at") if o.get("phase") == "at_restaurant" else o.get("at_customer_at") if o.get("phase") == "at_customer" else None
    since = f" since {hm(at)}" if at else ""
    return f"Order {o.get('ref')} · {PHASE_LABEL.get(o['phase'], o['phase'])}{since} · {o.get('restaurant') or ''} → {o.get('customer_addr') or ''} {o.get('customer_zip') or ''}".strip()


def customer_phone_of(o) -> str:
    return (o.get("customer_phone") or "").strip() if o else ""


async def _fetch_phone(o) -> str:
    """The number is not in the order yet: one read of the booking (MotionTools API, if open) before giving up."""
    if not o:
        return ""
    if not o.get("customer_phone"):
        try:
            await enrich_order(o["id"], datetime.now(UTC), bg=False)
        except Exception:
            pass
    return customer_phone_of(o)


BOT_SENT: list = []        # (time, first 60 chars) of what the dashboard itself wrote — to tell a teammate's reply from ours


def _norm(t: str) -> str:
    import html as _html_mod
    import re as _re
    t = _html_mod.unescape(_re.sub(r"<[^>]+>", " ", t or ""))          # Intercom sends isn&#39;t, we sent isn't
    return _re.sub(r"[^\w]+", " ", t).strip().lower()[:60]


async def human_replied_since(conv: str, since: float) -> bool:
    """Did a teammate (not the dashboard's bot, not the Intercom workflow bot) write in this conversation since `since`?"""
    if not intercom.ic.enabled or not conv:
        return False
    c = await intercom.ic.call("GET", f"/conversations/{conv}")
    ours = {b for _, b in BOT_SENT}
    rid = flows.conv_rider.get(conv, "")
    for m in (intercom.ic.threads.get(rid, {}).get("messages", []) if rid else []):   # bot answers from before a restart
        if isinstance(m, dict) and m.get("from") == "ops" and m.get("auto"):
            ours.add(_norm(m.get("body") or ""))
    for p in ((c.get("conversation_parts") or {}).get("conversation_parts")) or []:
        if p.get("part_type") != "comment" or (p.get("author") or {}).get("type") != "admin":
            continue
        if (p.get("created_at") or 0) < since - 5:
            continue
        if _norm(p.get("body") or "") not in ours:
            return True
    return False


async def rider_waiting(conv: str, since: float) -> bool:
    """Is the rider really still waiting? Not if the conversation is closed or snoozed, or a teammate wrote / closed it
    after the rider's last message. On any doubt (Intercom unreachable) → don't nag."""
    if not intercom.ic.enabled or not conv:
        return False
    try:
        c = await intercom.ic.call("GET", f"/conversations/{conv}")
    except Exception:
        return False
    if (c.get("state") or "") in ("closed", "snoozed") or c.get("open") is False:
        return False
    ours = {b for _, b in BOT_SENT}
    parts = ((c.get("conversation_parts") or {}).get("conversation_parts")) or []
    last_rider = max([p.get("created_at") or 0 for p in parts if (p.get("author") or {}).get("type") in ("user", "lead", "contact")] + [since - 5])
    for p in parts:
        if (p.get("created_at") or 0) < last_rider or (p.get("author") or {}).get("type") != "admin":
            continue
        kind = p.get("part_type")
        if kind == "close" or kind == "snoozed":
            return False
        if kind in ("comment", "note") and _norm(p.get("body") or "") not in ours and "rider waiting" not in (p.get("body") or "") \
                and "rider needs" not in (p.get("body") or "") and not (p.get("body") or "").lstrip("<p>").startswith(("⏰", "🔴", "⚠", "✉", "📞", "📷", "🔁", "ℹ")):
            return False                          # a teammate wrote after the rider
    return True


KEEP_AS_IS = ("phone", "address", "notes", "ref")      # never translated: sent exactly as MotionTools has them


async def _flow_send(rid: str, conv: str, key: str, o, closer_key: str = None, lang: str = "", **fmt):
    settings = store.get_settings()
    name = STATE["riders"].get(rid, {}).get("name") or "Rider"
    base = {"ref": (o or {}).get("ref") or "", "restaurant": (o or {}).get("restaurant") or "the restaurant", "name": name}
    base.update(fmt)
    template = _query_text(key, settings)
    if closer_key:
        template = template + "\n" + _query_text(closer_key, settings)
    text = render_query(template, **base)
    if lang and settings.get("bot_translate", "1") == "1":
        # the approved text in the rider's language (same meaning). Number, street, notes and order number are put in
        # AFTER translating, so they arrive exactly as in MotionTools (a street name must never be translated).
        keep = [(k, str(base[k])) for k in KEEP_AS_IS if "{" + k + "}" in template and str(base.get(k) or "").strip()]
        marked = render_query(template, **{**base, **{k: f"[[{n}]]" for n, (k, _) in enumerate(keep)}})
        need = [n for n in range(len(keep)) if f"[[{n}]]" in marked]
        out = await brain.translate(marked, lang)
        if out != marked and all(f"[[{n}]]" in out for n in need):
            for n, (_, v) in enumerate(keep):
                out = out.replace(f"[[{n}]]", v)
            text = out                                    # else: the English text (translation failed or lost a value)
    now = datetime.now(UTC)
    aid = store.auto_log(now, key, rid, name, (o or {}).get("id", ""), (o or {}).get("ref", ""), text, "pending" if intercom.ic.enabled else "dry")
    if intercom.ic.enabled:
        BOT_SENT.append((time.time(), _norm(text))); del BOT_SENT[:-300]
        m = await intercom.ic.reply_in(conv, rid, name, text)
        store.auto_update(aid, "sent" if m["status"] == "sent" else "failed", m.get("error", ""))


async def _conv_closed(conv: str) -> bool:
    """Is this Intercom chat closed (a teammate finished it)? On any doubt: False."""
    if not intercom.ic.enabled or not conv:
        return False
    try:
        c = await intercom.ic.call("GET", f"/conversations/{conv}")
    except Exception:
        return False
    return (c.get("state") or "") == "closed" or c.get("open") is False


async def _flow_note(rid: str, conv: str, note: str, o=None) -> bool:
    """An internal note for the team that changes nothing else: no re-assignment, no re-opening (information only)."""
    name = STATE["riders"].get(rid, {}).get("name") or "Rider"
    full = f"ℹ {name}: {note}\n{_order_ctx(o)}"
    if not intercom.ic.enabled or not conv or not _ic_notes_on():
        return False
    BOT_SENT.append((time.time(), _norm(full))); del BOT_SENT[:-300]
    try:
        if not await intercom.ic.resolve_admin():
            return False
        await intercom.ic.call("POST", f"/conversations/{conv}/reply", {"message_type": "note", "type": "admin", "admin_id": intercom.ic.admin, "body": _ic_html(full)})
        return True
    except Exception:
        return False


async def _flow_forward(rid: str, conv: str, note: str, urgent: bool = False, o=None):
    name = STATE["riders"].get(rid, {}).get("name") or "Rider"
    full = f"{'🔴 ' if urgent else '⚠ '}{name}: {note}\n{_order_ctx(o)}"
    BOT_SENT.append((time.time(), _norm(full))); del BOT_SENT[:-300]
    ok = await intercom.ic.escalate(conv, full) if intercom.ic.enabled else False
    store.auto_log(datetime.now(UTC), "reply:forwarded", rid, name, (o or {}).get("id", ""), (o or {}).get("ref", ""), note[:300], "sent" if ok else "failed", "" if ok else "could not reassign")
    store.log("warning" if urgent else "info", f"Intercom → inbox: {name}: {note[:100]}")


def _flow_log(rid: str, o, key: str, text: str):
    name = STATE["riders"].get(rid, {}).get("name") or "Rider"
    store.auto_log(datetime.now(UTC), key, rid, name, (o or {}).get("id", ""), (o or {}).get("ref", ""), text, "received")


def _riders_on(o) -> list:
    out = [(h.get("rider") or STATE["riders"].get(h.get("rider_id") or "", {}).get("name") or "?", (h.get("at") or "")[11:16]) for h in (o or {}).get("history") or [] if h.get("what") == "accepted"]
    if not out and o and o.get("rider"):
        out = [(o["rider"], hm(o.get("accepted_at")) or "")]
    return out


def _others(rid: str, o) -> str:
    mine = [x for x in list(STATE["orders"].values()) if x.get("rider_id") == rid and x["phase"] not in ("on_hold", "delivered", "cancelled", "closed") and x is not o]
    return ", ".join(f"{x.get('ref')} ({PHASE_LABEL.get(x['phase'], x['phase'])})" for x in mine) or "none"


flows = RiderFlows(store)
def _order_by_ref(text: str):
    """An order reference anywhere in the rider's message (6–8 letters/digits like 7DDP8F) that we know today."""
    import re as _re
    words = _re.findall(r"[A-Z0-9]+", (text or "").upper())
    joined = [a + b for a, b in zip(words, words[1:]) if 5 <= len(a + b) <= 9 and len(a) <= 5 and len(b) <= 5]   # "6dg 7vy" → 6DG7VY
    for tok in [w for w in words if 5 <= len(w) <= 9] + joined:
        if not _re.search(r"[A-Z]", tok) or not _re.search(r"\d", tok):
            continue
        hit = next((o for o in list(STATE["orders"].values()) if (o.get("ref") or "").upper() == tok), None)
        if hit is None:
            try:
                hit = store.order_by_ref(tok)                       # indexed lookup (was: every order of the day parsed)
                seen = hit and (hit.get("dispatched_at") or hit.get("created_at"))
                if hit and (not seen or (datetime.now(UTC) - seen) > timedelta(hours=24)):
                    hit = None                                      # an old order number — not what he means today
            except Exception:
                hit = None
        if hit is not None:
            return hit
    return None


flows.deps = {"rider_waiting": rider_waiting, "human_replied_since": human_replied_since, "order_by_ref": _order_by_ref,
              "status_of": lambda o: PHASE_LABEL.get(o.get("phase"), o.get("phase") or ""), "order_for": _rider_recent_order,
              "understand": _understand, "order_ctx": _ai_ctx, "send": _flow_send, "forward": _flow_forward, "log": _flow_log,
              "riders_on": _riders_on, "others": _others, "customer_phone": customer_phone_of, "fetch_phone": _fetch_phone, "note": _flow_note, "conv_closed": _conv_closed,
              "order_by_id": lambda oid: STATE["orders"].get(oid) or store.order(oid),
              "settings": store.get_settings}


def _migrate_texts():
    """v9 rewrote the bot's answers (training pack). Texts edited for the old flows would talk about cards and German /
    English pairs that no longer exist — they are reset once, so the new answers are live."""
    s = store.get_settings()
    if s.get("bot_texts_version") == TEXTS_VERSION:
        return
    old = {k: "" for k, v in s.items() if k.startswith("auto_text:q:") and v}
    store.set_settings({**old, "bot_texts_version": TEXTS_VERSION})
    if old:
        store.log("info", f"bot answers updated to the v{TEXTS_VERSION} texts ({len(old)} edited texts from the old version reset)")


_migrate_texts()


def _migrate_short_number():
    """9.1.4, once: the short number / keep-trying texts become active (an older saved copy is dropped) and the
    "we see order X is marked as delivered — send a photo" message is switched off. Both can be changed again in Settings."""
    s = store.get_settings()
    if s.get("mig_short_number") == "1":
        return
    keys = ("q:phone_number", "q:phone_number_find", "q:keep_trying", "q:keep_trying_find")
    store.set_settings({**{f"auto_text:{k}": "" for k in keys}, "auto:q:proof_photo": "", "mig_short_number": "1"})


_migrate_short_number()
CUSTOMER_INTENTS = ("customer_unreachable", "customer_phone", "customer_find", "customer_problem", "call_failed")
BURST_WAIT = float(env("BOT_BURST_SECONDS", "6") or 6)   # messages within these seconds are read together
BURSTS: dict = {}


RIDER_LOCKS: dict = {}


async def handle_rider_reply(rid: str, text: str, conversation_id: str, in_auto: bool = False, has_photo: bool = False, tags=None):
    """Riders send several short messages in a row ("Tkbt6q", "Hlo", "Brother, he is not giving the code"): everything
    that arrives within BURST_WAIT seconds is read and answered together — one answer, not one per message."""
    if not ic_master()["bot"]:
        intercom.ic.note_in(conversation_id, STATE["riders"].get(rid, {}).get("name") or rid, text or "📷 photo",
                            "bot is OFF (Intercom → master switch) — left for the team", rider_id=rid)
        return
    b = BURSTS.get(conversation_id)
    if b is None or b["rid"] != rid:
        b = BURSTS[conversation_id] = {"rid": rid, "msgs": [], "photo": False, "tags": None, "in_auto": False, "task": None}
    if (text or "").strip():
        b["msgs"].append(text.strip())
    b["photo"] = b["photo"] or has_photo
    b["tags"] = tags or b["tags"]
    b["in_auto"] = b["in_auto"] or in_auto
    if b["task"] is not None:
        b["task"].cancel()                                # still collecting: wait for the rider to finish typing
    b["task"] = asyncio.create_task(_burst_fire(conversation_id))


async def _burst_fire(conv: str):
    try:
        await asyncio.sleep(BURST_WAIT)
    except asyncio.CancelledError:
        return
    b = BURSTS.pop(conv, None)                            # from here on, new messages start a new burst
    if not b:
        return
    lock = RIDER_LOCKS.setdefault(b["rid"], asyncio.Lock())
    async with lock:
        await _handle_rider_reply(b["rid"], "\n".join(b["msgs"]), conv, b["in_auto"], b["photo"], b["tags"], burst=b["msgs"])


async def _handle_rider_reply(rid: str, text: str, conversation_id: str, in_auto: bool = False, has_photo: bool = False, tags=None, burst=None):
    """A rider wrote to us (Intercom webhook): the flow engine answers what it can and forwards the rest with context."""
    now = datetime.now(UTC)
    o = _rider_recent_order(rid)
    msgs = burst or [text]
    intent = classify_burst(msgs, has_photo, tags)
    flow = (flows.state.get(rid) or {}).get("flow")
    if o is not None and (intent in CUSTOMER_INTENTS or flow in ("phone", "unreachable", "find")) and not o.get("customer_phone"):
        try:
            await enrich_order(o["id"], now, bg=False)   # the number is ready if calling through the app fails
        except Exception:
            pass
    thread = intercom.ic.threads.get(rid, {}).get("messages", [])          # stored chat (dicts) — not the burst (texts)
    last_ops = next((m for m in reversed(thread) if isinstance(m, dict) and m.get("from") == "ops"), None)
    last_ops_auto = bool(last_ops and last_ops.get("auto") and now.timestamp() - (last_ops.get("at") or 0) < 3600)
    try:
        result = await flows.on_message(rid, text, conversation_id, in_auto=in_auto, has_photo=has_photo, last_ops_auto=last_ops_auto, tags=tags, burst=msgs)
        understood = flows.last_intent.get(rid, intent)
        ai = flows.last_ai.get(rid) or {}
        via = f"AI {round(ai.get('confidence', 0) * 100)}%" if ai.get("situation") == understood else "keywords"
        store.log("info", f"Intercom reply from {STATE['riders'].get(rid, {}).get('name') or rid}: {understood} ({via}) → {result}")
        intercom.ic.note_in(conversation_id, STATE['riders'].get(rid, {}).get('name') or rid, text or "📷 photo",
                            f"understood as {INTENT_LABEL.get(understood, understood)} ({via}){' · order ' + (o.get('ref') or '') if o else ' · no recent order found'}"
                            f"{' · ' + ai['summary'] if ai.get('summary') else ''} → {result}", rider_id=rid)
    except Exception as e:
        intercom.ic.note_in(conversation_id, rid, text or "", f"ERROR: {str(e)[:120]} → forwarded to team")
        log.exception("rider reply failed: %s", e)
        await _flow_forward(rid, conversation_id, f"(automation error: {e}) {text[:200]}", o=o)


LOOP_BEAT = {"t": time.monotonic(), "thread": None}
BLOCKED: list = []          # the last loop stalls with the code that caused them (watchdog thread)


def _watchdog():
    """Runs in its own thread, so it sees what the event loop is doing even while the loop is frozen: if the loop has not
    ticked for 3 s, the loop thread's current stack is written to the Railway log and kept for /health. That names the
    exact line that blocks the server instead of guessing."""
    import sys as _sys
    import traceback as _tb
    reported = 0.0
    while True:
        time.sleep(1)
        stuck = time.monotonic() - LOOP_BEAT["t"]
        if stuck < 3:
            reported = 0.0
            continue
        if stuck - reported < 5:
            continue
        reported = stuck
        try:
            frame = _sys._current_frames().get(LOOP_BEAT["thread"])
            stack = [ln.strip().replace("\n", " ") for ln in _tb.format_stack(frame)[-10:]] if frame else []
        except Exception as e:
            stack = [f"(no stack: {e})"]
        entry = {"at": iso(datetime.now(UTC)), "stuck_s": round(stuck, 1), "queue": EVENT_QUEUE.qsize(), "stack": stack}
        BLOCKED.append(entry); del BLOCKED[:-10]
        print(f"QUICKZI EVENT LOOP BLOCKED {stuck:.1f}s (queue {EVENT_QUEUE.qsize()}) at:\n  " + "\n  ".join(stack), flush=True)


def _mem_mb() -> float:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except Exception:
        pass
    return 0.0


async def loop_lag_monitor():
    """How long the server is blind: the event loop should wake every second; anything later = it was blocked."""
    worst = []
    LOOP_BEAT["thread"] = threading.get_ident()
    threading.Thread(target=_watchdog, name="loop-watchdog", daemon=True).start()
    while True:
        t = time.monotonic()
        LOOP_BEAT["t"] = t
        await asyncio.sleep(1)
        LOOP_BEAT["t"] = time.monotonic()
        lag = time.monotonic() - t - 1
        worst.append(lag); del worst[:-300]
        STATE["loop_lag"] = {"now_s": round(lag, 2), "max_5min_s": round(max(worst), 2)}
        if lag > 3:
            STATE.setdefault("slow", []).append({"at": iso(datetime.now(UTC)), "path": "(server blocked)", "s": round(lag, 1),
                                                 "eval_ms": STATE.get("eval_ms"), "queue": EVENT_QUEUE.qsize()})
            del STATE["slow"][:-30]


async def intercom_match_loop():
    """New riders are matched with their Intercom profile automatically (profile link → phone → name), a few at a
    time, so a rider who appears on the board today can be messaged today without anyone pressing 'Match all'."""
    await asyncio.sleep(180)
    tried: dict = {}
    while True:
        try:
            if intercom.ic.enabled:
                todo = [rid for rid in list(STATE["riders"]) if not INTERCOM_USER.get(rid) and time.time() - tried.get(rid, 0) > 6 * 3600][:20]
                for rid in todo:
                    tried[rid] = time.time()
                    r = STATE["riders"].get(rid) or {}
                    try:
                        c = await intercom.ic.find_contact(rid, r.get("name") or "", r.get("phone") or "")
                    except Exception:
                        c = None
                    if c:
                        _remember_intercom(rid, c)
                        t = intercom.ic.thread(rid, r.get("name") or "", r.get("phone") or "")
                        if t.get("contact_id") != c.get("id"):
                            t["contact_id"], t["conversation_id"] = c.get("id"), ""
                        link = str((c.get("custom_attributes") or {}).get((intercom.ic._link_attr or "").split(".", 1)[-1], "") or "")
                        t["contact_src"] = "link" if rid in link else "other"
                        intercom.ic._save()
                    await asyncio.sleep(0.6)
        except Exception as e:
            log.warning("intercom match loop: %s", e)
        await asyncio.sleep(600)


async def city_names_loop():
    """MotionTools webhooks carry only the service-area id, and the API that would give its name is restricted —
    so unnamed areas are named from their coordinates (OpenStreetMap reverse geocoding, once per area, cached).
    A name typed in Settings → Cities always wins."""
    import httpx
    await asyncio.sleep(120)
    while True:
        try:
            areas = {}
            for o in list(STATE["orders"].values()):
                a = o.get("area")
                if not a or store.city_map.get(a):
                    continue
                ll = next(((o.get(k1), o.get(k2)) for k1, k2 in (("pick_lat", "pick_lng"), ("drop_lat", "drop_lng"), ("rider_lat", "rider_lng")) if o.get(k1) is not None and o.get(k2) is not None), None)
                if ll and a not in areas:
                    areas[a] = ll
            async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "quickzi-ops/6.5 (fleet dashboard)"}) as cli:
                for a, (lat, lng) in list(areas.items())[:10]:
                    try:
                        r = await cli.get("https://nominatim.openstreetmap.org/reverse", params={"lat": lat, "lon": lng, "format": "json", "zoom": 10, "accept-language": "de"})
                        ad = (r.json() or {}).get("address") or {}
                        name = ad.get("city") or ad.get("town") or ad.get("municipality") or ad.get("village") or ad.get("county") or ""
                        if name:
                            store.set_city_name(a, name)
                            for o in list(STATE["orders"].values()):
                                if o.get("area") == a:
                                    o["city"] = name
                            store.log("info", f"city named from the map: {a[:8]}… = {name}")
                    except Exception as e:
                        log.warning("city name lookup failed for %s: %s", a[:8], e)
                    await asyncio.sleep(1.2)                      # OpenStreetMap asks for ≤ 1 request/s
        except Exception as e:
            log.warning("city names loop: %s", e)
        await asyncio.sleep(120)


async def automation_loop():
    await asyncio.sleep(90)
    while True:
        try:
            now = datetime.now(UTC)
            STATE["auto_last_tick"] = iso(now)
            t0 = time.monotonic()
            todo = await asyncio.get_event_loop().run_in_executor(None, automation_tick, now)
            STATE["auto_tick_ms"] = int((time.monotonic() - t0) * 1000)
            for aid, rid, name, text, ref in todo:
                r = STATE["riders"].get(rid, {})
                BOT_SENT.append((time.time(), _norm(text))); del BOT_SENT[:-300]
                m = await intercom.ic.send(rid, r.get("name") or name, r.get("phone") or "", text, ref, auto=True)
                store.auto_update(aid, "sent" if m["status"] == "sent" else "failed", m.get("error", "") or m.get("note", ""))
            if ic_master()["bot"]:
                await flows.tick(now)
            STATE["auto_last_error"] = ""
        except Exception as e:
            log.exception("automation failed: %s", e)
            STATE["auto_last_error"] = f"{type(e).__name__}: {e}"[:300]
        await asyncio.sleep(60)


@app.get("/api/fleets", dependencies=[Depends(require_login)])
@fast_json
@report_cache(60, 300)
def api_fleets(period: str = "week", city: str = ""):
    """The Fleets page: every MotionTools organization on the same metrics, 14-day trend, phases vs network, riders."""
    _check_period(period)
    now = datetime.now(UTC)
    data = cached(("fleets", period, city), 60, now, lambda: store.fleet_report(period, now, rules, city=city))
    data = json.loads(json.dumps(data))
    live_by = live_by_rider(city) if period == "today" else {}
    for f in data["fleets"]:
        for r in f["riders"]:
            r["status"], r["tone"] = rider_status_now(r, live_by.get(r["rider_id"], 0), now, period == "today")
            r["phone"] = STATE["riders"].get(r["rider_id"], {}).get("phone") or projector.phones.get(r["rider_id"], "")
            r["working_less"] = bool(r.get("usual") and r["delivered"] < 0.6 * r["usual"] * max(1, r["days"]) and period != "today")
    data["fleet_fill"] = FLEET_FILL
    data["target_within_pct"] = rules.target_within_pct
    return data


@app.get("/api/shifts", dependencies=[Depends(require_login)])
@fast_json
@report_cache(30, 60)
def api_shifts_get(day: str = ""):
    st = store.shifts_status()
    d = day or day_key(datetime.now(UTC))
    rows = store.shifts_between(d, d)
    return {**st, "day": d, "today_rows": sorted(rows, key=lambda r: (r.get("city") or "", r.get("start") or "", r.get("rider") or ""))[:400]}


@app.post("/api/shifts", dependencies=[Depends(require_login)])
async def api_shifts_import(request: Request):
    """Upload the shift sheet as CSV text (the dashboard reads the file in the browser and sends its text)."""
    raw = await request.body()
    text = raw.decode("utf-8-sig", errors="replace")
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            text = (json.loads(text) or {}).get("csv", "")
        except ValueError:
            pass
    if not text.strip():
        raise HTTPException(400, "empty upload")
    from starlette.concurrency import run_in_threadpool
    names = rider_names()
    res = await run_in_threadpool(store.shifts_import, text, datetime.now(UTC), names)
    if res.get("ok"):
        await run_in_threadpool(store.shifts_relink, names)
        PAGE_CACHE.clear()
    return res


@app.delete("/api/shifts", dependencies=[Depends(require_login)])
def api_shifts_clear():
    n = store.shifts_clear()
    PAGE_CACHE.clear()
    store.log("info", f"shift sheet cleared ({n} rows)")
    return {"ok": True, "deleted": n}


@app.post("/api/probe", dependencies=[Depends(require_login)])
async def api_probe():
    """Button in Settings: re-check which MotionTools endpoints this token may read, right now."""
    now = datetime.now(UTC)
    await probe_endpoints(now)
    if STATE["sync"]["mode"] == "webhook":
        STATE["sync"]["api_retry_at"] = iso(now)         # let the next sync run try the list endpoints immediately
        WAKE.set()
    return {"ok": True, "endpoints": mt.stats["endpoints"], "summary": mt.endpoint_summary()}


@app.get("/api/insights", dependencies=[Depends(require_login)])
@fast_json
@report_cache(60, 300)
def api_insights(period: str = "today", city: str = ""):
    _check_period(period)
    try:
        return cached_insights(period, datetime.now(UTC), city)
    except Exception as e:
        log.exception("insights failed")
        store.log("error", f"insights failed: {e}"[:300])
        raise HTTPException(500, f"insights failed: {e}")


@app.get("/api/staffing", dependencies=[Depends(require_login)])
@fast_json
@report_cache(300, 600)
def api_staffing(day: str = "", city: str = ""):
    """Riders per hour for one day (default tomorrow), weekday-aware, plus a summary for the next 7 days."""
    return store.staffing_plan(datetime.now(UTC), rules, day=day, city=city)


@app.get("/export-plan.csv", dependencies=[Depends(require_login)])
def export_plan(city: str = ""):
    body = store.staffing_csv(datetime.now(UTC), rules, city=city)
    return PlainTextResponse(body, media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="quickzi-{CITY.lower()}-rider-plan.csv"'})


def _check_period(period):
    if period not in ("today", "yesterday", "week", "lastweek", "month") and not (len(period) == 10 and period[4] == "-"):
        raise HTTPException(400, "period must be today, yesterday, week, lastweek, month or YYYY-MM-DD")


def _rider_ids_for(q: str) -> set:
    """Riders whose @login contains q (3+ letters, with or without @) or whose phone ends with q (4+ digits)."""
    ql = (q or "").strip().lower()
    qh, out = ql.lstrip("@"), set()
    if len(qh) >= 3:
        out |= {rid for rid in set(INTERCOM_USER) | set(MT_USER) if qh in login_of(rid).lower()}
    if ql.isdigit() and len(ql) >= 4:
        for rid, r in list(STATE["riders"].items()):
            if "".join(ch for ch in (r.get("phone") or "") if ch.isdigit()).endswith(ql):
                out.add(rid)
    return out


@app.get("/api/orders", dependencies=[Depends(require_login)])
@fast_json
@report_cache(15, 120)
def api_orders(period: str = "today", q: str = "", city: str = ""):
    _check_period(period)
    now = datetime.now(UTC)
    cap = 2500 if period not in ("today",) or not city else 5000     # a browser table of 20 000 rows helps nobody
    rows = store.orders_in(period, now, q, city=city, limit=cap, q_ids=_rider_ids_for(q))
    idx = alerts_index()
    total = len(rows) if q else store.count_in(period, now, city=city)
    return {"orders": [order_view(o, now, idx) for o in rows[:cap]], "total": total, "shown": min(total, cap)}


@app.get("/api/orders/{oid}", dependencies=[Depends(require_login)])
@fast_json
def api_order(oid: str):
    o = store.order(oid)
    if not o:
        raise HTTPException(404)
    now = datetime.now(UTC)
    pts = store.positions_for_order(o)
    step = max(1, len(pts) // 9)
    way = [f"{p['lat']:.5f},{p['lng']:.5f}" for p in pts[::step]][:10]
    view = order_view(o, now)
    view.update({"alerts_log": store.alerts_for_order(oid), "positions": len(pts), "trail_km": store.trail_km(o),
                 "route_url": "https://www.google.com/maps/dir/" + "/".join(way) if len(way) >= 2 else "",
                 "times": {k: iso(o.get(k + "_at")) for k in ("dispatched", "accepted", "started", "at_restaurant", "picked_up", "at_customer", "delivered", "cancelled")}})
    return view


REASONS = ["Restaurant late", "No rider available", "Rider slow / detour", "Double order", "Wrong address / customer unreachable",
           "Pre-order released late", "App / GPS problem", "Traffic / weather", "Other"]


@app.post("/api/orders/{oid}/reason", dependencies=[Depends(require_login)])
async def api_order_reason(oid: str, request: Request):
    body = await request.json()
    reason, note = str(body.get("reason") or "").strip()[:60], str(body.get("note") or "").strip()[:300]
    ok = store.set_reason(oid, reason, note, datetime.now(UTC))
    INSIGHTS_CACHE.clear()
    o = STATE["orders"].get(oid)
    if o is not None:
        o["reason"], o["note"] = reason, note
    return {"ok": ok}


@app.get("/api/orders/{oid}/events", dependencies=[Depends(require_login)])
@fast_json
def api_order_events(oid: str):
    """Every raw MotionTools event that touched this order (booking events + its tour's events) — the ground truth."""
    tours = {tid for tid, ids in projector.tours.items() if oid in ids}
    out = []
    for line in recent_event_lines(60000):
        if oid not in line and not any(t in line for t in tours):
            continue
        try:
            p = json.loads(line)
        except Exception:
            continue
        d = p.get("data") or {}
        ids = d.get("dispatched_booking_ids") or []
        hit = d.get("booking_id") == oid or (isinstance(ids, list) and oid in ids) or (d.get("tour_id") in tours)
        if not hit:
            continue
        if d.get("tour_id") and p.get("resource_type") == "tour":
            tours.add(d["tour_id"])
        users = d.get("affected_user_ids") or []
        out.append({"at": p.get("timestamp"), "name": f"{p.get('resource_type')}.{p.get('event')}",
                    "detail": " ".join(x for x in [
                        f"{d['from']} → {d['to']}" if d.get("to") else "",
                        f"({d['event']})" if d.get("event") else "",
                        f"status={d['status']}" if d.get("status") and not d.get("to") else "",
                        f"stop={d['stop_type']}" if d.get("stop_type") else "",
                        f"driver={d.get('driver_name') or d.get('driver_id')}" if d.get("driver_id") or d.get("driver_name") else "",
                        f"users={','.join(users) if isinstance(users, list) else users}" if users else "",
                        f"tour={str(d['tour_id'])[:8]}" if d.get("tour_id") else ""] if x)})
    return {"events": out[-80:]}


@app.get("/api/riders/{rid}", dependencies=[Depends(require_login)])
@fast_json
@report_cache(30, 300)
def api_rider(rid: str, period: str = "today", city: str = ""):
    _check_period(period)
    now = datetime.now(UTC)
    ins = cached_insights(period, now, city)
    stats = next((r for r in ins["riders"] if r["rider_id"] == rid), None)
    idx = alerts_index()
    orders = [order_view(o, now, idx) for o in store.orders_in(period, now, city=city, rider_id=rid)]
    r = STATE["riders"].get(rid, {})
    return {"rider": stats or {"rider_id": rid, "rider": r.get("name", "")}, "phone": r.get("phone", ""),
            "online": r.get("online"), "orders": orders, "period_phases": ins["phases"]}


@app.get("/api/daily", dependencies=[Depends(require_login)])
@fast_json
@report_cache(60, 600)
def api_daily(day: str = "", city: str = ""):
    now = datetime.now(UTC)
    day = day or day_key(now - timedelta(days=1))
    data = store.daily(day, city=city)
    frozen = data is not None
    if data is None:
        data = store.insights(day, now, rules, sessions_ok=STATE['sync']['mode'] == 'api', city=city)
        data["day"] = day
    data["frozen"] = frozen
    data["trend"] = store.daily_trend(14, city=city)
    try:
        data["staffing"] = store.staffing_plan(now, rules, city=city)
    except Exception as e:
        log.exception("staffing plan failed")
        data["staffing"] = None
    data["brief"] = daily_brief(data, data.get("staffing"))
    return data


def daily_brief(d: dict, staffing: dict = None) -> str:
    """Short text for the team chat."""
    lines = [f"Quickzi {d.get('city') or 'all cities'} — {d.get('day', '')}",
             f"Orders: {d['delivered']} delivered, {d['cancelled']} cancelled",
             f"Within {rules.ptod_target_min} min: {d['within_pct'] if d['within_pct'] is not None else '–'}% (target {rules.target_within_pct}%) · avg PTOD {d['avg_ptod'] or '–'} min · late: {d['late']}"]
    if d.get("on_time_pct") is not None:
        lines.append(f"On time for the customer (planned time +{d.get('plan_grace', rules.plan_grace_min)} min): {d['on_time_pct']}% of {d.get('plan_known', 0)} orders · {d.get('late_vs_plan', 0)} late vs plan")
    ph = d["phases"]
    if ph.get("to_accept") is not None:
        lines.append(f"Avg minutes: accept {ph['to_accept']} · to restaurant {ph['to_restaurant']} · at restaurant {ph['at_restaurant']} · to customer {ph['to_customer']} · handover {ph['handover']}")
    if d.get("late_reasons"):
        lines.append("Late orders — reasons: " + " · ".join(f"{r} {n}" for r, n in d["late_reasons"].items())
                     + (f" · {d['late_without_reason']} without reason" if d.get("late_without_reason") else ""))
    if d["riders"]:
        best = d["riders"][0]
        lines.append(f"Best rider: {best['rider']} ({best['within_pct']}% within target, {best['delivered']} orders)")
    for f in d["focus"][:3]:
        lines.append(f"• {f['title']}")
    if staffing and staffing.get("hours"):
        peak = [h for h in staffing["hours"] if h["hour"] in staffing["peak_hours"]]
        lines.append(f"Riders for {staffing['weekday']} {staffing['day']} (from {staffing['basis']}): "
                     + " · ".join(f"{h['hour']:02d}–{(h['hour'] + 1) % 24:02d}h {h['plan']}" for h in peak)
                     + f" — up to {staffing['riders_peak']} riders at the peak, full week in Insights")
    return "\n".join(lines)


@app.get("/api/settings", dependencies=[Depends(require_login)])
@fast_json
def api_settings_get():
    return {"rules": rules.as_dict(), "reasons": REASONS, "labels": {
        "ptod_target_min": "PTOD target (minutes from dispatch to delivered)", "ptod_warn_min": "PTOD warning at (minutes)",
        "target_within_pct": "Goal: % of orders within target", "accept_limit_min": "Alert if nobody accepted after (min)",
        "start_limit_min": "Alert if accepted but not started after (min)", "stationary_min": "Alert if not moving for (min)",
        "wrong_way_m": "Alert if further from next stop by (metres)", "late_grace_min": "Alert if behind ETA by (min)",
        "wait_restaurant_min": "Alert if waiting at restaurant (min)", "wait_customer_min": "Alert if waiting at customer (min)",
        "release_lead_min": "Pre-orders are released to riders this many min before the planned delivery (MotionTools auto-scheduling)",
        "plan_grace_min": "On time for the customer = delivered no later than the planned time + (min)",
        "riders_capacity_per_hour": "Staffing plan: orders one rider really delivers per hour (e.g. 1.5)",
        "day_start_hour": "Operating day starts at this hour (Berlin): 0 = midnight, 4 = orders after midnight count for the evening before"}}


@app.post("/api/settings", dependencies=[Depends(require_login)])
async def api_settings_set(request: Request):
    values = await request.json()
    rules.apply(values)
    projector.lead_min = rules.release_lead_min
    store.plan_grace = rules.plan_grace_min
    store.wait_restaurant_min = rules.wait_restaurant_min
    if store_mod.set_day_start(rules.day_start_hour) != rules.day_start_hour:
        rules.day_start_hour = store_mod.DAY_STARTS_AT
    STATE["sync"]["last_snapshot"] = None                 # the day boundary may have moved — re-freeze yesterday
    store.set_settings({k: v for k, v in values.items() if k in Rules.EDITABLE})
    store.log("info", "thresholds changed: " + ", ".join(f"{k}={v}" for k, v in values.items() if k in Rules.EDITABLE))
    return {"ok": True, "rules": rules.as_dict()}


@app.post("/api/admin/delete-day", dependencies=[Depends(require_login)])
async def api_delete_day(request: Request):
    """Settings → System: wipe one day that was recorded wrongly. {"day": "YYYY-MM-DD", "dry_run": true} only counts."""
    body = await request.json()
    day = str(body.get("day") or "").strip()
    if not (len(day) == 10 and day[4] == "-" and day[7] == "-"):
        raise HTTPException(400, "day must be YYYY-MM-DD")
    now = datetime.now(UTC)
    from starlette.concurrency import run_in_threadpool
    res = await run_in_threadpool(store.delete_day, day, now, bool(body.get("dry_run")), str(body.get("city") or ""))   # was 5 s on the loop
    if res["deleted"]:
        INSIGHTS_CACHE.clear(); PULSE_CACHE.clear()
        for key in [k for k in list(STATE["open_alerts"]) if k[0] not in STATE["orders"]]:   # alerts of deleted orders
            STATE["open_alerts"].pop(key, None); STATE["sev"].pop(key, None); STATE["heads"].pop(key, None)
        if STATE["sync"]["last_snapshot"] == day:
            STATE["sync"]["last_snapshot"] = None
    return res


@app.get("/api/intercom/customer")
def api_intercom_customer(request: Request, ref: str = "", key: str = ""):
    """Read-only lookup for the Intercom rider bot (Data connector / Workflow, or an external worker):
    GET /api/intercom/customer?ref=WPC4W7  with header X-Api-Key: <WEBHOOK_PATH_SECRET>  (or ?key=…).
    Answers with the customer's phone and address of that order; fetches the booking detail from MotionTools once
    if the number is not known yet (uses the hourly quota of the restricted token — only when a rider asks)."""
    given = request.headers.get("X-Api-Key") or request.headers.get("Authorization", "").replace("Bearer ", "").strip() or key
    if not secrets.compare_digest(given, PATH_SECRET):
        raise HTTPException(404)
    ref = (ref or "").strip().upper()
    o = next((x for x in list(STATE["orders"].values()) if (x.get("ref") or "").upper() == ref), None) or (store.order_by_ref(ref) if ref else None)
    if o is None:
        return {"found": False, "ref": ref, "phone": "", "address": "", "message": f"order {ref} not found"}
    return {"found": True, "ref": o["ref"], "phone": o.get("customer_phone") or "", "address": o.get("customer_addr") or "",
            "zip": o.get("customer_zip") or "", "restaurant": o.get("restaurant") or "", "restaurant_phone": o.get("restaurant_phone") or "",
            "rider": o.get("rider") or "", "status": PHASE_LABEL.get(o["phase"], o["phase"]), "order_id": o["id"],
            "message": f"📦 {o['ref']} — customer: {o.get('customer_phone') or 'number not available'} · {o.get('customer_addr') or ''} {o.get('customer_zip') or ''}".strip()}


@app.post("/api/intercom/customer", dependencies=[])
async def api_intercom_customer_fetch(request: Request, ref: str = "", key: str = ""):
    """Same as GET, but fetches the booking detail from MotionTools first when the number is missing."""
    given = request.headers.get("X-Api-Key") or request.headers.get("Authorization", "").replace("Bearer ", "").strip() or key
    if not secrets.compare_digest(given, PATH_SECRET):
        raise HTTPException(404)
    ref = (ref or "").strip().upper()
    o = next((x for x in list(STATE["orders"].values()) if (x.get("ref") or "").upper() == ref), None) or (store.order_by_ref(ref) if ref else None)
    if o is not None and not o.get("customer_phone") and mt.enabled:
        await enrich_order(o["id"])
        store.log("info", f"customer number of {ref} looked up for the Intercom bot")
    return api_intercom_customer(request, ref, key)


@app.get("/api/system", dependencies=[Depends(require_login)])
@fast_json
@report_cache(30, 30)
def api_system():
    s = STATE["sync"]
    return {"version": VERSION, "started": iso(STARTED), "uptime_min": int((datetime.now(UTC) - STARTED).total_seconds() // 60), "sync": s,
            "mode": s["mode"], "event_counts": projector.counts, "endpoint_summary": mt.endpoint_summary(), "disk": disk_report(),
            "api": mt.stats, "areas": AREAS, "sync_seconds": SYNC_SECONDS, "log": store.syslog(40),
            "db_orders": store._rows("SELECT COUNT(*) AS n FROM orders WHERE day >= ?", (day_key(datetime.now(UTC) - timedelta(days=30)),))[0]["n"],
            "cities": store.areas_seen(), "samples": STATE["raw_samples"],
            "webhook": {**WEBHOOK_STATS, "queue": EVENT_QUEUE.qsize(), "path_secret_set": PATH_SECRET != "change-me"}}


@app.post("/api/alerts/{aid}/dismiss", dependencies=[Depends(require_login)])
def api_dismiss(aid: int):
    STATE["hidden"][aid] = True
    return {"ok": store.dismiss_alert(aid, datetime.now(UTC))}


@app.post("/api/alerts/{aid}/snooze", dependencies=[Depends(require_login)])
def api_snooze(aid: int, minutes: int = 10):
    until = datetime.now(UTC) + timedelta(minutes=max(1, min(minutes, 120)))
    STATE["hidden"][aid] = until
    return {"ok": store.snooze_alert(aid, until)}


@app.get("/export.csv", dependencies=[Depends(require_login)])
def export_csv(period: str = "today", city: str = ""):
    _check_period(period)
    body = store.export_csv(period, datetime.now(UTC), rules, city=city)
    return PlainTextResponse(body, media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="quickzi-{(city or "all").lower()}-{period}.csv"'})


async def _render_pdf_elsewhere(data: dict) -> bytes:
    """Draw the PDF in its own short-lived Python process (only pdf_report is loaded there): the CPU work of a
    300-page PDF never competes with the live board. Falls back to a thread if a process can't be started."""
    import pickle
    from starlette.concurrency import run_in_threadpool
    from pdf_report import render
    try:
        proc = await asyncio.create_subprocess_exec(
            _sys.executable, "-c", "import sys, pickle; from pdf_report import render; "
                                  "sys.stdout.buffer.write(render(pickle.loads(sys.stdin.buffer.read())))",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=os.path.dirname(os.path.abspath(__file__)))
        out, err = await asyncio.wait_for(proc.communicate(pickle.dumps(data)), timeout=600)
        if proc.returncode == 0 and out[:4] == b"%PDF":
            return out
        raise RuntimeError((err or b"").decode(errors="replace")[-300:] or f"exit {proc.returncode}")
    except Exception as e:
        log.warning("PDF in a separate process failed (%s) — drawing it in a thread", e)
        return await run_in_threadpool(render, data)


@app.get("/export/waits.pdf", dependencies=[Depends(require_login)])
async def export_waits_pdf(period: str = "today", city: str = "", minutes: int = 10, restaurant: str = None,
                           frm: str = Query("", alias="from"), to: str = ""):
    """PDF of EVERY order whose rider waited `minutes`+ at the restaurant (first arrival -> pickup) — all
    restaurants, or one (restaurant=…&city=…); a named period or a custom from–to. The rows are gathered in a
    worker thread; the PDF is drawn in a separate process, so even a week with 10 000+ orders never slows the
    live board or the webhooks."""
    _v2_check(period, frm, to)
    from starlette.concurrency import run_in_threadpool
    m = max(1, min(120, int(minutes or 10)))
    data = await run_in_threadpool(lambda: _waits_data(period, city, m, frm, to, restaurant=restaurant))
    if restaurant is not None:
        data["where"] = f"{restaurant or '?'}{(' · ' + city) if city else ''}"
        data["title"] = f"Quickzi – long restaurant waits – {restaurant or '?'}{(' · ' + city) if city else ''} – {data['plabel']}"
    body = await _render_pdf_elsewhere(data)
    slug = _file_slug
    span = f"{min(frm, to)}_{max(frm, to)}" if frm and to else period
    name = f'quickzi-long-waits-{slug(restaurant) + "-" if restaurant else ""}{slug(city)}-{span}.pdf'
    return _Response(content=body, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/export-events.jsonl", dependencies=[Depends(require_login)])
def export_events(n: int = 300):
    """The last raw webhook events, for checking field names and event flows."""
    lines = recent_event_lines(max(1, min(n, 2000)))
    return PlainTextResponse("\n".join(lines), media_type="application/json",
                             headers={"Content-Disposition": 'attachment; filename="motiontools-events.jsonl"'})


from intercom_msg import make_router as _intercom_router, _html as _ic_html  # noqa: E402
def _rider_for_intercom(rid: str) -> dict:
    r = dict(STATE["riders"].get(rid) or {})
    r["intercom"] = store.get_settings().get(f"intercom:{rid}", "")     # email / contact id typed in Settings
    return r


intercom = _intercom_router(require_login, DATA_DIR, PATH_SECRET, _rider_for_intercom)
app.include_router(intercom)
INTERCOM_USER: dict = {k[14:]: v for k, v in store.get_settings().items() if k.startswith("intercom_user:")}


def _remember_intercom(rid: str, c: dict):
    """The rider's Intercom username — what Intercom shows as the name: the part of the email before @."""
    email = (c.get("email") or "").strip()
    user = email.split("@")[0] if email else (c.get("name") or "")
    if user and INTERCOM_USER.get(rid) != user:
        INTERCOM_USER[rid] = user
        store.set_settings({f"intercom_user:{rid}": user})


intercom.ic.on_match = _remember_intercom
def _rider_by_contact(cid: str, email: str, phone: str, name: str) -> str:
    user = email.split("@")[0].lower() if email else ""
    for rid, t in list(intercom.ic.threads.items()):
        if cid and t.get("contact_id") == cid and not str(rid).startswith("contact:"):
            return rid
    if user:
        for rid, u in list(INTERCOM_USER.items()):
            if (u or "").lower() == user:
                return rid
    digits = "".join(ch for ch in phone if ch.isdigit())[-9:]
    if len(digits) >= 8:
        for rid, r in list(STATE["riders"].items()):
            if "".join(ch for ch in str(r.get("phone") or "") if ch.isdigit()).endswith(digits):
                return rid
    return ""


intercom.ic.rider_by_contact = _rider_by_contact
intercom.ic.rider_known = lambda rid: rid in STATE["riders"] or bool(store.get_settings().get(f"intercom_user:{rid}"))
intercom.ic.on_incoming = lambda rid, text, conv, in_auto=False, has_photo=False, tags=None: asyncio.create_task(handle_rider_reply(rid, text, conv, in_auto, has_photo, tags))
UNKNOWN_ASKED: dict = {}


async def _unknown_rider(cid: str, name: str, text: str, conv: str):
    """We can't tell which rider this is (no profile link, never matched). Ask once for the order number — the
    number identifies him (the order's rider) and from then on he is known for good."""
    store.auto_log(datetime.now(UTC), "reply:unknown_rider", f"contact:{cid}", name, "", "", f"{text[:160]} — rider not identified yet", "received", "")
    if not ic_master()["bot"]:
        return                                              # bot off: the conversation stays with the team as it arrived
    if not conv or time.time() - UNKNOWN_ASKED.get(cid, 0) < 2 * 3600:
        if conv and intercom.ic.enabled:
            await intercom.ic.escalate(conv, f"⚠ {name}: rider not identified (no MotionTools profile link) and no order number — please answer.\nRider: {text[:300]}")
        return
    UNKNOWN_ASKED[cid] = time.time()
    settings = store.get_settings()
    msg = render_query(_query_text("q:ask_order", settings))     # "Hi! How can I help you? … order number …"
    if brain.enabled() and settings.get("bot_translate", "1") == "1":
        try:
            lang = (await brain.understand([text]) or {}).get("reply_language") or ""
            if lang:
                msg = await brain.translate(msg, lang)
        except Exception:
            pass
    BOT_SENT.append((time.time(), _norm(msg)))
    if intercom.ic.enabled:
        try:
            await intercom.ic.call("POST", f"/conversations/{conv}/reply", {"message_type": "comment", "type": "admin", "admin_id": intercom.ic.admin, "body": f"<p>{msg}</p>"})
        except Exception as e:
            log.warning("unknown rider reply failed: %s", e)


def _rider_from_text(text: str) -> str:
    o = _order_by_ref(text)
    return (o or {}).get("rider_id") or ""


intercom.ic.on_unknown = lambda cid, name, text, conv="": asyncio.create_task(_unknown_rider(cid, name, text, conv))
intercom.ic.rider_from_text = _rider_from_text
intercom.ic.auto_team_name = store.get_settings().get("intercom_auto_team", "")
intercom.ic.auto_close = store.get_settings().get("intercom_auto_close") == "1"


def _ic_notes_on() -> bool:
    """Settings → Bot brain → "internal notes in Intercom". OFF by default: the team reads the chat itself;
    hand-overs still assign and re-open the conversation, just without the yellow note."""
    return store.get_settings().get("bot_notes", "0") == "1"


intercom.ic.notes_on = _ic_notes_on


@app.post("/api/intercom/match-riders", dependencies=[Depends(require_login)])
async def api_intercom_match_riders():
    """Settings: match every known rider with Intercom once (profile link → phone → name) and keep the usernames."""
    riders = [{"rider_id": rid, "name": r.get("name") or "", "phone": r.get("phone") or ""} for rid, r in list(STATE["riders"].items())]
    for r in store.riders():
        if r["id"] not in STATE["riders"]:
            riders.append({"rider_id": r["id"], "name": r.get("name") or "", "phone": r.get("phone") or ""})
    out = {"matched": 0, "missing": [], "errors": 0, "total": len(riders)}
    for x in riders:
        try:
            c = await intercom.ic.find_contact(x["rider_id"], x["name"], x["phone"])
        except Exception:
            out["errors"] += 1
            continue
        if c:
            out["matched"] += 1
            _remember_intercom(x["rider_id"], c)
            t = intercom.ic.thread(x["rider_id"], x["name"], x["phone"])
            if t.get("contact_id") != c.get("id"):
                t["contact_id"], t["conversation_id"] = c.get("id"), ""
            link = str((c.get("custom_attributes") or {}).get((intercom.ic._link_attr or "").split(".", 1)[-1], "") or "")
            t["contact_src"] = "link" if x["rider_id"] in link else "other"
            intercom.ic._save()
        else:
            out["missing"].append(x["name"] or x["rider_id"])
    store.log("info", f"Intercom matching: {out['matched']} of {out['total']} riders found, {len(out['missing'])} not found")
    return out


# ====================================================================== premium dashboard (/v2)
# Performance, Restaurants, Riders & fleets on one fast page (app.html). Every number is a SQL aggregate (analytics.py)
# served from the shared report cache; the live parts come from memory. No customer data is sent to this page.
import analytics  # noqa: E402
from datetime import date as _date  # noqa: E402


def _v2_check(period: str, frm: str, to: str):
    if frm or to:
        try:
            _date.fromisoformat(frm); _date.fromisoformat(to)
        except (TypeError, ValueError):
            raise HTTPException(400, "from and to must be YYYY-MM-DD")
    elif period != "7d":
        _check_period(period)


def _v2_live_if(kw: dict) -> bool:
    """Does the requested range include today (→ short cache)?"""
    today = day_key(datetime.now(UTC))
    if kw.get("frm") and kw.get("to"):
        return max(kw["frm"], kw["to"]) >= today
    p = kw.get("period") or "today"
    return p in ("today", "week", "month") or p == today


def _v2_rider_ttl(kw: dict):
    """Riders: a single day that is today refreshes every 30 s; a week/month that includes today every 2 min (its
    numbers barely move, the computation is the biggest of the page); past ranges are fixed."""
    if not _v2_live_if(kw):
        return False
    p = kw.get("period") or "today"
    return 30 if (p == "today" or (kw.get("frm") and kw.get("frm") == kw.get("to"))) else 120


def _file_slug(x: str) -> str:
    """München → muenchen, BURGER KING ® Rostock → burger-king-rostock (for download file names)."""
    x = (x or "").lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        x = x.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", x).strip("-")[:40] or "all"


def _v2_range(period: str, frm: str, to: str, now: datetime) -> tuple:
    """(label for the PDF, start, end) of a named period or a custom from–to (operating days)."""
    from store import period_range
    if frm and to:
        a, b = sorted((frm, to))
        b = min(b, day_key(now))
        return "Custom", period_range(a, now)[0], period_range(b, now)[1]
    s, e = period_range(period, now)
    return period, s, e


def _waits_data(period: str, city: str, minutes: int, frm: str = "", to: str = "", restaurant: str = None,
                now: datetime = None, with_orders: bool = False):
    """Every order whose rider waited `minutes`+ at the restaurant, grouped per restaurant (pdf_report.collect)."""
    from pdf_report import collect
    now = now or datetime.now(UTC)
    label, start, end = _v2_range(period, frm, to, now)
    m = max(1, min(120, int(minutes or 10)))
    stored, reached = store.orders_at_restaurant(period, now, city=city, min_wait=m, restaurant=restaurant, rng=(start, end))
    want = None if restaurant is None else (restaurant or "?")
    seen, orders = set(), []
    for o in stored + [x for x in live_orders(city) if x.get("at_restaurant_at")]:
        if o.get("id") in seen or (want is not None and (o.get("restaurant") or "?") != want):
            continue
        seen.add(o.get("id")); orders.append(o)
    for o in orders:
        o.setdefault("city", city_of(o))
    data = collect(orders, m, start, end, now, label, city, reached)
    return (data, orders) if with_orders else data


def _v2_live_block(city: str, now: datetime) -> dict:
    net = network_now(now)
    cs = [c for c in net["cities"] if not city or c["city"] == city]
    g = lambda k: sum(c.get(k) or 0 for c in cs)
    return {"live": g("live"), "waiting": g("waiting"), "on_hold": g("on_hold"), "riders_on_orders": g("riders_on_orders"),
            "red": g("red"), "amber": g("amber"), "cities": len(cs),
            "critical": sum(1 for c in cs if c["status"] == "critical"), "strained": sum(1 for c in cs if c["status"] == "strained"),
            "ok": sum(1 for c in cs if c["status"] == "ok"),
            "trouble": [{"city": c["city"], "status": c["status"], "issue": c["issue"], "live": c["live"], "waiting": c["waiting"]}
                        for c in cs if c["status"] != "ok"][:8]}


@report_cache(20, 600, live_if=_v2_live_if)
def _v2_performance_data(period: str = "today", city: str = "", frm: str = "", to: str = "") -> dict:
    return analytics.performance(store, rules, datetime.now(UTC), period, city, frm, to)


@app.get("/api/v2/meta", dependencies=[Depends(require_login)])
@fast_json
def api_v2_meta():
    """Sidebar and filters: cities, fleets, the three systems, version."""
    now = datetime.now(UTC)
    s, st = STATE["sync"], store.get_settings()
    last_ok = s.get("last_ok")
    mt_ok = bool(mt.enabled) and not s.get("webhook_silent") and bool(last_ok) and (now - datetime.fromisoformat(last_ok)).total_seconds() < max(300, SYNC_SECONDS * 6)
    sc = slack.cfg()
    return {"version": VERSION, "now": iso(now), "today": day_key(now),
            "cities": sorted({c["city"] for c in network_now(now)["cities"]}),
            "fleets": sorted({f for f in store.fleet_map.values() if f}),
            "target": rules.ptod_target_min, "target_within_pct": rules.target_within_pct,
            "systems": {"motiontools": {"ok": mt_ok, "text": ("silent %d min" % s.get("silent_min", 0)) if s.get("webhook_silent") else ("live" if mt_ok else "check")},
                        "intercom": {"ok": bool(intercom.ic.enabled) and ic_master(st)["bot"],
                                     "text": "on" if (intercom.ic.enabled and ic_master(st)["bot"]) else ("off" if intercom.ic.enabled else "not set")},
                        "slack": {"ok": bool(sc["on"]), "text": "on" if sc["on"] else "off"}}}


@app.get("/api/v2/performance", dependencies=[Depends(require_login)])
@fast_json
def api_v2_performance(period: str = "today", city: str = "", frm: str = Query("", alias="from"), to: str = ""):
    _v2_check(period, frm, to)
    now = datetime.now(UTC)
    out = dict(_v2_performance_data(period=period, city=city, frm=frm, to=to))
    if out["period"]["has_today"]:
        out["live"] = _v2_live_block(city, now)
    out["generated"] = iso(now)
    return out


@report_cache(30, 600, live_if=_v2_live_if)
def _v2_restaurants_data(period: str = "today", city: str = "", minutes: int = 10, frm: str = "", to: str = "") -> dict:
    """The ranking from the day cube (each finished day aggregated once; delivered orders from their stored wait,
    not-delivered ones measured from their history like the PDF) + today's not-delivered orders measured live."""
    from pdf_report import collect
    from store import period_range
    now = datetime.now(UTC)
    m = max(1, min(120, int(minutes or 10)))
    P = analytics.resolve(period, now, frm, to)
    reached, long, hrs = {}, {}, [0] * 24
    for d in analytics._days(P["a"], P["b"]):
        data = analytics.rest_day(store, d, P["today"], m, now)
        for rest, cty, n in data["reached"]:
            if not city or cty == city:
                reached[(rest, cty)] = reached.get((rest, cty), 0) + n
        for rest, cty, h, n, sm, mx in data["long"]:
            if city and cty != city:
                continue
            x = long.setdefault((rest, cty), [0, 0.0, 0.0])
            x[0] += n; x[1] += sm; x[2] = max(x[2], mx)
            if h is not None and 0 <= h < 24:
                hrs[h] += n
    if P["has_today"]:                       # today's orders that are not delivered (still waiting, cancelled after waiting)
        start, end = period_range(P["today"], now)
        stored, _ = store.orders_at_restaurant("today", now, city=city, min_wait=m, rng=(start, end), open_only=True)
        seen, others = set(), []
        for o in stored + [x for x in live_orders(city) if x.get("at_restaurant_at") and x["phase"] != "delivered"]:
            if o.get("id") not in seen:
                seen.add(o.get("id")); o.setdefault("city", city_of(o)); others.append(o)
        for g in collect(others, m, start, end, now, "today", city, None)["groups"]:
            x = long.setdefault((g["restaurant"], g["city"]), [0, 0.0, 0.0])
            for r in g["rows"]:
                w = int(str(r[7]).split()[0])
                x[0] += 1; x[1] += w; x[2] = max(x[2], w)
                try:
                    hrs[int(r[3][:2])] += 1
                except (ValueError, TypeError, IndexError):
                    pass
            k = (g["restaurant"], g["city"])
            reached[k] = max(reached.get(k, 0), g["of_all"] or 0)
    groups = sorted(({"restaurant": k[0], "city": k[1], "n": v[0], "of_all": reached.get(k, 0), "avg": round(v[1] / v[0]) if v[0] else None,
                      "max": round(v[2]), "share": min(100, round(100 * v[0] / reached[k])) if reached.get(k) else None}
                     for k, v in long.items() if v[0]), key=lambda g: (-g["n"], -(g["max"] or 0), g["restaurant"]))
    n = sum(g["n"] for g in groups)
    tot_reached = sum(reached.values())
    longest = max(groups, key=lambda g: g["max"] or 0) if groups else None
    cities = {}
    for (rest, cty), v in reached.items():
        c = cities.setdefault(cty or "?", {"city": cty or "?", "n": 0, "reached": 0}); c["reached"] += v
    for g in groups:
        cities.setdefault(g["city"] or "?", {"city": g["city"] or "?", "n": 0, "reached": 0})["n"] += g["n"]
    for c in cities.values():
        c["share"] = min(100, round(100 * c["n"] / c["reached"])) if c["reached"] else None
    return {"reached": tot_reached, "n": n, "avg": round(sum(v[1] for v in long.values()) / n) if n else None,
            "max": longest["max"] if longest else None, "share": round(100 * n / tot_reached) if tot_reached else None,
            "max_where": f"{longest['restaurant']} · {longest['city']}" if longest else "", "restaurants": len(groups),
            "groups": groups[:400], "min_wait": m, "where": city or "All cities",
            "by_hour": [{"hour": h, "n": hrs[h]} for h in range(10, 24)],
            "by_city": sorted((c for c in cities.values() if c["n"]), key=lambda c: -c["n"])[:30]}


@app.get("/api/v2/restaurants", dependencies=[Depends(require_login)])
@fast_json
def api_v2_restaurants(period: str = "today", city: str = "", minutes: int = 10, frm: str = Query("", alias="from"), to: str = ""):
    _v2_check(period, frm, to)
    m = max(1, min(120, int(minutes or 10)))
    out = dict(_v2_restaurants_data(period=period, city=city, minutes=m, frm=frm, to=to))
    out["period"] = analytics.resolve(period, datetime.now(UTC), frm, to)
    return out


@app.get("/api/v2/restaurant", dependencies=[Depends(require_login)])
@fast_json
@report_cache(30, 600, live_if=_v2_live_if)
def api_v2_restaurant(name: str = "", city: str = "", period: str = "today", minutes: int = 10,
                      frm: str = Query("", alias="from"), to: str = ""):
    """One restaurant: its long-wait orders (every one), wait by hour, long waits per week. name=* = all restaurants."""
    _v2_check(period, frm, to)
    now = datetime.now(UTC)
    m = max(1, min(120, int(minutes or 10)))
    if name == "*":
        return _v2_all_restaurants(period, city, m, frm, to, now)
    data, orders = _waits_data(period, city, m, frm, to, restaurant=name, now=now, with_orders=True)
    g = next((x for x in data["groups"] if x["restaurant"] == (name or "?") and (not city or x["city"] == city)), None)
    by_ref = {(o.get("ref") or ""): o for o in orders}
    rows = []
    for r in (g["rows"] if g else []):
        o = by_ref.get(r[1]) or {}
        try:
            w = int(str(r[7]).split()[0])
        except (ValueError, IndexError):
            w = None
        rows.append({"date": r[0], "ref": r[1], "rider": r[2], "dispatched": r[3], "accepted": r[4], "arrived": r[5], "picked": r[6],
                     "wait": w, "delivered": r[8], "ptod": r[9], "note": r[10], "id": o.get("id") or "", "mt_url": mt_link(o) if o else "",
                     "rider_id": o.get("rider_id") or ""})
    P = analytics.resolve(period, now, frm, to)
    det = analytics.restaurant_detail(store, now, P, name, city, m)
    slow = max(det["by_hour"], key=lambda b: b["avg"]) if det["by_hour"] else None
    return {"name": name, "city": city, "n": g["n"] if g else 0, "of_all": g["of_all"] if g else 0,
            "share": round(100 * g["n"] / g["of_all"]) if g and g["of_all"] else None,
            "avg": g["avg"] if g else None, "max": g["max"] if g else None, "rows": rows, "min_wait": m,
            "by_hour": det["by_hour"], "weeks": det["weeks"], "slowest_hour": slow["hour"] if slow else None, "period": P}


ALL_ROWS_MAX = 300


@report_cache(600, 600)
def _v2_waits_per_week(end: str = "", city: str = "", minutes: int = 10) -> list:
    """All restaurants: long waits and delivered orders per week, the 8 weeks up to `end`."""
    e = _date.fromisoformat(end)
    start = e - timedelta(days=e.weekday() + 7 * 7)
    w, a = "day BETWEEN ? AND ? AND phase='delivered'", [start.isoformat(), end]
    if city:
        w += " AND city=?"; a.append(city)
    per = {r["wk"]: (r["long"] or 0, r["n"] or 0) for r in store._rows(
        "SELECT CAST((julianday(day) - julianday(?)) / 7 AS INTEGER) AS wk, SUM(kitchen_wait >= ?) AS long, COUNT(*) AS n "
        f"FROM orders WHERE {w} GROUP BY wk", [start.isoformat(), minutes] + a)}
    return [{"label": (start + timedelta(days=7 * i)).strftime("%d %b").lstrip("0"), "long": per.get(i, (0, 0))[0],
             "orders": per.get(i, (0, 0))[1]} for i in range(8)]


def _v2_all_restaurants(period: str, city: str, m: int, frm: str, to: str, now: datetime) -> dict:
    """All restaurants together: the totals of the ranking, wait by hour (day cube), long waits per week, and the
    latest long-wait orders (newest first, read straight from the stored columns — no order is loaded). The PDF
    and the CSV export carry every one."""
    P = analytics.resolve(period, now, frm, to)
    summ = _v2_restaurants_data(period=period, city=city, minutes=m, frm=frm, to=to)
    hs = {}
    for d in analytics._days(P["a"], P["b"]):
        for row in analytics.perf_day(store, rules, d, P["today"])["rows"]:
            if (city and row[0] != city) or row[1] is None:
                continue
            x = hs.setdefault(row[1], [0.0, 0])
            x[0] += row[2 + analytics.I["wt_s"]]; x[1] += row[2 + analytics.I["wt_n"]]
    by_hour = [{"hour": h, "avg": round(v[0] / v[1], 1), "n": v[1]} for h, v in sorted(hs.items()) if v[1]]
    slow = max((b for b in by_hour if b["n"] >= 5), key=lambda b: b["avg"], default=None)
    rows = []
    # still waiting right now (today)
    if P["has_today"]:
        for o in live_orders(city):
            if o["phase"] == "at_restaurant" and o.get("at_restaurant_at") and not o.get("picked_up_at"):
                w = mins(o["at_restaurant_at"], now)
                if w >= m:
                    rows.append({"date": o["at_restaurant_at"].astimezone(BERLIN).strftime("%a %d.%m."), "ref": o.get("ref") or "",
                                 "restaurant": o.get("restaurant") or "?", "city": city_of(o), "rider": o.get("rider") or "–", "rider_id": o.get("rider_id") or "",
                                 "dispatched": hm(o.get("dispatched_at")), "accepted": hm(o.get("accepted_at")), "arrived": hm(o["at_restaurant_at"]),
                                 "picked": "–", "wait": int(round(w)), "delivered": "–", "ptod": "–", "note": "still waiting",
                                 "id": o["id"], "mt_url": mt_link(o)})
        rows.sort(key=lambda r: -r["wait"])
    w, a = "day BETWEEN ? AND ? AND phase='delivered' AND kitchen_wait >= ?", [P["a"], P["b"], m]
    if city:
        w += " AND city=?"; a.append(city)
    for r in store._rows("SELECT id, ref, rider, rider_id, restaurant, city, dispatched_at, accepted_at, picked_up_at, delivered_at, ptod_min, kitchen_wait, "
                         "(SELECT COUNT(*) FROM handbacks h WHERE h.order_id = orders.id) AS hb "
                         f"FROM orders WHERE {w} ORDER BY picked_up_at DESC LIMIT ?", a + [ALL_ROWS_MAX]):
        pick, kw = ts(r["picked_up_at"]), r["kitchen_wait"] or 0
        arrived = pick - timedelta(minutes=kw) if pick else None          # the FIRST rider's arrival (kitchen_wait starts there)
        rows.append({"date": (arrived or pick or now).astimezone(BERLIN).strftime("%a %d.%m."), "ref": r["ref"] or "",
                     "restaurant": r["restaurant"] or "?", "city": r["city"] or "", "rider": r["rider"] or "–", "rider_id": r["rider_id"] or "",
                     "dispatched": hm(ts(r["dispatched_at"])), "accepted": hm(ts(r["accepted_at"])), "arrived": hm(arrived), "picked": hm(pick),
                     "wait": int(round(kw)), "delivered": hm(ts(r["delivered_at"])),
                     "ptod": f"{round(r['ptod_min'])} min" if r["ptod_min"] is not None else "–",
                     "note": (f"handed back {r['hb']}×" if r["hb"] else ""), "id": r["id"],
                     "mt_url": mt_link({"id": r["id"]})})
    return {"name": "*", "all": True, "city": city, "n": summ["n"], "of_all": summ["reached"], "share": summ["share"], "avg": summ["avg"],
            "max": summ["max"], "max_where": summ["max_where"], "restaurants": summ["restaurants"], "rows": rows,
            "rows_capped": summ["n"] > len(rows), "min_wait": m, "by_hour": by_hour,
            "weeks": _v2_waits_per_week(end=P["b"], city=city, minutes=m), "slowest_hour": slow["hour"] if slow else None, "period": P}


@app.get("/export/waits.csv", dependencies=[Depends(require_login)])
async def export_waits_csv(period: str = "today", city: str = "", minutes: int = 10, restaurant: str = None,
                           frm: str = Query("", alias="from"), to: str = ""):
    """Every long-wait order (all restaurants, or one) as a CSV for Excel — the same orders as the PDF."""
    _v2_check(period, frm, to)
    from starlette.concurrency import run_in_threadpool
    import csv as _csv
    import io as _io
    m = max(1, min(120, int(minutes or 10)))
    data = await run_in_threadpool(lambda: _waits_data(period, city, m, frm, to, restaurant=restaurant))
    buf = _io.StringIO()
    wr = _csv.writer(buf, delimiter=";")
    wr.writerow(["Restaurant", "City", "Date", "Order", "Rider", "Dispatched", "Accepted", "Arrived", "Picked up", "Waited (min)",
                 "Delivered", "Delivery time", "Note"])
    for g in data["groups"]:
        for r in g["rows"]:
            wr.writerow([g["restaurant"], g["city"], r[0], r[1], r[2], r[3], r[4], r[5], r[6], str(r[7]).split()[0], r[8], r[9], r[10]])
    slug = _file_slug
    span = f"{min(frm, to)}_{max(frm, to)}" if frm and to else period
    name = f'quickzi-long-waits-{slug(restaurant) + "-" if restaurant else ""}{slug(city)}-{span}.csv'
    return _Response(content=("\ufeff" + buf.getvalue()).encode("utf-8"), media_type="text/csv",
                     headers={"Content-Disposition": f'attachment; filename="{name}"'})


@report_cache(30, 900, live_if=_v2_rider_ttl)
def _v2_rider_stats(period: str = "today", city: str = "", fleet: str = "", frm: str = "", to: str = "") -> dict:
    now = datetime.now(UTC)
    if frm and to:
        P = analytics.resolve(period, now, frm, to)
        return store.rider_stats("custom", now, rules, city=city, fleet=fleet, span=(P["a"], P["b"]))
    return store.rider_stats(period, now, rules, city=city, fleet=fleet)


@report_cache(20, 20)
def _v2_today_by_rider(city: str = "") -> dict:
    """Today: per rider the last delivery, deliveries and hand-backs not excused (for 'right now' and the checks)."""
    now = datetime.now(UTC)
    d = day_key(now)
    w, a = "day=? AND phase='delivered' AND rider_id IS NOT NULL AND rider_id != ''", [d]
    if city:
        w += " AND city=?"; a.append(city)
    out = {r["rider_id"]: {"last": r["last"], "n": r["n"], "hb": 0} for r in store._rows(
        f"SELECT rider_id, MAX(delivered_at) AS last, COUNT(*) AS n FROM orders WHERE {w} GROUP BY rider_id", a)}
    hw, ha = "day=? AND excused=0", [d]
    if city:
        hw += " AND city=?"; ha.append(city)
    for r in store._rows(f"SELECT rider_id, COUNT(*) AS n FROM handbacks WHERE {hw} GROUP BY rider_id", ha):
        out.setdefault(r["rider_id"], {"last": None, "n": 0, "hb": 0})["hb"] = r["n"]
    return out


def _v2_riders_now(city: str, fleet: str, now: datetime) -> tuple:
    """(status counts, checks): what every rider who worked today is doing right now, and who needs a look."""
    today = _v2_today_by_rider(city=city)
    live, worst = {}, {}
    names, cities = {}, {}
    for o in list(STATE["orders"].values()):
        rid = o.get("rider_id")
        if not rid or o["phase"] in ("on_hold", "delivered", "cancelled", "closed") or (city and city_of(o) != city):
            continue
        if fleet and store.fleet_map.get(rid, "") != fleet:
            continue
        live[rid] = live.get(rid, 0) + 1
        names[rid] = o.get("rider") or names.get(rid)
        cities[rid] = city_of(o)
        why, tone, minutes = None, "amber", 0
        le = o.get("last_event_at")
        silent = mins(le, now) if le else None
        if o["phase"] == "at_restaurant" and o.get("at_restaurant_at") and mins(o["at_restaurant_at"], now) >= 15:
            minutes = int(mins(o["at_restaurant_at"], now))
            why = f"waiting {minutes}′ at {o.get('restaurant') or 'the restaurant'}"
        if o["phase"] in ("accepted", "to_restaurant") and o.get("accepted_at") and mins(o["accepted_at"], now) >= 15:
            minutes = int(mins(o["accepted_at"], now))
            why = f"accepted {minutes}′ ago, not at the restaurant yet"
        if o["phase"] in ("to_customer", "at_customer") and tracker.has_feed(rid, now):
            still = tracker.stationary_minutes(rid, now, rules.stationary_radius_m)
            if still is not None and still >= 10:
                minutes, tone, why = int(still), "red", f"not moving for {int(still)}′ with the food"
        fix = tracker.last_fix(rid)
        if why is None and fix and mins(fix[0], now) >= 15 and o["phase"] != "unassigned":
            minutes = int(mins(fix[0], now)); why = f"no GPS for {minutes}′"
        if silent is not None and silent >= 60:
            minutes, tone, why = int(silent), "red", f"no update for {int(silent)}′"
        if why:
            key = (0 if tone == "red" else 1, -minutes)
            if rid not in worst or key < worst[rid]["key"]:
                worst[rid] = {"key": key, "rider_id": rid, "why": why + (f" · {o['ref']}" if o.get("ref") else ""), "tone": tone,
                              "ref": o.get("ref") or "", "order_id": o["id"], "minutes": minutes}
    for rid, t in today.items():
        if fleet and store.fleet_map.get(rid, "") != fleet:
            continue
        if t["hb"] >= 2 and rid not in worst:
            worst[rid] = {"key": (1, -t["hb"]), "rider_id": rid, "why": f"handed back {t['hb']} orders today", "tone": "amber",
                          "ref": "", "order_id": "", "minutes": 0}
    counts = {"on_order": 0, "check": 0, "free": 0, "done": 0}
    for rid in set(live) | {r for r in today if not fleet or store.fleet_map.get(r, "") == fleet}:
        if live.get(rid):
            counts["check" if rid in worst else "on_order"] += 1
            continue
        last = ts((today.get(rid) or {}).get("last"))
        if last and mins(last, now) <= 30:
            counts["free"] += 1
        elif (today.get(rid) or {}).get("n"):
            counts["done"] += 1
    checks = sorted(worst.values(), key=lambda c: c["key"])[:60]
    for c in checks:
        r = STATE["riders"].get(c["rider_id"]) or {}
        c.pop("key", None)
        c.update(name=r.get("name") or names.get(c["rider_id"]) or "Rider", user=login_of(c["rider_id"]),
                 phone=r.get("phone") or projector.phones.get(c["rider_id"], ""), city=cities.get(c["rider_id"], ""))
    counts["checks_total"] = len(worst)
    return counts, checks


def _fix_text(r: dict) -> tuple:
    """The one thing that cost the rider the most points — said so the team can tell him (only what he can change)."""
    parts = r.get("score_parts") or {}
    lost = parts.get("lost") or {}
    if not lost:
        return "", ""
    k, v = max(lost.items(), key=lambda kv: kv[1])
    if v < 2:
        return "", "nothing big — keep it up"
    t = {"accept": f"accepts in {r.get('avg_accept')}′ (should be 2′)",
         "handbacks": f"{r.get('handbacks_bad')} hand-back{'s' if (r.get('handbacks_bad') or 0) != 1 else ''} that were not the kitchen's fault",
         "handover": f"{r.get('avg_handover')}′ at the door (should be 3′)",
         "sheet": (f"no order on {r.get('no_order_planned_days')} of {r.get('planned_days')} planned days" if r.get("no_order_planned_days")
                   else f"first order late on {r.get('first_late_days')} planned days"),
         "productivity": f"{r.get('per_hour_fair')} deliveries per working hour (city average {parts.get('avg_per_hour')})",
         "on_time": f"on time {r.get('on_time_fair_pct')} % even without kitchen delays",
         "ptod": f"{r.get('avg_ptod_fair')}′ per delivery even without kitchen delays"}
    return k, t.get(k, k)


@report_cache(600, 3600, live_if=lambda kw: False)
def _v2_review_data(city: str = "", fleet: str = "") -> dict:
    """Last week (Mon–Sun) per rider, with the two weeks before: who to talk to, who to watch, who did great."""
    now = datetime.now(UTC)
    today = _date.fromisoformat(day_key(now))
    mon = today - timedelta(days=today.weekday())
    weeks = [(mon - timedelta(days=7 * k), mon - timedelta(days=7 * k - 6)) for k in (3, 2, 1)]      # oldest → last week
    stats = [store.rider_stats("custom", now, rules, city=city, fleet=fleet, span=(a.isoformat(), b.isoformat())) for a, b in weeks]
    prev = [{r["rider_id"]: r["score"] for r in st["riders"]} for st in stats[:2]]
    talk, watch, top = [], [], []
    for r in stats[2]["riders"]:
        s0 = r["score"]
        if s0 is None:
            continue
        s2, s1 = prev[0].get(r["rider_id"]), prev[1].get(r["rider_id"])
        key, fix = _fix_text(r)
        row = {"id": r["rider_id"], "name": r["rider"], "city": r["city"], "fleet": r["fleet"], "scores": [s2, s1, s0], "score": s0,
               "fix_key": key, "fix": fix, "delivered": r["delivered"], "days": r["days"], "kitchen_lost": r.get("kitchen_lost_min"),
               "phone": projector.phone_for(r["rider_id"], (STATE["riders"].get(r["rider_id"]) or {}).get("phone") or "")}
        if s0 < 60 and s1 is not None and s1 < 60:
            row["block"] = s2 is not None and s2 < 60
            talk.append(row)
        elif s0 < 80:
            row["first_time"] = s0 < 60
            watch.append(row)
        else:
            top.append(row)
    talk.sort(key=lambda x: (not x.get("block"), x["score"]))
    watch.sort(key=lambda x: x["score"])
    top.sort(key=lambda x: (-x["score"], -x["delivered"]))
    a, b = weeks[2]
    return {"from": a.isoformat(), "to": b.isoformat(), "city": city, "fleet": fleet, "talk": talk, "watch": watch, "top": top[:20],
            "counts": {"talk": len(talk), "watch": len(watch), "top": len(top), "block": sum(1 for x in talk if x.get("block"))}}


@app.get("/api/handles", dependencies=[Depends(require_login)])
@fast_json
def api_handles():
    """rider id → what tells him apart from riders with the same name ("@login" or "☎ …4471"), for every page."""
    ids = set(STATE["riders"]) | set(INTERCOM_USER) | set(MT_USER) | {r["id"] for r in store.riders()}
    return {"h": {rid: h for rid in ids if rid and (h := handle(rid))}}


@app.get("/api/v2/review", dependencies=[Depends(require_login)])
@fast_json
def api_v2_review(city: str = "", fleet: str = ""):
    return _v2_review_data(city=city, fleet=fleet)


@report_cache(600, 900, live_if=lambda kw: False)
def _v2_twins_data(city: str = "", days: int = 14) -> dict:
    phones = dict(projector.phones)
    for rid, st in list(STATE["riders"].items()):
        if st.get("phone"):
            phones.setdefault(rid, st["phone"])
    names = {r["id"]: r["name"] for r in store.riders() if r.get("name") and r["name"] != "Rider" and "@" not in r["name"]}
    names.update({rid: full_name(rid) for rid in list(STATE["riders"]) if full_name(rid)})
    return analytics.twins(store, datetime.now(UTC), days=days, city=city, phones=phones, names=names)


@app.get("/api/v2/twins", dependencies=[Depends(require_login)])
@fast_json
def api_v2_twins(city: str = "", days: int = 14):
    """Rider accounts that move together (two accounts, one person?) — evidence to check, nothing automatic."""
    return _v2_twins_data(city=city, days=max(3, min(28, int(days or 14))))


@app.get("/api/v2/riders", dependencies=[Depends(require_login)])
@fast_json
def api_v2_riders(period: str = "today", city: str = "", fleet: str = "", frm: str = Query("", alias="from"), to: str = ""):
    _v2_check(period, frm, to)
    now = datetime.now(UTC)
    P = analytics.resolve(period, now, frm, to)
    rs = _v2_rider_stats(period=period, city=city, fleet=fleet, frm=frm, to=to)
    live_by = live_by_rider(city) if P["has_today"] else {}
    rows = []
    for r in rs["riders"]:
        lv = live_by.get(r["rider_id"], 0) if P["has_today"] else 0
        if not (r["delivered"] or lv or r["cancelled"]):
            continue
        st = STATE["riders"].get(r["rider_id"], {})
        rows.append({"id": r["rider_id"], "name": r["rider"], "city": r["city"], "fleet": r["fleet"], "delivered": r["delivered"], "live": lv,
                     "days": r["days"], "hours": r["hours"], "per_hour": r["per_hour"], "avg_ptod": r["avg_ptod"], "within_pct": r["within_pct"],
                     "on_time_pct": r["on_time_pct"], "accept": r["avg_accept"], "wait": r["avg_wait"], "handbacks": r["handbacks_bad"],
                     "handbacks_excused": r["handbacks_excused"], "double": r["double"], "usual": r["usual"], "score": r["score"],
                     "cancelled": r["cancelled"], "user": login_of(r["rider_id"]),
                     "on_time_fair": r.get("on_time_fair_pct"), "ptod_fair": r.get("avg_ptod_fair"), "per_hour_fair": r.get("per_hour_fair"),
                     "kitchen_lost": r.get("kitchen_lost_min"), "parts": r.get("score_parts"),
                     "phone": st.get("phone") or projector.phones.get(r["rider_id"], ""), "last_at": r["last_at"]})
    worked = [r for r in rows if r["delivered"]]
    delivered = sum(r["delivered"] for r in worked)
    rider_days = sum(max(1, r["days"]) for r in worked)
    w_n = sum(r["delivered"] for r in worked if r["within_pct"] is not None)
    # deliveries per rider per worked day: 1 … 10+
    dist = [0] * 10
    for r in worked:
        dist[min(10, max(1, round(r["delivered"] / max(1, r["days"])))) - 1] += 1
    pts = sorted((r for r in worked if r["delivered"] >= 3 and r["per_hour"] and r["avg_ptod"] is not None), key=lambda r: -r["delivered"])[:600]
    out = {"period": P, "riders": rows, "target": rules.ptod_target_min, "capacity_per_hour": rules.riders_capacity_per_hour,
           "kpis": {"riders": len(worked), "with_live": sum(1 for r in rows if r["live"]),
                    "per_rider": round(delivered / rider_days, 1) if rider_days else None, "delivered": delivered,
                    "per_hour": rs.get("avg_per_hour"),
                    "within_pct": round(sum(r["within_pct"] * r["delivered"] for r in worked if r["within_pct"] is not None) / w_n) if w_n else None,
                    "handbacks": sum(r["handbacks"] or 0 for r in rows), "handbacks_excused": sum(r["handbacks_excused"] or 0 for r in rows),
                    "low": sum(1 for r in worked if r["delivered"] / max(1, r["days"]) < 3)},
           "dist": [{"label": str(i + 1) if i < 9 else "10+", "n": n} for i, n in enumerate(dist)],
           "scatter": [{"id": r["id"], "name": r["name"], "x": r["per_hour"], "y": r["avg_ptod"], "n": r["delivered"]} for r in pts],
           "fleets": analytics.cached(("fleets", P["a"], P["b"], city), 30 if P["has_today"] else 600, lambda: analytics.fleets(store, rules, P, city))}
    if P["has_today"]:
        out["now"], out["checks"] = _v2_riders_now(city, fleet, now)
        out["checks_total"] = out["now"].pop("checks_total", len(out["checks"]))
    out["generated"] = iso(now)
    return out


@report_cache(600, 600)
def _v2_restaurant_list() -> list:
    """Every restaurant of the last 14 days (busiest first) for ⌘K — read once every 10 minutes, searched in memory."""
    rows = store._rows("SELECT restaurant, city, COUNT(*) AS n FROM orders WHERE day >= ? AND restaurant IS NOT NULL AND restaurant != '' "
                       "GROUP BY restaurant, city ORDER BY n DESC", (day_key(datetime.now(UTC) - timedelta(days=14)),))
    return [(r["restaurant"], r["city"] or "", r["n"], (r["restaurant"] + " " + (r["city"] or "")).lower()) for r in rows]


@app.get("/api/v2/staffing", dependencies=[Depends(require_login)])
@fast_json
@report_cache(60, 60)
def api_v2_staffing(day: str = "", city: str = ""):
    """Forecast for one day (default tomorrow): orders and riders needed per hour, per city, with the weather and the
    shift sheet — only shown here, nobody is messaged. Also the next 7 days at a glance."""
    if day:
        try:
            _date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "day must be YYYY-MM-DD")
    now = datetime.now(UTC)
    today = day_key(now)
    T = day or (_date.fromisoformat(today) + timedelta(days=1)).isoformat()
    out = analytics.forecast(store, rules, now, T, city, shifts=store.shifts_between(T, T, city=city))
    week = []
    for i in range(7):
        d = (_date.fromisoformat(today) + timedelta(days=i)).isoformat()
        f = out if d == out["day"] else analytics.forecast(store, rules, now, d, city, shifts=store.shifts_between(d, d, city=city))
        week.append({"day": d, "weekday": f["weekday"], "label": f["label"], "orders": f["totals"]["orders"],
                     "peak_needed": f["totals"]["peak_needed"], "rider_hours": f["totals"]["rider_hours"],
                     "gap_hours": f["totals"]["gap_hours"], "rain_cities": sum(1 for c in f["cities"] if c["rain_hours"])})
    out["week"] = week
    out["weather"]["updated"] = (STATE.get("weather") or {}).get("at")
    out["generated"] = iso(now)
    return out


def _evidence_range(period: str, frm: str, to: str, now: datetime) -> tuple:
    P = analytics.resolve(period or "lastweek", now, frm, to)
    return P, P["a"], P["b"]


@report_cache(120, 900, live_if=_v2_live_if)
def _v2_evidence_data(period: str = "lastweek", city: str = "", frm: str = "", to: str = "") -> dict:
    now = datetime.now(UTC)
    P, a, b = _evidence_range(period, frm, to, now)
    out = analytics.evidence(store, rules, now, a, b, city)
    out["period"] = P
    return out


@report_cache(30, 900, live_if=_v2_live_if)
def _v2_under30_data(period: str = "7d", city: str = "", frm: str = "", to: str = "") -> dict:
    return analytics.under30(store, rules, datetime.now(UTC), period, city, frm, to)


@app.get("/api/v2/under30", dependencies=[Depends(require_login)])
@fast_json
def api_v2_under30(period: str = "7d", city: str = "", frm: str = Query("", alias="from"), to: str = ""):
    """How to keep PTOD under 30′: where the minutes go, which fix brings the most, where to make it — plus the live
    orders that will go over unless someone acts now. Shown only here; nobody is messaged."""
    _v2_check(period, frm, to)
    now = datetime.now(UTC)
    out = dict(_v2_under30_data(period=period, city=city, frm=frm, to=to))
    out["now"] = analytics.late_risk(live_orders(city), now, rules.ptod_target_min, analytics.stage_avgs(store, rules, now), city_of)
    out["generated"] = iso(now)
    return out


@app.get("/api/v2/evidence", dependencies=[Depends(require_login)])
@fast_json
def api_v2_evidence(period: str = "lastweek", city: str = "", frm: str = Query("", alias="from"), to: str = ""):
    """Late deliveries caused by restaurant waiting — the evidence for Lieferando (no customer data, no rider names)."""
    _v2_check(period, frm, to)
    return _v2_evidence_data(period=period, city=city, frm=frm, to=to)


@app.get("/export/evidence.pdf", dependencies=[Depends(require_login)])
async def export_evidence_pdf(period: str = "lastweek", city: str = "", frm: str = Query("", alias="from"), to: str = ""):
    _v2_check(period, frm, to)
    from starlette.concurrency import run_in_threadpool
    data = await run_in_threadpool(lambda: _v2_evidence_data(period=period, city=city, frm=frm, to=to))
    data = dict(data, created=datetime.now(UTC).astimezone(BERLIN).strftime("%d %b %Y %H:%M"), kind="evidence")
    body = await _render_pdf_elsewhere(data)
    name = f'quickzi-evidence-{_file_slug(city)}-{data["from"]}_{data["to"]}.pdf'
    return _Response(content=body, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/export/evidence.csv", dependencies=[Depends(require_login)])
def export_evidence_csv(period: str = "lastweek", city: str = "", frm: str = Query("", alias="from"), to: str = ""):
    _v2_check(period, frm, to)
    import csv as _csv
    import io as _io
    data = _v2_evidence_data(period=period, city=city, frm=frm, to=to)
    buf = _io.StringIO()
    wr = _csv.writer(buf, delimiter=";")
    wr.writerow(["Date", "Order", "City", "Restaurant", "Dispatched", "Accepted", "Rider at restaurant", "Min after dispatch", "Picked up",
                 "Waited (min)", "Kitchen delay (min)", "Delivered", "Delivery time (min)", "Without the kitchen delay (min)", "Note"])
    for r in data["rows"]:
        wr.writerow([r["date"], r["ref"], r["city"], r["restaurant"], r["dispatched"], r["accepted"], r["arrived"], r["to_rest"], r["picked"],
                     r["wait"], r["delay"], r["delivered"], r["ptod"], r["without"], r["note"]])
    name = f'quickzi-evidence-{_file_slug(city)}-{data["from"]}_{data["to"]}.csv'
    return _Response(content=("\ufeff" + buf.getvalue()).encode("utf-8"), media_type="text/csv",
                     headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/v2/search", dependencies=[Depends(require_login)])
@fast_json
def api_v2_search(q: str = ""):
    """⌘K: orders (by number), riders, restaurants and cities."""
    q = (q or "").strip()
    if len(q) < 2:
        return {"results": []}
    ql, now, out = q.lower(), datetime.now(UTC), []
    for o in list(STATE["orders"].values()):
        if (o.get("ref") or "").lower().startswith(ql):
            out.append({"kind": "Order", "id": o["id"], "title": f"{o['ref']} · {o.get('restaurant') or ''}",
                        "meta": f"{PHASE_LABEL.get(o['phase'], o['phase'])} · {city_of(o)}"})
            if len(out) >= 5:
                break
    if not out and 5 <= len(q) <= 9 and q.isalnum():
        o = store.order_by_ref(q.upper())
        if o:
            out.append({"kind": "Order", "id": o["id"], "title": f"{o['ref']} · {o.get('restaurant') or ''}",
                        "meta": f"{PHASE_LABEL.get(o['phase'], o['phase'])} · {store.city_of(o)} · {(o.get('dispatched_at') or o.get('created_at') or now).astimezone(BERLIN).strftime('%d %b')}"})
    live = live_by_rider()
    riders, qh, qd = [], ql.lstrip("@"), "".join(ch for ch in ql if ch.isdigit())
    known = {r["id"]: r.get("name") or "" for r in store.riders()}
    known.update({rid: r.get("name") or known.get(rid, "") for rid, r in list(STATE["riders"].items())})
    for rid, nm in known.items():
        nm = full_name(rid, nm)
        lg = login_of(rid).lower()
        ph = "".join(ch for ch in ((STATE["riders"].get(rid) or {}).get("phone") or projector.phones.get(rid) or "") if ch.isdigit())
        if ql in nm.lower() or (len(qh) >= 3 and qh in lg) or (len(qd) >= 4 and qd == ql and ph.endswith(qd)):
            riders.append((-(live.get(rid) or 0), nm, rid))
    for _, name, rid in sorted(riders)[:8]:
        n, h = live.get(rid) or 0, handle(rid)
        out.append({"kind": "Rider", "id": rid, "title": name + (f"  {h}" if h else ""), "q": h or name,
                    "meta": (f"on {n} order{'s' if n > 1 else ''} now" if n else "no live order")
                    + (f" · {store.fleet_map[rid]}" if store.fleet_map.get(rid) else "")})
    hits = [r for r in _v2_restaurant_list() if ql in r[3]][:5]
    for name, cty, n, _ in hits:
        out.append({"kind": "Restaurant", "id": name, "city": cty, "title": name, "meta": f"{cty} · {n} orders in 14 days"})
    for c in network_now(now)["cities"]:
        if ql in c["city"].lower():
            out.append({"kind": "City", "id": c["city"], "title": c["city"], "meta": f"{c['live']} live · {c['delivered']} delivered today · {c['status']}"})
    return {"results": out[:16]}


@app.get("/v2", response_class=HTMLResponse, dependencies=[Depends(require_login)])
@app.get("/app", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def dashboard_v2():
    if LITE:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/")
    html = (Path(__file__).parent / "app.html").read_text(encoding="utf-8")
    return HTMLResponse(html, headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})


@app.get("/history.db", dependencies=[Depends(require_login)])
def history_db():
    """The full history from before the small version — there for 7 days."""
    p = DATA_DIR / lite.OLD
    if not p.exists():
        raise HTTPException(404, "The old history is not there (deleted 7 days after the change, or there never was one).")
    from fastapi.responses import FileResponse
    return FileResponse(p, filename=lite.OLD, media_type="application/octet-stream")


@app.get("/health")
async def health():                                           # async: answers even when every worker thread waits on the DB
    s = STATE["sync"]
    return {"ok": True, "version": VERSION, "city": CITY, "live_orders": len(STATE["orders"]), "riders_known": len(STATE["riders"]),
            "event_queue": EVENT_QUEUE.qsize(), "slow_requests": STATE.get("slow", [])[-8:], "automation_error": STATE.get("auto_last_error", ""),
            "last_500": STATE.get("last_500"), "claude_classifier": brain.enabled(), "ai": brain.stats(), "slack": {k: v for k, v in slack.status([]).items() if k not in ("names", "matching_now")}, "intercom_received": len(intercom.ic.webhooks), "intercom_last_at": (intercom.ic.webhooks[0]["at"] if intercom.ic.webhooks else None), "loop_lag": STATE.get("loop_lag"), "loop_blocked": BLOCKED[-5:], "memory_mb": _mem_mb(), "eval_ms": STATE.get("eval_ms"), "auto_tick_ms": STATE.get("auto_tick_ms"),
            "enrich_bg_last_hour": len([x for x in ENRICH_LOG if time.time() - x < 3600]), "enrich_bg_budget": ENRICH_BG_PER_HOUR,
            "v2_cube_days": len(analytics._CUBE),
            "open_alerts": len(STATE["open_alerts"]), "uptime_min": int((datetime.now(UTC) - STARTED).total_seconds() // 60),
            "setup": {"dashboard_password_set": bool(DASH_PASSWORD), "motiontools_token_set": mt.enabled,
                      "webhook_secret_set": PATH_SECRET != "change-me", "data_dir": str(DATA_DIR), "areas": AREAS},
            "sync": {k: s[k] for k in ("last_ok", "last_error", "runs", "orders_seen", "riders_seen", "backfilled", "webhook_events", "last_snapshot",
                                       "last_webhook", "silent_min", "webhook_silent", "mode")},
            "webhook": {**WEBHOOK_STATS, "queue": EVENT_QUEUE.qsize()}, "api": mt.stats,
            "events_by_type": dict(sorted(STATE["sync"]["events"].items(), key=lambda kv: -kv[1])[:30])}


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_login)])
@app.get("/dashboard", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def dashboard():
    html = (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8").replace("/*LITE*/false", "true" if LITE else "false")
    return HTMLResponse(html, headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})
