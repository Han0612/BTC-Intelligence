import asyncio
import json
import logging
import os
import random
import resource
import signal
import shutil
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import now, socket, subscription, ROUTES
from .normalize import Book, Ticker, oi, trade, liquidation, timestamp, number
from .rest import API, HISTORY, backfill
from .storage import DB, Writer, connect, encode, exclusive, retain

LIMIT = {
    "trade": 15000,
    "book": 5000,
    "ticker": 7000,
    "oi": 30000,
    "liquidation": 45000,
    "validation": 150000,
    "interval": 7200000,
    "history": 900000,
}


@dataclass
class Health:
    last: int = 0
    attempts: int = 0
    success: int = 0
    errors: int = 0
    messages: int = 0
    outage: int | None = None

    def state(self, t, ch):
        if self.outage:
            return "down"
        if not self.last:
            return "starting"
        return "stale" if t - self.last > LIMIT[ch] else "ok"


def delay(n):
    return min(60, 2 ** min(n, 6)) + random.random()


class Feed:
    def __init__(self, ex, writer, start):
        self.ex = ex
        self.w = writer
        self.api = API(ex)
        self.start = start
        self.health = {k: Health() for k in LIMIT if k != "interval" or ex == "binance"}
        self.hours = None
        self.last = {}
        self.segment = start
        self.agg_id = None
        self.previous_time = None
        self.published = {}
        self.sockets = {}
        self.repairs = set()

    def good(self, ch, r, n=1):
        h = self.health[ch]
        if h.outage:
            self.w.recover(h.outage, r)
            h.outage = None
        h.last = r
        h.messages += n

    def bad(self, ch, reason):
        h = self.health[ch]
        h.errors += 1
        if not h.outage:
            h.outage = self.w.gap(self.ex, ch, h.last or self.start, reason)
        if ch == "trade":
            self.segment = now()
        if ch == "ticker" and self.ex == "bybit":
            self.bad("oi", reason)
        self.last.pop(ch, None)
        logging.warning("%s %s %s", self.ex, ch, reason)

    def due(self, ch, r, ms):
        if r // ms == self.published.get(ch, 0) // ms:
            return False
        self.published[ch] = r
        return True

    def emit_oi(self, t, r, value, single, source, raw):
        tick = self.last.get("ticker")
        mark = tick[1]["mark"] if tick and abs(tick[0] - t) <= 10000 else None
        d = oi(value, self.ex, mark, single)
        d.update(raw=raw, mark_ms=tick[0] if mark else None)
        self.w.put(self.ex, "oi", t, r, d, source=source)
        self.last["oi"] = (t, d)
        self.good("oi", r)

    async def repair(self, first, last, segment):
        # Recovered rows stay separate from the observed WS CVD.
        try:
            for page in range(60):
                if page:
                    await asyncio.sleep(1)
                data, r = await self.api.get("trade", fromId=first, limit=min(1000, last - first + 1))
                if not data:
                    break
                for x in data:
                    if x["a"] != first:
                        raise ValueError("missing aggregate ID")
                    key, t, d = trade(self.ex, dict(x, s="BTCUSDT"))
                    self.w.put(self.ex, "recovered_trade", t, r, d, key, "rest:aggTrades")
                    first += 1
                if first > last:
                    return
            raise ValueError("unfilled aggregate range")
        except Exception as e:
            logging.warning("incomplete trade repair %s-%s %s", first, last, e)
            self.w.gap(self.ex, "recovered_trade", segment, f"missing {first}-{last}", now())

    async def recent(self, start, end):
        try:
            data, r = await self.api.get("recent-trade", limit=1000)
            for x in data:
                if start < int(x["time"]) < end:
                    key, t, d = trade(
                        self.ex,
                        dict(
                            s=x["symbol"],
                            i=x["execId"],
                            T=x["time"],
                            p=x["price"],
                            v=x["size"],
                            S=x["side"],
                        ),
                    )
                    d["raw"] = x
                    self.w.put(self.ex, "recovered_trade", t, r, d, key, "rest:recent-trade")
        except Exception as e:
            logging.warning("partial recent-trade repair %s", e)
            self.w.gap(self.ex, "recovered_trade", start, type(e).__name__, end)

    def message(self, ch, j, r, parser):
        ex = self.ex
        bn = ex == "binance"
        n = 1
        if ch == "book":
            if not parser.apply(j):
                return
            t = timestamp(j["E"] if bn else j["ts"])
            if self.due(ch, r, 1000):
                d = parser.metrics()
                self.w.put(ex, ch, t, r, d, key=f"{t}:{parser.uid}")
                self.last[ch] = t, d
        elif ch == "trade":
            rows = [j] if bn else j["data"]
            n = len(rows)
            for x in rows:
                key, t, d = trade(ex, x)
                if bn:
                    if self.agg_id is not None and x["a"] > self.agg_id + 1:
                        self.bad(ch, f"aggregate IDs {self.agg_id+1}-{x['a']-1}")
                        task = asyncio.create_task(self.repair(self.agg_id + 1, x["a"] - 1, r))
                        self.repairs.add(task)
                        task.add_done_callback(self.repairs.discard)
                    self.agg_id = max(self.agg_id or 0, x["a"])
                elif self.health[ch].outage and self.previous_time and x is rows[0]:
                    task = asyncio.create_task(self.recent(self.previous_time, t))
                    self.repairs.add(task)
                    task.add_done_callback(self.repairs.discard)
                self.previous_time = max(t, self.previous_time or 0)
                self.w.put(ex, ch, t, r, d, key, segment=self.segment)
                if t >= self.last.get(ch, (0,))[0]:
                    self.last[ch] = t, d

        elif ch == "liquidation":
            rows = [j["o"]] if bn else j["data"]
            n = len(rows)
            seen = {}
            for x in rows:
                key, t, d = liquidation(ex, x)
                seen[key] = seen.get(key, 0) + 1
                self.w.put(ex, ch, t, r, d, key + ":" + str(seen[key]))
        else:
            t, d = parser.apply(j, self.hours)
            if bn:
                last = self.last.get("trade")
                d.update(last=last[1]["price"] if last else None, last_ms=last[0] if last else None)
            self.last[ch] = t, d
            if self.due(ch, r, 1000):
                self.w.put(ex, ch, t, r, d)
            if not bn:
                if self.due("oi", r, 5000):
                    v = d["raw"]
                    self.emit_oi(
                        t,
                        r,
                        v["openInterest"],
                        v.get("singleOpenInterest"),
                        "ws:tickers",
                        {
                            "changed_ms": d["changed"]["openInterest"],
                            "single": v.get("singleOpenInterest"),
                        },
                    )
                if not self.health["oi"].success:
                    self.health["oi"].attempts = self.health["oi"].success = 1
        self.good(ch, r, n)

    async def listen(self, ch):
        ex = self.ex
        h = self.health[ch]
        failures = 0
        while True:
            h.attempts += 1
            count = h.messages
            try:
                async with socket(ex, ch) as ws:
                    self.sockets[ch] = ws
                    sub = subscription(ex, ch)
                    if sub:
                        await ws.send(encode(sub))
                    h.success += 1
                    parser = Book(ex) if ch == "book" else Ticker(ex)
                    if ch == "book" and not sub:
                        # websockets buffers ordered deltas during the REST snapshot.
                        snapshot, _ = await self.api.get("book", limit=1000)
                        parser.seed(snapshot)
                    deadline = time.monotonic() + 23 * 3600 + random.uniform(0, 1200)
                    ping = time.monotonic() + 15
                    last_data = now()
                    subscribed = not sub
                    while True:
                        if time.monotonic() > deadline:
                            raise TimeoutError("planned rotation")
                        if sub and time.monotonic() >= ping:
                            await ws.send('{"op":"ping"}')
                            ping = time.monotonic() + 15
                        if ch == "liquidation" and subscribed:
                            self.good(ch, now(), 0)
                        try:
                            raw = await asyncio.wait_for(ws.recv(), 3)
                        except TimeoutError:
                            if now() - last_data > LIMIT[ch] and (ch != "liquidation" or not subscribed):
                                raise TimeoutError("data stale")
                            continue
                        r = now()
                        j = json.loads(raw)
                        if j.get("success") is False:
                            raise ValueError("subscription rejected")
                        if "op" in j:
                            if j["op"] == "subscribe":
                                subscribed = True
                            continue
                        if sub and j.get("topic") != ROUTES[ex][1][ch]:
                            raise ValueError("topic mismatch")
                        subscribed = True
                        if ch == "book" and r - int(j.get("E", j.get("ts"))) > LIMIT["book"]:
                            raise TimeoutError("old depth stream")
                        self.message(ch, j, r, parser)
                        last_data = r
            except sqlite3.Error:
                raise
            except Exception as e:
                self.bad(ch, type(e).__name__ + " " + str(e)[:120])
                failures = 0 if count != h.messages else failures + 1
                pause = delay(failures)
                if getattr(getattr(e, "response", None), "status_code", 0) in (403, 418, 429, 451):
                    pause = 600
                await asyncio.sleep(pause)
            finally:
                self.sockets.pop(ch, None)

    async def sample(self, ch):
        ex = self.ex
        if ch == "oi":
            x, r = await self.api.get("oi")
            self.emit_oi(timestamp(x["time"]), r, x["openInterest"], None, "rest:openInterest", x)
        elif ch == "interval":
            rows, r = await self.api.get("interval")
            self.hours = number(
                next(x["fundingIntervalHours"] for x in rows if x["symbol"] == "BTCUSDT")
            )
        elif ch == "history":
            previous = self.w.db.execute(
                "SELECT max(event_ms) FROM events WHERE exchange=? AND channel='kline'", (ex,)
            ).fetchone()[0]
            days = min(7, max(1 / 24, (now() - previous) / 86400000)) if previous else 7
            if await backfill(self.api, self.w, days):
                raise ValueError("history incomplete")
        else:
            bn = ex == "binance"
            x, r = await self.api.get("ticker" if bn else "tickers")
            x = x if bn else x[0]
            mark = number(x["markPrice"])
            tick = self.last.get("ticker")
            if not tick:
                raise ValueError("ticker unavailable")
            t, d = tick
            check = dict(
                ws_ms=t,
                ws_mark=d["mark"],
                rest_mark=mark,
                delta_bp=10000 * (d["mark"] / mark - 1),
                ws_index=d["index"],
                rest_index=number(x["indexPrice"]),
                ws_rate=d["rate"],
                rest_rate=number(x["lastFundingRate" if bn else "fundingRate"], False),
                raw=x,
            )
            if not bn:
                check.update(rest_oi=x["singleOpenInterest"], ws_oi=d["raw"]["singleOpenInterest"])
            self.w.put(ex, ch, None, r, check, r, "rest_vs_ws")

    async def poll(self, ch, seconds):
        h = self.health[ch]
        if ch == "validation":
            await asyncio.sleep(12)
        while True:
            start = time.monotonic()
            h.attempts += 1
            try:
                await self.sample(ch)
                h.success += 1
                if ch != "oi":
                    self.good(ch, now())
            except sqlite3.Error:
                raise
            except Exception as e:
                self.bad(ch, type(e).__name__ + " " + str(e)[:100])
            await asyncio.sleep(
                max(1, min(seconds, 30) if h.outage else seconds - (time.monotonic() - start))
            )

    def tasks(self):
        polls = {"history": 300, "validation": 60}
        if self.ex == "binance":
            polls.update(interval=3600, oi=7)
        return [self.listen(ch) for ch in ROUTES[self.ex][1]] + [
            self.poll(k, v) for k, v in polls.items()
        ]


def record(feeds, t, start, stopped=False):
    w = feeds[0].w
    if not stopped and shutil.disk_usage(DB.parent).free < 4 * 1024**3:
        raise OSError("M3 storage reserve reached (4 GiB); collection stopped")
    with w.db as db:
        for f in feeds:
            for ch, h in f.health.items():
                db.execute(
                    "INSERT OR REPLACE INTO health VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        f.ex,
                        ch,
                        t,
                        "stopped" if stopped else h.state(t, ch),
                        h.last,
                        h.attempts,
                        h.success,
                        h.errors,
                        h.messages,
                        w.duplicates.get((f.ex, ch), 0),
                    ),
                )
        usage = resource.getrusage(resource.RUSAGE_SELF)
        disk = sum(p.stat().st_size for p in DB.parent.glob(DB.name + "*") if p.exists())
        db.execute(
            "INSERT INTO resources VALUES(?,?,?,?,?)",
            (start, t, usage.ru_utime + usage.ru_stime, usage.ru_maxrss, disk),
        )


async def drill(feed, after):
    await asyncio.sleep(after)
    ws = feed.sockets.get("trade")
    if ws and not ws.close_code:
        logging.warning("controlled disconnect %s trade", feed.ex)
        await ws.close(code=4001, reason="M3 recovery drill")


async def run(args, exchanges):
    os.umask(0o077)
    with exclusive(), closing(connect()) as db:
        retain(db, args.retain_days, args.archive)
        w = Writer(db)
        start = now()
        feeds = [Feed(e, w, start) for e in exchanges]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        with db:
            db.execute("INSERT INTO runs VALUES(?,NULL,'live',?)", (start, encode(vars(args))))
            for f in feeds:
                prev = db.execute("SELECT max(at_ms) FROM health WHERE exchange=?", (f.ex,)).fetchone()[
                    0
                ]
                if prev:
                    prior = db.execute(
                        "SELECT event_ms,identity FROM events WHERE exchange=? AND channel='trade' ORDER BY event_ms DESC,id DESC LIMIT 1",
                        (f.ex,),
                    ).fetchone()
                    if prior and start - prior[0] < 3600000:
                        f.previous_time = prior[0]
                        if f.ex == "binance":
                            f.agg_id = int(prior[1])
                    for ch in ROUTES[f.ex][1]:
                        f.health[ch].outage = w.gap(f.ex, ch, prev, "restart")
        jobs = [asyncio.create_task(c) for f in feeds for c in f.tasks()]
        drills = (
            [asyncio.create_task(drill(f, args.drill_after)) for f in feeds] if args.drill_after else []
        )
        check = start
        next_clean = start + 86400000
        deadline = time.monotonic() + args.seconds if args.seconds else float("inf")
        logging.info("start %s %s", exchanges, start)
        try:
            while not stop.is_set() and time.monotonic() < deadline:
                for job in jobs:
                    if job.done():
                        job.result()
                w.flush()
                t = now()
                if t >= check:
                    record(feeds, t, start)
                    check = t + 2000
                if t >= next_clean:
                    retain(db, args.retain_days, args.archive)
                    next_clean = t + 86400000
                try:
                    await asyncio.wait_for(stop.wait(), 0.25)
                except TimeoutError:
                    pass
        finally:
            tasks = jobs + drills + [task for f in feeds for task in f.repairs]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for f in feeds:
                await f.api.client.aclose()
            w.flush()
            end = now()
            record(feeds, end, start, True)
            with db:
                for f in feeds:
                    for h in f.health.values():
                        if h.outage:
                            w.recover(h.outage, end)
                db.execute("UPDATE runs SET end_ms=? WHERE start_ms=?", (end, start))
            logging.info("stop %s", end)
        return 0
