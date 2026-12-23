"""Small version ("Intercom only"): helpers that run before the app starts.

shrink_database(): on the first start of the small version the big database (months of history) is set aside and a new,
small one is made with the settings, the riders and the last few days. The old file is NOT deleted at once: it stays on
the volume as quickzi-full-history.db for HISTORY_KEEP_DAYS days (download: Settings), then it is removed."""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("lite")
OLD = "quickzi-full-history.db"
WHOLE = ("settings", "riders")


def _marked(path: Path) -> bool:
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT 1 FROM settings WHERE key='lite_db'").fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        c.close()


def shrink_database(data_dir: Path, keep_days: int) -> str:
    """Returns what was done, "" when there was nothing to do. If anything fails the old database stays in use."""
    db, old, tmp = data_dir / "quickzi.db", data_dir / OLD, data_dir / "quickzi-lite.tmp"
    if not db.exists():
        if not old.exists():
            return ""
        os.replace(old, db)                         # stopped exactly between the two renames below: start again
    if _marked(db) or old.exists():
        return ""
    t0 = time.monotonic()
    for x in (tmp, Path(str(tmp) + "-journal")):
        x.unlink(missing_ok=True)
    now = datetime.now(timezone.utc)
    cut_at = (now - timedelta(days=keep_days)).isoformat(timespec="seconds")
    cut_day = cut_at[:10]
    try:
        c = sqlite3.connect(db, timeout=30)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.execute("PRAGMA temp_store=FILE")
        c.execute("ATTACH DATABASE ? AS n", (str(tmp),))
        have = {}
        for typ, name, sql in c.execute("SELECT type, name, sql FROM main.sqlite_master WHERE sql IS NOT NULL").fetchall():
            if typ == "table" and not name.startswith("sqlite_"):
                have[name] = sql
        for name, sql in have.items():
            c.execute(sql.replace(name, "n." + name, 1) if not sql.upper().startswith("CREATE TABLE IF") else sql.replace(name, "n." + name, 1))
        rules = {"orders": ("closed=0 OR day >= ?", (cut_day,)),
                 "alerts": ("resolved_at IS NULL OR opened_at >= ?", (cut_at,)),
                 "handbacks": ("day >= ?", (cut_day,)), "auto_msgs": ("day >= ?", (cut_day,)), "shifts": ("day >= ?", (cut_day,))}
        for name in have:
            if name in WHOLE:
                c.execute(f"INSERT INTO n.{name} SELECT * FROM main.{name}")
            elif name in rules:
                where, args = rules[name]
                c.execute(f"INSERT INTO n.{name} SELECT * FROM main.{name} WHERE {where}", args)
        c.execute("INSERT OR REPLACE INTO n.settings (key, value) VALUES ('lite_db', ?)", (now.isoformat(timespec="seconds"),))
        c.commit()
        n = c.execute("SELECT COUNT(*) FROM n.orders").fetchone()[0]
        same = all(c.execute(f"SELECT COUNT(*) FROM n.{t}").fetchone()[0] >= c.execute(f"SELECT COUNT(*) FROM main.{t}").fetchone()[0]
                   for t in WHOLE if t in have)
        c.execute("DETACH DATABASE n")
        c.close()
        if not same:
            raise RuntimeError("settings or riders incomplete in the copy")
        os.replace(db, old)
        for ext in ("-wal", "-shm"):
            Path(str(db) + ext).unlink(missing_ok=True)
        os.replace(tmp, db)
        os.utime(old)                               # its age counts from today
        for b in data_dir.glob("quickzi-backup-*.db*"):
            b.unlink(missing_ok=True)               # a second copy of the same history
        return f"small database made in {time.monotonic() - t0:.0f} s: {n} orders of the last {keep_days} days; full history set aside as {OLD}"
    except Exception as e:
        log.exception("could not make the small database, going on with the full one: %s", e)
        try:
            c.close()
        except Exception:
            pass
        if not db.exists() and old.exists():
            os.replace(old, db)
        tmp.unlink(missing_ok=True)
        return ""


def drop_history(data_dir: Path, keep_days: float) -> bool:
    old = data_dir / OLD
    if old.exists() and time.time() - old.stat().st_mtime > keep_days * 86400:
        old.unlink()
        return True
    return False
