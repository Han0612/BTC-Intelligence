import asyncio
import logging
import random
import time
import httpx
from . import REST, now, proxy
from .normalize import oi, timestamp, number
from .preflight import ENDPOINTS


class API:
    def __init__(self, ex):
        self.ex = ex
        self.client = httpx.AsyncClient(
            base_url=REST[ex], proxy=proxy(), timeout=12, follow_redirects=False
        )
        self.lock = asyncio.Lock()
        self.allowed = 0

    async def get(self, k, **params):
        path = ENDPOINTS[self.ex][k].split("&limit=")[0]
        for attempt in range(3):
            async with self.lock:
                await asyncio.sleep(max(0, self.allowed - time.monotonic()))
                self.allowed = time.monotonic() + 0.45
            try:
                r = await self.client.get(self.client.base_url.join(path).copy_merge_params(params))
                recv = now()
                if r.status_code in (403, 418, 429, 451):
                    retry = r.headers.get("Retry-After", "0")
                    wait = max(
                        60 if r.status_code == 429 else 600, int(retry) if retry.isdecimal() else 600
                    )
                    self.allowed = max(self.allowed, time.monotonic() + wait)
                    r.raise_for_status()
                r.raise_for_status()
                j = r.json()
                if self.ex == "bybit":
                    if j["retCode"] == 10006:
                        self.allowed = time.monotonic() + 60
                    if j["retCode"]:
                        raise ValueError("Bybit code " + str(j["retCode"]))
                    j = j["result"]
                    j = j.get("list", j)
                return j, recv
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                if attempt == 2 or (
                    isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500
                ):
                    raise
                logging.warning("%s %s retry %s", self.ex, k, type(e).__name__)
                await asyncio.sleep(2**attempt + random.random())


# API name, period (ms), max rows. Settlement spacing is not a fixed interval.
HISTORY = {
    "binance": {
        "kline": ("kline", 60000, 499),
        "oi_5m": ("openInterestHist", 300000, 499),
        "settled": ("funding", None, 500),
        "accounts": ("globalLongShortAccountRatio", 300000, 499),
        "top_accounts": ("topLongShortAccountRatio", 300000, 499),
        "top_positions": ("topLongShortPositionRatio", 300000, 499),
        "taker_ratio": ("takerlongshortRatio", 300000, 499),
    },
    "bybit": {
        "kline": ("kline", 60000, 999),
        "oi_5m": ("open-interest", 300000, 199),
        "settled": ("funding/history", None, 200),
        "accounts": ("account-ratio", 300000, 499),
    },
}


def history_row(ex, ch, x):
    if ch == "kline":
        return timestamp(x[0]), dict(
            zip(("open", "high", "low", "close", "btc"), map(number, x[1:6]))
        ) | {"raw": x}
    if ch == "settled":
        t = timestamp(x.get("fundingTime", x.get("fundingRateTimestamp")))
        return t, dict(rate=number(x["fundingRate"], False), mark=x.get("markPrice"), raw=x)
    t = timestamp(x["timestamp"])
    if ch == "oi_5m":
        d = oi(x.get("openInterest", x.get("sumOpenInterest")), ex, single=x.get("singleOpenInterest"))
        d.update(raw=x, reported_value=x.get("sumOpenInterestValue"))
    else:
        ratio = x.get("longShortRatio", x.get("buySellRatio"))
        if ratio is None and float(x["sellRatio"]) > 0:
            ratio = float(x["buyRatio"]) / float(x["sellRatio"])
        d = dict(ratio=number(ratio, False) if ratio is not None else None, raw=x)
    return t, d


async def backfill(api, writer, days, only=None):
    ex = api.ex
    end = now()
    failed = 0
    for ch, (k, step, limit) in HISTORY[ex].items():
        if only and ch != only:
            continue
        width = step or 3600000
        start = (end - int(days * 86400000)) // width * width
        while start < end:
            stop = min(start + width * (limit - 2), end)
            try:
                data, r = await api.get(k, startTime=start, endTime=stop - 1, limit=limit)
                if not data and stop - start >= (step or 86400000):
                    raise ValueError("empty history")
                for x in data:
                    t, d = history_row(ex, ch, x)
                    if ch == "kline" and t + 60000 > r:
                        continue
                    writer.put(ex, ch, t, r, d, source="rest:" + k)
                writer.flush()
            except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as e:
                logging.warning("history %s %s %s", ex, ch, e)
                writer.gap(ex, ch, start, type(e).__name__, stop)
                failed += 1
                if api.allowed - time.monotonic() > 10:
                    return failed
            start = stop
    return failed
