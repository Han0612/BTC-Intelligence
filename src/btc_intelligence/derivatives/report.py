"""Read-only, consistent WAL snapshot. Empty windows are not measurements."""

import json
from collections import Counter
from math import ceil
from . import now
from .preflight import percentiles
from .service import LIMIT

WINDOWS = (1, 5, 15, 60, 1440)


def latest_row(db, ex, ch, end):
    order = "received_ms DESC" if ch == "validation" else "event_ms DESC,id DESC"
    row = db.execute(
        f"""SELECT event_ms,received_ms,stored_ms,source,payload FROM events
       WHERE exchange=? AND channel=? AND received_ms<=? ORDER BY {order} LIMIT 1""",
        (ex, ch, end),
    ).fetchone()
    if not row:
        return None
    t, r, s, src, body = row
    d = json.loads(body)
    d.pop("raw", None)
    if ch == "book":
        for key in ("bids", "asks"):
            d[key] = len(d[key])
    if ch == "ticker":
        d.pop("changed", None)
    return dict(
        event_ms=t,
        received_ms=r,
        stored_ms=s,
        source=src,
        age_ms=end - t if t else None,
        receive_delay_ms=r - t if t else None,
        write_delay_ms=s - r,
        **d,
    )


def sources(db, ex, end):
    rows = db.execute(
        """SELECT * FROM health WHERE exchange=? AND at_ms=(
      SELECT max(at_ms) FROM health WHERE exchange=? AND at_ms<=?)""",
        (ex, ex, end),
    )
    result = {}
    for row in rows:
        d = dict(row)
        key = d["channel"]
        d["age_ms"] = end - d["last_ms"] if d["last_ms"] else None
        if d["state"] != "stopped" and (
            end - d["at_ms"] > 6000 or (d["state"] == "ok" and d["age_ms"] > LIMIT[key])
        ):
            d["state"] = "stale"
        result[key] = d
    return result


def coverage(db, ex, ch, start, end):
    gaps = db.execute(
        """SELECT count(*) FROM gaps WHERE exchange=? AND channel=?
        AND start_ms<? AND coalesce(end_ms,?)>?""",
        (ex, ch, end, end, start),
    ).fetchone()[0]
    first = db.execute(
        "SELECT min(at_ms) FROM health WHERE exchange=? AND channel=? AND state='ok'", (ex, ch)
    ).fetchone()[0]
    states = db.execute(
        """SELECT count(*),sum(state!='ok') FROM health WHERE exchange=? AND channel=?
                     AND at_ms>? AND at_ms<=?""",
        (ex, ch, start, end),
    ).fetchone()
    return {
        "gaps": gaps,
        "monitored": bool(
            first
            and first <= start
            and not gaps
            and not states[1]
            and states[0] >= 0.9 * (end - start) / 2100
        ),
    }


def snapshot(db, ex, end, health):
    result = {
        ch: latest_row(db, ex, ch, end)
        for ch in ("trade", "ticker", "oi", "book", "liquidation", "validation")
    }
    for ch, x in result.items():
        if x:
            x["channel_state"] = health.get(ch, {}).get("state", "unknown")
            if ch != "liquidation":
                x["current"] = (
                    x["channel_state"] == "ok" and end - (x["event_ms"] or x["received_ms"]) <= LIMIT[ch]
                )
    if result["book"] and not result["book"]["current"]:
        result["book"] = {"current": False, "last_valid_ms": result["book"]["event_ms"]}
    result["latest_flows"] = {}
    for period in (1000, 60000):
        row = db.execute(
            """SELECT segment,bucket,buy,sell,n FROM flows WHERE exchange=? AND period=?
               AND bucket+?<=? AND segment<=? ORDER BY segment DESC,bucket DESC LIMIT 1""",
            (ex, period, period, end, end),
        ).fetchone()
        if row:
            seg, bucket, buy, sell, n = row
            cvd = db.execute(
                """SELECT sum(buy-sell) FROM flows WHERE exchange=? AND period=?
                                 AND segment=? AND bucket<=?""",
                (ex, period, seg, bucket),
            ).fetchone()[0]
            result["latest_flows"][period] = dict(
                segment=seg,
                bucket_ms=bucket,
                n=n,
                buy=buy,
                sell=sell,
                delta=buy - sell,
                cvd=cvd,
                partial_start=seg > bucket,
            )
    result["ratios"] = {}
    for ch in ("accounts", "top_accounts", "top_positions", "taker_ratio"):
        row = db.execute(
            """SELECT event_ms,json_extract(payload,'$.ratio') FROM events
                   WHERE channel=? AND exchange=? AND event_ms<=? AND received_ms<=?
                   ORDER BY event_ms DESC LIMIT 1""",
            (ch, ex, end, end),
        ).fetchone()
        if row:
            result["ratios"][ch] = dict(event_ms=row[0], ratio=row[1])
    if result["oi"]:
        t = result["oi"]["event_ms"]
        deltas = {}
        for m in WINDOWS[:-1]:
            at = t - 60000 * m
            base = db.execute(
                """SELECT event_ms,json_extract(payload,'$.btc') FROM events
              WHERE exchange=? AND channel='oi' AND event_ms BETWEEN ? AND ? AND received_ms<=?
              ORDER BY event_ms DESC LIMIT 1""",
                (ex, at - 15000, at, end),
            ).fetchone()
            deltas[m] = dict(base_ms=base[0], btc=result["oi"]["btc"] - base[1]) if base else None
        result["oi"]["change"] = deltas
    for ch, field in (("trade", "flow_5m"), ("liquidation", "observed_liquidations")):
        wins = {}
        for m in (5,) if ch == "trade" else WINDOWS:
            start = end - 60000 * m
            data = coverage(db, ex, ch, start, end)
            groups = db.execute(
                """SELECT json_extract(payload,'$.side'),count(*),
                 sum(json_extract(payload,'$.btc')),sum(json_extract(payload,'$.estimated_usdt')),
                 max(event_ms) FROM events WHERE exchange=? AND channel=?
                 AND event_ms>? AND event_ms<=? AND received_ms<=? GROUP BY 1""",
                (ex, ch, start, end, end),
            )
            data["end_ms"] = end
            data["observed"] = {
                s: dict(n=n, btc=q, estimated_usdt=v, last_ms=t) for s, n, q, v, t in groups
            }
            if ch == "trade":
                buy, sell = [data["observed"].get(k, {}).get("btc") for k in ("BUY", "SELL")]
                data["delta_btc"] = buy - sell if buy is not None and sell is not None else None
                data["ratio"] = buy / sell if buy is not None and sell else None
            else:
                data["coverage"] = "partial_snapshot" if ex == "binance" else "public_allLiquidation"
            wins[m] = data
        result[field] = wins if ch != "trade" else wins[5]
    return result


def availability(db, ex, start, end):
    result = {}
    for ch in LIMIT:
        rows = db.execute(
            """SELECT at_ms,state,attempts,success,errors,messages,duplicates
          FROM health WHERE exchange=? AND channel=? AND at_ms BETWEEN ? AND ? ORDER BY at_ms""",
            (ex, ch, start, end),
        ).fetchall()
        if not rows:
            continue
        ok = 0
        for i, row in enumerate(rows):
            following = rows[i + 1][0] if i + 1 < len(rows) else end
            if row[1] == "ok":
                ok += min(following - row[0], 4000)
        # Counters restart on every invocation. Include only changes inside this window.
        previous = db.execute(
            """SELECT attempts,success,errors,messages,duplicates,state FROM health
            WHERE exchange=? AND channel=? AND at_ms<? ORDER BY at_ms DESC LIMIT 1""",
            (ex, ch, start),
        ).fetchone()
        prev = list(previous[:5]) if previous and previous[5] != "stopped" else [0] * 5
        counts = [0] * 5
        for row in rows:
            values = list(row[2:])
            for i, x in enumerate(values):
                counts[i] += x - prev[i] if x >= prev[i] else x
            prev = values if row[1] != "stopped" else [0] * 5
        attempts, success, errors, messages, dups = counts
        result[ch] = dict(
            ok_ms=ok,
            availability=round(ok / max(1, end - start), 6),
            success=success,
            attempts=attempts,
            success_rate=success / attempts if attempts else None,
            errors=errors,
            messages=messages,
            duplicates=dups,
        )
    return result


def distribution(counter):
    total = sum(counter.values())
    if not total:
        return None
    ranks = [ceil(total * x / 100) for x in (50, 95, 99)]
    result = []
    count = 0
    for value, n in sorted(counter.items()):
        count += n
        while len(result) < 3 and count >= ranks[len(result)]:
            result.append(value)
    return result


def stats(db, ex, start, end):
    counts = {
        k: n
        for k, n in db.execute(
            """SELECT channel,count(*) FROM events
        WHERE exchange=? AND received_ms BETWEEN ? AND ? GROUP BY channel""",
            (ex, start, end),
        )
    }
    lat = {}
    for ch in counts:
        if ch not in ("trade", "book", "liquidation", "ticker", "oi"):
            continue
        rows = db.execute(
            """SELECT received_ms-event_ms,stored_ms-received_ms
            FROM events WHERE exchange=? AND channel=? AND received_ms BETWEEN ? AND ?""",
            (ex, ch, start, end),
        )
        recv, write = Counter(), Counter()
        for lag, commit in rows:
            recv[lag] += 1
            write[commit] += 1
        lat[ch] = dict(
            receive_ms=distribution(recv),
            write_ms=distribution(write),
            negative=sum(n for lag, n in recv.items() if lag < 0),
        )
    checks = list(
        db.execute(
            """SELECT abs(json_extract(payload,'$.delta_bp')),
       abs(json_extract(payload,'$.ws_ms')-received_ms) FROM events
       WHERE exchange=? AND channel='validation' AND received_ms BETWEEN ? AND ?""",
            (ex, start, end),
        )
    )
    sample = dict(
        n=len(checks),
        abs_mark_bp=percentiles([x[0] for x in checks]),
        pair_age_ms=percentiles([x[1] for x in checks]),
    )
    gaps = [
        dict(x)
        for x in db.execute(
            """SELECT * FROM gaps WHERE exchange=? AND detected_ms
        BETWEEN ? AND ? ORDER BY id""",
            (ex, start, end),
        )
    ]
    periods = {}
    for ch in ("kline", "oi_5m", "accounts", "top_accounts", "top_positions", "taker_ratio"):
        step = 60000 if ch == "kline" else 300000
        n, lo, hi = db.execute(
            """SELECT count(*),min(event_ms),max(event_ms) FROM events
           WHERE exchange=? AND channel=? AND event_ms BETWEEN ? AND ?""",
            (ex, ch, start, end),
        ).fetchone()
        if n:
            expected = (hi - lo) // step + 1
            periods[ch] = dict(
                rows=n, first=lo, last=hi, missing=expected - n, missing_rate=(expected - n) / expected
            )
    first = db.execute("SELECT min(at_ms) FROM health WHERE exchange=?", (ex,)).fetchone()[0]
    measured = max(start, first or start)
    return dict(
        inserted=counts,
        latency=lat,
        rest_vs_ws=sample,
        availability_start_ms=measured,
        availability=availability(db, ex, measured, end),
        gaps=gaps,
        regular_series=periods,
    )


def report(db, op, exchanges, hours, run_start=None):
    db.execute("BEGIN")
    end = now()
    start = end - int(hours * 3600000)
    run = db.execute(
        (
            "SELECT * FROM runs WHERE start_ms=?"
            if run_start
            else "SELECT * FROM runs ORDER BY start_ms DESC LIMIT 1"
        ),
        (run_start,) if run_start else (),
    ).fetchone()
    if run_start:
        if not run:
            raise ValueError("unknown run")
        start, end = run_start, run["end_ms"] or end
    out = dict(start_ms=start, end_ms=end, run=dict(run) if run else None)
    for ex in exchanges:
        health = sources(db, ex, end)
        data = out[ex] = {}
        if op in ("sources", "status", "report"):
            data["health"] = health
        if op in ("latest", "report"):
            data["latest"] = snapshot(db, ex, end, health)
        if op in ("stats", "report"):
            data.update(stats(db, ex, start, end))
    if op in ("status", "stats", "report"):
        out["integrity"] = db.execute("PRAGMA quick_check").fetchone()[0]
        if run:
            a = db.execute(
                "SELECT * FROM resources WHERE run=? ORDER BY at_ms LIMIT 1", (run[0],)
            ).fetchone()
            b = db.execute(
                "SELECT * FROM resources WHERE run=? ORDER BY at_ms DESC LIMIT 1", (run[0],)
            ).fetchone()
            if a and b:
                out["resources"] = dict(
                    peak_rss_bytes=b[3],
                    growth_bytes=b[4] - a[4],
                    disk_bytes=b[4],
                    cpu_pct=(b[2] - a[2]) * 100000 / max(1, b[1] - a[1]),
                )
    db.rollback()
    return out
