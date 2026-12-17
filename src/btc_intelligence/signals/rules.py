"""V0 research hypotheses. Strength counts satisfied conditions, never likelihood."""

from . import VENUES
from .features import abnormal


def sign(v, threshold):
    return 1 if v >= threshold else -1 if v <= -threshold else 0


def classify(p, o):
    if not p:
        return "SIDEWAYS"
    if not o:
        return "LOW_CHANGE"
    return "PRICE_" + ("UP" if p > 0 else "DOWN") + "_OI_" + ("UP" if o > 0 else "DOWN")


def assess(f, row, n, c, prior):
    i = c["windows"].index(n)
    p, o, u = c["price"][i], c["interest"][i], c["pressure"]
    sources = f["sources"]
    quorum = c["sources"]

    def ok(k):
        return len(sources[k]) >= quorum

    def quality(ex):
        if len(ex) < quorum:
            return "INSUFFICIENT_DATA"
        return "VALID" if len(ex) == len(VENUES) else "DEGRADED"

    q = {k: quality(v) for k, v in sources.items()}
    triggers = {}

    def emit(name, ex, tests, d=0, phase=None):
        if not all(tests.values()):
            return
        triggers[name] = dict(
            included_sources=ex,
            excluded_sources=[e for e in VENUES if e not in ex],
            quality_status=quality(ex) if len(ex) >= quorum else "DEGRADED",
            conditions=tests,
            rule_strength=sum(tests.values()),
            direction=d,
            phase=phase,
        )

    pair = f["oi"]
    state = "UNKNOWN"
    pd = od = 0
    if ok("structure"):
        pd, od = sign(pair["price_return"], p), sign(pair["oi_return"], o)
        state = classify(pd, od)
        if pd and od:
            emit(state, sources["structure"], dict(price=True, oi=True), pd)
        if od:
            emit("RAPID_OI_" + ("UP" if od > 0 else "DOWN"), sources["structure"], dict(oi=True))
    elif ok("price") and ok("oi"):
        q["structure"] = "NOT_COMPARABLE"
    if ok("price") and abs(f["price_return"]) >= p:
        emit("RAPID_PRICE_MOVE", sources["price"], dict(price=True))
    pts = f["point"]
    for name, vals, limit in [
        ("PRICE", pts["trade"]["prices"], c["price_spread_bp"]),
        ("FUNDING", pts["rates"], c["rate_spread"]),
    ]:
        if f["observed_minutes"] == n and len(vals) >= quorum:
            diff = max(vals.values()) - min(vals.values())
            if name == "PRICE":
                diff *= 10000 / pts["trade"]["median"]
            if diff >= limit:
                emit("CROSS_EXCHANGE_" + name + "_DIVERGENCE", list(vals), dict(spread=True))
    base = f["baseline"]
    flow = f["flow"]
    fd = 0
    if flow:
        whales = [
            e for e, x in flow["by_exchange"].items() if x["largest"]["usdt"] >= c["large_usdt"]
        ]
        if whales:
            emit("LARGE_TRADE", whales, dict(notional=True))
    if ok("flow"):
        ex = sources["flow"]
        fd = sign(flow["imbalance"], u)
        if fd:
            emit("BUY_PRESSURE" if fd > 0 else "SELL_PRESSURE", ex, dict(pressure=True), fd)
            if f["flow_price_return"] is not None:
                move = sign(f["flow_price_return"], p)
                if fd == -move:
                    emit(
                        "PRICE_UP_CVD_DOWN" if move > 0 else "PRICE_DOWN_CVD_UP",
                        ex,
                        dict(pressure=True, opposite=True),
                        fd,
                    )
                if not move:
                    emit(
                        ("BUY" if fd > 0 else "SELL") + "_ABSORPTION_CANDIDATE",
                        ex,
                        dict(pressure=True, flat=True),
                        -fd,
                    )
        directions = {sign(x["imbalance"], u) for x in flow["by_exchange"].values()}
        if {1, -1} <= directions:
            emit("CROSS_EXCHANGE_FLOW_DIVERGENCE", ex, dict(opposing=True))
        if abnormal(flow["total_btc"], base["volume"], c["volume_multiple"], 0, c):
            emit("VOLUME_SPIKE", ex, dict(multiple=True, mad=True))
    for side in ("LONG", "SHORT"):
        if ok("liquidation") and abnormal(
            f["liquidation"][side]["btc"], base[side], c["liq_multiple"], c["liq_floor_btc"], c
        ):
            emit(
                side + "_LIQUIDATION_CLUSTER",
                sources["liquidation"],
                dict(floor=True, baseline=True),
            )
    unusual = []
    for e, v in pts["rates"].items():
        b = base["funding"][e]
        if (
            b["status"] == "VALID"
            and abs(v) >= c["funding"]
            and abs(v - b["median"]) > c["mad_factor"] * 1.4826 * b["mad"]
        ):
            unusual.append(e)
    if unusual:
        emit("FUNDING_ANOMALY", unusual, dict(level=True, mad=True))
    for d in (-1, 1):
        ex = [e for e, v in f["books"].items() if d * v >= c["book_imbalance"]]
        if len(ex) >= quorum:
            emit("PERSISTENT_BOOK_IMBALANCE", ex, dict(book=True), d)
    votes = {}
    for e in sources["structure"]:
        if e not in pts["rates"]:
            continue
        v = dict(funding=sign(pts["rates"][e], c["funding"]))
        if e in pts["premium"]:
            v["premium"] = sign(pts["premium"][e], c["premium"])
        for key, x in row[e].get("ratios", {}).items():
            if x and x.get("ratio") and x["ratio"] > 0:
                v[key] = (
                    1 if x["ratio"] >= c["ratio"] else -1 if x["ratio"] <= 1 / c["ratio"] else 0
                )
        votes[e] = v
    sides = {s for v in votes.values() for s in v.values() if s}
    crowd = "UNKNOWN" if len(votes) < quorum else "DIVERGENT" if len(sides) > 1 else "NEUTRAL"
    checks = {}
    for d, side in [(1, "LONG"), (-1, "SHORT")]:
        voters = [
            e for e, v in votes.items() if v["funding"] == d and list(v.values()).count(d) >= 2
        ]
        risk = len(voters) >= quorum and od == 1 and sides == {d}
        if risk:
            crowd = side + "_CROWDED"
            emit(crowd, voters, dict(oi_growth=True, funding=True, confirmation=True))
        name = side + "_SQUEEZE"
        aligned = (
            ok("structure") and sources["structure"] == sources["flow"] == sources["liquidation"]
        )
        tests = dict(
            comparable=aligned,
            history=base[side]["status"] == "VALID",
            price=pd == -d,
            oi_drop=od == -1,
            flow=fd == -d,
            liquidation=side + "_LIQUIDATION_CLUSTER" in triggers,
        )
        checks[name] = tests
        old = prior.get(name, {})
        if all(tests.values()):
            emit(name, sources["structure"], tests, d, "ACTIVE_CANDIDATE")
        elif risk:
            emit(name, voters, dict(crowded=True), 0, "RISK_BUILDUP")
        elif (
            aligned
            and tests["history"]
            and old.get("phase") == "ACTIVE_CANDIDATE"
            and old.get("included_sources") == sources["structure"]
            and not tests["liquidation"]
            and fd != -d
        ):
            emit(
                name,
                sources["structure"],
                dict(flow_relief=True, liquidation_relief=True),
                0,
                "COOLING_CANDIDATE",
            )
    if not ok("structure") and any(
        r.get("health", {}).get("oi", {}).get("state") == "stale" for r in row.values()
    ):
        q["structure"] = "STALE"
    enough = ok("flow") and ok("structure")
    neg = [k + "." + t for k, v in checks.items() for t, x in v.items() if not x]
    neg.extend(k for k, v in q.items() if v != "VALID")
    if len(sides) > 1:
        neg.append("crowding_conflict")
    if pd and fd == -pd:
        neg.append("flow_opposes_price")
    decisions = {}
    for k, names in {
        "structure": [
            "PRICE_UP_OI_UP",
            "PRICE_DOWN_OI_UP",
            "PRICE_UP_OI_DOWN",
            "PRICE_DOWN_OI_DOWN",
            "RAPID_OI_UP",
            "RAPID_OI_DOWN",
        ],
        "flow": [
            "BUY_PRESSURE",
            "SELL_PRESSURE",
            "BUY_ABSORPTION_CANDIDATE",
            "SELL_ABSORPTION_CANDIDATE",
            "PRICE_DOWN_CVD_UP",
            "PRICE_UP_CVD_DOWN",
            "CROSS_EXCHANGE_FLOW_DIVERGENCE",
            "VOLUME_SPIKE",
        ],
        "book": ["PERSISTENT_BOOK_IMBALANCE"],
        "liquidation": ["LONG_LIQUIDATION_CLUSTER", "SHORT_LIQUIDATION_CLUSTER"],
        "squeeze": ["LONG_SQUEEZE", "SHORT_SQUEEZE"],
        "funding": ["FUNDING_ANOMALY", "CROSS_EXCHANGE_FUNDING_DIVERGENCE"],
        "price": ["RAPID_PRICE_MOVE", "CROSS_EXCHANGE_PRICE_DIVERGENCE"],
    }.items():
        for name in names:
            if name in triggers:
                decisions[name] = triggers[name]["quality_status"]
                continue
            status = "NO_SIGNAL" if ok(k) else q[k]
            if f["observed_minutes"] < n:
                status = "INSUFFICIENT_DATA"
            if ("CVD" in name or "ABSORPTION" in name) and f["flow_price_return"] is None:
                status = "NOT_COMPARABLE" if ok(k) else status
            if k == "squeeze" and ok(k) and not checks[name]["comparable"]:
                status = "NOT_COMPARABLE"
            if k == "structure" and not ok(k):
                status = q[k]
            if status == "NO_SIGNAL":
                if name == "VOLUME_SPIKE" and base["volume"]["status"] != "VALID":
                    status = "INSUFFICIENT_DATA"
                if (
                    k in ("squeeze", "liquidation")
                    and base[name.split("_")[0]]["status"] != "VALID"
                ):
                    status = "INSUFFICIENT_DATA"
                if name == "FUNDING_ANOMALY" and not any(
                    b["status"] == "VALID" for b in base["funding"].values()
                ):
                    status = "INSUFFICIENT_DATA"
            decisions[name] = status
    for side in ("LONG", "SHORT"):
        key = side + "_CROWDED"
        decisions[key] = (
            triggers[key]["quality_status"]
            if key in triggers
            else "INSUFFICIENT_DATA" if crowd == "UNKNOWN" else "NO_SIGNAL"
        )
    decisions["LARGE_TRADE"] = (
        triggers["LARGE_TRADE"]["quality_status"]
        if "LARGE_TRADE" in triggers
        else "NO_SIGNAL" if flow else "INSUFFICIENT_DATA"
    )
    return dict(
        rule_status=decisions,
        market_state=state,
        crowding=crowd,
        votes=votes,
        evidence_count=sum(bool(x) for v in votes.values() for x in v.values()),
        checks=checks,
        quality=q,
        negative_evidence=neg,
        thresholds=dict(price=p, interest=o, pressure=u),
        triggers=triggers,
        status=(
            (
                "DEGRADED"
                if any(t["quality_status"] != "VALID" for t in triggers.values())
                or not ok("structure")
                else "VALID"
            )
            if triggers
            else ("NO_SIGNAL" if enough else q["structure"] if not ok("structure") else q["flow"])
        ),
    )
