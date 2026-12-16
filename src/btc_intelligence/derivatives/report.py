"""Read-only, consistent WAL snapshot. Empty windows are not measurements."""

import json
from collections import Counter
from math import ceil
from . import now, audit, ROUTES
from .preflight import percentiles
from .service import LIMIT
from .okx import LIVE_SQL, delivery

WINDOWS = (1, 5, 15, 60, 1440)


def latest_row(db, ex, ch, end):
    order = "received_ms DESC" if ch == "validation" else "event_ms DESC,id DESC"
    row = db.execute(
        f"""SELECT event_ms,received_ms,stored_ms,source,payload FROM events
       WHERE exchange=? AND channel=? AND received_ms<=? AND {LIVE_SQL} ORDER BY {order} LIMIT 1""",
        (ex, ch, end),
    ).fetchone()
    if not row:
        return None
    t, r, s, src, body = row
    d = json.loads(body)
    d.pop("raw", None)
    ref = d.pop("clock_id", None)
    c = db.execute("SELECT * FROM clocks WHERE id=?", (ref,)).fetchone() if ref else None
    if c:
        d.update(clock_offset_ms=c["offset_ms"], clock_error_ms=c["error_ms"])
    d.update(
        corrected_ms=r - t + c["offset_ms"] if t and c else None,
        clock_trusted=bool(c),
        estimated_age_ms=end - t + c["offset_ms"] if c and t else None,
    )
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
    if audit.exists(db, "diagnostics"):
        diag = db.execute(
            "SELECT details FROM diagnostics WHERE exchange=? AND at_ms<=? ORDER BY at_ms DESC LIMIT 1",
            (ex, end),
        ).fetchone()
        if diag:
            for k, meta in json.loads(diag[0])["channels"].items():
                if k in result:
                    result[k].update(meta)
    return result


def coverage(db, ex, ch, start, end):
    gaps = len(audit.intervals(db, ex, ch, start, end))
    rows = db.execute(
        """SELECT at_ms,state FROM health WHERE exchange=? AND channel=?
                       AND at_ms BETWEEN ? AND ? ORDER BY at_ms""",
        (ex, ch, start, end),
    ).fetchall()
    prev = db.execute(
        """SELECT at_ms,state FROM health WHERE exchange=? AND channel=?
                     AND at_ms<? ORDER BY at_ms DESC LIMIT 1""",
        (ex, ch, start),
    ).fetchone()
    if prev and start - prev[0] < 4000 and (not rows or rows[0][0] > start):
        rows.insert(0, (start, prev[1]))
    u = audit.uptime(rows, start, end, set())
    return dict(
        gaps=gaps,
        monitored=not gaps and u["ok_ms"] == end - start,
        observed_ms=u["ok_ms"],
        unmonitored_ms=u["unmonitored_ms"],
    )


def snapshot(db, ex, end, health):
    result = {
        ch: latest_row(db, ex, ch, end)
        for ch in (
            "trade",
            "ticker",
            "oi",
            "book",
            "liquidation",
            "validation",
            "kline",
            *(("mark", "index", "funding") if ex == "okx" else ()),
        )
    }
    for ch, x in result.items():
        if x:
            key = "candle" if ch == "kline" and x["source"].startswith("ws") else ch
            x["channel_state"] = health.get(key, {}).get("state", "unknown")
            age = (
                x["estimated_age_ms"]
                if x["estimated_age_ms"] is not None
                else end - x["received_ms"]
            )
            x["current"] = bool(
                x["channel_state"] == "ok"
                and 0 <= age <= LIMIT[ch]
                and 0 <= end - x["received_ms"] <= LIMIT[ch]
                and (x["clock_trusted"] or x["age_ms"] is None or x["age_ms"] <= LIMIT[ch])
            )
            x["age_basis"] = "corrected" if x["clock_trusted"] else "receipt_only"
            x["last_valid_ms"] = x["event_ms"] or x["received_ms"]
            x["missing_reason"] = (
                None
                if x["current"]
                else health.get(ch, {}).get("reason")
                or (
                    "stale_or_clock_uncertain" if x["channel_state"] == "ok" else x["channel_state"]
                )
            )
    if result["book"] and not result["book"]["current"]:
        result["book"] = {
            k: v
            for k, v in result["book"].items()
            if k
            in (
                "current",
                "last_valid_ms",
                "channel_state",
                "missing_reason",
                "age_ms",
                "received_ms",
                "age_basis",
            )
        }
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
            state = health.get(ch, {}).get("state", "unknown")
            result["ratios"][ch] = dict(
                event_ms=row[0],
                ratio=row[1],
                age_ms=end - row[0],
                channel_state=state,
                current=state == "ok" and 0 <= end - row[0] <= LIMIT[ch],
            )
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
                f"""SELECT json_extract(payload,'$.side'),count(*),
                 sum(json_extract(payload,'$.btc')),sum(json_extract(payload,'$.estimated_usdt')),
                 max(event_ms) FROM events WHERE exchange=? AND channel=?
                 AND event_ms>? AND event_ms<=? AND received_ms<=? AND {LIVE_SQL} GROUP BY 1""",
                (ex, ch, start, end, end),
            )
            data["end_ms"] = end
            data["observed"] = {
                s: dict(n=n, btc=q, estimated_usdt=v, last_ms=t) for s, n, q, v, t in groups
            }
            data["window_state"] = (
                "gap"
                if data["gaps"]
                else (
                    "unmonitored"
                    if not data["observed_ms"]
                    else (
                        "partial"
                        if not data["monitored"]
                        else "observed" if data["observed"] else "monitored_zero"
                    )
                )
            )
            if ch == "trade":
                buy, sell = [data["observed"].get(k, {}).get("btc") for k in ("BUY", "SELL")]
                data["delta_btc"] = buy - sell if buy is not None and sell is not None else None
                data["ratio"] = buy / sell if buy is not None and sell else None
            else:
                data["coverage"] = "public_allLiquidation" if ex == "bybit" else "partial_snapshot"
            wins[m] = data
        result[field] = wins if ch != "trade" else wins[5]
    result["missing"] = {
        k: health.get(k, {}).get("reason") or health.get(k, {}).get("state", "unmonitored")
        for k in (*ROUTES[ex][1], "oi", "validation")
        if k in result and result[k] is None
    }
    return result


def gap_adjusted(unavailable, gaps, start, end):
    """Combine health downtime with last-valid to first-recovered intervals once."""
    intervals = list(unavailable) + [(a, b or end) for a, b, _ in gaps]
    cursor = start
    missed = 0
    for a, b in sorted((max(a, start), min(b, end)) for a, b in intervals):
        missed += max(0, b - max(cursor, a))
        cursor = max(cursor, b)
    return round(1 - missed / max(1, end - start), 6)


def availability(db, ex, start, end, sleep=()):
    witness = audit.network_evidence(db, start, end)
    result = {}
    for ch in LIMIT:
        rows = db.execute(
            """SELECT at_ms,state,attempts,success,errors,messages,duplicates
          FROM health WHERE exchange=? AND channel=? AND at_ms BETWEEN ? AND ? ORDER BY at_ms""",
            (ex, ch, start, end),
        ).fetchall()
        if not rows and ch not in (*ROUTES[ex][1], "oi"):
            continue
        drills = [
            (a, b or end)
            for a, b, reason in audit.intervals(db, ex, ch, start, end)
            if "M3 recovery drill" in reason
        ]
        u = audit.uptime(rows, start, end, witness, drills, sleep)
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
            **u,
            gap_adjusted_availability=gap_adjusted(
                u["unavailable_ranges"], audit.intervals(db, ex, ch, start, end), start, end
            ),
            # Time between last valid reception and first valid data after a failure.
            # Separate from sampled health coverage (usually a two second grid).
            drill_recovery_ms=[
                b - a
                for a, b, reason in audit.intervals(db, ex, ch, start, end)
                if "M3 recovery drill" in reason
                and b is not None
                and b <= end
                and (not rows or rows[-1][1] != "stopped" or b < rows[-1][0])
            ],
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


def stats(db, ex, start, end, sleep=()):
    offsets = (
        {r[0]: r[1] for r in db.execute("SELECT id,offset_ms FROM clocks WHERE state='trusted'")}
        if audit.exists(db, "clocks")
        else {}
    )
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
        clock_column = "json_extract(payload,'$.clock_id')" if offsets else "NULL"
        rows = db.execute(
            f"""SELECT received_ms-event_ms,stored_ms-received_ms,{clock_column}
            FROM events WHERE exchange=? AND channel=? AND received_ms BETWEEN ? AND ?""",
            (ex, ch, start, end),
        )
        recv, write = Counter(), Counter()
        adjusted = Counter()
        all_delays, classes = Counter(), Counter()
        for lag, commit, ref in rows:
            if ex == "okx" and ch == "liquidation":
                all_delays[lag] += 1
                kind = delivery(lag)
                classes[kind] += 1
                if kind != "realtime_candidate":
                    continue
            if ref in offsets:
                adjusted[round(lag + offsets[ref], 2)] += 1
            recv[lag] += 1
            write[commit] += 1
        lat[ch] = dict(
            receive_ms=distribution(recv),
            corrected_ms=distribution(adjusted),
            trusted_samples=sum(adjusted.values()),
            untrusted_samples=sum(recv.values()) - sum(adjusted.values()),
            confidence=(
                "trusted"
                if adjusted and sum(recv.values()) == sum(adjusted.values())
                else "partial" if adjusted else "untrusted"
            ),
            corrected_negative=(
                sum(n for lag, n in adjusted.items() if lag < 0) if adjusted else None
            ),
            write_ms=distribution(write),
            negative=sum(n for lag, n in recv.items() if lag < 0),
        )
        if all_delays:
            lat[ch].update(
                delivery_counts=dict(classes),
                all_receive_ms=distribution(all_delays),
                receive_scope="realtime_candidate",
            )
    checks = list(
        db.execute(
            """SELECT abs(json_extract(payload,'$.delta_bp')),
       abs(json_extract(payload,'$.ws_ms')-received_ms),
       abs(json_extract(payload,'$.ws_ms')-json_extract(payload,'$.rest_ms')) FROM events
       WHERE exchange=? AND channel='validation' AND received_ms BETWEEN ? AND ?""",
            (ex, start, end),
        )
    )
    sample = dict(
        n=len(checks),
        abs_mark_bp=percentiles([x[0] for x in checks]),
        pair_age_ms=percentiles([x[1] for x in checks]),
        event_skew_ms=percentiles([x[2] for x in checks if x[2] is not None]),
    )
    gaps = [
        dict(x)
        for x in db.execute(
            """SELECT * FROM gaps WHERE exchange=? AND detected_ms
        BETWEEN ? AND ? ORDER BY id""",
            (ex, start, end),
        )
    ]
    periods = audit.regular(db, ex, start, end)
    measured = start
    return dict(
        inserted=counts,
        latency=lat,
        rest_vs_ws=sample,
        availability_start_ms=measured,
        availability=availability(db, ex, measured, end, sleep),
        **audit.summary(db, ex, start, end),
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
    sleep = audit.sleep_evidence(start, end) if op in ("stats", "report") else []
    out["sleep_intervals"] = sleep
    for ex in exchanges:
        health = sources(db, ex, end)
        data = out[ex] = {}
        if op in ("sources", "status", "report"):
            data["health"] = health
        if op in ("latest", "report"):
            data["latest"] = snapshot(db, ex, end, health)
        if op in ("stats", "report"):
            data.update(stats(db, ex, start, end, sleep))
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
