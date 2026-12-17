"""Independent raw exchange field reconciliation. No production imports or writes."""

import sqlite3, math, json, argparse
from pathlib import Path
from statistics import median
from collections import defaultdict

M = 60000


def check(a, b):
    if not math.isclose(a, b, abs_tol=1e-8, rel_tol=1e-9):
        raise ValueError((a, b))


def read(path):
    if path.name == "btc.sqlite3":
        raise ValueError("production path")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--store", type=Path, required=True)
    args = p.parse_args()
    raw, store = read(args.input), read(args.store)
    since, config = store.execute("select since,settings from meta").fetchone()
    c = json.loads(config)
    price, oi = {}, {}
    by_minute = {}
    count = observations = pressures = structures = 0
    for b, body in store.execute("select b,body from decisions where n=1 order by b"):
        result = json.loads(body)
        f = result["evidence"]
        if not f["flow"]:
            continue
        buy = sell = usd = 0.0
        buckets = defaultdict(lambda: [0.0, 0.0])
        for e in f["sources"]["flow"]:
            by_minute[b, e] = dict(buy=0.0, sell=0.0, usdt=0.0, bins=defaultdict(float))
            local = by_minute[b, e]
            rows = raw.execute(
                """SELECT payload FROM events WHERE exchange=? and channel='trade'
                and event_ms>=? and event_ms<? and received_ms between ? and ? and stored_ms between ? and ?
                and stored_ms>=received_ms and event_ms<=received_ms+3000 order by event_ms,id""",
                (e, b - M, b, since, b + 3000, since, b + 3000),
            )
            for (data,) in rows:
                x = json.loads(data)
                r = x["raw"]
                if e == "binance":
                    q, p, bid = float(r["q"]), float(r["p"]), not r["m"]
                elif e == "bybit":
                    q, p, bid = float(r["v"]), float(r["p"]), r["S"] == "Buy"
                else:
                    q, p, bid = (
                        float(r["sz"]) * float(x["ctVal"]) * float(x["ctMult"]),
                        float(r["px"]),
                        r["side"] == "buy",
                    )
                local["buy" if bid else "sell"] += q
                local["usdt"] += p * q
                local["bins"][int(p // c["bucket"]) * c["bucket"]] += q
                if bid:
                    buy += q
                else:
                    sell += q
                usd += p * q
                bucket = buckets[int(p // c["bucket"]) * c["bucket"]]
                bucket[0] += q
                bucket[1] += p * q
                price[b, e] = p
                count += 1
        flow = f["flow"]
        for value, key in [
            (buy, "buy_btc"),
            (sell, "sell_btc"),
            (buy - sell, "cvd_btc"),
            (usd, "notional_usdt"),
        ]:
            check(value, flow[key])
        (
            check(median(price[b, e] for e in f["sources"]["flow"]), f["point"]["trade"]["median"])
            if len(f["sources"]["flow"]) >= c["sources"]
            else None
        )
        vp = flow["profile"]
        check(max(sorted(buckets), key=lambda k: buckets[k][0]), vp["poc"])
        check(len(buckets), len(vp["bins"]))
        for k, v, u in vp["bins"]:
            check(buckets[k][0], v)
            check(buckets[k][1], u)
        for d, name in [(1, "BUY_PRESSURE"), (-1, "SELL_PRESSURE")]:
            expected = (
                len(f["sources"]["flow"]) >= c["sources"]
                and d * (buy - sell) / (buy + sell) >= c["pressure"]
            )
            check(int(expected), int(name in result["triggers"]))
            pressures += int(expected)
        ex = f["sources"]["structure"]
        if len(ex) >= c["sources"]:
            for t in [b - M, b]:
                for e in ex:
                    rec = raw.execute(
                        """SELECT payload FROM events WHERE exchange=? AND channel='oi' AND event_ms>=? AND event_ms<?
                        AND received_ms BETWEEN ? AND ? AND stored_ms BETWEEN ? AND ? AND stored_ms>=received_ms AND event_ms<=received_ms+3000
                        ORDER BY event_ms DESC,id DESC LIMIT 1""",
                        (e, t - 30000, t, since, t + 3000, since, t + 3000),
                    ).fetchone()
                    x = json.loads(rec[0])
                    r = x["raw"]
                    if e == "bybit":
                        v = float(r["single"]) if r.get("single") else float(x["raw_oi"]) / 2
                    elif e == "binance":
                        v = float(r["openInterest"])
                    else:
                        v = float(r["oiCcy"])
                    oi[t, e] = v
            new, old = [sum(oi[t, e] for e in ex) for t in (b, b - M)]
            move = median(price[b, e] for e in ex) / median(price[b - M, e] for e in ex) - 1
            check(move, f["oi"]["price_return"])
            check(new - old, f["oi"]["delta_btc"])
            check(new / old - 1, f["oi"]["oi_return"])
            if abs(move) >= c["price"][0] and abs(new / old - 1) >= c["interest"][0]:
                name = (
                    "PRICE_"
                    + ("UP" if move > 0 else "DOWN")
                    + "_OI_"
                    + ("UP" if new > old else "DOWN")
                )
                if result["market_state"] != name:
                    raise ValueError(name)
                structures += 1
            observations += 1
    if count == 0:
        raise ValueError("no comparable trades")
    longer = defaultdict(int)
    for b, n, body in store.execute("select b,n,body from decisions where n>1 order by b"):
        v = json.loads(body)
        f = v["evidence"]
        if not f["flow"]:
            continue
        ex = f["sources"]["flow"]
        rows = [by_minute[t, e] for t in range(b - (n - 1) * M, b + 1, M) for e in ex]
        buy, sell, usd = [math.fsum(q[k] for q in rows) for k in ("buy", "sell", "usdt")]
        for value, key in [
            (buy, "buy_btc"),
            (sell, "sell_btc"),
            (buy - sell, "cvd_btc"),
            (usd, "notional_usdt"),
        ]:
            check(value, f["flow"][key])
        bins = defaultdict(float)
        for q in rows:
            for k, amount in q["bins"].items():
                bins[k] += amount
        for k, qty, _ in f["flow"]["profile"]["bins"]:
            check(qty, bins[k])
        check(bins[f["flow"]["profile"]["poc"]], max(bins.values()))
        ex = f["sources"]["structure"]
        if len(ex) >= c["sources"]:
            new, old = [sum(oi[t, e] for e in ex) for t in (b, b - n * M)]
            move = median(price[b, e] for e in ex) / median(price[b - n * M, e] for e in ex) - 1
            check(move, f["oi"]["price_return"])
            check(new - old, f["oi"]["delta_btc"])
            longer[n] += 1
    print(
        json.dumps(
            dict(
                raw_trades=count,
                paired_minutes=observations,
                pressure=pressures,
                quadrants=structures,
                longer=longer,
            )
        )
    )


if __name__ == "__main__":
    main()
