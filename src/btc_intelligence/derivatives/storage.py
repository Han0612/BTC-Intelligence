"""Single writer, WAL readers. JSON payloads keep exchange-specific provenance."""

import fcntl
import gzip
import json
import logging
import os
import sqlite3
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import now
from .quality import mono

DB = Path("data/derivatives.sqlite3")
APP = 0x4D334131
SCHEMA = """
PRAGMA application_id=0x4D334131;
PRAGMA user_version=1;
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, exchange TEXT, symbol TEXT DEFAULT 'BTCUSDT',
 instrument_type TEXT DEFAULT 'linear_perpetual', channel TEXT, source TEXT,
 event_ms INTEGER, received_ms INTEGER, stored_ms INTEGER, identity TEXT, payload TEXT,
 UNIQUE(exchange,channel,identity));
CREATE INDEX IF NOT EXISTS moment ON events(exchange,channel,event_ms);
CREATE INDEX IF NOT EXISTS receipt ON events(received_ms);
CREATE TABLE IF NOT EXISTS flows(exchange TEXT, segment INTEGER, period INTEGER, bucket INTEGER,
 buy REAL,sell REAL,n INTEGER, PRIMARY KEY(exchange,period,segment,bucket)) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS derivative_trade_aggregates AS
 SELECT *,buy-sell AS delta,sum(buy-sell) OVER (
 PARTITION BY exchange,period,segment ORDER BY bucket) AS cvd FROM flows;
CREATE TABLE IF NOT EXISTS gaps(id INTEGER PRIMARY KEY,exchange TEXT,channel TEXT,
 start_ms INTEGER,end_ms INTEGER,reason TEXT,detected_ms INTEGER);
CREATE INDEX IF NOT EXISTS outages ON gaps(exchange,channel,start_ms);
CREATE TABLE IF NOT EXISTS health(exchange TEXT,channel TEXT,at_ms INTEGER,state TEXT,
 last_ms INTEGER,attempts INTEGER,success INTEGER,errors INTEGER,messages INTEGER,duplicates INTEGER,
 PRIMARY KEY(exchange,channel,at_ms)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS runs(start_ms INTEGER PRIMARY KEY, end_ms INTEGER,kind TEXT,settings TEXT);
CREATE TABLE IF NOT EXISTS clocks(id INTEGER PRIMARY KEY, exchange TEXT, sent_ms INTEGER,
 recv_ms INTEGER, server_ms INTEGER, rtt_ms INTEGER, sample_offset REAL, offset_ms REAL,
 error_ms REAL, state TEXT);
CREATE TABLE IF NOT EXISTS rest_audit(exchange TEXT,endpoint TEXT,at_ms INTEGER,
 status TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS rest_time ON rest_audit(at_ms);
CREATE TABLE IF NOT EXISTS backlog(exchange TEXT,channel TEXT,low_ms INTEGER,high_ms INTEGER,
 PRIMARY KEY(exchange,channel));
CREATE TABLE IF NOT EXISTS checkpoints(exchange TEXT,channel TEXT,at_ms INTEGER,
 from_ms INTEGER,to_ms INTEGER,rows INTEGER,state TEXT);
CREATE TABLE IF NOT EXISTS diagnostics(at_ms INTEGER,exchange TEXT,details TEXT);
CREATE INDEX IF NOT EXISTS diag_time ON diagnostics(exchange,at_ms);
CREATE TABLE IF NOT EXISTS oi_samples(
 exchange TEXT,period INTEGER,bucket INTEGER,event_ms INTEGER,received_ms INTEGER,btc REAL,
 source TEXT DEFAULT 'locally_sampled',PRIMARY KEY(exchange,period,bucket)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS turnover(
 exchange TEXT,bucket INTEGER,segment INTEGER,usdt REAL,late INTEGER,
 PRIMARY KEY(exchange,bucket,segment)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS resources(run INTEGER,at_ms INTEGER,cpu_seconds REAL,rss_bytes INTEGER,disk_bytes INTEGER);
"""


@contextmanager
def exclusive(path=DB):
    path.parent.mkdir(exist_ok=True, parents=True)
    lock = path.with_suffix(".lock")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def connect(path=DB, readonly=False):
    if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
        raise ValueError("unsafe database path")
    for ext in ("-wal", "-shm", "-journal"):
        if Path(str(path) + ext).is_symlink():
            raise ValueError("unsafe sidecar")
    existing = path.exists() and path.stat().st_size > 0
    db = sqlite3.connect(
        path.absolute().as_uri() + ("?mode=ro" if readonly else "?mode=rwc"), uri=True, timeout=3
    )
    db.row_factory = sqlite3.Row
    if existing and (
        db.execute("pragma application_id").fetchone()[0] != APP
        or db.execute("pragma user_version").fetchone()[0] != 1
    ):
        db.close()
        raise ValueError("not an M3-A database")
    if not readonly:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(SCHEMA)
    return db


def encode(obj):
    return json.dumps(obj, separators=(",", ":"), allow_nan=False)


class Writer:
    def __init__(self, db):
        self.db = db
        self.rows = []
        self.duplicates = {}
        self.clocks = {}
        self.max_pending = 0
        self.max_flush_ms = 0

    def put(self, ex, ch, t, received, data, key=None, source="ws", segment=None):
        if ex in self.clocks and ch in (
            "trade",
            "ticker",
            "book",
            "liquidation",
            "oi",
            "index",
            "mark",
            "funding",
        ):
            data = dict(data, clock_id=self.clocks[ex].stamp(mono()))
        self.max_pending = max(self.max_pending, len(self.rows) + 1)
        self.rows.append(
            (ex, ch, source, t, received, str(t if key is None else key), encode(data), segment)
        )

    def flush(self):
        if not self.rows:
            return
        then = mono()
        try:
            with self.db as db:
                stored = now()
                for ex, ch, src, t, r, key, body, seg in self.rows:
                    cur = db.execute(
                        """INSERT INTO events(exchange,symbol,channel,source,event_ms,received_ms,
                       identity,payload,stored_ms) VALUES(?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(exchange,channel,identity) DO NOTHING""",
                        (
                            ex,
                            "BTC-USDT-SWAP" if ex == "okx" else "BTCUSDT",
                            ch,
                            src,
                            t,
                            r,
                            key,
                            body,
                            stored,
                        ),
                    )
                    if not cur.rowcount:
                        self.duplicates[ex, ch] = self.duplicates.get((ex, ch), 0) + 1
                        continue
                    if ch == "oi":
                        qty = json.loads(body)["btc"]
                        for period in (60000, 300000, 900000, 3600000):
                            db.execute(
                                """INSERT INTO oi_samples(exchange,period,bucket,event_ms,received_ms,btc)
                            VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET event_ms=excluded.event_ms,
                            received_ms=excluded.received_ms,btc=excluded.btc WHERE excluded.event_ms>event_ms""",
                                (ex, period, t - t % period, t, r, qty),
                            )
                    if ch == "trade":
                        d = json.loads(body)
                        buy = d["btc"] if d["side"] == "BUY" else 0
                        bucket = t - t % 60000
                        db.execute(
                            """INSERT INTO turnover VALUES(?,?,?,?,?)
                        ON CONFLICT DO UPDATE SET usdt=usdt+excluded.usdt,late=late+excluded.late""",
                            (
                                ex,
                                bucket,
                                seg,
                                float(d["amount"]) if "amount" in d else None,
                                int(r > bucket + 63000),
                            ),
                        )
                        for period in (1000, 60000):
                            db.execute(
                                """INSERT INTO flows VALUES(?,?,?,?,?,?,1)
                              ON CONFLICT DO UPDATE SET buy=buy+excluded.buy,sell=sell+excluded.sell,n=n+1""",
                                (ex, seg, period, t - t % period, buy, d["btc"] - buy),
                            )
        except sqlite3.Error:
            logging.exception("M3 storage failure, batch retained")
            raise
        self.max_flush_ms = max(self.max_flush_ms, mono() - then)
        self.rows.clear()

    def gap(self, ex, ch, start, reason, end=None):
        with self.db as db:
            return db.execute(
                "INSERT INTO gaps VALUES(NULL,?,?,?,?,?,?)", (ex, ch, start, end, reason, now())
            ).lastrowid

    def recover(self, idx, at):
        with self.db as db:
            db.execute("UPDATE gaps SET end_ms=? WHERE id=?", (at, idx))


def retain(db, days, archive=False):
    """Archive expired raw events by receipt day before deleting. Keep minute flows."""
    cutoff = (now() // 86400000 - days) * 86400000
    budget = int(os.getenv("M3_ARCHIVE_GIB", "20")) * 1024**3
    used = sum(p.stat().st_size for p in Path("data/archive").rglob("*.gz")) if archive else 0
    for ch in ("trade", "recovered_trade", "book", "ticker", "index", "mark", "validation"):
        while True:
            rows = db.execute(
                """SELECT * FROM events WHERE received_ms<? AND channel=?
                           ORDER BY received_ms LIMIT 5000""",
                (cutoff, ch),
            ).fetchall()
            if not rows:
                break
            if not archive:
                logging.warning("raw retention skipped without an archive")
                break
            date = datetime.fromtimestamp(rows[0]["received_ms"] / 1000, timezone.utc)
            day = rows[0]["received_ms"] // 86400000
            rows = [r for r in rows if r["received_ms"] // 86400000 == day]
            directory = Path("data/archive") / date.strftime("%Y-%m-%d")
            directory.mkdir(exist_ok=True, parents=True)
            dest = directory / f"{ch}-{rows[0]['id']}.jsonl.gz"
            if used >= budget or shutil.disk_usage(directory).free < 4 * 1024**3:
                raise OSError("archive budget or free space exhausted, retaining raw rows")
            temp = dest.with_suffix(".part")
            with gzip.open(temp, "wt", compresslevel=3) as f:
                for r in rows:
                    f.write(encode(dict(r)) + "\n")
            with gzip.open(temp, "rt") as check:
                verified = [json.loads(line)["id"] for line in check]
            if verified != [r["id"] for r in rows]:
                raise ValueError("archive verification failed")
            used += temp.stat().st_size
            if dest.exists():
                with gzip.open(dest, "rt") as previous:
                    if [json.loads(line) for line in previous] != [dict(r) for r in rows]:
                        raise OSError("archive collision, retaining raw rows")
            if used > budget:
                raise OSError("archive quota or collision, retaining raw rows")
            temp.replace(dest)
            logging.info("retention %s %d archived=%s cutoff=%d", ch, len(rows), archive, cutoff)
            with db:
                db.executemany("DELETE FROM events WHERE id=?", [(r["id"],) for r in rows])
    with db:
        db.execute(
            "DELETE FROM flows WHERE period=1000 AND bucket<?",
            ((now() // 86400000 - 7) * 86400000,),
        )
