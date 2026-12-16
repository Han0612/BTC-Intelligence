"""Read one WAL snapshot. Windows are UTC, left-closed, right-open."""

import json
from statistics import median, mean
from . import now, audit
from .report import sources, latest_row
from .service import LIMIT
from .okx import LIVE_SQL

MIN = 60000
VENUES = ("binance", "bybit", "okx")
COVER = {
    "binance": "partial_snapshot:average_fill_or_order",
    "okx": "partial_snapshot:liquidation_mark",
    "bybit": "allLiquidation_observed:bankruptcy",
}


def ratio(a, b):
    return a / b if b else None


def summary(
    requested, values, errors, start, end, asof, method, *, changed=False, partial=False, ages=None
):
    included = list(values)
    excluded = [e for e in requested if e not in values]
    status = "unavailable" if not included else ("partial" if excluded or partial else "ok")
    return dict(
        requested_sources=requested,
        included_sources=included,
        excluded_sources=excluded,
        exclusion_reasons={e: errors.get(e, "missing") for e in excluded},
        expected_source_count=len(requested),
        valid_source_count=len(included),
        source_coverage_ratio=len(included) / len(requested),
        window_start=start,
        window_end=end,
        as_of=asof,
        freshness=ages if ages is not None else {"window_age_ms": asof - end},
        completeness=status,
        quality_status=status,
        coverage_changed=changed,
        calculation_method=method,
        by_exchange=values,
    )


def differences(values):
    return {f"{a}-{b}": v - values[b] for a, v in values.items() for b in values if a < b}


def oi_change(old, new):
    btc = sum(new[e]["btc"] - old[e]["btc"] for e in new)
    if not all(x.get("mark") for e in new for x in (old[e], new[e])):
        return dict(
            delta_btc=btc, delta_usdt=None, quantity_effect_usdt=None, price_effect_usdt=None
        )
    size = sum((v["btc"] - old[e]["btc"]) * old[e]["mark"] for e, v in new.items())
    price = sum(v["btc"] * (v["mark"] - old[e]["mark"]) for e, v in new.items())
    return dict(
        delta_btc=btc, delta_usdt=size + price, quantity_effect_usdt=size, price_effect_usdt=price
    )


def equivalent(x):
    hours = x.get("interval_h")
    if not hours or hours <= 0 or x.get("rate") is None or x.get("kind") == "settled":
        return None
    return x["rate"] * 8 / hours


def flows(rows):
    buy = sum(r["buy_btc"] for r in rows)
    sell = sum(r["sell_btc"] for r in rows)
    return dict(
        buy_btc=buy,
        sell_btc=sell,
        total_btc=buy + sell,
        delta_btc=buy - sell,
        buy_sell_ratio=ratio(buy, sell),
        notional_usdt=(
            sum(r["notional_usdt"] for r in rows)
            if all(r["notional_usdt"] is not None for r in rows)
            else None
        ),
    )


def reason(state):
    return state.get("state", "unmonitored")


class Market:
    def __init__(self, db, venues, at, hours):
        self.db = db
        self.venues = venues
        self.at = at
        self.hours = hours
        run = db.execute("SELECT * FROM runs ORDER BY start_ms DESC LIMIT 1").fetchone()
        self.stopped = bool(run and run["end_ms"])
        self.end = min(at, run["end_ms"] - 1) if self.stopped else at
        if self.stopped:
            # Socket shutdown can take several seconds after monitoring ends.
            witness = db.execute(
                "SELECT max(at_ms) FROM health WHERE at_ms BETWEEN ? AND ? AND state!='stopped'",
                (run["start_ms"], self.end),
            ).fetchone()[0]
            if witness is not None:
                self.end = witness
        self.cut = (self.end - 3000) // MIN * MIN
        self.start = self.cut - max(1440, int(hours * 60)) * MIN
        self.states = {e: sources(db, e, self.end) for e in venues}
        self.has_turnover = audit.exists(db, "turnover")
        self.health = {}
        self.gaps = {}
        self.recent = {}
        for e in venues:
            for ch in ("trade", "liquidation", "oi", "ticker", "book", "mark", "index", "funding"):
                if ch not in self.states[e] and ch not in (
                    "trade",
                    "liquidation",
                    "oi",
                    "ticker",
                    "book",
                ):
                    continue
                rows = db.execute(
                    """SELECT at_ms,state FROM health WHERE exchange=? AND channel=?
                AND at_ms BETWEEN ? AND ? ORDER BY at_ms""",
                    (e, ch, self.start - 4000, self.end),
                ).fetchall()
                self.health[e, ch] = rows
                self.gaps[e, ch] = audit.intervals(db, e, ch, self.start, self.end)
                if any(right is None or right > self.end for _, right, _ in self.gaps[e, ch]):
                    # A detected gap is durable before the next periodic health observation.
                    if reason(self.states[e].get(ch, {})) == "ok":
                        self.states[e][ch]["state"] = "gap"
                if rows and ch != "liquidation":
                    self.recent[e, ch] = latest_row(db, e, ch, self.end)

    def observed(self, e, ch, start, end):
        rows = self.health.get((e, ch), [])
        gaps = []
        cursor = start
        for i, (t, state) in enumerate(rows):
            if t >= end:
                break
            if t + 4000 <= start or state != "ok":
                continue
            stop = min(end, t + 4000, rows[i + 1][0] if i + 1 < len(rows) else end)
            if stop <= start:
                continue
            left = max(start, t)
            if cursor < left:
                gaps.append([cursor, left])
            cursor = stop
        if cursor < end:
            gaps.append([cursor, end])
        for x, y, _ in self.gaps.get((e, ch), []):
            if x < end and (y or end) > start:
                gaps.append([max(start, x), min(y or end, end)])
        merged = []
        for x, y in sorted(gaps):
            if merged and merged[-1][1] >= x:
                merged[-1][1] = max(merged[-1][1], y)
            else:
                merged.append([x, y])
        ms = end - start - sum(y - x for x, y in merged)
        return dict(observed_ms=ms, gaps=merged, complete=ms == end - start)

    def point(self, ch, field=None):
        values = {}
        errors = {}
        ages = {}
        changed = False
        for e in self.venues:
            channel = "ticker" if e != "okx" and ch in ("mark", "index", "funding") else ch
            x = self.recent.get((e, channel))
            state = reason(self.states[e].get(channel, {}))
            rows = self.health.get((e, channel), [])
            changed |= any((row[1] == "ok") != (state == "ok") for row in rows[-31:]) or any(
                (b or self.end) > self.end - MIN for _, b, _ in self.gaps.get((e, channel), [])
            )
            if state != "ok":
                errors[e] = state
                continue
            if not x:
                errors[e] = "missing"
                continue
            raw_age = self.end - x["event_ms"]
            age = x.get("estimated_age_ms")
            age = raw_age if age is None else age
            ages[e] = dict(
                event_age_ms=age,
                receipt_age_ms=self.end - x["received_ms"],
                clock_trusted=x["clock_trusted"],
            )
            if (
                not -3000 <= age <= LIMIT[channel]
                or not 0 <= self.end - x["received_ms"] <= LIMIT[channel]
            ):
                errors[e] = "stale_or_clock_skew"
                continue
            if field and x.get(field) is None:
                errors[e] = "missing_field"
                continue
            values[e] = dict(
                x,
                current=not self.stopped,
                quality="valid" if x["clock_trusted"] else "clock_untrusted",
                age_at_query_ms=self.at - x["received_ms"],
            )
        return summary(
            self.venues,
            values,
            errors,
            self.end,
            self.end,
            self.at,
            "latest_valid",
            changed=changed,
            ages=ages,
        )

    def prices(self):
        result = {}
        for ch, k in (("trade", "price"), ("mark", "mark"), ("index", "index")):
            s = self.point(ch, k)
            values = {e: x[k] for e, x in s["by_exchange"].items()}
            center = median(values.values()) if values else None
            s.update(
                reference=center,
                calculation_method="median_USDT",
                prices=values,
                deviation_bp={e: 10000 * (v / center - 1) for e, v in values.items()},
            )
            result[k] = s
        marks, indices = result["mark"]["prices"], result["index"]["prices"]
        premiums = {e: marks[e] / indices[e] - 1 for e in marks if e in indices}
        result["premium"] = summary(
            self.venues,
            premiums,
            {**result["mark"]["exclusion_reasons"], **result["index"]["exclusion_reasons"]},
            self.end,
            self.end,
            self.at,
            "mark / index - 1",
            changed=result["mark"]["coverage_changed"] or result["index"]["coverage_changed"],
            ages={"mark": result["mark"]["freshness"], "index": result["index"]["freshness"]},
        )
        return result

    def interest(self):
        s = self.point("oi", "btc")
        items = s["by_exchange"]
        total = sum(x["btc"] for x in items.values()) or None
        s.update(
            sample_btc=total,
            calculation_method="sum_one_sided_BTC",
            shares={e: x["btc"] / total for e, x in items.items()},
            sample_usdt=(
                sum(x["mark"] * x["btc"] for x in items.values())
                if items and all(x.get("mark") for x in items.values())
                else None
            ),
            changes={},
        )
        for minutes in (5, 15, 60, 240, 1440):
            t = self.end - minutes * MIN
            old = {}
            errors = dict(s["exclusion_reasons"])
            changed = False
            for e in self.venues:
                obs = self.observed(e, "oi", t, self.end)
                if obs["observed_ms"] and not obs["complete"]:
                    changed = True
                if e not in items:
                    continue
                x = latest_row(self.db, e, "oi", t)
                if (
                    not x
                    or not -3000 <= t - x["event_ms"] <= LIMIT["oi"]
                    or t - x["received_ms"] > LIMIT["oi"]
                ):
                    errors[e] = "missing_baseline"
                elif not obs["complete"]:
                    errors[e] = "gap_or_coverage_change"
                else:
                    old[e] = x
            new = {e: items[e] for e in old}
            p = summary(
                self.venues,
                old,
                errors,
                t,
                self.end,
                self.at,
                "continuous_common_sources",
                changed=changed,
            )
            if new:
                p.update(oi_change(old, new))
            else:
                p.update(quality_status="not_comparable", delta_btc=None, delta_usdt=None)
            s["changes"][minutes] = p
        return s

    def funding(self, oi):
        s = self.point("funding", "rate")
        rates = {}
        weights = {}
        errors = dict(s["exclusion_reasons"])
        for e, v in s["by_exchange"].items():
            rate = equivalent(v)
            if rate is None or not v.get("next_ms") or v["next_ms"] <= self.end:
                errors[e] = "unknown_period_or_expired"
                continue
            rates[e] = rate
            if e in oi["by_exchange"]:
                weights[e] = oi["by_exchange"][e]["btc"]
            else:
                errors[e] = oi["exclusion_reasons"].get(e, "missing_oi")
        norm = summary(
            self.venues,
            rates,
            errors,
            self.end,
            self.end,
            self.at,
            "indicative_rate * 8 / interval_h",
            changed=s["coverage_changed"],
            ages=s["freshness"],
        )
        norm.update(average=mean(rates.values()) if rates else None, differences=differences(rates))
        w = summary(
            self.venues,
            weights,
            errors,
            self.end,
            self.end,
            self.at,
            "sum(rate_8h * btc) / sum(btc)",
            changed=s["coverage_changed"] or oi["coverage_changed"],
            ages=oi["freshness"],
        )
        w["rate"] = ratio(sum(rates[e] * v for e, v in weights.items()), sum(weights.values()))
        s.update(equivalent_8h=norm, weighted_8h=w)
        return s

    def books(self):
        s = self.point("book", "bid")
        s["bands"] = {}
        for bp in (25, 50, 100):
            values = {}
            errors = dict(s["exclusion_reasons"])
            for e, x in s["by_exchange"].items():
                band = x["bands_bp"].get(str(bp))
                if band is None:
                    errors[e] = "insufficient_depth"
                else:
                    values[e] = band
            p = summary(
                self.venues,
                values,
                errors,
                self.end,
                self.end,
                self.at,
                "BTC_relative_to_venue_mid",
                changed=s["coverage_changed"],
                ages=s["freshness"],
            )
            p["comparable"] = len(values) >= 2
            s["bands"][bp] = p
        return s

    def window(self, ch, minutes):
        end = self.cut
        start = end - minutes * MIN
        values = {}
        errors = {}
        monitoring = {}
        for e in self.venues:
            obs = monitoring[e] = self.observed(e, ch, start, end)
            if not obs["observed_ms"]:
                state = reason(self.states[e].get(ch, {}))
                errors[e] = state if state != "ok" else "unmonitored"
                continue
            if ch == "trade":
                if self.has_turnover:
                    row = self.db.execute(
                        """SELECT sum(f.buy),sum(f.sell),sum(f.n),sum(t.usdt),
                    sum(t.late),count(*)-count(t.usdt) FROM flows f LEFT JOIN turnover t
                    USING(exchange,bucket,segment) WHERE f.exchange=? AND f.period=60000
                    AND f.bucket>=? AND f.bucket<?""",
                        (e, start, end),
                    ).fetchone()
                else:
                    row = self.db.execute(
                        """SELECT sum(buy),sum(sell),sum(n),NULL,NULL,1 FROM flows
                        WHERE exchange=? AND period=60000 AND bucket>=? AND bucket<?""",
                        (e, start, end),
                    ).fetchone()
                buy, sell, n, usdt, late, missing = row
                if not n and not obs["complete"]:
                    errors[e] = "gap"
                    continue
                values[e] = dict(
                    buy_btc=buy or 0,
                    sell_btc=sell or 0,
                    notional_usdt=None if missing else usdt or 0,
                    records=n or 0,
                    late=late,
                    quality="partial" if not obs["complete"] else ("ok" if n else "monitored_zero"),
                )
            else:
                rows = self.db.execute(
                    f"""SELECT json_extract(payload,'$.side'),count(*),
                    sum(json_extract(payload,'$.btc')),sum(json_extract(payload,'$.estimated_usdt'))
                    FROM events WHERE exchange=? AND channel='liquidation' AND event_ms>=?
                    AND event_ms<? AND received_ms<=? AND {LIVE_SQL} GROUP BY 1""",
                    (e, start, end, self.at),
                ).fetchall()
                if not rows and not obs["complete"]:
                    errors[e] = "gap"
                    continue
                values[e] = {
                    side: dict(events=n, btc=q, estimated_usdt=v) for side, n, q, v in rows
                }
                values[e]["quality"] = (
                    "partial" if not obs["complete"] else ("ok" if rows else "monitored_zero")
                )
        partial = any(not x["complete"] for x in monitoring.values())
        s = summary(
            self.venues,
            values,
            errors,
            start,
            end,
            self.at,
            "sum_observed_by_event_time",
            changed=any(o["observed_ms"] and o["gaps"] for o in monitoring.values()),
            partial=partial,
        )
        s["monitoring"] = monitoring
        if ch == "trade":
            if values:
                s.update(flows(list(values.values())))
                s["contributions"] = {
                    e: ratio(x["buy_btc"] + x["sell_btc"], s["total_btc"])
                    for e, x in values.items()
                }
            # A common CVD segment starts on the next full minute after any gap.
            reset = max([start] + [b for e in values for a, b in monitoring[e]["gaps"]])
            anchor = (reset + MIN - 1) // MIN * MIN
            s.update(cvd_start=anchor if values and anchor < end else None, cvd_btc=None)
            if values and anchor < end:
                s["cvd_btc"] = sum(
                    self.db.execute(
                        """SELECT coalesce(sum(buy-sell),0) FROM flows
                    WHERE exchange=? AND period=60000 AND bucket>=? AND bucket<?""",
                        (e, anchor, end),
                    ).fetchone()[0]
                    for e in values
                )
            s["cvd_rule"] = "window_delta_since_last_common_uninterrupted_full_minute_segment"
        else:
            s.update(name="Observed Liquidations", coverage={e: COVER[e] for e in self.venues})
            for side in ("LONG", "SHORT"):
                s[side] = {}
                for field in ("events", "btc", "estimated_usdt"):
                    amounts = [v[side][field] for v in values.values() if side in v]
                    s[side][field] = sum(amounts) if amounts or (values and not partial) else None
            a, b = s["LONG"]["btc"], s["SHORT"]["btc"]
            s["long_short_btc_ratio"] = ratio(a, b) if a is not None else None
            s["contributions_estimated_usdt"] = {
                e: sum(x.get(side, {}).get("estimated_usdt", 0) for side in ("LONG", "SHORT"))
                for e, x in values.items()
            }
            if any(e in ("binance", "okx") for e in values):
                s["completeness"] = "partial_snapshot"
                s["quality_status"] = "partial"
        return s

    def closed_candle(self, e):
        # Only the last closed minute. A local fallback never changes official history.
        t = self.cut - MIN
        row = self.db.execute(
            """SELECT source,payload FROM events WHERE exchange=? AND channel='kline' AND event_ms=? AND received_ms<=?""",
            (e, t, self.at),
        ).fetchone()
        if row:
            data = json.loads(row[1])
            data.pop("raw", None)
            return dict(start_ms=t, source=row[0], quality="official_closed", values=data)
        obs = self.observed(e, "trade", t, self.cut)
        rows = self.db.execute(
            """SELECT json_extract(payload,'$.price'),json_extract(payload,'$.btc')
            FROM events WHERE exchange=? AND channel='trade' AND event_ms>=? AND event_ms<? AND received_ms<=? ORDER BY event_ms,id""",
            (e, t, self.cut, self.at),
        ).fetchall()
        if not rows:
            return dict(start_ms=t, quality="unavailable", values=None)
        prices = [r[0] for r in rows]
        return dict(
            start_ms=t,
            source="locally_computed",
            quality="complete" if obs["complete"] else "partial",
            values=dict(
                open=prices[0],
                high=max(prices),
                low=min(prices),
                close=prices[-1],
                btc=sum(r[1] for r in rows),
            ),
        )

    def build(self):
        oi = self.interest()
        intervals = sorted({1, 5, 15, 60, 240, 1440, max(1, int(self.hours * 60))})
        instruments = {}
        for e in self.venues:
            clock = (
                self.db.execute(
                    "SELECT state,offset_ms,error_ms,recv_ms FROM clocks WHERE exchange=? ORDER BY id DESC LIMIT 1",
                    (e,),
                ).fetchone()
                if audit.exists(self.db, "clocks")
                else None
            )
            instruments[e] = dict(
                exchange=e,
                instrument_id="BTC-USDT-SWAP" if e == "okx" else "BTCUSDT",
                instrument_type="linear_perpetual",
                settlement_asset="USDT",
                candle=self.closed_candle(e),
                clock_sample=dict(clock) if clock else None,
                states={
                    k: dict(
                        state="stopped" if self.stopped else reason(v),
                        last_received_ms=v["last_ms"] or None,
                        age_ms=self.at - v["last_ms"] if v["last_ms"] else None,
                        reason=v.get("reason"),
                    )
                    for k, v in self.states[e].items()
                },
            )
        prices = self.prices()
        current = not self.stopped and bool(prices["price"]["included_sources"])
        return dict(
            as_of=self.at,
            current=current,
            point_time=self.end,
            closed_window_end=self.cut,
            status="stopped" if self.stopped else "live" if current else "unmonitored_or_stale",
            instruments=instruments,
            prices=prices,
            oi=oi,
            funding=self.funding(oi),
            books=self.books(),
            trades={m: self.window("trade", m) for m in intervals},
            observed_liquidations={m: self.window("liquidation", m) for m in intervals},
        )


def market(db, exchanges=VENUES, hours=24):
    if not exchanges or set(exchanges) - set(VENUES) or len(set(exchanges)) != len(exchanges):
        raise ValueError("invalid source set")
    db.execute("BEGIN")
    try:
        return Market(db, list(exchanges), now(), hours).build()
    finally:
        db.rollback()
