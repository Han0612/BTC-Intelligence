"""Contract fixtures are synthetic, not live evidence."""

import asyncio
import json
import sqlite3
from contextlib import closing
from argparse import Namespace

import httpx
import pytest

from btc_intelligence.derivatives import now, subscription, ROUTES
from btc_intelligence.derivatives.normalize import Book, Ticker, oi, liquidation, timestamp, trade
from btc_intelligence.derivatives.storage import Writer, connect, exclusive, retain
from btc_intelligence.derivatives.rest import API, history_row
from btc_intelligence.derivatives import service
from btc_intelligence.derivatives.report import latest_row, availability, snapshot
from btc_intelligence.derivatives.preflight import percentiles

T = 1700000000123
BN = dict(s="BTCUSDT", a=12, m=True, T=T, p="50000.1", q="0.002")
BY = dict(s="BTCUSDT", i="uuid", S="Buy", T=T, p="50000.1", v="0.002")


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    with closing(connect()) as db:
        yield db


@pytest.mark.parametrize(
    "ex,row,side,kind",
    [
        ("binance", BN, "SELL", "aggTrade"),
        ("binance", dict(BN, m=False), "BUY", "aggTrade"),
        ("bybit", BY, "BUY", "publicTrade"),
        ("bybit", dict(BY, S="Sell"), "SELL", "publicTrade"),
    ],
)
def test_trade(ex, row, side, kind):
    key, t, d = trade(ex, row)
    assert (t, d["side"], d["kind"], d["amount"]) == (T, side, kind, "100.0002")
    assert d["raw"] == row


@pytest.mark.parametrize(
    "ex,row,side,price,qty,kind",
    [
        ("binance", dict(BN, S="SELL", z="0.001", ap="50001"), "LONG", 50001, 0.001, "average_fill"),
        ("binance", dict(BN, S="BUY", z="0", ap="0"), "SHORT", 50000.1, 0.002, "order"),
        ("bybit", BY, "LONG", 50000.1, 0.002, "bankruptcy"),
        ("bybit", dict(BY, S="Sell"), "SHORT", 50000.1, 0.002, "bankruptcy"),
    ],
)
def test_liquidation(ex, row, side, price, qty, kind):
    key, t, d = liquidation(ex, row)
    assert (d["side"], d["price"], d["btc"], d["price_type"]) == (side, price, qty, kind)
    assert d["estimated_usdt"] == price * qty
    assert d["raw"]["S"] == row["S"]


def test_oi_rounding_units():
    assert oi("10", "binance", 50000)["usd_est"] == 500000
    assert oi("10", "bybit")["btc"] == 5
    assert oi("10.001", "bybit", 50000, "5.001")["btc"] == 5.001
    assert oi("10", "bybit")["usd_est"] is None
    with pytest.raises(ValueError):
        oi("10", "bybit", 50000, "10")


def test_ticker_merge_and_funding():
    ticker = Ticker("bybit")
    base = dict(
        symbol="BTCUSDT",
        markPrice="101",
        indexPrice="100",
        lastPrice="102",
        fundingRate="-0.001",
        nextFundingTime=str(T + 5000),
        fundingIntervalHour="4",
        openInterest="4",
        singleOpenInterest="2",
    )
    _, old = ticker.apply(dict(ts=T, type="snapshot", data=base))
    _, new = ticker.apply(dict(ts=T + 1, type="delta", data={"symbol": "BTCUSDT", "markPrice": "102"}))
    assert (old["mark"], new["mark"], new["rate"], new["interval_h"]) == (101, 102, -0.001, 4)
    assert new["changed"]["fundingRate"] == T and new["premium"] == pytest.approx(0.02)
    _, a = Ticker("binance").apply(dict(s="BTCUSDT", p="9", i="10", r="0", E=T, T=T + 5000))
    assert a["interval_h"] is None and a["next_ms"] == T + 5000
    assert (
        history_row("bybit", "settled", dict(fundingRateTimestamp=T, fundingRate=".002"))[1]["rate"]
        == 0.002
    )


def levels(step=0.01):
    return [[(100 - step * i, 1) for i in range(1, 51)], [(100 + step * i, 2) for i in range(1, 51)]]


def test_binance_depth_bridge():
    book = Book("binance")
    b, a = levels()
    book.seed(dict(bids=b, asks=a, lastUpdateId=100))
    x = dict(U=99, u=101, pu=98, b=[], a=[], s="BTCUSDT")
    assert not book.apply(dict(x, u=98))
    assert book.apply(x)
    assert book.apply(dict(x, pu=101, u=105, b=[[99.99, "0"]]))
    m = book.metrics()
    assert m["bid"] == 99.98 and m["spread"] == pytest.approx(0.03)
    assert m["bands_bp"][25] and m["bands_bp"][100] is None
    with pytest.raises(ValueError):
        book.apply(dict(x, pu=104, u=109))
    with pytest.raises(ValueError):
        book.metrics()


def test_bybit_new_snapshot_and_broken_sequence():
    book = Book("bybit")
    b, a = levels(0.1)
    x = dict(u=20, seq=200, s="BTCUSDT", b=b, a=a)
    with pytest.raises(ValueError):
        book.apply(dict(type="delta", data=x))
    book.apply(dict(type="snapshot", data=x))
    book.apply(dict(type="delta", data=dict(x, u=21, seq=255, b=[(99.9, 5)], a=[])))
    assert book.metrics()["bid_btc"] == 54
    with pytest.raises(ValueError):
        book.apply(dict(type="delta", data=dict(x, u=24, seq=300)))
    assert not book.ready
    book.apply(dict(type="snapshot", data=dict(x, u=1)))
    assert book.metrics()["bid_btc"] == 50
    with pytest.raises(ValueError):
        book.apply(dict(type="delta", data=dict(x, u=2, b=[[104, 1]])))
    assert not book.ready


def test_cvd_dedupe_and_segments(db, monkeypatch):
    w = Writer(db)
    monkeypatch.setattr("btc_intelligence.derivatives.storage.now", lambda: T + 110)
    for key, buy, seg in [(1, True, T), (1, True, T), (2, False, T), (3, False, T + 2)]:
        w.put(
            "binance",
            "trade",
            T + key,
            T + 100,
            dict(side="BUY" if buy else "SELL", btc=key),
            key,
            segment=seg,
        )
    w.flush()
    rows = db.execute(
        "SELECT period,segment,n,delta,cvd FROM derivative_trade_aggregates ORDER BY 1,2"
    ).fetchall()
    assert [tuple(x) for x in rows] == [
        (p, s, n, v, v) for p in (1000, 60000) for s, n, v in ((T, 2, -1), (T + 2, 1, -3))
    ]
    assert w.duplicates["binance", "trade"] == 1
    row = latest_row(db, "binance", "trade", T + 200)
    assert row["receive_delay_ms"] == 97 and row["write_delay_ms"] == 10
    assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert db.execute("pragma journal_mode").fetchone()[0] == "wal"


def test_time_and_age():
    with pytest.raises(ValueError):
        timestamp(1700000000)
    assert percentiles([-4, 1, 9]) == [1, 9, 9]
    assert service.Health(last=T).state(T + 9000, "book") == "stale"
    assert service.Health(last=T).state(T + 9000, "liquidation") == "ok"
    assert service.Health().state(T, "trade") == "starting"


def test_rate_limit(db, monkeypatch):
    async def main():
        api = API("binance")
        await api.client.aclose()

        def reply(req):
            assert req.url.params["symbol"] == "BTCUSDT"
            return httpx.Response(429, headers={"Retry-After": "120"})

        async with httpx.AsyncClient(
            base_url="https://fapi.binance.com", transport=httpx.MockTransport(reply)
        ) as client:
            api.client = client
            with pytest.raises(httpx.HTTPStatusError):
                await api.get("oi")
            assert api.allowed - service.time.monotonic() > 119

    asyncio.run(main())


def test_fault_isolation_and_resubscribe(db, monkeypatch):
    class WS:
        def __init__(self, ex):
            self.ex = ex

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, raw):
            assert json.loads(raw)["args"] == ["publicTrade.BTCUSDT"]
            subscribed.append(1)

        async def recv(self):
            if self.ex == "bybit" and len(subscribed) == 1:
                raise ConnectionError("heartbeat")
            if self.ex in received:
                await asyncio.Event().wait()
            received.add(self.ex)
            return json.dumps(
                BN if self.ex == "binance" else dict(data=[BY], topic="publicTrade.BTCUSDT")
            )

    subscribed = []
    received = set()
    monkeypatch.setattr(service, "socket", lambda ex, ch: WS(ex))
    monkeypatch.setattr(service, "delay", lambda n: 0)

    async def main():
        w = Writer(db)
        b, y = [service.Feed(e, w, T) for e in ("binance", "bybit")]
        jobs = [asyncio.create_task(f.listen("trade")) for f in [b, y]]
        try:
            for _ in range(50):
                if all(f.health["trade"].messages for f in [b, y]):
                    break
                await asyncio.sleep(0.002)
            assert len(subscribed) == 2
            assert b.health["trade"].errors == 0
            assert y.health["trade"].errors == 1
            w.flush()
            assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 2
            row = db.execute("SELECT * FROM gaps").fetchone()
            assert row["end_ms"] and row["exchange"] == "bybit"
        finally:
            for j in jobs:
                j.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            for f in (b, y):
                await f.api.client.aclose()

    asyncio.run(main())


def test_data_timeout(db, monkeypatch):
    class Silent:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def recv(self):
            raise TimeoutError()

    monkeypatch.setattr(service, "socket", lambda ex, ch: Silent())
    monkeypatch.setitem(service.LIMIT, "trade", -1)

    async def main():
        f = service.Feed("binance", Writer(db), T)
        task = asyncio.create_task(f.listen("trade"))
        try:
            await asyncio.sleep(0.01)
            assert f.health["trade"].outage
            assert "data stale" in db.execute("SELECT reason FROM gaps").fetchone()[0]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await f.api.client.aclose()

    asyncio.run(main())


def test_batch_failure_rollback(db):
    w = Writer(db)
    db.execute(
        "CREATE TRIGGER fail BEFORE INSERT ON events WHEN NEW.identity='bad' BEGIN SELECT RAISE(ABORT,'disk'); END"
    )
    for key in ("good", "bad"):
        w.put("bybit", "ticker", T, T, {}, key)
    with pytest.raises(sqlite3.IntegrityError):
        w.flush()
    assert len(w.rows) == 2 and db.execute("select count(*) from events").fetchone()[0] == 0
    db.execute("DROP TRIGGER fail")
    w.flush()
    assert db.execute("select count(*) from events").fetchone()[0] == 2


def test_refuse_other_db_and_duplicate_lock(tmp_path):
    path = tmp_path / "production.sqlite3"
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE candles(id)")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        connect(path)
    link = tmp_path / "derivatives.sqlite3"
    link.symlink_to(path)
    with pytest.raises(ValueError):
        connect(link)
    assert path.read_bytes() == before
    with exclusive(path), pytest.raises(BlockingIOError):
        with exclusive(path):
            pass


def test_retention(db):
    import gzip
    from pathlib import Path

    w = Writer(db)
    w.put("bybit", "trade", T, T, dict(side="BUY", btc=0.25), "id", segment=T)
    w.flush()
    retain(db, 1, True)
    assert db.execute("select count(*) from events").fetchone()[0] == 0
    assert db.execute("select period from flows").fetchone()[0] == 60000
    with gzip.open(next(Path("data/archive").rglob("*.gz")), "rt") as f:
        assert json.loads(f.readline())["identity"] == "id"


def test_timed_stop_flushes_and_unlocks(db, monkeypatch):
    async def wait(f):
        f.w.put(f.ex, "oi", T, T, {"btc": 123})
        await asyncio.Event().wait()

    monkeypatch.setattr(service.Feed, "tasks", lambda self: [wait(self)])
    args = Namespace(retain_days=7, archive=False, seconds=0.05, drill_after=None)
    assert asyncio.run(service.run(args, ["binance"])) == 0
    with exclusive():
        assert db.execute("select end_ms from runs").fetchone()[0]
        assert db.execute("select count(*) from events").fetchone()[0] == 1


def test_history_separate_and_missing_window(db):
    w = Writer(db)
    for i in range(2):
        t = T + i * 300000
        w.put("bybit", "oi_5m", t, t, {"btc": 25}, source="rest:open-interest")
    w.put("bybit", "oi", T, T, {"btc": 20})
    w.flush()
    snap = snapshot(db, "bybit", T + 1000, {})
    assert snap["oi"]["change"][1] is None
    assert snap["flow_5m"]["delta_btc"] is None
    assert not snap["observed_liquidations"][5]["monitored"]


def test_availability_missing_heartbeat(db):
    for i, state in [(0, "ok"), (2000, "down"), (4000, "ok")]:
        db.execute("INSERT INTO health VALUES('binance','book',?,?,0,2,2,1,1,0)", (T + i, state))
    result = availability(db, "binance", T, T + 10000)
    assert result["book"]["availability"] == 0.6
