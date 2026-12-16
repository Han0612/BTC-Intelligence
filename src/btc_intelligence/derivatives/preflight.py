"""Independent live probe. No trading endpoints, no database writes."""

import asyncio
import json
import math
import time
from urllib.parse import urlsplit

import httpx

from .okx import delivery
from . import REST, ROUTES, now, proxy, socket, subscription

ENDPOINTS = {
    "binance": {
        "oi": "/fapi/v1/openInterest?symbol=BTCUSDT",
        "ticker": "/fapi/v1/premiumIndex?symbol=BTCUSDT",
        "book": "/fapi/v1/depth?symbol=BTCUSDT&limit=100",
        "funding": "/fapi/v1/fundingRate?symbol=BTCUSDT&limit=3",
        "interval": "/fapi/v1/fundingInfo",
        "trade": "/fapi/v1/aggTrades?symbol=BTCUSDT&limit=3",
        "kline": "/fapi/v1/klines?symbol=BTCUSDT&interval=1m&limit=3",
        **{
            k: "/futures/data/" + k + "?symbol=BTCUSDT&period=5m&limit=3"
            for k in (
                "openInterestHist",
                "globalLongShortAccountRatio",
                "topLongShortAccountRatio",
                "topLongShortPositionRatio",
                "takerlongshortRatio",
            )
        },
    },
    "bybit": {
        k: "/v5/market/" + k + "?category=linear&symbol=BTCUSDT" + suffix
        for k, suffix in {
            "tickers": "",
            "instruments-info": "",
            "orderbook": "&limit=50",
            "recent-trade": "&limit=3",
            "open-interest": "&intervalTime=5min&limit=3",
            "funding/history": "&limit=3",
            "account-ratio": "&period=5min&limit=3",
            "kline": "&interval=1&limit=3",
        }.items()
    },
    "okx": {
        k: "/api/v5/" + k + "?" + p
        for k, p in {
            "public/instruments": "instType=SWAP&instId=BTC-USDT-SWAP",
            "public/time": "",
            "market/ticker": "instId=BTC-USDT-SWAP",
            "market/history-candles": "instId=BTC-USDT-SWAP&bar=1m&limit=3",
            "public/funding-rate-history": "instId=BTC-USDT-SWAP&limit=3",
            "rubik/stat/contracts/open-interest-volume": "ccy=BTC&period=5m",
            "public/open-interest": "instType=SWAP&instId=BTC-USDT-SWAP",
            "public/mark-price": "instType=SWAP&instId=BTC-USDT-SWAP",
            "public/funding-rate": "instId=BTC-USDT-SWAP",
            "market/books": "instId=BTC-USDT-SWAP&sz=5",
            "market/trades": "instId=BTC-USDT-SWAP&limit=3",
            "rubik/stat/contracts/long-short-account-ratio": "ccy=BTC&period=5m",
        }.items()
    },
}


def percentiles(values):
    s = sorted(values)
    return [s[math.ceil(len(s) * p / 100) - 1] for p in (50, 95, 99)] if s else None


async def dns(host):
    try:
        return len(await asyncio.get_running_loop().getaddrinfo(host, 443))
    except OSError as e:
        return repr(e)


async def rest(ex, out):
    async with httpx.AsyncClient(base_url=REST[ex], proxy=proxy(), timeout=15) as c:
        for k, path in ENDPOINTS[ex].items():
            d = out[k] = {"path": path, "start": now()}
            try:
                r = await c.get(path)
                d.update(http=r.status_code, received=now())
                if not r.is_success:
                    try:
                        err = r.json()
                        d.update(
                            code=err.get("code", err.get("retCode")),
                            msg=str(err.get("msg", err.get("retMsg")))[:200],
                        )
                    except ValueError:
                        pass
                r.raise_for_status()
                j = r.json()
                if isinstance(j, dict):
                    d["code"] = j.get("retCode", j.get("code", 0))
                    j = j.get("result", j.get("data", j))
                    if isinstance(j, dict):
                        j = j.get("list", j)
                if isinstance(j, list):
                    j = next(
                        (i for i in j if isinstance(i, dict) and i.get("symbol") == "BTCUSDT"),
                        j[0] if j else None,
                    )
                d["sample"] = (
                    {key: val[:1] if isinstance(val, list) else val for key, val in j.items()}
                    if isinstance(j, dict)
                    else j
                )
                if k == "interval":
                    d["btc"] = next((x for x in r.json() if x["symbol"] == "BTCUSDT"), None)
            except Exception as e:
                d["error"] = repr(e)
                if d.get("http") in (403, 418, 429, 451):
                    break
            await asyncio.sleep(0.4)


async def probe(ex, ch, seconds, d, stagger):
    await asyncio.sleep(stagger)
    d.update(start=now(), attempts=0, connected=0, frames=0, messages=0, errors=[], invalid=0)
    delays = []
    deadline = time.monotonic() + seconds + 20
    while time.monotonic() < deadline:
        d["attempts"] += 1
        try:
            async with socket(ex, ch) as ws:
                d["connected"] += 1
                if d["connected"] == 1:
                    d["handshake"] = now()
                    deadline = time.monotonic() + seconds
                sub = subscription(ex, ch)
                if sub:
                    await ws.send(json.dumps(sub))
                else:
                    d["ack"] = "URL"
                ping = time.monotonic() + 18
                while (left := deadline - time.monotonic()) > 0:
                    if time.monotonic() >= ping:
                        if sub:
                            await ws.send("ping" if ex == "okx" else '{"op":"ping"}')
                        ping = time.monotonic() + 18
                    try:
                        raw = await asyncio.wait_for(
                            ws.recv(), min(left, max(0.05, ping - time.monotonic()))
                        )
                    except TimeoutError:
                        continue
                    received = now()
                    if raw == "pong":
                        continue
                    j = json.loads(raw)
                    if j.get("success") is False or j.get("event") == "error":
                        d["errors"].append(str(j)[:250])
                        return
                    if j.get("op") == "subscribe" or j.get("event") == "subscribe":
                        d["ack"] = True
                        continue
                    if "op" in j or "event" in j:
                        continue
                    d["frames"] += 1
                    data = j.get("data", j)
                    for x in data if isinstance(data, list) else [data]:
                        if ex == "okx" and j.get("arg", {}).get("channel") != ROUTES[ex][1][ch]:
                            continue
                        if ex == "okx" and ch == "candle":
                            x = dict(
                                zip(
                                    (
                                        "ts",
                                        "o",
                                        "h",
                                        "l",
                                        "c",
                                        "vol",
                                        "volCcy",
                                        "volCcyQuote",
                                        "confirm",
                                    ),
                                    x,
                                )
                            )
                        elif (
                            ex == "okx"
                            and ch != "book"
                            and x.get("instId")
                            != ("BTC-USDT" if ch == "index" else "BTC-USDT-SWAP")
                        ):
                            continue
                        t = j.get("E") or j.get("ts") or x.get("ts")
                        if ch == "trade":
                            t = x.get("T", t)
                        if ex == "okx" and ch == "liquidation":
                            for detail in x["details"]:
                                t = int(detail["ts"])
                                lag = received - t
                                counts = d.setdefault("delivery_counts", {})
                                kind = delivery(lag)
                                counts[kind] = counts.get(kind, 0) + 1
                                if kind != "realtime_candidate":
                                    continue
                                if not delays:
                                    d.update(
                                        first_ms=received - d["start"],
                                        event=t,
                                        received=received,
                                        fields=list(detail),
                                        sample=str(detail)[:900],
                                    )
                                delays.append(lag)
                                d["messages"] += 1
                                d["last"] = received
                            continue
                        if ch == "candle":
                            closed = x["k"]["x"] if ex == "binance" else x["confirm"] in (True, "1")
                            if closed:
                                d["closed"] = d.get("closed", 0) + 1
                        if ex == "okx" and ch == "instrument" and not t:
                            d["updates"] = d.get("updates", 0) + 1
                            d["sample"] = str(x)[:900]
                            continue
                        if ch == "book" and ex == "okx":
                            if j.get("action") == "snapshot":
                                d["depth"] = [len(x["bids"]), len(x["asks"])]
                            elif x["prevSeqId"] != d.get("seq"):
                                d["breaks"] = d.get("breaks", 0) + 1
                            d["seq"] = x["seqId"]
                        if (
                            not t
                            or not isinstance(x, dict)
                            or (
                                ch == "trade"
                                and not (
                                    x.get("p", x.get("px")) and x.get("q", x.get("v", x.get("sz")))
                                )
                            )
                        ):
                            d["invalid"] += 1
                            continue
                        d["messages"] += 1
                        if not delays:
                            d.update(
                                first_ms=received - d["start"],
                                event=int(t),
                                received=received,
                                fields=list(x),
                                sample=str(x)[:900],
                            )
                        delays.append(received - int(t))
                        d["last"] = received
                break
        except Exception as e:
            d["errors"].append(repr(e)[:250])
            if getattr(getattr(e, "response", None), "status_code", 0) in (403, 418, 429, 451):
                break
            await asyncio.sleep(min(30, 2 ** min(5, d["attempts"])))
    d.update(end=now(), p_ms=percentiles(delays))


async def run(seconds=600, exchanges=tuple(REST)):
    out = {"start": now(), "seconds": seconds}

    async def one(ex):
        d = out[ex] = {"rest": {}, "ws": {}}
        hosts = [urlsplit(u).hostname for u in (REST[ex], ROUTES[ex][0])]
        d["dns"] = dict(zip(hosts, await asyncio.gather(*(dns(h) for h in hosts))))
        await asyncio.gather(
            rest(ex, d["rest"]),
            *(
                probe(ex, ch, seconds, d["ws"].setdefault(ch, {}), i * 0.6)
                for i, ch in enumerate(ROUTES[ex][1])
            ),
        )

    async def progress():
        while True:
            await asyncio.sleep(15)
            print(
                json.dumps(
                    {
                        ex: {
                            k: [v.get("messages"), v.get("errors", [])[-1:]]
                            for k, v in out[ex]["ws"].items()
                        }
                        for ex in exchanges
                    }
                ),
                file=__import__("sys").stderr,
                flush=True,
            )

    task = asyncio.create_task(progress())
    try:
        await asyncio.gather(*(one(ex) for ex in exchanges))
    finally:
        task.cancel()
    out["end"] = now()
    return out


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run()), indent=2))
