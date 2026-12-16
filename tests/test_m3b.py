"""Synthetic unit tests. Live evidence is kept in isolated, ignored databases."""

import asyncio
import gzip
import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from btc_intelligence.derivatives import now, subscription, okx, storage, service
from btc_intelligence.derivatives.market import Market, MIN, VENUES, equivalent, flows, oi_change
from btc_intelligence.derivatives.venue import OKXFeed
from btc_intelligence.derivatives.rest import history_row
from btc_intelligence.derivatives.quality import server_ms

T = 1800000000000
META = dict(
    instType="SWAP",
    instId=okx.SWAP,
    ctType="linear",
    ctValCcy="BTC",
    ctVal="0.02",
    ctMult="2",
    settleCcy="USDT",
    state="live",
)
UNIT = okx.Contract.parse(META)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    with closing(storage.connect()) as c:
        yield c


def health(db, e, ch, start=T - 5 * MIN, end=T + 4000, state="ok"):
    db.executemany(
        "INSERT OR REPLACE INTO health VALUES(?,?,?,?,?,1,1,0,1,0)",
        [(e, ch, t, state, t) for t in range(start, end + 1, 2000)],
    )
    db.commit()


def snap(db, venues=VENUES, at=T + 4000):
    return Market(db, list(venues), at, 24)


def test_okx_topics():
    assert subscription("okx", "index")["args"][0]["instId"] == "BTC-USDT"
    assert subscription("okx", "trade")["args"] == [dict(channel="trades", instId=okx.SWAP)]
    assert subscription("okx", "liquidation")["args"] == [
        dict(channel="liquidation-orders", instType="SWAP")
    ]
    assert server_ms("okx", [{"ts": str(T)}]) == T


@pytest.mark.parametrize(
    "bad",
    [
        dict(ctVal="0"),
        dict(ctMult=""),
        dict(ctType="inverse"),
        dict(settleCcy="USDC"),
        dict(instId="BTC-USDT"),
        dict(state="suspend"),
    ],
)
def test_metadata_guard(bad):
    with pytest.raises(ValueError):
        okx.Contract.parse({**META, **bad})


def test_units_and_interest():
    assert UNIT.btc("1.25") == 0.05
    x = dict(oi="10", oiCcy=".4", oiUsd="42", ts=T)
    d = UNIT.interest(x, (T, 100))
    assert (d["btc"], d["raw_oi"], d["notional_usdt"], d["reported_usd"]) == (0.4, "10", 40, 42)
    assert UNIT.interest(x, (T - 11000, 100))["mark"] is None
    with pytest.raises(ValueError):
        UNIT.interest(dict(x, oiCcy=".8"), None)


def test_quotes_and_cycle():
    assert okx.quote("mark", dict(markPx="102"))["mark"] == 102
    assert okx.quote("index", dict(idxPx="100"))["index"] == 100
    x = okx.funding(dict(fundingRate=".002", fundingTime=T, nextFundingTime=T + 4 * 3600000))
    assert x["interval_h"] == 4 and equivalent(x) == 0.004
    assert equivalent(dict(x, interval_h=None)) is None
    assert equivalent(dict(x, kind="settled")) is None
    _, d = history_row(
        "okx",
        "settled",
        dict(instId=okx.SWAP, fundingTime=T, realizedRate="-0.003", fundingRate=".5"),
    )
    assert d["rate"] == -0.003 and d["kind"] == "settled"


@pytest.mark.parametrize("side,position", [("buy", "SHORT"), ("sell", "LONG")])
def test_trade_and_liquidation(side, position):
    x = dict(side=side, sz="5", px="10", ts=T, tradeId="5", count="20")
    k, t, d = UNIT.trade(x)
    assert (k, t, d["btc"], d["side"], float(d["amount"])) == ("5", T, 0.2, side.upper(), 2)
    _, _, liq = UNIT.liquidation(dict(x, bkPx="20", posSide=position.lower()))
    assert liq["side"] == position and liq["price_type"] == "liquidation_mark"
    assert liq["estimated_usdt"] == 4 and liq["coverage"] == "partial_snapshot"
    with pytest.raises(ValueError):
        UNIT.liquidation(dict(x, bkPx="20", posSide="other"))


def depth_frame():
    return dict(
        action="snapshot",
        data=[
            dict(
                prevSeqId=-1,
                seqId=7,
                bids=[[100000 - i, "5", "0", "1"] for i in range(400)],
                asks=[[100001 + i, "7", "0", "1"] for i in range(400)],
            )
        ],
    )


def test_snapshot_delta_and_resync():
    book = okx.Depth(UNIT)
    book.apply(depth_frame())
    assert len(book.metrics()["bids"]) == 400
    assert book.metrics()["bands_bp"][25] and book.metrics()["bands_bp"][50] is None
    update = dict(
        action="update",
        data=[dict(prevSeqId=7, seqId=8, bids=[[100000, "0"], [99600, "1"]], asks=[])],
    )
    book.apply(update)
    assert book.metrics()["bid"] == 99999
    with pytest.raises(ValueError):
        book.apply(update)
    with pytest.raises(ValueError):
        book.metrics()
    book.apply(depth_frame())
    assert book.ready
    assert book.apply(dict(action="update", data=[dict(prevSeqId=7, seqId=7, bids=[], asks=[])]))


@pytest.mark.parametrize("ex", VENUES)
def test_final_candles(ex, db):
    def payload(closed):
        if ex == "binance":
            return dict(
                k=dict(t=T, s="BTCUSDT", i="1m", x=closed, o="1", h="3", l="1", c="2", v="9")
            )
        if ex == "bybit":
            return dict(
                data=[
                    dict(
                        start=T,
                        interval="1",
                        confirm=closed,
                        open="1",
                        high="3",
                        low="1",
                        close="2",
                        volume="9",
                    )
                ]
            )
        return dict(data=[[str(T), "1", "3", "1", "2", "900", "9", "20", str(int(closed))]])

    assert okx.candle(ex, payload(False)) is None
    t, d = okx.candle(ex, payload(True))
    assert t == T and d["btc"] == 9
    w = storage.Writer(db)
    for _ in range(2):
        w.put(ex, "kline", t, T + MIN, d)
    w.flush()
    assert w.duplicates[ex, "kline"] == 1


def test_candle_before_ack(db):
    class Socket:
        def __init__(self):
            arg = subscription("okx", "candle")["args"][0]
            self.frames = iter(
                [
                    dict(arg=arg, data=[[str(T), "1", "3", "1", "2", "900", "9", "20", "1"]]),
                    dict(arg=arg, event="subscribe"),
                ]
            )

        async def send(self, raw):
            pass

        async def recv(self):
            j = next(self.frames, None)
            if j is None:
                raise ConnectionError
            return json.dumps(j)

    async def main():
        f = OKXFeed("okx", storage.Writer(db), T)
        try:
            with pytest.raises(ConnectionError):
                await f.stream("candle", Socket())
            assert f.health["candle"].subscribed and f.health["candle"].messages == 1
        finally:
            await f.api.client.aclose()

    asyncio.run(main())


def test_price_and_book_quality(db):
    w = storage.Writer(db)
    for i, e in enumerate(VENUES):
        for ch in ("trade", "book"):
            health(db, e, ch)
        w.put(
            e,
            "trade",
            T,
            T,
            dict(price=[100, 500, 101][i], amount="5", btc=1, side="BUY"),
            segment=T,
        )
        w.put(
            e,
            "book",
            T,
            T,
            dict(bid=10, bids=[], asks=[], bands_bp={25: None, 50: None, 100: None}),
        )
    w.flush()
    health(db, "okx", "book", T, T + 4000, "invalid")
    m = snap(db)
    price = m.prices()["price"]
    assert price["reference"] == 101 and not price["by_exchange"]["okx"]["clock_trusted"]
    assert price["by_exchange"]["okx"]["corrected_ms"] is None
    assert m.books()["exclusion_reasons"]["okx"] == "invalid"
    assert not m.books()["bands"][25]["comparable"]


def test_oi_source_loss_not_a_crash(db):
    w = storage.Writer(db)
    for e, qty in zip(VENUES, (90000, 35000, 25000)):
        health(db, e, "oi", T - 6 * MIN)
        w.put(e, "oi", T - 5 * MIN, T - 5 * MIN, dict(btc=qty, mark=100))
        if e != "binance":
            w.put(e, "oi", T, T, dict(btc=qty, mark=110))
    w.flush()
    health(db, "binance", "oi", T, T + 4000, "restricted")
    oi = snap(db).interest()
    assert oi["sample_btc"] == 60000 and oi["coverage_changed"]
    assert oi["source_coverage_ratio"] == 2 / 3
    diff = oi["changes"][5]
    assert (
        diff["coverage_changed"] and diff["delta_btc"] == 0 and diff["price_effect_usdt"] == 600000
    )
    assert diff["included_sources"] == ["bybit", "okx"]
    assert oi["changes"][15]["delta_btc"] is None
    health(db, "bybit", "oi", T - 60000, T - 40000, "failed")
    assert snap(db).interest()["changes"][5]["included_sources"] == ["okx"]


def test_oi_effects_and_samples(db):
    result = oi_change({"a": dict(mark=10, btc=2)}, {"a": dict(mark=11, btc=3)})
    assert result == dict(delta_btc=1, delta_usdt=13, quantity_effect_usdt=10, price_effect_usdt=3)
    w = storage.Writer(db)
    for t in (T + 2000, T, T + 1000):
        w.put("okx", "oi", t, T + 4000, dict(btc=2))
    w.flush()
    samples = list(db.execute("select period,event_ms,source from oi_samples"))
    assert len(samples) == 4 and all(
        t == T + 2000 and src == "locally_sampled" for p, t, src in samples
    )


def test_weighted_rate_and_stale(db):
    w = storage.Writer(db)
    for e, qty, rate in zip(VENUES, (200, 1, 3), (0.1, 0.01, 0.03)):
        ch = "funding" if e == "okx" else "ticker"
        health(db, e, ch)
        health(db, e, "oi")
        t = T - MIN if e == "binance" else T
        w.put(e, "oi", t, t, dict(btc=qty, mark=100))
        w.put(e, ch, T, T, dict(rate=rate, next_ms=T + MIN, interval_h=4))
    w.flush()
    m = snap(db)
    oi = m.interest()
    assert oi["exclusion_reasons"]["binance"] == "stale_or_clock_skew"
    f = m.funding(oi)
    assert f["weighted_8h"]["rate"] == pytest.approx(0.05)
    assert f["weighted_8h"]["excluded_sources"] == ["binance"]


def test_flow_ratio_and_zero_denominator():
    a = dict(buy_btc=8, sell_btc=2, notional_usdt=1)
    b = dict(buy_btc=1, sell_btc=4, notional_usdt=4)
    assert flows([a, b])["buy_sell_ratio"] == 1.5
    assert flows([dict(a, sell_btc=0)])["buy_sell_ratio"] is None


def test_event_time_late_and_common_cvd(db):
    w = storage.Writer(db)
    for e in VENUES:
        health(db, e, "trade")
        for i in (-4, -1, 0):
            w.put(
                e,
                "trade",
                T + i * MIN,
                T + 3500,
                dict(price=4, btc=2, amount="8", side="BUY"),
                segment=T - 5 * MIN,
            )
    w.flush()
    w.gap("okx", "trade", T - 3 * MIN, "disconnect", T - 2 * MIN)
    m = snap(db)
    d = m.window("trade", 5)
    assert d["total_btc"] == 12 and d["notional_usdt"] == 48
    assert d["cvd_start"] == T - 2 * MIN and d["cvd_btc"] == 6
    assert d["coverage_changed"] and d["by_exchange"]["okx"]["late"] == 2
    long = m.window("trade", 1440)
    assert (
        long["completeness"] == "partial" and long["monitoring"]["bybit"]["observed_ms"] == 5 * MIN
    )
    assert m.closed_candle("bybit")["quality"] == "complete"
    w.gap("bybit", "trade", T - 4000, "disconnect", T - 2000)
    assert snap(db).closed_candle("bybit")["quality"] == "partial"


def test_liquidation_gap_not_zero(db):
    health(db, "bybit", "liquidation")
    a = snap(db, ["bybit"]).window("liquidation", 1)
    assert a["by_exchange"]["bybit"]["quality"] == "monitored_zero" and a["LONG"]["events"] == 0
    storage.Writer(db).gap("bybit", "liquidation", T - 20000, "disconnect", T)
    b = snap(db).window("liquidation", 1)
    assert b["LONG"]["events"] is None and not b["included_sources"]
    assert b["exclusion_reasons"]["okx"] == "unmonitored"


def test_liquidation_observed_only(db):
    w = storage.Writer(db)
    for e in VENUES:
        health(db, e, "liquidation")
        w.put(e, "liquidation", T - 1000, T, dict(side="LONG", btc=1, estimated_usdt=10))
    w.flush()
    v = snap(db).window("liquidation", 1)
    assert v["LONG"]["btc"] == 3 and v["completeness"] == "partial_snapshot"
    assert v["name"] == "Observed Liquidations" and v["long_short_btc_ratio"] is None


def test_stopped_and_cli(db):
    t = now()
    db.execute("INSERT INTO runs VALUES(?,?, 'live','{}')", (t - 10000, t))
    db.commit()
    for op in ("market", "status", "sources", "latest", "report"):
        d = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-m",
                    "btc_intelligence",
                    "derivatives-" + op,
                    "--exchange",
                    "okx",
                    "--json",
                ]
            )
        )
        if op == "market":
            assert d["status"] == "stopped" and not d["current"]
        else:
            assert "okx" in d


def test_storage_quota_and_tiers(db, monkeypatch):
    t = now() - 5 * 86400000
    w = storage.Writer(db)
    w.put("okx", "trade", t, t, dict(side="SELL", btc=1, amount="9"), segment=t)
    w.put("okx", "oi", t, t, dict(btc=5))
    w.flush()
    monkeypatch.setenv("M3_ARCHIVE_GIB", "0")
    with pytest.raises(OSError):
        storage.retain(db, 3, True)
    assert db.execute("select count(*) from events").fetchone()[0] == 2
    monkeypatch.setenv("M3_ARCHIVE_GIB", "1")
    storage.retain(db, 3, True)
    with gzip.open(next(Path("data/archive").rglob("*.gz")), "rt") as f:
        assert json.loads(f.readline())["symbol"] == okx.SWAP
    assert db.execute("select channel from events").fetchone()[0] == "oi"
    assert db.execute("select count(*) from flows").fetchone()[0] == 2
    assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert not db.execute("pragma foreign_key_check").fetchall()


def test_batched_closed_candles(db):
    async def check():
        w = storage.Writer(db)
        feed = service.Feed("bybit", w, T)
        try:
            frames = [
                dict(
                    start=T + i * MIN,
                    interval="1",
                    confirm=i != 2,
                    open="1",
                    high="3",
                    low="1",
                    close="2",
                    volume="9",
                )
                for i in range(3)
            ]
            feed.message("candle", dict(data=frames), T + 2 * MIN, None)
            w.flush()
            assert [r[0] for r in db.execute("SELECT event_ms FROM events ORDER BY event_ms")] == [
                T,
                T + MIN,
            ]
        finally:
            await feed.api.client.aclose()

    asyncio.run(check())


def test_open_gap_precedes_next_health_record(db):
    health(db, "okx", "book")
    w = storage.Writer(db)
    w.put("okx", "book", T, T, dict(bid=10, bids=[], asks=[], bands_bp={}))
    w.flush()
    w.gap("okx", "book", T + 3000, "sequence")
    assert snap(db).books()["exclusion_reasons"]["okx"] == "gap"


def test_stop_cleanup_is_not_monitoring(db):
    db.execute("INSERT INTO runs VALUES(?,?, 'live','{}')", (T - 6 * MIN, T + 10000))
    health(db, "binance", "oi", T - 6 * MIN)
    w = storage.Writer(db)
    for t in (T - 5 * MIN, T):
        w.put("binance", "oi", t, t, dict(btc=2))
    w.flush()
    result = snap(db, ["binance"], T + 20000).build()
    assert not result["current"] and result["point_time"] == T + 4000
    assert result["oi"]["changes"][5]["delta_btc"] == 0


def test_downtime_union():
    from btc_intelligence.derivatives.report import gap_adjusted

    assert gap_adjusted([[0, 10], [60, 70]], [(50, 65, "lost"), (95, None, "down")], 0, 100) == 0.65


def test_legacy_report_liquidation_coverage(db):
    from btc_intelligence.derivatives.report import snapshot

    for e in VENUES:
        d = snapshot(db, e, T, {})
        assert d["observed_liquidations"][5]["coverage"] == (
            "public_allLiquidation" if e == "bybit" else "partial_snapshot"
        )


@pytest.mark.parametrize(
    "lag,expected",
    [
        (-3001, "future_or_clock_skew"),
        (-3000, "realtime_candidate"),
        (60000, "realtime_candidate"),
        (60001, "delayed_or_historical"),
    ],
)
def test_delivery_boundaries(lag, expected):
    assert okx.delivery(lag) == expected


def test_mixed_okx_liquidation_details(db):
    from btc_intelligence.derivatives.report import stats, snapshot, latest_row

    async def receive():
        w = storage.Writer(db)
        feed = OKXFeed("okx", w, T - 300000)
        feed.contract = UNIT
        try:

            def detail(lag):
                return dict(ts=str(T - lag), side="sell", posSide="long", bkPx="40000", sz="5")

            frame = dict(
                data=[
                    dict(instId=okx.SWAP, details=[detail(56574936), detail(1700), detail(-4000)])
                ]
            )
            feed.message("liquidation", frame, T, None)
            w.flush()
        finally:
            await feed.api.client.aclose()

    asyncio.run(receive())
    raw = [json.loads(r[0]) for r in db.execute("select payload from events order by id")]
    assert len(raw) == 3 and raw[0]["pre_run"] and int(raw[0]["raw"]["ts"]) == T - 56574936
    assert not raw[1]["pre_run"] and raw[2]["delivery"] == "future_or_clock_skew"
    health(db, "okx", "liquidation")
    part = stats(db, "okx", T - 300000, T + 5000)["latency"]["liquidation"]
    assert part["all_receive_ms"][1] == 56574936 and part["receive_ms"] == [1700] * 3
    assert part["untrusted_samples"] == 1 and part["corrected_ms"] is None
    assert latest_row(db, "okx", "liquidation", T + 5000)["event_ms"] == T - 1700
    view = snap(db, ["okx"]).window("liquidation", 1440)
    assert view["LONG"]["events"] == 1
    legacy = snapshot(db, "okx", T + 5000, {})["observed_liquidations"][1440]
    assert legacy["observed"]["LONG"]["n"] == 1


def test_legacy_okx_raw_no_delivery_flag(db):
    from btc_intelligence.derivatives.report import stats, latest_row

    w = storage.Writer(db)
    w.put("okx", "liquidation", T - 54000000, T, dict(side="SHORT", btc=1, estimated_usdt=1))
    w.flush()
    health(db, "okx", "liquidation")
    lat = stats(db, "okx", T - 60000, T + 4000)["latency"]["liquidation"]
    assert lat["receive_ms"] is None and lat["delivery_counts"] == {"delayed_or_historical": 1}
    assert latest_row(db, "okx", "liquidation", T + 4000) is None
    assert snap(db, ["okx"]).window("liquidation", 1440)["SHORT"]["events"] is None


def test_okx_pair_rejects_bad_matches():
    x = dict(instId=okx.SWAP, instType="SWAP", ts=T, markPx="44000")
    assert okx.mark_pair(x, T + 100, (T + 200, 44000))["delta_bp"] == 0
    for raw, r, mark in [
        (dict(x, instId="BTC-USD-SWAP"), T, (T, 44000)),
        (x, T, None),
        (x, T, (T - 3100, 44000)),
        (x, T + 6000, (T, 44000)),
    ]:
        with pytest.raises(ValueError):
            okx.mark_pair(raw, r, mark)


def test_okx_mark_poll(db):
    from btc_intelligence.derivatives.report import stats

    async def run():
        w = storage.Writer(db)
        feed = OKXFeed("okx", w, T)

        async def get(key):
            assert key == "public/mark-price"
            return [dict(instId=okx.SWAP, instType="SWAP", ts=T, markPx="44000")], T + 500

        feed.api.get = get
        feed.last["mark"] = (T - 200, 44004.4)
        try:
            assert "validation" in feed.health
            await feed.sample("validation")
            w.flush()
        finally:
            await feed.api.client.aclose()

    asyncio.run(run())
    pair = stats(db, "okx", T, T + 1000)["rest_vs_ws"]
    assert pair["n"] == 1 and pair["event_skew_ms"] == [200] * 3
    assert pair["abs_mark_bp"][1] == pytest.approx(1)


def test_invalid_depth_is_excluded_before_close(db, monkeypatch):
    async def run():
        feed = service.Feed("binance", storage.Writer(db), T)
        observed = []

        class Socket:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                observed.append(feed.health["book"].stage)
                assert (
                    db.execute(
                        "select count(*) from gaps where channel='book' and end_ms is null"
                    ).fetchone()[0]
                    == 1
                )
                raise asyncio.CancelledError

        async def fail(channel, ws):
            raise ValueError("empty bid side")

        monkeypatch.setattr(service, "socket", lambda *args: Socket())
        feed.stream = fail
        try:
            with pytest.raises(asyncio.CancelledError):
                await feed.listen("book")
            assert observed == ["invalid"] and feed.health["book"].errors == 1
        finally:
            await feed.api.client.aclose()

    asyncio.run(run())
