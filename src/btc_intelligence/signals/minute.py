"""Immutable minute inputs, ordered by exchange event time with a separate availability cutoff."""

import json, math
from types import SimpleNamespace
from collections import Counter
from statistics import mean
from ..derivatives.market import Market, equivalent
from ..derivatives.service import LIMIT
from ..derivatives.okx import delivery
from . import MIN, WATER, WAIT, VENUES


def coverage(db, e, ch, a, b):
    rows = db.execute(
        """SELECT at_ms,state FROM health WHERE exchange=? AND channel=?
        AND at_ms BETWEEN ? AND ? ORDER BY at_ms""",
        (e, ch, a - 4000, b + WATER),
    ).fetchall()
    gaps = db.execute(
        """SELECT start_ms,CASE WHEN end_ms<=? THEN end_ms END,reason FROM gaps
          WHERE exchange=? AND channel=? AND detected_ms<=? AND start_ms<? AND (end_ms IS NULL OR end_ms>?)""",
        (b + WATER, e, ch, b + WATER, b, a),
    ).fetchall()
    view = SimpleNamespace(health={(e, ch): rows}, gaps={(e, ch): gaps})
    seen = Market.observed(view, e, ch, a, b)
    last = rows[-1] if rows else None
    state = last[1] if last and b - last[0] <= 4000 else "stale" if last else "unmonitored"
    if any(not end for _, end, _ in gaps):
        state = "gap"
    return dict(**seen, state=state, ratio=seen["observed_ms"] / (b - a))


def events(db, e, ch, a, b, since, *, one=False):
    sym = "BTC-USDT-SWAP" if e == "okx" else "BTCUSDT"
    stmt = """SELECT event_ms,received_ms,stored_ms,source,payload,identity FROM events
      WHERE exchange=? AND channel=? AND symbol=? AND instrument_type='linear_perpetual'
      AND event_ms>=? AND event_ms<? AND received_ms BETWEEN ? AND ? AND stored_ms BETWEEN ? AND ?
      AND stored_ms>=received_ms AND event_ms<=received_ms+3000 ORDER BY event_ms """
    stmt += "DESC,id DESC LIMIT 1" if one else "ASC,id ASC"
    for t, r, s, src, p, key in db.execute(
        stmt, (e, ch, sym, a, b, since, b + WATER, since, b + WATER)
    ):
        yield t, r, s, src, json.loads(p), key


def point(db, e, ch, b, since, ttl=None):
    ttl = ttl or LIMIT[ch]
    row = next(events(db, e, ch, b - ttl, b, since, one=True), None)
    if not row:
        return None
    t, r, s, src, x, key = row
    if b - r > ttl:
        return None
    x.pop("raw", None)
    x.pop("changed", None)
    return dict(x, event_ms=t, received_ms=r, stored_ms=s, source=src, age_ms=b - t)


def add_bucket(bins, p, q, value, size):
    k = str(math.floor(p / size) * size)
    pair = bins.setdefault(k, [0.0, 0.0])
    pair[0] += q
    pair[1] += value


def trades(rows, size):
    bins = {}
    buy = sell = bu = su = 0.0
    biggest = last = None
    n = 0
    for t, r, s, src, x, key in rows:
        q, p = x["btc"], x["price"]
        amount = float(x["amount"])
        if not (
            0 < amount < math.inf
            and 0 < q < math.inf
            and 0 < p < math.inf
            and math.isclose(amount, q * p, rel_tol=1e-8)
        ) or x["side"] not in ("BUY", "SELL"):
            return None
        if x["side"] == "BUY":
            buy += q
            bu += amount
        else:
            sell += q
            su += amount
        add_bucket(bins, p, q, amount, size)
        n += 1
        if not biggest or amount > biggest["usdt"]:
            biggest = dict(
                usdt=amount,
                btc=q,
                price=p,
                event_ms=t,
                kind=x["kind"],
                side=x["side"],
                identity=key,
            )
        last = (t, r, s, src, p, x.get("clock_id"))
    if not n:
        return None
    t, r, s, src, p, clock = last
    return dict(
        buy_btc=buy,
        sell_btc=sell,
        buy_usdt=bu,
        sell_usdt=su,
        notional_usdt=bu + su,
        bins=bins,
        largest=biggest,
        records=n,
        price=p,
        event_ms=t,
        received_ms=r,
        stored_ms=s,
        source=src,
        clock_id=clock,
    )


def depth(rows, e, b, c):
    hits = Counter()
    imbalances = []
    last = None
    for t, r, s, src, x, _ in rows:
        n = min(len(x["bids"]), len(x["asks"]))
        if not -1 <= x["imbalance"] <= 1 or any(
            p <= 0 or q <= 0 for side in ("bids", "asks") for p, q in x[side]
        ):
            return None
        if n < dict(binance=20, bybit=50, okx=50)[e] or not 0 < x["bid"] < x["ask"]:
            return None
        mid = (x["bid"] + x["ask"]) / 2
        imbalances.append(x["imbalance"])
        for side in ("bids", "asks"):
            buckets = Counter()
            for p, q in x[side]:
                buckets[math.floor(p / c["bucket"]) * c["bucket"]] += q
            total = sum(buckets.values())
            for k, v in buckets.items():
                if v >= total * c["wall_share"]:
                    hits[side, k] += 1
        last = dict(
            source=src,
            event_ms=t,
            received_ms=r,
            stored_ms=s,
            levels=n,
            mid=mid,
            bid=x["bid"],
            ask=x["ask"],
            bands=x["bands_bp"],
            clock_id=x.get("clock_id"),
        )
    if not last or b - min(t, r) > LIMIT["book"]:
        return None
    last.update(
        samples=len(imbalances),
        imbalance=mean(imbalances),
        age_ms=b - t,
        zones=[
            dict(
                side=side,
                lower=k,
                distance_bp=((k + c["bucket"] / 2) / mid - 1) * 10000,
                observed_seconds=v,
                frequency=v / len(imbalances),
            )
            for (side, k), v in hits.items()
            if v / len(imbalances) >= c["wall_frequency"] and len(imbalances) >= c["book_samples"]
        ],
    )
    return last


def minute(db, e, b, since, c):
    a = b - MIN
    h = {
        ch: coverage(db, e, ch, a, b)
        for ch in (
            "trade",
            "liquidation",
            "book",
            "oi",
            "ticker",
            "funding",
            "mark",
            "index",
            "accounts",
            "top_accounts",
            "top_positions",
        )
        if ch not in {"funding", "mark", "index"} or e == "okx"
    }

    def good(ch, strict=False):
        v = h[ch]
        return v["state"] == "ok" and (v["complete"] if strict else v["ratio"] >= c["coverage"])

    witness = db.execute(
        "SELECT at_ms FROM health WHERE exchange=? AND channel='trade' AND at_ms>? AND at_ms<=? AND state!='stopped' LIMIT 1",
        (e, b + WATER, b + WAIT),
    ).fetchone()
    out = dict(health=h, witness=witness[0] if witness else None)
    if not witness:
        return out

    def stream(ch):
        return events(db, e, ch, a, b, since)

    if good("trade", True):
        flow = trades(stream("trade"), c["bucket"])
        if flow and b - min(flow["event_ms"], flow["received_ms"]) <= LIMIT["trade"]:
            flow["age_ms"] = b - flow["event_ms"]
            out["trade"] = flow
    k = point(db, e, "kline", b, since, MIN)
    if k and k["event_ms"] == a and k.get("closed", True) and k["received_ms"] >= b - 1000:
        out["candle"] = k
    if good("liquidation", True):
        liq = {side: dict(btc=0.0, estimated_usdt=0.0, events=0) for side in ("LONG", "SHORT")}
        for t, r, s, src, x, _ in stream("liquidation"):
            if e == "okx" and (
                delivery(r - t) != "realtime_candidate"
                or x.get("delivery", "realtime_candidate") != "realtime_candidate"
            ):
                continue
            if x.get("side") not in liq or not (
                0 < x["btc"] < math.inf and 0 < x["estimated_usdt"] < math.inf
            ):
                liq = None
                break
            d = liq[x["side"]]
            d["btc"] += x["btc"]
            d["estimated_usdt"] += x["estimated_usdt"]
            d["events"] += 1
        out["liquidation"] = liq
    if good("book", True):
        out["book"] = depth(stream("book"), e, b, c)
    if good("oi", True):
        oi = point(db, e, "oi", b, since)
        if oi and 0 < oi["btc"] < math.inf and (not oi.get("mark_ms") or oi["mark_ms"] < b):
            out["oi"] = oi
    tick = point(db, e, "ticker", b, since) if good("ticker") else None
    for ch in ("mark", "index", "funding"):
        src = (
            point(db, e, ch, b, since) if e == "okx" and good(ch) else tick if e != "okx" else None
        )
        if src:
            info = {
                k: src.get(k)
                for k in ("source", "event_ms", "received_ms", "stored_ms", "age_ms", "clock_id")
            }
            if ch == "funding":
                if (
                    equivalent(src) is not None
                    and math.isfinite(equivalent(src))
                    and (src.get("next_ms") or 0) > b
                ):
                    out[ch] = dict(
                        info,
                        rate=src["rate"],
                        interval_h=src["interval_h"],
                        next_ms=src["next_ms"],
                        equivalent=equivalent(src),
                    )
            elif src.get(ch) and 0 < src[ch] < math.inf:
                out[ch] = dict(info, price=src[ch])
    out["ratios"] = {
        ch: point(db, e, ch, b, since)
        for ch in ("accounts", "top_accounts", "top_positions")
        if good(ch)
    }
    out["settled"] = point(db, e, "settled", b, since, 7 * 1440 * MIN)
    clock = db.execute(
        "SELECT id,state,recv_ms,offset_ms FROM clocks WHERE exchange=? AND recv_ms<=? ORDER BY recv_ms DESC LIMIT 1",
        (e, b + WATER),
    ).fetchone()
    out["clock"] = dict(clock) if clock else None
    if clock and b - clock["recv_ms"] > LIMIT["clock"]:
        out["clock"]["state"] = "stale"
    return out
