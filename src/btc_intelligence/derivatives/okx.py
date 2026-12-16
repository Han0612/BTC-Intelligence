"""Public linear BTC-USDT-SWAP. All derivative sizes are contracts."""

import hashlib
import math
from dataclasses import dataclass
from decimal import Decimal

from .normalize import Book, number, timestamp

SWAP = "BTC-USDT-SWAP"


@dataclass(frozen=True)
class Contract:
    value: Decimal
    multiplier: Decimal

    @classmethod
    def parse(cls, x):
        if (x["instType"], x["instId"], x["ctType"], x["ctValCcy"], x["settleCcy"], x["state"]) != (
            "SWAP",
            SWAP,
            "linear",
            "BTC",
            "USDT",
            "live",
        ):
            raise ValueError("unsupported instrument")
        number(x["ctVal"])
        number(x["ctMult"])
        return cls(Decimal(x["ctVal"]), Decimal(x["ctMult"]))

    def btc(self, size):
        return number(Decimal(str(size)) * self.value * self.multiplier)

    def units(self):
        return dict(
            ctVal=str(self.value), ctMult=str(self.multiplier), ctValCcy="BTC", unit="contracts"
        )

    def interest(self, x, mark):
        qty = self.btc(x["oi"])
        if not math.isclose(qty, number(x["oiCcy"]), rel_tol=1e-8):
            raise ValueError("OI contract conversion mismatch")
        t = timestamp(x["ts"])
        mt, price = mark if mark and abs(t - mark[0]) <= 10000 else (None, None)
        return dict(
            **self.units(),
            raw_oi=x["oi"],
            btc=qty,
            sides=1,
            basis="reported_contracts",
            reported_usd=number(x["oiUsd"]) if x.get("oiUsd") else None,
            mark=price,
            mark_ms=mt,
            notional_usdt=qty * price if price else None,
            raw=x,
        )

    def trade(self, x):
        price = number(x["px"])
        qty = self.btc(x["sz"])
        return (
            str(x["tradeId"]),
            timestamp(x["ts"]),
            dict(
                price=price,
                btc=qty,
                amount=str(Decimal(x["sz"]) * self.value * self.multiplier * Decimal(x["px"])),
                side={"buy": "BUY", "sell": "SELL"}[x["side"]],
                kind="aggregated",
                raw=x,
                **self.units(),
            ),
        )

    def liquidation(self, x):
        side = {"sell": "LONG", "buy": "SHORT"}[x["side"]]
        if x.get("posSide") not in (None, "", "net", side.lower()):
            raise ValueError("inconsistent position side")
        price = number(x["bkPx"])
        qty = self.btc(x["sz"])
        key = hashlib.sha256(repr(sorted(x.items())).encode()).hexdigest()
        return (
            key,
            timestamp(x["ts"]),
            dict(
                side=side,
                btc=qty,
                price=price,
                price_type="liquidation_mark",
                estimated_usdt=qty * price,
                coverage="partial_snapshot",
                raw=x,
                **self.units(),
            ),
        )


class Depth(Book):
    def __init__(self, contract):
        super().__init__("okx")
        self.contract = contract

    def apply(self, j):
        ready, self.ready = self.ready, False
        x = j["data"][0]
        snap = j["action"] == "snapshot"
        if snap and x["prevSeqId"] != -1:
            raise ValueError("invalid snapshot sequence")
        if not snap and (j["action"] != "update" or not ready or x["prevSeqId"] != self.seq):
            raise ValueError("OKX depth sequence gap")
        if not snap and x["seqId"] == self.seq and (x["bids"] or x["asks"]):
            raise ValueError("duplicate seqId with non-empty update")

        def convert(side):
            return [(p, self.contract.btc(q) if Decimal(q) else 0) for p, q, *_ in x[side]]

        self._update(convert("bids"), convert("asks"), snap)
        for i, levels in enumerate(self.levels):
            if len(levels) > 400:
                for p in sorted(levels, reverse=i == 0)[400:]:
                    del levels[p]
        self.seq = self.uid = x["seqId"]
        self.ready = True
        return True


def funding(x):
    end = timestamp(x["fundingTime"])
    following = timestamp(x["nextFundingTime"]) if x.get("nextFundingTime") else None
    return dict(
        rate=number(x["fundingRate"], False),
        next_ms=end,
        interval_h=number(following - end) / 3600000 if following else None,
        kind="indicative",
        raw=x,
    )


def quote(ch, x):
    field, key = {
        "ticker": ("last", "last"),
        "mark": ("markPx", "mark"),
        "index": ("idxPx", "index"),
    }[ch]
    return {key: number(x[field]), "raw": x}


def candle(ex, j):
    if ex == "okx":
        t, o, h, l, c, contracts, v, quote_volume, flag = j["data"][0]
        if flag != "1":
            return
    elif ex == "binance":
        x = j["k"]
        if x["s"] != "BTCUSDT" or x["i"] != "1m" or x["x"] is not True:
            return
        t, o, h, l, c, v = [x[k] for k in ("t", "o", "h", "l", "c", "v")]
    else:
        x = j["data"][0]
        if str(x["interval"]) != "1" or x["confirm"] is not True:
            return
        t, o, h, l, c, v = [x[k] for k in ("start", "open", "high", "low", "close", "volume")]
    t = timestamp(t)
    o, h, l, c = map(number, (o, h, l, c))
    v = number(v, False)
    if t % 60000 or v < 0 or not l <= min(o, c) <= max(o, c) <= h:
        raise ValueError("invalid minute")
    return t, dict(open=o, high=h, low=l, close=c, btc=v, closed=True, raw=j)


# Local freshness policy, not an exchange guarantee of delivery time.
MIN_LAG_MS = -3000
MAX_LAG_MS = 60000
LIVE_SQL = f"(exchange!='okx' OR channel!='liquidation' OR received_ms-event_ms BETWEEN {MIN_LAG_MS} AND {MAX_LAG_MS})"


def delivery(lag):
    if lag < MIN_LAG_MS:
        return "future_or_clock_skew"
    if lag > MAX_LAG_MS:
        return "delayed_or_historical"
    return "realtime_candidate"


def mark_pair(x, received, mark):
    if x["instId"] != SWAP or x["instType"] != "SWAP":
        raise ValueError("wrong mark instrument")
    if not mark:
        raise ValueError("WS mark unavailable")
    ws_ms, ws_mark = mark
    rest_ms, rest_mark = timestamp(x["ts"]), number(x["markPx"])
    if abs(ws_ms - rest_ms) > 3000 or max(abs(received - ws_ms), abs(received - rest_ms)) > 5000:
        raise ValueError("stale mark pair")
    return dict(
        ws_ms=ws_ms,
        rest_ms=rest_ms,
        ws_mark=ws_mark,
        rest_mark=rest_mark,
        delta_bp=10000 * (ws_mark / rest_mark - 1),
        raw=x,
    )
