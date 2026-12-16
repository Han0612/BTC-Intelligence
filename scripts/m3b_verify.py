"""Offline checks against original event fields. Run in the isolated checkout."""

import argparse
import json
import math
from pathlib import Path
from statistics import median, mean
from contextlib import closing
from btc_intelligence.derivatives.storage import connect
from btc_intelligence.derivatives.market import market, VENUES
from btc_intelligence.derivatives.report import report


def check(actual, expected):
    if not math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-7):
        raise ValueError(f"aggregate mismatch {actual} versus {expected}")


def verify(db, m):
    # Use the original venue fields, independently of flows, turnover and the adapters.
    output = {}
    for ex in VENUES:
        factor = 1
        if ex == "okx":
            metadata = db.execute(
                "SELECT payload FROM events WHERE channel='metadata' AND exchange='okx' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if metadata:
                raw = json.loads(metadata[0])
                factor = float(raw["ctVal"]) * float(raw["ctMult"])
            else:
                output[ex] = {"error": "missing metadata"}
                continue
        checked = 0
        for minutes in (1, 5, 15, 60, 240, 1440):
            win = m["trades"][minutes]
            expected = win["by_exchange"].get(ex)
            if expected is None:
                continue
            # Identical ranges for long windows can be large. Reuse the same independent rows.
            if not checked:
                rows = list(raw_trades(db, ex, m["trades"][1440], factor))
            selected = [r for r in rows if r[0] >= win["window_start"]]
            check(len(selected), expected["records"])
            check(math.fsum(q for _, q, _ in selected if q > 0), expected["buy_btc"])
            check(-math.fsum(q for _, q, _ in selected if q < 0), expected["sell_btc"])
            check(math.fsum(v for _, _, v in selected), expected["notional_usdt"])
            checked += 1
        out = output[ex] = dict(trade_windows=checked)
        if checked:
            out["raw_trade_rows"] = len(rows)
        liq = m["observed_liquidations"][1440]
        if ex in liq["by_exchange"]:
            original = db.execute(
                """SELECT payload, received_ms FROM events WHERE exchange=? AND channel='liquidation'
                    AND event_ms>=? AND event_ms<?""",
                (ex, liq["window_start"], liq["window_end"]),
            )
            totals = {"LONG": [0, 0, 0], "SHORT": [0, 0, 0]}
            for row in original:
                raw = json.loads(row[0])["raw"]
                if ex == "okx":
                    # Independently use the original detail timestamp.
                    if not -3000 <= row[1] - int(raw["ts"]) <= 60000:
                        continue
                    long, qty, price = (
                        raw["side"] == "sell",
                        float(raw["sz"]) * factor,
                        float(raw["bkPx"]),
                    )
                elif ex == "bybit":
                    long, qty, price = raw["S"] == "Buy", float(raw["v"]), float(raw["p"])
                else:
                    long = raw["S"] == "SELL"
                    qty, price = float(raw["z"]), float(raw["ap"])
                    if qty <= 0 or price <= 0:
                        qty, price = float(raw["q"]), float(raw["p"])
                v = totals["LONG" if long else "SHORT"]
                v[0] += 1
                v[1] += qty
                v[2] += qty * price
            for side, v in totals.items():
                stats = liq["by_exchange"][ex].get(side, {})
                for field, amount in zip(("events", "btc", "estimated_usdt"), v):
                    check(stats.get(field, 0), amount)
            out["observed_liquidations_checked"] = sum(v[0] for v in totals.values())
        oi = m["oi"]["by_exchange"].get(ex)
        if oi:
            data = db.execute(
                """SELECT payload FROM events WHERE exchange=? AND channel='oi'
                         AND event_ms=?""",
                (ex, oi["event_ms"]),
            ).fetchone()
            payload = json.loads(data[0])
            if ex == "okx":
                btc = float(payload["raw"]["oiCcy"])
                check(btc, float(payload["raw"]["oi"]) * factor)
            elif ex == "bybit":
                btc = float(payload["raw"].get("single") or float(payload["raw_oi"]) / 2)
            else:
                btc = float(payload["raw"]["openInterest"])
            check(oi["btc"], btc)
            out["oi_btc"] = btc
    for key in ("price", "mark", "index"):
        v = m["prices"][key]
        if v["prices"]:
            check(v["reference"], median(v["prices"].values()))
    if m["oi"]["sample_btc"]:
        check(m["oi"]["sample_btc"], sum(v.get("oi_btc", 0) for v in output.values()))
    weights = m["funding"]["weighted_8h"]
    if weights["included_sources"]:
        numerator = denominator = 0
        for e in weights["included_sources"]:
            rate = m["funding"]["by_exchange"][e]
            qty = output[e]["oi_btc"]
            numerator += qty * rate["rate"] * 8 / rate["interval_h"]
            denominator += qty
        check(numerator / denominator, weights["rate"])
    for win in m["trades"].values():
        if win["included_sources"]:
            check(
                win["delta_btc"],
                sum(v["buy_btc"] - v["sell_btc"] for v in win["by_exchange"].values()),
            )
        if win["cvd_start"] is not None:
            result = 0
            for ex in win["included_sources"]:
                result += (
                    db.execute(
                        """SELECT sum(CASE json_extract(payload,'$.side')
                    WHEN 'BUY' THEN 1 ELSE -1 END * json_extract(payload,'$.btc'))
                    FROM events WHERE exchange=? AND channel='trade' AND event_ms>=? AND event_ms<?""",
                        (ex, win["cvd_start"], win["window_end"]),
                    ).fetchone()[0]
                    or 0
                )
            check(result, win["cvd_btc"])
    return output


def raw_trades(db, ex, window, factor):
    for t, body in db.execute(
        """SELECT event_ms,payload FROM events WHERE exchange=? AND channel='trade'
            AND event_ms>=? AND event_ms<?""",
        (ex, window["window_start"], window["window_end"]),
    ):
        raw = json.loads(body)["raw"]
        if ex == "okx":
            px, qty, buy = raw["px"], raw["sz"], raw["side"] == "buy"
        elif ex == "binance":
            px, qty, buy = raw["p"], raw["q"], not raw["m"]
        else:
            px, qty, buy = raw["p"], raw["v"], raw["S"] == "Buy"
        q = float(qty) * factor
        yield t, q if buy else -q, q * float(px)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--profile", choices=("smoke", "drill", "stability", "closeout"), required=True)
    p.add_argument(
        "--output-dir",
        type=Path,
        help="New directory for reanalysis without replacing original evidence",
    )
    args = p.parse_args()
    root = Path(__file__).resolve().parents[1] / "data" / "quality" / args.profile
    with closing(connect(root / "data/derivatives.sqlite3", readonly=True)) as db:
        run = db.execute("SELECT * FROM runs ORDER BY start_ms DESC LIMIT 1").fetchone()
        if not run or not run["end_ms"]:
            p.error("profile still running or missing end marker")
        full = report(db, "report", VENUES, 24, run["start_ms"])
        full["integrity_check"] = [r[0] for r in db.execute("pragma integrity_check")]
        full["foreign_key_errors"] = len(db.execute("pragma foreign_key_check").fetchall())
        snapshot = market(db)
        full["verified"] = verify(db, snapshot)
        total = []
        accessible = []
        adjusted = []
        adjusted_accessible = []
        for e in VENUES:
            core = ["trade", "ticker", "oi", "book", "liquidation", "candle"]
            if e == "okx":
                core += ["mark", "index", "funding"]
            for ch in core:
                state = full[e]["availability"][ch]
                total.append(state["availability"])
                adjusted.append(state["gap_adjusted_availability"])
                # Only exclude explicitly blocked channels with zero successful coverage.
                if state["restricted_ms"] and not state["ok_ms"]:
                    continue
                accessible.append(state["availability"])
                adjusted_accessible.append(state["gap_adjusted_availability"])
        full["core"] = {
            k: dict(
                count=len(v), mean=mean(v) if v else None, at_least_99=sum(r >= 0.99 for r in v)
            )
            for k, v in (
                ("planned", total),
                ("accessible", accessible),
                ("gap_adjusted_planned", adjusted),
                ("gap_adjusted_accessible", adjusted_accessible),
            )
        }
        hours = (run["end_ms"] - run["start_ms"]) / 3600000
        full["projected_growth_gib"] = {
            h: h * full["resources"]["growth_bytes"] / 2**30 / hours for h in (24, 168)
        }
    if args.output_dir:
        root = args.output_dir
        root.mkdir(mode=0o700, exist_ok=False)
    for name, data in (("report", full), ("snapshot", snapshot)):
        temp = root / (name + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))
        temp.replace(root / (name + ".json"))
    print(
        json.dumps(
            {
                k: full[k]
                for k in (
                    "start_ms",
                    "end_ms",
                    "verified",
                    "core",
                    "integrity_check",
                    "foreign_key_errors",
                    "projected_growth_gib",
                )
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
