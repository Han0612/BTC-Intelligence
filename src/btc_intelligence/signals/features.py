from statistics import median, mean
from ..derivatives.market import flows, oi_change, ratio, COVER
from . import MIN, VENUES


def baseline(values, n):
    if len(values) < n:
        return dict(status="BASELINE_INSUFFICIENT", n=len(values))
    center = median(values)
    return dict(
        status="VALID", n=len(values), median=center, mad=median(abs(x - center) for x in values)
    )


def abnormal(v, b, multiple, floor, c):
    if b["status"] != "VALID":
        return False
    return v > max(floor, b["median"] * multiple, b["median"] + c["mad_factor"] * 1.4826 * b["mad"])


def profile(bins, width, price):
    if not bins:
        return None
    items = sorted((int(k), q, u) for k, (q, u) in bins.items())
    poc = max(items, key=lambda x: x[1])[0]
    ordered = sorted(q for _, q, _ in items)
    hi, lo = ordered[int((len(items) - 1) * 0.75)], ordered[int((len(items) - 1) * 0.25)]
    high = [k for k, q, _ in items if q >= hi]
    return dict(
        bucket_usdt=width,
        bins=items,
        poc=poc,
        hvn=high,
        lvn=[k for k, q, _ in items if q <= lo and q < hi],
        support_candidate=max((k for k in high if k + width <= price), default=None),
        resistance_candidate=min((k for k in high if k > price), default=None),
    )


def profile_sum(rows, width, price):
    bins = {}
    for x in rows:
        for k, (q, u) in x["bins"].items():
            z = bins.setdefault(k, [0.0, 0.0])
            z[0] += q
            z[1] += u
    return profile(bins, width, price)


def join_flow(series, exs, c):
    items = {}
    for e in exs:
        rows = [r[e]["trade"] for r in series]
        x = flows(rows)
        x.update(
            buy_usdt=sum(v["buy_usdt"] for v in rows),
            sell_usdt=sum(v["sell_usdt"] for v in rows),
            imbalance=ratio(x["delta_btc"], x["total_btc"]),
            largest=max((v["largest"] for v in rows), key=lambda v: v["usdt"]),
            profile=profile_sum(rows, c["bucket"], rows[-1]["price"]),
        )
        items[e] = x
    if not items:
        return None
    f = flows(list(items.values()))
    normalized = ratio(f["delta_btc"], f["total_btc"])
    f.update(
        buy_usdt=sum(v["buy_usdt"] for v in items.values()),
        sell_usdt=sum(v["sell_usdt"] for v in items.values()),
        by_exchange=items,
        imbalance=normalized,
        cvd_btc=f["delta_btc"],
        contributions={e: ratio(v["total_btc"], f["total_btc"]) for e, v in items.items()},
        agreement=mean(int(v["delta_btc"] * f["delta_btc"] > 0) for v in items.values()),
        profile=profile_sum(
            [r[e]["trade"] for r in series for e in exs],
            c["bucket"],
            median(series[-1][e]["trade"]["price"] for e in exs),
        ),
    )
    return f


def cohort(rows, ch):
    return [e for e in VENUES if rows and all(r[e].get(ch) for r in rows)]


def structure(rows, exs):
    if not exs:
        return None
    a, b = rows[0], rows[-1]
    rate = lambda e: b[e]["trade"]["price"] / a[e]["trade"]["price"] - 1
    start, end = [median(r[e]["trade"]["price"] for e in exs) for r in (a, b)]
    old, new = [{e: r[e]["oi"] for e in exs} for r in (a, b)]
    d = oi_change(old, new)
    d.update(
        price_return=end / start - 1,
        price_start=start,
        price_end=end,
        oi_btc=sum(x["btc"] for x in new.values()),
        oi_return=d["delta_btc"] / sum(x["btc"] for x in old.values()),
        by_exchange={
            e: dict(
                price_return=rate(e), delta_btc=new[e]["btc"] - old[e]["btc"], oi_btc=new[e]["btc"]
            )
            for e in exs
        },
    )
    return d


def samples(history, n, exs, ch, measure, lookback):
    if not exs:
        return []
    result = []
    for j in range(len(history) - n, max(-1, len(history) - lookback - 1), -n):
        block = history[j : j + n]
        if all(row[e].get(ch) for row in block for e in exs):
            result.append(measure(block, exs))
    return result


def volume(rows, exs):
    return sum(r[e]["trade"][s] for r in rows for e in exs for s in ("buy_btc", "sell_btc"))


def liquidation(rows, exs, side):
    return sum(r[e]["liquidation"][side]["btc"] for r in rows for e in exs)


def point(row, c):
    result = {}
    for name in ("trade", "mark", "index"):
        p = {e: r[name]["price"] for e, r in row.items() if r.get(name)}
        result[name] = dict(prices=p, median=median(p.values()) if len(p) >= c["sources"] else None)
    rates = {e: r["funding"]["equivalent"] for e, r in row.items() if r.get("funding")}
    weights = {e: row[e]["oi"]["btc"] for e in rates if row[e].get("oi")}
    result.update(
        rates=rates,
        weights=weights,
        weighted_8h=(
            ratio(sum(q * rates[e] for e, q in weights.items()), sum(weights.values()))
            if len(weights) >= c["sources"]
            else None
        ),
        premium={
            e: r["mark"]["price"] / r["index"]["price"] - 1
            for e, r in row.items()
            if r.get("index") and r.get("mark")
        },
    )
    result["books"] = {e: r["book"] for e, r in row.items() if r.get("book")}
    result["bands"] = {}
    for k in ("25", "50", "100"):
        v = {e: b["bands"][k] for e, b in result["books"].items() if b["bands"].get(k) is not None}
        result["bands"][k] = dict(comparable=len(v) >= c["sources"], by_exchange=v)
    return result


def features(history, n, c):
    minimum = c["baseline_n"][c["windows"].index(n)]
    now = history[-1]
    pts = point(now, c)
    count = len(history)
    rows = history[-n:] if count >= n else []
    ends = history[-n - 1 :] if count > n else []
    prev = history[:-n]
    trades = cohort(rows, "trade")
    px = cohort(ends, "trade")
    oi = cohort(ends, "oi")
    common = [e for e in px if e in oi]
    liquid = cohort(rows, "liquidation")
    all_sources = [e for e in common if e in liquid]

    def price_return(exs):
        if not exs:
            return None
        a, b = (median(r[e]["trade"]["price"] for e in exs) for r in (ends[0], ends[-1]))
        return b / a - 1

    f = join_flow(rows, trades, c)
    if f:
        f["cvd_origin"] = "window_start"
    base = {}
    look = c["history_minutes"]
    vs = samples(prev, n, trades, "trade", volume, look)
    base["volume"] = baseline(vs, minimum)
    if f:
        prior = prev[-n:]
        previous = (
            volume(prior, trades)
            if len(prior) == n and set(trades) <= set(cohort(prior, "trade"))
            else None
        )
        f["volume_change"] = f["total_btc"] / previous - 1 if previous else None
        if base["volume"]["status"] == "VALID":
            f["volume_multiple"] = ratio(f["total_btc"], base["volume"]["median"])
    liq = {}
    for side in ("LONG", "SHORT"):
        values = {
            e: {
                key: sum(r[e]["liquidation"][side][key] for r in rows)
                for key in ("btc", "events", "estimated_usdt")
            }
            for e in liquid
        }
        liq[side] = dict(
            by_exchange=values,
            btc=liquidation(rows, liquid, side) if liquid else None,
            estimated_usdt=sum(x["estimated_usdt"] for x in values.values()) if liquid else None,
            events=sum(x["events"] for x in values.values()) if liquid else None,
        )
        base[side] = baseline(
            samples(
                prev, n, liquid, "liquidation", lambda block, ex: liquidation(block, ex, side), look
            ),
            minimum,
        )
    # Sample indicative funding at non-overlapping decision boundaries, never settled rates.
    base["funding"] = {
        e: baseline(
            [r[e]["funding"]["equivalent"] for r in prev[-look:][::-n] if r[e].get("funding")],
            minimum,
        )
        for e in pts["rates"]
    }
    order = [
        e
        for e in cohort(rows, "book")
        if all(r[e]["book"]["samples"] >= c["book_samples"] for r in rows)
    ]
    sets = dict(
        price=px,
        oi=oi,
        structure=common,
        flow=trades,
        liquidation=liquid,
        squeeze=all_sources,
        book=order,
        funding=list(pts["rates"]),
    )
    coverage = {}
    for ch in ("trade", "oi", "liquidation", "book"):
        coverage[ch] = {
            e: sum(r[e]["health"][ch]["ratio"] for r in history[-n:]) / n for e in VENUES
        }
    freshness = {
        e: {k: b.get("age_ms") for k, b in v.items() if isinstance(b, dict) and "age_ms" in b}
        for e, v in now.items()
    }
    valid_fraction = {
        ch: {e: sum(bool(r[e].get(ch)) for r in history[-n:]) / n for e in VENUES}
        for ch in coverage
    }
    return dict(
        freshness_ms=freshness,
        valid_fraction=valid_fraction,
        sources=sets,
        coverage=coverage,
        point=pts,
        price_return=price_return(px),
        flow_price_return=price_return(trades) if trades and set(trades) <= set(px) else None,
        oi=structure(ends, common),
        flow=f,
        liquidation=liq,
        liquidation_scope=COVER,
        baseline=base,
        oi_only=(
            oi_change({e: ends[0][e]["oi"] for e in oi}, {e: ends[-1][e]["oi"] for e in oi})
            if oi
            else None
        ),
        books={e: mean(r[e]["book"]["imbalance"] for r in rows) for e in order},
        observed_minutes=min(count, n),
    )
