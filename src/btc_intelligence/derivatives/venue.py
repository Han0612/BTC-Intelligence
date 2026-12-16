"""OKX public-feed specialization of the M3-A connection supervisor."""

import asyncio
from . import ROUTES
from . import okx
from .normalize import timestamp
from .service import Feed, Health


class OKXFeed(Feed):
    def __init__(self, ex, writer, start):
        super().__init__(ex, writer, start)
        self.contract = None
        self.ready = asyncio.Event()
        self.health["public/instruments"] = Health()

    async def sample(self, ch):
        if ch == "validation":
            rows, r = await self.api.get("public/mark-price")
            pair = okx.mark_pair(rows[0], r, self.last.get("mark"))
            self.w.put(self.ex, ch, None, r, pair, r, "rest_vs_ws")
            return
        if ch != "public/instruments":
            return await super().sample(ch)
        rows, r = await self.api.get(ch)
        self.metadata(rows[0], r, "rest:" + ch)

    def metadata(self, x, r, source):
        try:
            new = okx.Contract.parse(x)
        except Exception:
            self.generation += 1
            self.contract = None
            self.ready.clear()
            raise
        if self.contract and self.contract != new:
            self.generation += 1
        self.contract = new
        self.w.put("okx", "metadata", None, r, x, r, source)
        self.ready.set()

    async def listen(self, ch):
        if ch in ("trade", "oi", "book", "liquidation"):
            await self.ready.wait()
        await super().listen(ch)

    def tasks(self):
        return [self.listen(ch) for ch in ROUTES[self.ex][1]] + [
            self.poll("public/instruments", 3600),
            self.poll("clock", 30),
            self.poll("validation", 60),
            self.poll("kline", 60),
            self.poll("settled", 300),
        ]

    def message(self, ch, j, r, parser):
        source = "ws:" + ROUTES["okx"][1][ch]
        if ch == "candle":
            return super().message(ch, j, r, parser)
        count = 0
        for x in j["data"]:
            if ch in ("liquidation", "instrument") and x["instId"] != okx.SWAP:
                continue
            if ch != "book" and x["instId"] != ("BTC-USDT" if ch == "index" else okx.SWAP):
                raise ValueError("unexpected OKX instrument")
            if ch == "instrument":
                self.metadata(x, r, source)
            elif ch == "book":
                if not self.contract or parser.contract != self.contract:
                    raise ValueError("metadata changed")
                parser.apply(j)
                if self.due(ch, r, 1000):
                    t = timestamp(x["ts"])
                    self.w.put(
                        self.ex,
                        ch,
                        t,
                        r,
                        dict(**parser.metrics(), **self.contract.units()),
                        f"{t}:{parser.uid}",
                        source,
                    )
            elif ch == "trade":
                k, t, d = self.contract.trade(x)
                self.w.put(self.ex, ch, t, r, d, k, source, self.segment)
            elif ch == "liquidation":
                for i, item in enumerate(x["details"]):
                    k, t, d = self.contract.liquidation(item)
                    d.update(delivery=okx.delivery(r - t), pre_run=t < self.start)
                    self.w.put(self.ex, ch, t, r, d, f"{k}:{i}", source)
                    count += 1
                continue
            else:
                t = timestamp(x["ts"])
                if ch == "oi":
                    d = self.contract.interest(x, self.last.get("mark"))
                elif ch == "funding":
                    d = okx.funding(x)
                else:
                    d = okx.quote(ch, x)
                    self.last[ch] = t, d[ch if ch != "ticker" else "last"]
                    if ch == "ticker":
                        for field in ("mark", "index"):
                            ref = self.last.get(field)
                            if ref and abs(t - ref[0]) <= 7000:
                                d[field], d[field + "_ms"] = ref[1], ref[0]
                        if "mark" in d and "index" in d:
                            d["premium"] = d["mark"] / d["index"] - 1
                if ch in ("funding", "oi") or self.due(ch, r, 1000):
                    self.w.put(self.ex, ch, t, r, d, source=source)
            count += 1
        if count:
            self.good(ch, r, count)
