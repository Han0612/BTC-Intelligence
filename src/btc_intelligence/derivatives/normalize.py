"""BTCUSDT linear contracts only. Do not infer other instruments' units."""

import hashlib
import json
import math
from decimal import Decimal


def number(v, positive=True):
    n = float(v)
    if not math.isfinite(n) or (positive and n <= 0):
        raise ValueError("invalid price or quantity")
    return n


def timestamp(x):
    n = int(x)
    if not 10**12 <= n < 10**13:
        raise ValueError("expected UTC milliseconds")
    return n


def oi(raw, ex, price=None, single=None):
    both = ex == "bybit"
    qty = number(raw)
    btc = number(single) if both and single is not None else qty / (2 if both else 1)
    if both and abs(2 * btc - qty) > 0.002:
        raise ValueError("inconsistent OI sides")
    return dict(
        raw_oi=raw,
        unit="BTC",
        sides=2 if both else 1,
        btc=btc,
        basis="reported_single" if single is not None else ("half" if both else "reported"),
        mark=price,
        usd_est=btc * price if price else None,
    )


def trade(ex, x):
    if x["s"] != "BTCUSDT":
        raise ValueError("unexpected symbol")
    if ex == "binance":
        if type(x["m"]) is not bool:
            raise ValueError("maker flag")
        buy = not x["m"]
        key = x["a"]
        qty = x["q"]
    else:
        buy = {"Buy": True, "Sell": False}[x["S"]]
        key = x["i"]
        qty = x["v"]
    return (
        str(key),
        timestamp(x["T"]),
        dict(
            price=number(x["p"]),
            btc=number(qty),
            amount=str(Decimal(qty) * Decimal(x["p"])),
            side="BUY" if buy else "SELL",
            kind="aggTrade" if ex == "binance" else "publicTrade",
            raw=x,
        ),
    )


def liquidation(ex, x):
    if x["s"] != "BTCUSDT":
        raise ValueError("unexpected symbol")
    if ex == "binance":
        side = {"SELL": "LONG", "BUY": "SHORT"}[x["S"]]
        qty = number(x["z"], False)
        if qty > 0 and number(x["ap"], False) > 0:
            price, kind = number(x["ap"]), "average_fill"
        else:
            price, qty, kind = number(x["p"]), number(x["q"]), "order"
        coverage = "largest_snapshot_per_1000ms"
    else:
        side = {"Buy": "LONG", "Sell": "SHORT"}[x["S"]]
        price, qty, kind = number(x["p"]), number(x["v"]), "bankruptcy"
        coverage = "allLiquidation_observed"
    key = hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()
    return (
        key,
        timestamp(x["T"]),
        dict(
            side=side,
            btc=qty,
            price=price,
            price_type=kind,
            estimated_usdt=qty * price,
            coverage=coverage,
            raw=x,
        ),
    )


class Ticker:
    def __init__(self, ex):
        self.ex = ex
        self.state = {}
        self.changed = {}

    def apply(self, j, hours=None):
        if self.ex == "binance":
            if j["s"] != "BTCUSDT":
                raise ValueError("symbol")
            t = timestamp(j["E"])
            d = dict(
                mark=number(j["p"]),
                index=number(j["i"]),
                rate=number(j["r"], False),
                next_ms=timestamp(j["T"]),
                interval_h=hours,
                raw=j,
            )
        else:
            x = j["data"]
            if x["symbol"] != "BTCUSDT":
                raise ValueError("symbol")
            t = timestamp(j["ts"])
            if j["type"] == "snapshot":
                self.state.clear()
                self.changed.clear()
            elif not self.state:
                raise ValueError("missing ticker snapshot")
            self.state.update(x)
            self.changed.update(dict.fromkeys(x, t))
            v = self.state
            d = dict(
                mark=number(v["markPrice"]),
                index=number(v["indexPrice"]),
                last=number(v["lastPrice"]),
                rate=number(v["fundingRate"], False),
                next_ms=timestamp(v["nextFundingTime"]),
                interval_h=number(v["fundingIntervalHour"]),
                raw=v.copy(),
                changed=self.changed.copy(),
            )
        d["premium"] = d["mark"] / d["index"] - 1
        return t, d


class Book:
    """An invalid update poisons this instance. Reconnect for a fresh snapshot."""

    def __init__(self, ex):
        self.ex = ex
        self.levels = [{}, {}]
        self.ready = False
        self.uid = None
        self.seq = None
        self.bounds = None

    def _update(self, b, a, reset):
        for i, rows in enumerate((b, a)):
            dst = self.levels[i]
            if reset:
                dst.clear()
            for p, q in rows:
                p, q = number(p), number(q, False)
                if q < 0:
                    raise ValueError("negative size")
                if self.bounds and (p < self.bounds[0] if not i else p > self.bounds[1]):
                    continue
                if q:
                    dst[p] = q
                else:
                    dst.pop(p, None)
        bids, asks = self.levels
        if not bids or not asks:
            raise ValueError("empty bid side" if not bids else "empty ask side")
        if max(bids) >= min(asks):
            raise ValueError("crossed book")
        if min(len(bids), len(asks)) < (20 if self.ex == "binance" else 50):
            raise ValueError("insufficient levels")

    def seed(self, snapshot):
        self.ready = False
        self.bounds = None
        self._update(snapshot["bids"], snapshot["asks"], True)
        self.bounds = min(self.levels[0]), max(self.levels[1])
        self.uid = snapshot["lastUpdateId"]

    def apply(self, j):
        was_ready = self.ready
        self.ready = False
        if self.ex == "binance":
            x = j
            if self.uid is None:
                raise ValueError("missing depth seed")
            if x["u"] < self.uid or (was_ready and x["u"] == self.uid):
                self.ready = was_ready
                return False
            if x["pu"] != self.uid if was_ready else not x["U"] <= self.uid <= x["u"]:
                raise ValueError("depth sequence gap")
            reset = False
        else:
            x = j["data"]
            reset = j["type"] == "snapshot"
            if not reset and (not was_ready or x["u"] != self.uid + 1 or x["seq"] < self.seq):
                raise ValueError("depth sequence gap")
            self.seq = x["seq"]
        if x["s"] != "BTCUSDT":
            raise ValueError("depth symbol")
        self._update(x["b"], x["a"], reset)
        self.uid = x["u"]
        self.ready = True
        return True

    def metrics(self):
        if not self.ready:
            raise ValueError("invalid book")
        b, a = [sorted(d.items(), reverse=i == 0) for i, d in enumerate(self.levels)]
        mid = (b[0][0] + a[0][0]) / 2
        n = {"binance": 20, "bybit": 50, "okx": 400}[self.ex]
        buy, sell = [sum(q for p, q in side[:n]) for side in (b, a)]
        bands = {}
        for bp in (25, 50, 100):
            lo, hi = mid * (1 - bp / 10000), mid * (1 + bp / 10000)
            bands[bp] = (
                [sum(q for p, q in b if p >= lo), sum(q for p, q in a if p <= hi)]
                if b[-1][0] <= lo and a[-1][0] >= hi
                else None
            )
        return dict(
            uid=self.uid,
            seq=self.seq,
            bids=b[:n],
            asks=a[:n],
            bid=b[0][0],
            ask=a[0][0],
            spread=a[0][0] - b[0][0],
            bid_btc=buy,
            ask_btc=sell,
            imbalance=(buy - sell) / (buy + sell),
            bands_bp=bands,
            extent=[b[-1][0], a[-1][0]],
        )
