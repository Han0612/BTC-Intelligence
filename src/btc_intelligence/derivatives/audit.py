"""Quality measures over a requested window, including unobserved edges."""

import json
from collections import Counter, defaultdict
from .rest import HISTORY


def exists(db, name):
    return bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    )


def regular(db, ex, start, end):
    out = {}
    for ch, (_, step, _) in HISTORY[ex].items():
        if not step:
            continue
        # Only complete candles. Other fixed series are instants on the UTC grid.
        first = (start + step - 1) // step * step
        last = (end - step if ch == "kline" else end - 1) // step * step
        actual = {
            r[0]
            for r in db.execute(
                """SELECT event_ms FROM events WHERE exchange=? AND channel=?
                 AND event_ms BETWEEN ? AND ? AND received_ms<=?""",
                (ex, ch, first, last, end),
            )
        }
        expected = range(first, last + 1, step)
        missing = [t for t in expected if t not in actual]
        intervals = []
        for t in missing:
            if intervals and t == intervals[-1][1]:
                intervals[-1][1] += step
            else:
                intervals.append([t, t + step])
        latest = max(actual, default=None)
        low = min(actual, default=None)
        out[ch] = dict(
            expected=len(expected),
            rows=len(expected) - len(missing),
            missing=len(missing),
            unrecovered=len(missing),
            missing_rate=len(missing) / len(expected) if expected else None,
            first=low,
            last=latest,
            age_ms=end - latest if latest else None,
            leading=sum(t < low for t in missing) if low else None,
            internal=sum(low < t < latest for t in missing) if low else None,
            trailing=sum(t > latest for t in missing) if latest else None,
            missing_ranges=intervals,
        )
    return out


def summary(db, ex, start, end):
    if not exists(db, "rest_audit"):
        return {"rest": None, "clock": None}
    endpoints = defaultdict(Counter)
    for k, status, amount in db.execute(
        """SELECT endpoint,status,count(*) FROM rest_audit
                  WHERE exchange=? AND at_ms BETWEEN ? AND ? GROUP BY 1,2""",
        (ex, start, end),
    ):
        endpoints[k][status] = amount
    rest = {
        k: dict(counts=dict(c), requests=sum(c.values()), success_rate=c["ok"] / sum(c.values()))
        for k, c in endpoints.items()
    }
    http = {
        str(status or "transport"): n
        for status, n in db.execute(
            """SELECT json_extract(detail,'$.http'),count(*) FROM rest_audit
            WHERE exchange=? AND at_ms BETWEEN ? AND ? GROUP BY 1""",
            (ex, start, end),
        )
    }
    rows = db.execute(
        """SELECT * FROM clocks WHERE exchange=? AND recv_ms BETWEEN ? AND ? ORDER BY id""",
        (ex, start, end),
    ).fetchall()
    pauses = []
    max_lag = max_pending = max_flush = 0
    for row in db.execute(
        "SELECT details FROM diagnostics WHERE exchange=? AND at_ms BETWEEN ? AND ?",
        (ex, start, end),
    ):
        data = json.loads(row[0])
        max_lag = max(max_lag, data["loop_lag_ms"])
        max_pending = max(max_pending, data["max_pending"])
        max_flush = max(max_flush, data["max_flush_ms"])
        if data["pause"]:
            pauses.append(data["pause"])
    return dict(
        rest=rest,
        http=http,
        clock=dict(
            samples=len(rows),
            trusted=sum(r["state"] == "trusted" for r in rows),
            last=dict(rows[-1]) if rows else None,
        ),
        interruptions=pauses,
        loop_lag_ms=max_lag,
        peak_queue=max_pending,
        max_flush_ms=max_flush,
    )


def network_evidence(db, start, end):
    # Independent positive connectivity witness: both venues delivered live
    # market updates recently. Never infer external outage from silence alone.
    stamps = defaultdict(set)
    for ex, t in db.execute(
        """SELECT exchange,at_ms FROM health WHERE at_ms BETWEEN ? AND ?
              AND channel IN ('trade','ticker','book') AND state='ok'
              AND at_ms-last_ms BETWEEN 0 AND 3000""",
        (start, end),
    ):
        stamps[t].add(ex)
    return {t for t, venues in stamps.items() if len(venues) == 2}


def intervals(db, ex, ch, start, end):
    return db.execute(
        """SELECT start_ms,end_ms,reason FROM gaps WHERE exchange=? AND channel=?
                  AND start_ms<? AND coalesce(end_ms,?)>? AND detected_ms<=? ORDER BY id""",
        (ex, ch, end, end, start, end),
    ).fetchall()


def uptime(rows, start, end, witness, drills=(), sleep=()):
    total = Counter()
    missing = []

    def down(left, right):
        if right <= left:
            return
        if missing and missing[-1][1] == left:
            missing[-1][1] = right
        else:
            missing.append([left, right])

    def overlap(a, b, windows):
        return sum(max(0, min(b, y) - max(a, x)) for x, y in windows)

    cursor = start
    for i, row in enumerate(rows):
        t, state = row[:2]
        if t > cursor:
            down(cursor, t)
        until = min(rows[i + 1][0] if i + 1 < len(rows) else end, t + 4000)
        ms = max(0, until - t)
        cursor = until
        # A confirmed disconnect overrides an older positive sample until
        # the first valid trade. Keep the original sampling estimate separately.
        forced = 0
        if state == "ok":
            forced = overlap(t, until, drills)
            total["sampled_during_drill"] += forced
            total["ok"] += ms - forced
            for x, y in drills:
                down(max(t, x), min(until, y))
        else:
            down(t, until)
        total[state if state != "ok" else "live"] += ms
        if t in witness:
            total["normal"] += ms
            if state == "ok":
                total["normal_ok"] += ms - forced
    down(cursor, end)

    tested = overlap(start, end, drills)
    drill_down = sum(overlap(a, b, drills) for a, b in missing)
    natural = missing.copy()
    for x, y in drills:
        natural = [(l, r) for a, b in natural for l, r in ((a, min(b, x)), (max(a, y), b)) if r > l]
    # A sampling boundary after a drill isn't a second, natural reconnection.
    recoveries = [b - a for a, b in missing if a > start and b < end and not overlap(a, b, drills)]
    duration = end - start
    # No exclusion from total. Non-reporting and stopped time never count as OK.
    unsampled = duration - sum(total[k] for k in set(r[1] for r in rows) if k != "ok") - total["ok"]
    return dict(
        ok_ms=total["ok"],
        availability=round(total["ok"] / max(1, duration), 6),
        dual_feed_witness_ms=total["normal"],
        witnessed_availability=total["normal_ok"] / total["normal"] if total["normal"] else None,
        drill_ms=tested,
        drill_sampled_availability=total["sampled_during_drill"] / tested if tested else None,
        drill_availability=1 - drill_down / tested if tested else None,
        external_device_ms=overlap(start, end, sleep) if sleep else None,
        external_network_ms=None,
        application_fault_ms=None,
        invalid_ms=total["invalid"],
        restricted_ms=total["restricted"],
        stale_ms=total["stale"],
        unmonitored_ms=unsampled + total["stopped"] - total["sampled_during_drill"],
        unavailable_ms=duration - total["ok"],
        longest_natural_ms=max((b - a for a, b in natural), default=0),
        recoveries=len(recoveries),
        recovery_ms=recoveries,
        unavailable_ranges=missing,
    )


def sleep_evidence(start, end):
    import datetime
    import re
    import subprocess
    import sys

    if sys.platform != "darwin":
        return []
    try:
        log = subprocess.check_output(
            ["/usr/bin/pmset", "-g", "log"], timeout=5, text=True, errors="replace"
        )
    except (OSError, subprocess.SubprocessError):
        return []
    windows = []
    for line in log.splitlines():
        m = re.match(r"^(.{19} [+-]\d{4})\s+Sleep\s+Entering Sleep.*?\s(\d+) secs", line)
        if not m:
            continue
        t = int(datetime.datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S %z").timestamp() * 1000)
        stop = t + int(m[2]) * 1000
        if t < end and stop > start:
            windows.append([max(start, t), min(stop, end)])
    return windows
