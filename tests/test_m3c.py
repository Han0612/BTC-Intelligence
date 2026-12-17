"""All market values in this file are synthetic. No network access."""

import json
from pathlib import Path
import pytest
from btc_intelligence.signals import config, MIN, VENUES, WAIT, WATER
from btc_intelligence.signals.minute import trades, depth, minute, coverage
from btc_intelligence.signals.features import features, baseline, abnormal, profile, point
from btc_intelligence.signals.rules import assess
from btc_intelligence.signals.engine import open_pair, advance
from btc_intelligence.signals.study import outcome, describe, evaluate
from btc_intelligence.signals.report import snapshot, markdown
from btc_intelligence.derivatives.storage import connect
from btc_intelligence.derivatives.market import equivalent
from btc_intelligence import cli

C = config()
M = MIN
B = 100 * M


def row(price=100, amount=1000, buy=5, sell=5, long=0, short=0):
    health = {
        k: dict(ratio=1, complete=True, state="ok") for k in ("trade", "book", "oi", "liquidation")
    }

    def venue():
        trade = dict(
            price=price,
            buy_btc=buy,
            sell_btc=sell,
            buy_usdt=price * buy,
            sell_usdt=price * sell,
            notional_usdt=(buy + sell) * price,
            largest=dict(usdt=100),
            bins={"100": [buy + sell, price * (buy + sell)]},
        )
        return dict(
            trade=trade,
            oi=dict(btc=amount, mark=price),
            health=health,
            liquidation={
                k: dict(events=int(v > 0), btc=v, estimated_usdt=v * price)
                for k, v in [("LONG", long), ("SHORT", short)]
            },
        )

    return {e: venue() for e in VENUES}


def score(history, n=1, prior=None):
    f = features(history, n, C)
    return assess(f, history[-1], n, C, prior or {})


@pytest.mark.parametrize(
    "p,q,label",
    [
        (101, 1100, "PRICE_UP_OI_UP"),
        (101, 900, "PRICE_UP_OI_DOWN"),
        (99, 1200, "PRICE_DOWN_OI_UP"),
        (99, 800, "PRICE_DOWN_OI_DOWN"),
        (100, 1000, "SIDEWAYS"),
        (101, 1000, "LOW_CHANGE"),
    ],
)
def test_quadrants(p, q, label):
    rows = [row(), row(p, q)]
    assert score(rows)["market_state"] == label
    f = features(rows, 1, C)["oi"]
    assert f["quantity_effect_usdt"] + f["price_effect_usdt"] == pytest.approx(f["delta_usdt"])


def test_source_exit_not_deleveraging():
    rows = [row(amount=30000) for _ in range(6)]
    for x in rows:
        x["binance"]["oi"]["btc"] = 90000
    del rows[2]["binance"]["oi"]
    f = features(rows, 5, C)
    assert f["oi"]["oi_btc"] == 60000 and f["oi"]["delta_btc"] == 0
    assert f["sources"]["structure"] == ["bybit", "okx"]
    del rows[-1]["okx"]["oi"]
    assert score(rows, 5)["market_state"] == "UNKNOWN"


def test_common_origin_no_cvd_bridge():
    rows = [row(buy=8, sell=0) for _ in range(6)]
    del rows[2]["okx"]["trade"]
    f = features(rows, 5, C)
    assert f["flow"]["cvd_btc"] == 80 and f["flow"]["buy_sell_ratio"] is None
    assert f["sources"]["flow"] == ["binance", "bybit"]
    assert features(rows, 1, C)["flow"]["cvd_btc"] == 24
    del rows[1]["bybit"]["trade"]
    assert "BUY_PRESSURE" not in score(rows, 5)["triggers"]


def test_no_pressure():
    assert score([row(), row()])["status"] == "NO_SIGNAL"
    assert score([row()], 5)["status"] == "INSUFFICIENT_DATA"


@pytest.mark.parametrize(
    "p,b,s,label",
    [
        (101, 1, 9, "PRICE_UP_CVD_DOWN"),
        (99, 8, 2, "PRICE_DOWN_CVD_UP"),
        (100, 1, 9, "SELL_ABSORPTION_CANDIDATE"),
        (100, 8, 2, "BUY_ABSORPTION_CANDIDATE"),
    ],
)
def test_divergence(p, b, s, label):
    assert label in score([row(), row(p, 1000, b, s)])["triggers"]


@pytest.mark.parametrize("d,name", [(1, "LONG_SQUEEZE"), (-1, "SHORT_SQUEEZE")])
def test_squeeze_and_false_positives(d, name):
    rows = [row() for _ in range(21)]
    active = row(100 - d, 950, 5 - d * 3, 5 + d * 3, 2 if d == 1 else 0, 2 if d < 0 else 0)
    assert name not in score(rows[-2:] + [active])["triggers"]
    assert name not in score(rows + [row(100 - d, 950, 5 - d * 3, 5 + d * 3)])["triggers"]
    triggers = score(rows + [active])["triggers"]
    assert triggers[name]["phase"] == "ACTIVE_CANDIDATE" and triggers[name]["direction"] == d
    assert (
        score(rows + [active, row(100 - d, 950)], prior=triggers)["triggers"][name]["phase"]
        == "COOLING_CANDIDATE"
    )
    del active["okx"]["liquidation"]
    assert name not in score(rows + [active])["triggers"]


def test_funding_separation():
    assert equivalent(dict(interval_h=4, rate=0.001)) == 0.002
    assert equivalent(dict(rate=0.001)) is None
    assert equivalent(dict(interval_h=4, rate=0.001, kind="settled")) is None
    assert baseline([1], 2)["status"] == "BASELINE_INSUFFICIENT"
    assert not abnormal(0.01, baseline([0] * 20, 20), 2.5, 1, C)


def test_crowding():
    x = row(amount=1100)
    for r in x.values():
        r["ratios"] = {"accounts": dict(ratio=2)}
        r["funding"] = dict(equivalent=0.001)
    s = score([row(), x])
    assert (
        s["crowding"] == "LONG_CROWDED" and s["triggers"]["LONG_SQUEEZE"]["phase"] == "RISK_BUILDUP"
    )
    x["okx"]["ratios"]["accounts"]["ratio"] = 0.1
    assert score([row(), x])["crowding"] == "DIVERGENT"
    for r in x.values():
        r.pop("funding")
    assert score([row(), x])["crowding"] == "UNKNOWN"


def test_profile_conservation():
    def record(p, q):
        return (
            B,
            B,
            B,
            "ws",
            dict(btc=q, price=p, side="BUY", amount=p * q, kind="aggregated"),
            "key",
        )

    x = trades([record(99, 1), record(100, 1), record(124, 3), record(125, 2)], 25)
    v = profile(x["bins"], 25, 114)
    assert v["poc"] == 100 and [k for k, q, u in v["bins"]] == [75, 100, 125]
    assert sum(q for k, q, u in v["bins"]) == 7
    assert sum(u for k, q, u in v["bins"]) == x["notional_usdt"]
    assert trades([record(1, 0)], 25) is None


def test_depth_incomplete():
    x = dict(
        bids=[[100, 1]] * 50,
        asks=[[101, 1]] * 50,
        bid=100,
        ask=101,
        imbalance=0.1,
        bands_bp={"25": None},
    )
    book = depth([(B - 1, B, B, "ws", x, "id")], "bybit", B, C)
    r = row()
    for v in r.values():
        v["book"] = book
    assert not point(r, C)["bands"]["25"]["comparable"]
    x["bid"] = 102
    assert depth([(B - 1, B, B, "ws", x, "id")], "bybit", B, C) is None


@pytest.fixture
def source(tmp_path):
    p = tmp_path / "input.sqlite3"
    d = connect(p)
    d.execute("insert into runs values(?,?,?,?)", (B - 2 * M, B + 4 * M + WAIT, "live", "{}"))
    for e in VENUES:
        for k in ("trade", "oi", "liquidation", "book"):
            d.executemany(
                "insert into health values(?,?,?,'ok',0,0,0,0,0,0)",
                [(e, k, t) for t in range(B - M, B + 5 * M, 2000)],
            )
        for i in range(5):
            t = B + i * M - 500
            put(
                d,
                e,
                "trade",
                t,
                t,
                dict(
                    price=100,
                    btc=1,
                    side="BUY" if i != 2 else "SELL",
                    amount="100",
                    kind="synthetic",
                ),
            )
            put(d, e, "oi", t, t, dict(btc=100))
    d.commit()
    yield d, p, tmp_path / "signals.sqlite3"
    d.close()


def put(d, e, ch, t, r, x, stored=None):
    d.execute(
        """insert into events(exchange,symbol,channel,event_ms,received_ms,stored_ms,identity,payload,source)
        values(?,?,?,?,?,?,?,?,?)""",
        (
            e,
            "BTC-USDT-SWAP" if e == "okx" else "BTCUSDT",
            ch,
            t,
            r,
            stored or r,
            str(t),
            json.dumps(x),
            "ws",
        ),
    )


def test_old_future_and_zero(source):
    d, _, _ = source
    for delta, flag in [
        (1000, "future_or_clock_skew"),
        (2000, "delayed_or_historical"),
        (3000, "realtime_candidate"),
    ]:
        put(
            d,
            "okx",
            "liquidation",
            B - delta,
            B - delta,
            dict(delivery=flag, side="SHORT", estimated_usdt=20, btc=1),
        )
    put(
        d,
        "okx",
        "liquidation",
        B - 57000,
        B + 16 * 3600000,
        dict(side="LONG", estimated_usdt=20, btc=1),
    )
    x = minute(d, "okx", B, B - 2 * M, C)
    assert x["liquidation"]["LONG"]["events"] == 0 and x["liquidation"]["SHORT"]["events"] == 1
    d.execute(
        "insert into gaps values(NULL,'okx','liquidation',?,NULL,'gap',?)", (B - 5000, B - 2000)
    )
    assert "liquidation" not in minute(d, "okx", B, B - 2 * M, C)


def test_known_at_cutoff(source):
    d, _, _ = source
    put(d, "okx", "trade", B - 100, B + 5000, {})
    put(d, "okx", "trade", B - 90, B, {}, B + 4000)
    put(d, "okx", "trade", B + 1, B, {})
    put(d, "okx", "kline", B - M, B + 10, dict(close=100, closed=False))
    d.execute("insert into gaps values(NULL,'okx','trade',?,NULL,'gap',?)", (B - 3000, B + 7000))
    r = minute(d, "okx", B, B - 2 * M, C)
    assert r["trade"]["records"] == 1 and "candle" not in r
    d.execute("delete from health where at_ms>?", (B + WATER,))
    assert not minute(d, "okx", B, B - 2 * M, C).get("trade")


def test_replay_atomic_dedup_and_stopped(source):
    d, p, dest = source
    db, out, since, end, mode = open_pair(p, dest, C, True, "point_in_time_replay")
    assert advance(db, out, since, end, C, mode) == 5
    first = out.execute("select * from decisions").fetchall()
    assert out.execute(
        "select lifecycle from signals where n=1 and type='BUY_PRESSURE' order by b"
    ).fetchall() == [("START",), ("CONTINUE",), ("END",), ("SUPPRESSED",), ("CONTINUE",)]
    put(d, "okx", "kline", B - M, B + 8000, dict(close=200))
    d.commit()
    assert advance(db, out, since, end, C, mode) == 0
    assert first == out.execute("select * from decisions").fetchall()
    s = snapshot(db, out, end, mode)
    assert not s["current"] and "历史快照" in markdown(s, None)
    assert evaluate(out, C)["observations"][0]["status"] == "PENDING"
    db.close()
    out.close()
    with pytest.raises(ValueError):
        open_pair(p, dest, dict(C, version="other"), True, mode)


def test_boundaries(source, tmp_path):
    d, p, dest = source
    for bad in (
        p,
        tmp_path / "btc.sqlite3",
        tmp_path / "derivatives.sqlite3",
        Path("relative.sqlite3"),
    ):
        with pytest.raises(ValueError):
            open_pair(p, bad, C, True, "online")
    dest.symlink_to(p)
    with pytest.raises(ValueError):
        open_pair(p, dest, C, True, "online")
    with pytest.raises(ValueError):
        open_pair(p, p, C)
    assert d.execute("pragma integrity_check").fetchone()[0] == "ok"


def test_forward_outcomes():
    values = {B: {"a": 100}, B + M: {"a": 95}, B + 2 * M: {"a": 110}}
    assert outcome(values, B, 3, ["a"], 1, B + 2 * M)["status"] == "PENDING"
    assert outcome(values, B, 2, ["b"], 1, B + 2 * M)["status"] == "UNAVAILABLE"
    v = outcome(values, B, 2, ["a"], 1, B + 2 * M)
    assert v["hit"] and v["mae"] == pytest.approx(-0.05) and v["mfe"] == pytest.approx(0.1)
    assert describe([v], 30)["status"] == "INSUFFICIENT_EVIDENCE"
    assert outcome(values, B, 2, ["a"], 0, B + 2 * M)["hit"] is None


def test_dispatch(source, monkeypatch, capsys):
    d, p, dest = source
    for command in ["replay", "evaluate", "latest", "report", "history", "status"]:
        monkeypatch.setattr(
            "sys.argv",
            [
                "btc-intelligence",
                "signals-" + command,
                "--input",
                str(p),
                "--store",
                str(dest),
                "--json",
            ],
        )
        assert cli.main() == 0
        assert json.loads(capsys.readouterr().out)


def test_online_resume_skips_suspended_minutes(source, monkeypatch):
    from btc_intelligence.signals import engine

    d, p, dest = source
    d.execute("update runs set end_ms=NULL")
    d.commit()
    db, out, since, end, mode = open_pair(p, dest, C, True, "online")
    monkeypatch.setattr(engine, "now", lambda: B + WAIT)
    assert advance(db, out, since, end, C, mode, start=B) == 1
    monkeypatch.setattr(engine, "now", lambda: B + 4 * M + WAIT)
    assert advance(db, out, since, end, C, mode, start=B + 4 * M) == 1
    assert out.execute("select b from minutes order by b").fetchall() == [(B,), (B + 4 * M,)]
    x = json.loads(
        out.execute("select body from decisions where n=5 and b=?", (B + 4 * M,)).fetchone()[0]
    )
    assert x["evidence"]["flow"] is None and x["market_state"] == "UNKNOWN"
    out.close()
    db.close()


def test_replay_future_input_cannot_rewrite_baseline(source):
    d, p, dest = source
    original = minute(d, "bybit", B, B - 2 * M, C)
    put(d, "bybit", "oi", B - 5, B + WAIT + 2, dict(btc=1))
    put(d, "bybit", "kline", B - M, B + WAIT + 3, dict(close=90))
    d.execute("update health set state='down' where exchange='bybit' and at_ms>?", (B + WAIT,))
    d.commit()
    assert minute(d, "bybit", B, B - 2 * M, C) == original
    warm = [row() for _ in range(20)]
    f = features(warm + [row(buy=200, sell=2)], 1, C)
    assert f["baseline"]["volume"]["median"] == 30
    assert "VOLUME_SPIKE" in score(warm + [row(buy=200, sell=2)])["triggers"]


def test_health_outage_and_no_leakage(source):
    d, _, _ = source
    d.execute(
        "update health set state='down' where exchange='bybit' and channel='trade' and at_ms=?",
        (B - M // 2,),
    )
    assert not coverage(d, "bybit", "trade", B - M, B)["complete"]
    assert "trade" not in minute(d, "bybit", B, B - 2 * M, C)
    assert minute(d, "binance", B, B - 2 * M, C)["trade"]["records"] == 1


def test_stale_states():
    y = row()
    for v in y.values():
        v.pop("oi")
        v["health"]["oi"]["state"] = "stale"
    r = score([row(), y])
    assert r["status"] == "STALE" and r["rule_status"]["RAPID_OI_DOWN"] == "STALE"


def test_zero_denominator_and_coverage():
    x = row(buy=0, sell=1)
    y = row(buy=1, sell=0)
    x["okx"]["trade"] = y["okx"]["trade"]
    r = score([row(), x])
    assert "CROSS_EXCHANGE_FLOW_DIVERGENCE" in r["triggers"]
    assert r["rule_status"]["LONG_SQUEEZE"] == "INSUFFICIENT_DATA"
    assert r["rule_status"]["SELL_PRESSURE"] == "VALID"


def test_bad_configuration(tmp_path):
    from btc_intelligence.signals import DEFAULT

    path = tmp_path / "unsafe.toml"
    path.write_text(DEFAULT.read_text().replace("sources = 2", "sources = 1"))
    with pytest.raises(ValueError):
        config(path)


def test_atomic_rollback(source, monkeypatch):
    from btc_intelligence.signals import engine

    d, p, dest = source
    db, out, since, end, mode = open_pair(p, dest, C, True, "point_in_time_replay")

    def fail_second(history, n, c):
        if n == 5:
            raise RuntimeError("synthetic computation failure")
        return features(history, n, c)

    with monkeypatch.context() as patch:
        patch.setattr(engine, "features", fail_second)
        with pytest.raises(RuntimeError):
            advance(db, out, since, end, C, mode)
    assert out.execute("select count(*) from decisions").fetchone()[0] == 0
    assert out.execute("select count(*) from signals").fetchone()[0] == 0
    assert advance(db, out, since, end, C, mode) == 5
    out.close()
    db.close()


def test_noncomparable_and_short_windows():
    a, b = row(), row()
    del a["binance"]["trade"]
    del b["bybit"]["oi"]
    r = score([a, b])
    assert r["quality"]["structure"] == "NOT_COMPARABLE"
    assert score([a, b], 1440)["rule_status"]["BUY_PRESSURE"] == "INSUFFICIENT_DATA"


def test_clock_and_book_invalid(source):
    d, _, _ = source
    d.execute("insert into clocks(exchange,recv_ms,state) values('bybit',?,'untrusted')", (B - 1,))
    x = minute(d, "bybit", B, B - 2 * M, C)
    assert x["clock"]["state"] == "untrusted"
    assert x["trade"]["event_ms"] == B - 500 and x.get("book") is None


def test_indicative_funding_anomaly():
    rows = [row() for _ in range(21)]
    for r in rows:
        for v in r.values():
            v["funding"] = dict(equivalent=0)
    rows[-1]["okx"]["funding"]["equivalent"] = 0.001
    r = score(rows)
    assert r["triggers"]["FUNDING_ANOMALY"]["included_sources"] == ["okx"]
    assert "CROSS_EXCHANGE_FUNDING_DIVERGENCE" in r["triggers"]


def test_gap_detected_after_decision_quarantined_only_in_research(source):
    d, p, dest = source
    db, out, since, end, mode = open_pair(p, dest, C, True, "point_in_time_replay")
    advance(db, out, since, end, C, mode)
    before = out.execute("select body from decisions where b=? and n=1", (B,)).fetchone()[0]
    d.execute(
        "insert into gaps values(NULL,'bybit','trade',?,?,'late detection',?)",
        (B - 2000, B + 8000, B + 7500),
    )
    d.commit()
    study = evaluate(out, C, db)
    assert study["late_gap_review"][str(B)] == [("bybit", "trade")]
    assert any(x.get("reason") == "late_gap_review" for x in study["observations"])
    assert before == out.execute("select body from decisions where b=? and n=1", (B,)).fetchone()[0]
    db.close()
    out.close()
