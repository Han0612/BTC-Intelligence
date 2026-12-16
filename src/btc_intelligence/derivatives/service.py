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

from . import now, socket, subscription, ROUTES
from .normalize import Book, Ticker, oi, trade, liquidation, timestamp, number
from .rest import API, HISTORY, backfill, Cooling
from .quality import Clock, mono
from .storage import DB, Writer, connect, encode, exclusive, retain

LIMIT = {
    "instrument": 45000,
    "public/instruments": 7200000,
    "mark": 8000,
    "index": 10000,
    "funding": 180000,
    "candle": 75000,
    "trade": 15000,
    "book": 5000,
    "ticker": 7000,
    "oi": 30000,
    "liquidation": 45000,
    "validation": 150000,
    "interval": 7200000,
    "history": 900000,
    "clock": 120000,
    **{ch: 900000 for entries in HISTORY.values() for ch in entries},
}


@dataclass
class Health:
    last: int = 0
    attempts: int = 0
    success: int = 0
    errors: int = 0
    messages: int = 0
    outage: int | None = None

    stage: str = "starting"
    steady: int = 0
    connected: bool = False
    subscribed: bool = False
    reason: str | None = None
    seen: int = 0

    def state(self, t, ch):
        if self.outage:
            return self.stage if self.stage != "starting" else "down"
        if not self.last:
            return self.stage
        age = mono() - self.steady if self.steady else t - self.last
        return "stale" if age > LIMIT[ch] else "ok"


def delay(n):
    return min(60, 2 ** min(n, 6)) + random.random()


class Feed:
    def __init__(self, ex, writer, start):
        self.ex = ex
        self.w = writer
        self.api = API(ex, writer.db)
        self.clock = writer.clocks[ex] = Clock()
        self.start = start
        self.health = {
            k: Health() for k in (*ROUTES[ex][1], "oi", "validation", "clock", *HISTORY[ex])
        }
        if ex == "binance":
            self.health["interval"] = Health()
        self.loop_lag = 0
        self.pause = None
        self.generation = 0
        self.hours = None
        self.last = {}
        self.segment = start
        self.agg_id = None
        self.oi_time = None
        self.previous_time = None
        self.published = {}
        self.sockets = {}
        self.repairs = set()
        self.resume_after = 0

    def watch(self, wall, steady):
        previous = self.clock.anchor
        if self.clock.observe(wall, steady) and previous:
            jump = wall - previous[0] - (steady - previous[1])
            logging.warning("%s clock or execution discontinuity delta=%d ms", self.ex, jump)
            if wall - previous[0] > 5000 or steady - previous[1] > 5000:
                self.generation += 1
                self.pause = [previous[0], wall]
                for ch in ROUTES[self.ex][1]:
                    self.bad(ch, "runtime interruption", "recovering")

    def good(self, ch, r, n=1):
        h = self.health[ch]
        if h.outage:
            self.w.recover(h.outage, r)
            h.outage = None
        if ch in self.sockets:
            # The first valid frame can also expose an aggregate-ID gap.
            # Keep the gap, but don't mark the new connection as disconnected.
            h.connected = h.subscribed = True
        h.last = r
        h.steady = mono()
        h.stage = "ok"
        h.reason = None
        h.messages += n

    def bad(self, ch, reason, state="failed"):
        h = self.health[ch]
        h.errors += 1
        h.stage = state
        h.reason = reason
        if ch in ROUTES[self.ex][1]:
            h.connected = h.subscribed = False
        if not h.outage:
            h.outage = self.w.gap(self.ex, ch, h.last or self.start, reason)
        if ch == "trade":
            self.segment = now()
        if ch == "ticker" and self.ex == "bybit":
            self.bad("oi", reason, state)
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
        if self.ex == "binance":
            if self.oi_time is not None and self.oi_time >= t:
                if self.health["oi"].steady and mono() - self.health["oi"].steady < LIMIT["oi"]:
                    return
                raise ValueError("OI timestamp stale")
            self.oi_time = t
        self.w.put(self.ex, "oi", t, r, d, source=source)
        self.last["oi"] = (t, d)
        self.good("oi", r)

    async def repair(self, first, last, segment):
        # Recovered rows stay separate from the observed WS CVD.
        try:
            for page in range(60):
                if page:
                    await asyncio.sleep(1)
                data, r = await self.api.get(
                    "trade", fromId=first, limit=min(1000, last - first + 1)
                )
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
        if ch == "candle":
            from .okx import candle

            frames = [j] if bn else [dict(j, data=[x]) for x in j["data"]]
            if not frames:
                raise ValueError("empty candle frame")
            n = len(frames)
            for frame in frames:
                row = candle(ex, frame)
                if row:
                    t, d = row
                    self.w.put(ex, "kline", t, r, d, source="ws:" + ROUTES[ex][1][ch])
        elif ch == "book":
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

    async def stream(self, ch, ws):
        h = self.health[ch]
        sub = subscription(self.ex, ch)
        h.connected = True
        h.success += 1
        h.stage = "connected"
        if sub:
            await ws.send(encode(sub))
        else:
            h.subscribed = True
        parser = Book(self.ex) if ch == "book" else Ticker(self.ex)
        ok = self.ex == "okx"
        quiet = ch in ("liquidation", "instrument")
        if ok and ch == "book":
            from .okx import Depth

            parser = Depth(self.contract)
        early = []
        generation = self.generation
        if ch == "book" and not sub:
            snapshot, _ = await self.api.get("book", limit=1000)
            parser.seed(snapshot)
        deadline = mono() + 23000 * 3600 + random.randrange(1200000)
        ping = mono() + 15000
        pending = None
        last_data = mono()
        while True:
            current = mono()
            if current >= deadline:
                raise TimeoutError("planned rotation")
            if generation != self.generation:
                raise TimeoutError("resume resync")
            if pending and current - pending > 10000:
                raise TimeoutError("application heartbeat timeout")
            if sub and current >= ping:
                await asyncio.wait_for(ws.send("ping" if ok else '{"op":"ping"}'), 3)
                pending = current
                ping = current + 15000
            if quiet and h.subscribed:
                # First acknowledgment plus the protocol ping watchdog; an empty
                # stream must never be treated as a stream of zero-valued events.
                self.good(ch, now(), 0)
            try:
                raw = await asyncio.wait_for(
                    ws.recv(),
                    (
                        min(3, max(0.01, (LIMIT[ch] - current + last_data) / 1000))
                        if not quiet
                        else 3
                    ),
                )
            except TimeoutError:
                if mono() - last_data > LIMIT[ch] and (not quiet or not h.subscribed):
                    raise TimeoutError("data stale")
                continue
            r = now()
            self.watch(r, mono())
            if generation != self.generation:
                raise TimeoutError("resume resync")
            if ok and raw == "pong":
                pending = None
                continue
            j = json.loads(raw)
            if ok:
                if j.get("event") == "error":
                    raise ValueError(f"OKX {j.get('code')} {j.get('msg')}")
                if j.get("event") == "notice":
                    logging.warning("OKX notice code=%s", j.get("code"))
                    if str(j.get("code")) == "64008":
                        raise ConnectionError("OKX service restart")
                    continue
                if j.get("arg") != sub["args"][0]:
                    raise ValueError("OKX subscription mismatch")
                if j.get("event") == "subscribe":
                    h.subscribed = True
                    h.stage = "subscribed"
                    for frame, received in early:
                        self.message(ch, frame, received, parser)
                        h.seen = received
                    early.clear()
                    continue
                if not h.subscribed:
                    # The business endpoint may send its initial candle before the ack.
                    if len(early) >= 32 or mono() - last_data > 5000:
                        raise ValueError("missing OKX acknowledgment")
                    early.append((j, r))
                    continue
            if j.get("success") is False:
                raise ValueError("subscription rejected")
            if "op" in j:
                if j["op"] == "subscribe" and j.get("success"):
                    h.subscribed = True
                    h.stage = "subscribed"
                if j["op"] in ("ping", "pong") and (
                    j.get("ret_msg") == "pong" or j["op"] == "pong"
                ):
                    pending = None
                if mono() - last_data > LIMIT[ch] and (not quiet or not h.subscribed):
                    raise TimeoutError("data stale")
                continue
            if sub and not ok and j.get("topic") != ROUTES[self.ex][1][ch]:
                raise ValueError("topic mismatch")
            h.subscribed = True
            if ch == "book":
                age = r - int(j["data"][0]["ts"] if ok else j.get("E", j.get("ts")))
                estimate = self.clock.estimate(mono())
                if estimate:
                    age += estimate[0]
                if age > LIMIT[ch]:
                    raise TimeoutError("old depth stream")
            h.seen = r
            old = h.messages
            self.message(ch, j, r, parser)
            if h.messages != old:
                last_data = mono()
            elif not quiet and mono() - last_data > LIMIT[ch]:
                raise TimeoutError("no valid update")
            await asyncio.sleep(0)

    async def listen(self, ch):
        ex = self.ex
        h = self.health[ch]
        failures = 0
        while True:
            count = h.messages
            invalidated = False
            if self.resume_after > mono():
                await asyncio.sleep((self.resume_after - mono()) / 1000)
            try:
                if ch == "book" and ex == "binance":
                    self.api.check("book")
                h.stage = "recovering" if h.errors else "starting"
                h.attempts += 1
                async with socket(ex, ch) as ws:
                    self.sockets[ch] = ws
                    try:
                        await self.stream(ch, ws)
                    except ValueError as e:
                        # Invalidate before awaiting the potentially slow WS close handshake.
                        if ch == "book":
                            self.bad(ch, type(e).__name__ + " " + str(e)[:100], "invalid")
                            invalidated = True
                        raise
            except sqlite3.Error:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as e:
                status = getattr(getattr(e, "response", None), "status_code", 0)
                state = getattr(e, "state", None) or (
                    "restricted"
                    if status in (403, 451)
                    else (
                        "limited"
                        if status in (418, 429)
                        else "invalid" if isinstance(e, ValueError) else "failed"
                    )
                )
                if not invalidated:
                    self.bad(ch, type(e).__name__ + " " + str(e)[:100], state)
                failures = 0 if count != h.messages else failures + 1
                pause = max(delay(failures), getattr(e, "seconds", 0))
                if status in (403, 418, 429, 451):
                    pause = max(pause, 600)
            finally:
                self.sockets.pop(ch, None)
                h.connected = h.subscribed = False
            await asyncio.sleep(pause)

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
        elif ch == "clock":
            samples, _ = await self.api.get("time")
            self.clock.measure(self.w.db, ex, *samples)
        elif ch in HISTORY[ex]:
            key, period, _ = HISTORY[ex][ch]
            previous = self.w.db.execute(
                "SELECT max(event_ms) FROM events WHERE exchange=? AND channel=?", (ex, ch)
            ).fetchone()[0]
            floor = previous or self.start
            days = min(7, max(1 / 24, (now() - floor) / 86400000)) if period else 1
            if await backfill(self.api, self.w, days, ch, live=True):
                raise ValueError("history incomplete")
            if period:
                last = self.w.db.execute(
                    "SELECT max(event_ms) FROM events WHERE exchange=? AND channel=?", (ex, ch)
                ).fetchone()[0]
                if not last or now() - last > period * 2 + 60000:
                    raise ValueError("series stale")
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
        key = (
            HISTORY[self.ex][ch][0]
            if ch in HISTORY[self.ex]
            else {
                "clock": "time",
                "validation": {"okx": "public/mark-price", "binance": "ticker", "bybit": "tickers"}[
                    self.ex
                ],
            }.get(ch, ch)
        )
        while True:
            start = time.monotonic()
            h.attempts += 1
            if h.outage:
                h.stage = "recovering"
            try:
                await self.sample(ch)
                h.success += 1
                if ch != "oi":
                    self.good(ch, now())
            except sqlite3.Error:
                raise
            except Exception as e:
                state = getattr(e, "state", None) or self.api.latest.get(key, "failed")
                if state == "ok":
                    state = "stale" if "stale" in str(e) else "invalid"
                self.bad(ch, type(e).__name__ + " " + str(e)[:96], state)
            wait = min(seconds, 30) if h.outage else seconds
            if ch == "clock" and not h.outage and h.success < 3:
                wait = 2
            try:
                self.api.check(key)
            except Cooling as e:
                # Cooldown is measured from the failure, not the start of the request.
                wait = max(wait, time.monotonic() - start + e.seconds + random.random())
            await asyncio.sleep(max(1, wait - (time.monotonic() - start)))

    def tasks(self):
        polls = {"clock": 30, "validation": 60}
        if self.ex == "binance":
            polls.update(interval=3600, oi=7)
        polls.update({ch: 60 if ch == "kline" else 300 for ch in HISTORY[self.ex]})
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
            est = f.clock.estimate(mono())
            details = dict(
                loop_lag_ms=f.loop_lag,
                max_pending=w.max_pending,
                max_flush_ms=w.max_flush_ms,
                clock_state=f.clock.state,
                offset=est,
                pause=f.pause,
                channels={
                    k: dict(
                        connected=h.connected,
                        subscribed=h.subscribed,
                        seen=h.seen,
                        reason=h.reason,
                        stage=h.stage,
                    )
                    for k, h in f.health.items()
                },
            )
            db.execute("INSERT INTO diagnostics VALUES(?,?,?)", (t, f.ex, encode(details)))
            f.pause = None
            f.loop_lag = 0
        usage = resource.getrusage(resource.RUSAGE_SELF)
        disk = sum(p.stat().st_size for p in DB.parent.glob(DB.name + "*") if p.exists())
        db.execute(
            "INSERT INTO resources VALUES(?,?,?,?,?)",
            (start, t, usage.ru_utime + usage.ru_stime, usage.ru_maxrss, disk),
        )


async def drill(feed, after, venue=False):
    await asyncio.sleep(after)
    if venue:
        feed.resume_after = mono() + 15000
        sockets = list(feed.sockets.items())
        logging.warning("controlled disconnect %s, %d channels", feed.ex, len(sockets))
        for ch, _ in sockets:
            feed.bad(ch, "M3 recovery drill", "recovering")
        await asyncio.gather(
            *(ws.close(code=4001, reason="M3 recovery drill") for _, ws in sockets)
        )
        return
    ws = feed.sockets.get("trade")
    if ws and not ws.close_code:
        logging.warning("controlled disconnect %s trade", feed.ex)
        await ws.close(code=4001, reason="M3 recovery drill")


def maintenance(args):
    # A dedicated WAL connection keeps compression out of the receive loop.
    with closing(connect()) as db:
        retain(db, args.retain_days, args.archive)


async def run(args, exchanges):
    os.umask(0o077)
    with exclusive(), closing(connect()) as db:
        retain(db, args.retain_days, args.archive)
        w = Writer(db)
        start = now()
        from .venue import OKXFeed

        feeds = [(OKXFeed if e == "okx" else Feed)(e, w, start) for e in exchanges]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        with db:
            db.execute("INSERT INTO runs VALUES(?,NULL,'live',?)", (start, encode(vars(args))))
            for f in feeds:
                prev = db.execute(
                    "SELECT max(at_ms) FROM health WHERE exchange=?", (f.ex,)
                ).fetchone()[0]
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
            [
                asyncio.create_task(
                    drill(f, args.drill_after, bool(getattr(args, "drill_exchange", None)))
                )
                for f in feeds
                if getattr(args, "drill_exchange", None) in (None, f.ex)
            ]
            if args.drill_after
            else []
        )
        check = previous_tick = mono()
        next_clean = start + 86400000
        deadline = time.monotonic() + args.seconds if args.seconds else float("inf")
        logging.info("start %s %s", exchanges, start)
        try:
            while not stop.is_set() and time.monotonic() < deadline:
                for job in jobs:
                    if job.done():
                        job.result()
                steady = mono()
                for f in feeds:
                    f.loop_lag = max(f.loop_lag, steady - previous_tick - 250)
                    f.watch(now(), steady)
                previous_tick = steady
                w.flush()
                t = now()
                if steady >= check:
                    record(feeds, t, start)
                    check = steady + 2000
                if t >= next_clean:
                    jobs.append(asyncio.create_task(asyncio.to_thread(maintenance, args)))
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
