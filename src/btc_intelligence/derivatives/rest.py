import asyncio
from collections import Counter
from email.utils import parsedate_to_datetime
import logging
import random
import re
import socket
import ssl
import time
import httpx
from . import REST, now, proxy
from .normalize import oi, timestamp, number
from .preflight import ENDPOINTS
from .storage import encode
from .quality import mono, server_ms


class Cooling(Exception):
    def __init__(self, state, seconds):
        self.state = state
        self.seconds = seconds
        super().__init__(f"{state}: retry in {seconds:.1f}s")


def retry_after(value):
    if not value:
        return 0
    if value.isdecimal():
        return int(value)
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0


def transport_reason(exc):
    cause = exc
    while cause:
        if isinstance(cause, socket.gaierror):
            return "dns"
        if isinstance(cause, ssl.SSLError):
            return "tls"
        cause = cause.__cause__
    return "timeout" if isinstance(exc, httpx.TimeoutException) else "network"


def message(body):
    if not isinstance(body, dict):
        return ""
    text = str(body.get("msg") or body.get("retMsg") or "")[:240]
    return re.sub(
        r"(?i)https?://\S+|\b(?:\d+\.){3}\d+|[\w.-]+@[\w.-]+|(?:token|key|cookie|secret|signature)\s*[:=]\s*\S+|[\w-]{32,}",
        "[redacted]",
        text,
    )


class API:
    def __init__(self, ex, db=None):
        self.ex = ex
        self.db = db
        self.client = httpx.AsyncClient(
            base_url=REST[ex], proxy=proxy(), timeout=12, follow_redirects=False
        )
        self.lock = asyncio.Lock()
        self.allowed = 0
        self.slot = 0
        self.breakers = {}
        self.failures = Counter()
        self.latest = {}

    def check(self, k):
        current = time.monotonic()
        if current < self.allowed:
            raise Cooling("limited", self.allowed - current)
        if k in self.breakers:
            until, state = self.breakers[k]
            if current < until:
                raise Cooling(state, until - current)

    async def throttle(self, k):
        self.check(k)
        async with self.lock:
            delay = max(0, self.slot - time.monotonic())
            self.slot = time.monotonic() + delay + 0.45
        await asyncio.sleep(delay)
        self.check(k)

    def audit(self, k, state, d):
        self.latest[k] = state
        if state == "ok":
            self.failures[k] = 0
        else:
            self.failures[k] += 1
        d["consecutive"] = self.failures[k]
        if state != "ok":
            logging.warning("%s %s %s %s", self.ex, k, state, encode(d))
        if self.db is not None:
            with self.db:
                self.db.execute(
                    "INSERT INTO rest_audit VALUES(?,?,?,?,?)",
                    (self.ex, k, d["received_ms"], state, encode(d)),
                )

    async def get(self, k, **params):
        if k == "time":
            path = "/fapi/v1/time" if self.ex == "binance" else "/v5/market/time"
        else:
            path = ENDPOINTS[self.ex][k].split("&limit=")[0]
        if self.ex == "okx" and k == "time":
            path = "/api/v5/public/time"
        url = self.client.base_url.join(path).copy_merge_params(params)
        for attempt in range(3):
            await self.throttle(k)
            before = mono()
            d = dict(
                path=url.path,
                params=dict(url.params),
                attempt=attempt + 1,
                sent_ms=now(),
                http=None,
                code=None,
            )
            state = "network"
            try:
                async with asyncio.timeout(15):
                    r = await self.client.get(url)
                recv = now()
                after = mono()
                d.update(
                    received_ms=recv,
                    rtt_ms=after - before,
                    http=r.status_code,
                    headers={
                        key: val[:100]
                        for key, val in r.headers.items()
                        if key.startswith(("x-mbx-used", "x-bapi-limit", "retry-after"))
                    },
                )
                try:
                    j = r.json()
                except ValueError:
                    j = None
                code = j.get("code", j.get("retCode")) if isinstance(j, dict) else None
                d.update(
                    code=code,
                    message=message(j) or ("" if r.is_success else "no public JSON error message"),
                )
                wait = retry_after(r.headers.get("Retry-After"))
                if r.status_code in (429, 418) or code in (10006, -1003):
                    state = "limited"
                    self.allowed = time.monotonic() + max(wait, 600 if r.status_code == 418 else 60)
                elif r.status_code in (403, 451):
                    state = "restricted"
                    self.breakers[k] = (time.monotonic() + max(wait, 600), state)
                elif r.status_code >= 500:
                    state = "server"
                elif not r.is_success:
                    state = "request"
                elif code not in (0, "0", None):
                    state = "business"
                elif j is None:
                    state = "parse"
                else:
                    state = "parse"
                    if self.ex == "bybit":
                        j = j["result"]
                        j = j.get("list", j)
                    if self.ex == "okx":
                        j = j["data"]
                    if k == "time":
                        ts = server_ms(self.ex, j)
                        j = (d["sent_ms"], recv, before, after, ts)
                    self.audit(k, "ok", d)
                    self.breakers.pop(k, None)
                    return j, recv
                r.raise_for_status()
                raise ValueError(f"{state} code={code}")
            except (
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                TimeoutError,
            ) as e:
                if isinstance(e, httpx.TransportError):
                    state = transport_reason(e)
                if isinstance(e, TimeoutError):
                    state = "timeout"
                d.setdefault("received_ms", now())
                d.setdefault("rtt_ms", mono() - before)
                d["exception"] = type(e).__name__
                self.audit(k, state, d)
                if state in ("restricted", "limited"):
                    raise
                if attempt >= 2 or state not in ("network", "server", "timeout"):
                    seconds = min(300, 5 * 2 ** min(6, self.failures[k] // 3))
                    self.breakers[k] = (
                        time.monotonic()
                        + max(seconds, retry_after(d.get("headers", {}).get("retry-after"))),
                        state,
                    )
                    raise
                pause = max(
                    2**attempt + random.random(),
                    retry_after(d.get("headers", {}).get("retry-after")),
                )
                if pause > 8:
                    self.breakers[k] = (time.monotonic() + pause, state)
                    raise
                await asyncio.sleep(pause)


# API name, period (ms), max rows. Settlement spacing is not a fixed interval.
HISTORY = {
    "okx": {
        "kline": ("market/history-candles", 60000, 100),
        "settled": ("public/funding-rate-history", None, 100),
    },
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
    if ex == "okx":
        if ch == "kline":
            from .okx import candle

            return candle(ex, {"data": [x]})
        if x["instId"] != "BTC-USDT-SWAP":
            raise ValueError("instrument")
        return timestamp(x["fundingTime"]), dict(
            rate=number(x["realizedRate"], False), kind="settled", raw=x
        )
    if ch == "kline":
        return timestamp(x[0]), dict(
            zip(("open", "high", "low", "close", "btc"), map(number, x[1:6]))
        ) | {"raw": x}
    if ch == "settled":
        t = timestamp(x.get("fundingTime", x.get("fundingRateTimestamp")))
        return t, dict(rate=number(x["fundingRate"], False), mark=x.get("markPrice"), raw=x)
    t = timestamp(x["timestamp"])
    if ch == "oi_5m":
        d = oi(
            x.get("openInterest", x.get("sumOpenInterest")), ex, single=x.get("singleOpenInterest")
        )
        d.update(
            raw=x, provenance="exchange_reported", reported_value=x.get("sumOpenInterestValue")
        )
    else:
        ratio = x.get("longShortRatio", x.get("buySellRatio"))
        if ratio is None and float(x["sellRatio"]) > 0:
            ratio = float(x["buyRatio"]) / float(x["sellRatio"])
        d = dict(ratio=number(ratio, False) if ratio is not None else None, raw=x)
    return t, d


async def backfill(api, writer, days, only=None, *, live=False):
    ex = api.ex
    end = now()
    failed = 0
    for ch, (k, step, limit) in HISTORY[ex].items():
        if only and ch != only:
            continue
        width = step or 3600000
        start = (end - int(days * 86400000)) // width * width
        span = min(width * (limit - 2), 3600000 if live and step else 86400000 * 7)
        # Resume older pages after interruptions without growing live requests.
        pending = (
            writer.db.execute(
                "SELECT low_ms,high_ms FROM backlog WHERE exchange=? AND channel=?", (ex, ch)
            ).fetchone()
            if live
            else None
        )
        if pending:
            start = max(end - 604800000, min(start, pending[0]))
        stop = end
        pages = 0
        while stop > start:
            left = max(start, stop - span)
            if left > start:
                left = left // width * width
            state = "ok"
            count = 0
            try:
                if ex == "okx":
                    data, r = await api.get(k, before=left - 1, after=stop, limit=limit)
                else:
                    data, r = await api.get(k, startTime=left, endTime=stop - 1, limit=limit)
                if not data and stop - left >= (step or 86400000):
                    raise ValueError("empty history")
                for x in data:
                    row = history_row(ex, ch, x)
                    if row is None:
                        continue
                    t, d = row
                    if not left <= t < stop or (ch == "kline" and t + 60000 > r):
                        continue
                    writer.put(ex, ch, t, r, d, source="rest:" + k)
                    count += 1
                writer.flush()
            except (
                Cooling,
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
            ) as e:
                state = getattr(e, "state", None) or api.latest.get(k)
                if state in (None, "ok"):
                    state = "parse"
                writer.gap(ex, ch, left, state, stop)
                failed += 1
            with writer.db as db:
                db.execute(
                    "INSERT INTO checkpoints VALUES(?,?,?,?,?,?,?)",
                    (ex, ch, now(), left, stop, count, state),
                )
            pages += 1
            if live:
                resume = stop if state != "ok" else left
                if pending and pages == 1 and state == "ok":
                    resume = min(resume, pending[1])
                with writer.db as db:
                    if resume > start:
                        db.execute(
                            "INSERT OR REPLACE INTO backlog VALUES(?,?,?,?)",
                            (ex, ch, start, resume),
                        )
                    else:
                        db.execute("DELETE FROM backlog WHERE exchange=? AND channel=?", (ex, ch))
                stop = resume
                if pages >= 3 or state != "ok":
                    break
            else:
                if state != "ok":
                    if left > start:
                        writer.gap(ex, ch, start, "deferred", left)
                    break
                stop = left
            await asyncio.sleep(0)
    return failed
