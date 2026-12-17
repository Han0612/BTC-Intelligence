"""Forward event studies on immutable closes. No price information enters rule evaluation."""

from statistics import median, mean
from collections import Counter, defaultdict
from math import sqrt
import json
from . import MIN, WATER, encode
from .engine import now


def outcome(prices, entry, h, ex, d, last):
    if entry + h * MIN > last:
        return dict(status="PENDING")
    path = []
    for t in range(entry, entry + (h + 1) * MIN, MIN):
        if not ex or any(e not in prices.get(t, {}) for e in ex):
            return dict(status="UNAVAILABLE")
        path.append(median(prices[t][e] for e in ex))
    moves = [p / path[0] - 1 for p in path]
    oriented = [x * d for x in moves]
    return dict(
        status="VALID",
        entry_ms=entry,
        entry=path[0],
        sources=ex,
        return_rate=moves[-1],
        absolute=abs(moves[-1]),
        amplitude=max(moves) - min(moves),
        mfe=max(oriented) if d else None,
        mae=min(oriented) if d else None,
        hit=d * moves[-1] > 0 if d else None,
    )


def describe(items, minimum):
    if not items:
        return dict(n=0, status="INSUFFICIENT_EVIDENCE")
    values = sorted(v["return_rate"] for v in items)
    hits = [v["hit"] for v in items if v["hit"] is not None]
    n = len(hits)
    ci = None
    if hits:
        p = mean(hits)
        z = 1.96
        ci = [
            (p + z * z / (2 * n) + s * z * sqrt((p * (1 - p) + z * z / (4 * n)) / n))
            / (1 + z * z / n)
            for s in (-1, 1)
        ]
    return dict(
        n=len(values),
        status="INSUFFICIENT_EVIDENCE" if len(values) < minimum else "DESCRIPTIVE_ONLY",
        mean=mean(values),
        median=median(values),
        p10=values[int((len(values) - 1) * 0.1)],
        p90=values[int((len(values) - 1) * 0.9)],
        mean_absolute=mean(x["absolute"] for x in items),
        mean_range=mean(x["amplitude"] for x in items),
        hit_rate=mean(hits) if n else None,
        directional_n=n,
        wilson95=ci,
    )


def delayed_gaps(db, start, last):
    """For post-decision audit only. Never fed to the classifier."""
    if db is None:
        return {}
    flagged = defaultdict(set)
    for exchange, channel, a, end, detected in db.execute(
        """SELECT exchange,channel,start_ms,end_ms,detected_ms FROM gaps
           WHERE start_ms < ? AND (end_ms IS NULL OR end_ms > ?)
           AND channel IN ('trade','oi','book','liquidation','ticker','mark','index','funding')""",
        (last, start - MIN),
    ):
        first = max(start, (a // MIN + 1) * MIN)
        for boundary in range(first, min(last + 1, detected - WATER, (end or last) + MIN), MIN):
            flagged[boundary].add((exchange, channel))
    return {t: sorted(v) for t, v in flagged.items()}


def evaluate(out, c, db=None):
    prices = {}
    availability = {}
    mode = out.execute("select mode from meta").fetchone()[0]
    for b, body, available in out.execute("select b,body,available from minutes order by b"):
        availability[b] = available
        prices[b] = {e: r["trade"]["price"] for e, r in json.loads(body).items() if r.get("trade")}
    if not prices:
        raise ValueError("empty store")
    start, last = min(prices), max(prices)

    late = delayed_gaps(db, start, last)
    reviewed = {t: dict(v) for t, v in prices.items()}
    for t, channels in late.items():
        for e, ch in channels:
            if ch == "trade" and t in reviewed:
                reviewed[t].pop(e, None)

    def split(t):
        fraction = (t - start) / max(1, last + MIN - start)
        return "development" if fraction < 0.6 else "calibration" if fraction < 0.8 else "holdout"

    rows = out.execute(
        """select s.b,s.n,s.type,s.id,s.direction,s.body,json_extract(d.body,'$.market_state')
        from signals s join decisions d on s.b=d.b and s.n=d.n where s.alert=1 and s.b<=? order by s.b,s.n,s.type""",
        (last,),
    )
    counts = {
        k: dict(raw=r, events=v)
        for k, r, v in out.execute(
            "select type,count(*),sum(alert) from signals where lifecycle!='END' and b<=? group by type",
            (last,),
        )
    }
    observations = []
    occupied = {}
    groups = defaultdict(list)
    baseline = {}
    for b, n, name, key, d, body, state in rows:
        signal = json.loads(body)
        phase = signal["phase"]
        # Leave enough time that the final accepted trade (max age 15s)
        # at the entry close must postdate publication.
        known = signal["detected_at"] if mode == "point_in_time_replay" else availability[b]
        entry = ((known or b) + 15000) // MIN * MIN + MIN
        ex = sorted(prices[b]) if known else []
        if len(ex) < c["sources"]:
            ex = []
        label = name + ("/" + phase if phase else "")
        invalid = any(
            b - n * MIN <= t <= b and any(e in signal["included_sources"] for e, ch in channels)
            for t, channels in late.items()
        )
        for h in c["horizons"]:
            result = (
                dict(status="UNAVAILABLE", reason="late_gap_review")
                if invalid
                else outcome(reviewed, entry, h, ex, d, last)
            )
            group = (label, n, h)
            end = entry + h * MIN
            overlap = entry < occupied.get(group, 0)
            partition = split(b)
            if result["status"] == "VALID" and not overlap:
                occupied[group] = end
            crosses = split(end) != partition
            x = dict(
                id=key,
                b=b,
                type=label,
                minutes=n,
                horizon=h,
                state=state,
                direction=d,
                partition=partition,
                crosses_split=crosses,
                overlap=overlap,
                **result,
            )
            observations.append(x)
            groups[label, h].append(x)
            groups[label, n, state, h].append(x)
            if not crosses:
                groups[label, n, state, h, partition].append(x)
            if ex:
                signature = ",".join(ex) + "/" + str(h) + "/" + str(d)
                if signature not in baseline:
                    samples = [
                        outcome(reviewed, t, h, ex, d, last)
                        for t in range(start, last + 1, h * MIN)
                    ]
                    baseline[signature] = describe(
                        [z for z in samples if z["status"] == "VALID"], c["min_outcomes"]
                    )
                x["benchmark"] = signature
    stats = {}
    for g, items in groups.items():
        chosen = []
        until = 0
        for x in items:
            if x["status"] != "VALID" or x["overlap"] or x["entry_ms"] < until:
                continue
            chosen.append(x)
            until = x["entry_ms"] + x["horizon"] * MIN
        stats["|".join(map(str, g))] = dict(
            counts=dict(Counter(x["status"] for x in items)),
            nonoverlap=describe(chosen, c["min_outcomes"]),
        )
    report = dict(
        start=start,
        end=last,
        mode=mode,
        config_hash=c["hash"],
        rule_version=c["version"],
        counts=counts,
        statistics=stats,
        benchmarks=baseline,
        late_gap_review={str(t): pairs for t, pairs in late.items()},
        observations=observations,
    )
    previous = out.execute("select body from research order by created desc limit 1").fetchone()
    serialized = encode(report)
    if not previous or previous[0] != serialized:
        with out:
            out.execute("insert into research values(?,?)", (now(), serialized))
    return report
