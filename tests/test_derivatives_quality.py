import asyncio
import gzip
import json
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from websockets.client import ClientProtocol
from websockets.uri import parse_uri

from btc_intelligence.derivatives import MarketConnection, audit, service, storage, now
from btc_intelligence.derivatives.normalize import Book
from btc_intelligence.derivatives.quality import Clock, mono, server_ms
from btc_intelligence.derivatives.report import stats, snapshot, sources
from btc_intelligence.derivatives.rest import API, Cooling, backfill

T = 1800000000000


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    with closing(storage.connect()) as db:
        yield db


def stable(db):
    c = Clock()
    for i in range(3):
        local = T + i * 1000
        at = mono() - 5000 + i * 1000
        c.measure(db, "binance", local, local + 40, at, at + 40, local + 2020)
    return c


def test_offset_corrects_but_does_not_erase_negative(db):
    w = storage.Writer(db)
    w.clocks["binance"] = stable(db)
    for i, raw in enumerate([-1950, -2010]):
        w.put("binance", "ticker", T + 5000 + i, T + 5000 + i + raw, {})
    w.flush()
    m = stats(db, "binance", T, T + 10000)["latency"]["ticker"]
    assert m["negative"] == 2 and m["corrected_negative"] == 1
    assert m["receive_ms"] == [-2010, -1950, -1950]
    assert m["corrected_ms"] == [-10, 50, 50] and m["confidence"] == "trusted"


def test_offset_step_and_expiry(db):
    c = stable(db)
    c.observe(T, 100)
    assert c.observe(T - 1800, 300)
    assert not c.calibration and c.state == "jump_or_pause"
    assert not stable(db).stamp(mono() + 130000)
    c = stable(db)
    assert not c.add(T, T + 15, mono(), mono() + 15, T + 17)
    assert c.state == "offset_shift"


def test_untrusted_latency(db):
    w = storage.Writer(db)
    w.put("bybit", "ticker", T + 2500, T, {})
    w.flush()
    d = stats(db, "bybit", T, T + 5000)["latency"]["ticker"]
    assert d["confidence"] == "untrusted" and d["negative"] == 1
    assert d["corrected_ms"] is None and d["corrected_negative"] is None


def test_time_units_and_rtt():
    c = Clock()
    assert server_ms("bybit", {"timeNano": str(T * 10**6)}) == T
    with pytest.raises(ValueError):
        server_ms("binance", {"serverTime": T // 1000})
    for i in range(5):
        assert c.add(T, T + 501, i, i + 501, T + 250) is None
    assert c.add(T, T + 5000, 0, 1, T + 50) is None and c.state == "jump_during_request"


def test_sleep_invalidation(db):
    async def main():
        f = service.Feed("binance", storage.Writer(db), T)
        try:
            f.watch(T, 1)
            f.good("book", T)
            f.watch(T + 900000, 101)
            assert f.generation == 1 and f.health["book"].outage
            f.sockets["book"] = object()
            f.good("book", T + 900001)
            assert f.health["book"].connected and f.health["book"].subscribed
            assert f.health["book"].state(T + 900001, "book") == "ok"
        finally:
            await f.api.client.aclose()

    asyncio.run(main())


def test_tls_cleanup_before_transport():
    async def main():
        c = MarketConnection(ClientProtocol(parse_uri("wss://example.org/")))
        exc = ConnectionResetError()
        c.connection_lost(exc)
        assert c.connection_lost_waiter.done() and c.recv_exc is exc
        c.connection_lost(exc)

    asyncio.run(main())


def test_pong_timeout(db, monkeypatch):
    clock = [T]

    class WS:
        async def send(self, _):
            pass

        async def recv(self):
            clock[0] += 3000
            return '{"op":"subscribe","success":true}'

    async def main():
        f = service.Feed("bybit", storage.Writer(db), T)
        try:
            monkeypatch.setattr(service, "mono", lambda: clock[0])
            monkeypatch.setattr(service, "now", lambda: clock[0])
            with pytest.raises(TimeoutError, match="heartbeat"):
                await f.stream("liquidation", WS())
        finally:
            await f.api.client.aclose()

    asyncio.run(main())


def test_cancel_and_cleanup(db, monkeypatch):
    closed = []

    class WS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            closed.append(True)

        async def recv(self):
            await asyncio.Event().wait()

    monkeypatch.setattr(service, "socket", lambda *_: WS())

    async def main():
        f = service.Feed("binance", storage.Writer(db), T)
        j = asyncio.create_task(f.listen("trade"))
        await asyncio.sleep(0.01)
        j.cancel()
        with pytest.raises(asyncio.CancelledError):
            await j
        assert closed and not f.sockets and not f.health["trade"].connected
        await f.api.client.aclose()

    asyncio.run(main())


def test_period_edges_and_future_backfill(db):
    w = storage.Writer(db)
    for i in [1, 3, 4]:
        w.put("bybit", "kline", T + i * 60000, T + (10 if i == 4 else i) * 60000, {})
    w.flush()
    d = audit.regular(db, "bybit", T, T + 6 * 60000)
    x = d["kline"]
    assert (x["expected"], x["rows"], x["leading"], x["internal"], x["trailing"]) == (6, 2, 1, 1, 2)
    assert x["missing_rate"] == 4 / 6 and d["accounts"]["missing_rate"] == 1


def test_no_events_and_stopped(db):
    w = storage.Writer(db)
    w.put("binance", "ticker", T, T, {})
    w.flush()
    empty = snapshot(db, "binance", T + 60000, {})
    assert empty["observed_liquidations"][1]["window_state"] == "unmonitored"
    for i in range(31):
        db.execute(
            "INSERT INTO health VALUES('binance','liquidation',?,'ok',?,1,1,0,0,0)",
            (T + i * 2000, T + i * 2000),
        )
    assert (
        snapshot(db, "binance", T + 60000, {})["observed_liquidations"][1]["window_state"]
        == "monitored_zero"
    )
    db.execute("INSERT INTO health VALUES('binance','ticker',?,'stopped',?,1,1,0,1,0)", (T, T))
    assert not snapshot(db, "binance", T, sources(db, "binance", T))["ticker"]["current"]


def test_window_denominator():
    u = audit.uptime(
        [(1000, "ok"), (3000, "down"), (5000, "ok"), (7000, "stopped")],
        0,
        10000,
        {1000, 3000},
        [(3000, 5000)],
        [(8000, 9000)],
    )
    assert u["availability"] == 0.4 and u["witnessed_availability"] == 0.5
    assert u["drill_availability"] == 0 and u["external_device_ms"] == 1000
    assert u["unmonitored_ms"] == 4000
    u = audit.uptime(
        [(0, "ok"), (2000, "failed"), (4000, "ok")], 0, 6000, {0, 4000}, [(1000, 3500)]
    )
    assert u["drill_availability"] == 0 and u["drill_sampled_availability"] == 0.4
    assert u["recoveries"] == 0 and u["unmonitored_ms"] == 0 and u["availability"] == 0.5


async def mock_api(db, reply):
    api = API("binance", db)
    await api.client.aclose()
    api.client = httpx.AsyncClient(
        base_url="https://example.org", transport=httpx.MockTransport(reply)
    )
    return api


@pytest.mark.parametrize(
    "status,state", [(429, "limited"), (403, "restricted"), (451, "restricted"), (503, "server")]
)
def test_rest_breakers_and_diagnostics(db, status, state):
    async def main():
        def reply(req):
            return httpx.Response(
                status,
                headers={"Retry-After": "120", "x-mbx-used-weight-1m": "2"},
                json={"code": -9, "msg": "key=private example"},
            )

        api = await mock_api(db, reply)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await api.get("oi")
            with pytest.raises(Cooling):
                await api.get("oi")
            row = db.execute("select * from rest_audit").fetchone()
            d = json.loads(row["detail"])
            assert row["status"] == state and d["http"] == status and d["code"] == -9
            assert d["params"]["symbol"] == "BTCUSDT" and "private" not in row["detail"]
            assert d["headers"]["retry-after"] == "120" and d["consecutive"] == 1
            assert db.execute("select count(*) from rest_audit").fetchone()[0] == 1
        finally:
            await api.client.aclose()

    asyncio.run(main())


def test_partial_failure_and_recovery(db):
    async def main():
        def reply(req):
            if req.url.path.endswith("klines"):
                return httpx.Response(451, json={"code": 0})
            return httpx.Response(200, json={"time": T, "openInterest": "5"})

        api = await mock_api(db, reply)
        w = storage.Writer(db)
        try:
            assert await backfill(api, w, 7, "kline", live=True) == 1
            assert db.execute("select state from checkpoints").fetchone()[0] == "restricted"
            assert (await api.get("oi"))[0]["time"] == T
            api.breakers["kline"] = (time.monotonic() - 1, "restricted")
            await api.client.aclose()
            api.client = httpx.AsyncClient(
                base_url="https://example.org",
                transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])),
            )
            await api.get("kline")
            assert api.latest["kline"] == "ok" and not api.failures["kline"]
        finally:
            await api.client.aclose()

    asyncio.run(main())


def test_rebuild_after_invalid_book():
    b = Book("binance")
    bids = [[100 - i, 1] for i in range(20)]
    asks = [[101 + i, 1] for i in range(20)]
    snap = {"bids": bids, "asks": asks, "lastUpdateId": 50}
    b.seed(snap)
    with pytest.raises(ValueError):
        b.apply(dict(U=60, u=61, pu=59, s="BTCUSDT", a=[], b=[]))
    assert not b.ready
    b.seed(dict(snap, lastUpdateId=60))
    assert b.apply(dict(U=60, u=61, pu=59, s="BTCUSDT", a=[], b=[]))


def test_archive_readback_and_minute_retention(db):
    w = storage.Writer(db)
    t = now() - 10 * 86400000
    for i in range(2):
        w.put("binance", "trade", t + i, t + i, dict(side="BUY", btc=1), segment=t)
    w.flush()
    storage.retain(db, 7, True)
    with gzip.open(next(Path("data/archive").rglob("*.gz")), "rt") as f:
        assert [json.loads(x)["event_ms"] for x in f] == [t, t + 1]
    assert db.execute("select sum(n) from flows where period=60000").fetchone()[0] == 2
    assert db.execute("select count(*) from events").fetchone()[0] == 0


def test_missing_channel_and_delayed_event(db):
    w = storage.Writer(db)
    w.put("binance", "ticker", T, T + 90000, {})
    w.flush()
    latest = snapshot(db, "binance", T + 90000, {"ticker": {"state": "ok"}})
    assert not latest["ticker"]["current"]
    assert latest["missing"]["book"] == "unmonitored"
    data = stats(db, "binance", T, T + 90000)
    assert data["availability"]["oi"]["unmonitored_ms"] == 90000


def test_unchanged_oi_requires_new_observation(db, monkeypatch):
    async def main():
        f = service.Feed("binance", storage.Writer(db), T)
        ticks = [200]
        monkeypatch.setattr(service, "mono", lambda: ticks[0])
        try:
            for i in (0, 7000, 7000):
                ticks[0] += 7000
                f.emit_oi(T + i, T + i, 5, None, "rest", {})
            assert f.health["oi"].messages == 2
            ticks[0] += 31000
            assert f.health["oi"].state(T + 55000, "oi") == "stale"
            with pytest.raises(ValueError, match="timestamp stale"):
                f.emit_oi(T + 7000, T + 55000, 5, None, "rest", {})
            f.emit_oi(T + 55000, T + 55000, 5, None, "rest", {})
            assert f.health["oi"].state(T + 55000, "oi") == "ok"
        finally:
            await f.api.client.aclose()

    asyncio.run(main())


def test_disk_reserve_stops_before_writes(db, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(service.shutil, "disk_usage", lambda _: SimpleNamespace(free=2**30))
    with pytest.raises(OSError, match="reserve"):
        service.record([SimpleNamespace(w=storage.Writer(db))], T, T)


def test_multiple_archive_pages_and_days(db):
    w = storage.Writer(db)
    start = (now() // 86400000 - 12) * 86400000
    for i in range(5002):
        t = start + i + (86400000 if i == 5001 else 0)
        w.put("binance", "trade", t, t, dict(side="SELL", btc=1), segment=start)
    w.put("binance", "trade", now(), now(), dict(side="BUY", btc=1), segment=start)
    w.flush()
    storage.retain(db, 7, True)
    files = list(Path("data/archive").rglob("*.gz"))
    assert len(files) == 3 and len({p.parent for p in files}) == 2
    ids = []
    for path in files:
        with gzip.open(path, "rt") as f:
            ids.extend(json.loads(line)["id"] for line in f)
    assert sorted(ids) == list(range(1, 5003))
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    assert db.execute("SELECT sum(n) FROM flows WHERE period=60000").fetchone()[0] == 5003
    assert db.execute("SELECT sum(n) FROM flows WHERE period=1000").fetchone()[0] == 1
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
