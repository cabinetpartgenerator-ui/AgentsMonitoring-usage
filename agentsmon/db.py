"""Tiny SQLite uptime store — powers per-service SLA + uptime + timeline.

One table, ``probes(ts, service, up, latency, detail)``: every probe of a monitored service
appends a row. From that we derive current status, current uptime streak, SLA over a window, and
a bucketed timeline for the dashboard. Standard library only (sqlite3, WAL mode for safe
concurrent read while the probe thread writes).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
import time

from . import config


def _path() -> str:
    return str(config.state_dir() / "uptime.sqlite")


@contextmanager
def _db():
    """Open, hand out, and CLOSE a connection. ``with sqlite3.connect() as c`` only commits or rolls
    back — it never closes — so every probe leaked one handle on uptime.sqlite until the process hit
    ``OSError: Too many open files`` (dashboard, 2026-09-12 after ~2 days: 125 open handles)."""
    c = _conn()
    try:
        with c:
            yield c
    finally:
        c.close()


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(_path(), timeout=10)
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=5000")
        c.execute("""CREATE TABLE IF NOT EXISTS probes(
            ts INTEGER NOT NULL, service TEXT NOT NULL, up INTEGER NOT NULL,
            latency REAL, detail TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_probes_service_ts ON probes(service, ts)")
        c.execute("CREATE TABLE IF NOT EXISTS baselines(service TEXT PRIMARY KEY, ts INTEGER NOT NULL, probe_id INTEGER NOT NULL DEFAULT 0)")
        baseline_columns={row[1] for row in c.execute("PRAGMA table_info(baselines)")}
        if "probe_id" not in baseline_columns:
            c.execute("ALTER TABLE baselines ADD COLUMN probe_id INTEGER NOT NULL DEFAULT 0")
    except BaseException:
        c.close()
        raise
    return c


def _baseline(c: sqlite3.Connection, service: str) -> tuple[int,int]:
    row=c.execute("SELECT ts,probe_id FROM baselines WHERE service=?",(service,)).fetchone()
    return (int(row[0]),int(row[1])) if row else (0,0)


def _cutoff(c: sqlite3.Connection, service: str, window_start: int = 0) -> tuple[int,int]:
    baseline_ts,baseline_id=_baseline(c,service)
    cutoff=max(window_start,baseline_ts)
    return cutoff,baseline_id if cutoff==baseline_ts else 0


def reset_history(ts: int | None = None) -> int:
    """Start fresh uptime/SLA windows without deleting the historical probe data.

    Each service keeps its latest known state as a new baseline sample, so status stays
    visible immediately while uptime restarts at zero and the old timeline is excluded.
    """
    now=int(ts if ts is not None else time.time())
    with _db() as c:
        services=[r[0] for r in c.execute("SELECT DISTINCT service FROM probes")]
        for service in services:
            latest=c.execute("SELECT up,latency,detail FROM probes WHERE service=? ORDER BY ts DESC,rowid DESC LIMIT 1",
                             (service,)).fetchone()
            if latest:
                inserted=c.execute("INSERT INTO probes(ts,service,up,latency,detail) VALUES(?,?,?,?,?)",
                                   (now,service,latest["up"],latest["latency"],latest["detail"]))
                probe_id=int(inserted.lastrowid)
            else:
                probe_id=0
            c.execute("INSERT INTO baselines(service,ts,probe_id) VALUES(?,?,?) "
                      "ON CONFLICT(service) DO UPDATE SET ts=excluded.ts,probe_id=excluded.probe_id",
                      (service,now,probe_id))
    return len(services)


def record(service: str, up: bool, latency: float | None = None, detail: str = "",
           ts: int | None = None) -> None:
    with _db() as c:
        c.execute("INSERT INTO probes(ts,service,up,latency,detail) VALUES(?,?,?,?,?)",
                  (int(ts if ts is not None else time.time()), service, 1 if up else 0, latency, detail))


def last(service: str) -> dict | None:
    with _db() as c:
        r = c.execute("SELECT * FROM probes WHERE service=? ORDER BY ts DESC,rowid DESC LIMIT 1",
                      (service,)).fetchone()
    return dict(r) if r else None


def sla(service: str, window_seconds: int) -> tuple[float | None, int]:
    """(% of samples that were up in the window, sample count)."""
    since = int(time.time()) - window_seconds
    with _db() as c:
        cutoff,probe_id=_cutoff(c,service,since)
        rows = c.execute("SELECT up, COUNT(*) n FROM probes WHERE service=? "
                          "AND (ts>? OR (ts=? AND rowid>=?)) GROUP BY up",
                         (service,cutoff,cutoff,probe_id)).fetchall()
    total = sum(r["n"] for r in rows)
    up = sum(r["n"] for r in rows if r["up"])
    return (100.0 * up / total if total else None), total


def avg_latency(service: str, window_seconds: int) -> float | None:
    """Average health-check latency (seconds) over the window — the card's 'avg latency' metric
    (distinct from the agent row's current latency)."""
    since = int(time.time()) - window_seconds
    with _db() as c:
        cutoff,probe_id=_cutoff(c,service,since)
        r = c.execute("SELECT AVG(latency) a FROM probes WHERE service=? "
                      "AND (ts>? OR (ts=? AND rowid>=?)) AND latency IS NOT NULL",
                      (service,cutoff,cutoff,probe_id)).fetchone()
    return r["a"] if r and r["a"] is not None else None


def uptime_seconds(service: str, min_outage: int = 3) -> int | None:
    """Seconds in the current up-streak. A *real outage* is ``min_outage`` or more consecutive
    down samples; isolated transient blips (e.g. one slow health check while the process stays up)
    do NOT reset uptime — so this reads as "time since the last real restart/outage", matching how
    a status page reports uptime. Returns 0 if currently down, None if there's no data."""
    now = int(time.time())
    with _db() as c:
        cutoff,probe_id=_cutoff(c,service)
        rows = c.execute("SELECT ts, up FROM probes WHERE service=? "
                         "AND (ts>? OR (ts=? AND rowid>=?)) ORDER BY ts,rowid",
                         (service,cutoff,cutoff,probe_id)).fetchall()
    if not rows:
        return None
    if not rows[-1]["up"]:
        return 0
    streak_start = int(rows[0]["ts"])
    run = 0
    for r in rows:
        if not r["up"]:
            run += 1
        else:
            if run >= min_outage:           # a real outage just ended → uptime restarts here
                streak_start = int(r["ts"])
            run = 0
    return now - streak_start


def history_seconds(service: str) -> int:
    """How long we've been recording this service (newest − oldest sample)."""
    with _db() as c:
        cutoff,probe_id=_cutoff(c,service)
        r = c.execute("SELECT MIN(ts) a, MAX(ts) b FROM probes WHERE service=? "
                      "AND (ts>? OR (ts=? AND rowid>=?))",
                      (service,cutoff,cutoff,probe_id)).fetchone()
    return int(r["b"] - r["a"]) if r and r["a"] is not None else 0


def timeline(service: str, window_seconds: int, buckets: int) -> list[dict]:
    """Bucket the window into *buckets* slices. Each → {start: epoch, uptime_pct: float|None}
    (percent of up samples in that bucket; None when no data). The UI greens a bucket at ≥99 %."""
    now = int(time.time())
    start = now - window_seconds
    agg = [[0, 0] for _ in range(buckets)]   # [up_samples, total_samples]
    with _db() as c:
        start,probe_id=_cutoff(c,service,start)
        rows = c.execute("SELECT ts, up FROM probes WHERE service=? "
                          "AND (ts>? OR (ts=? AND rowid>=?)) ORDER BY ts,rowid",
                         (service,start,start,probe_id)).fetchall()
    size = max(1, (now-start) // buckets)
    for r in rows:
        idx = min(buckets - 1, (int(r["ts"]) - start) // size)
        agg[idx][1] += 1
        agg[idx][0] += int(r["up"])
    out = []
    for i, (up, total) in enumerate(agg):
        out.append({"start": start + i * size,
                    "uptime_pct": (round(100.0 * up / total, 2) if total else None)})
    return out
