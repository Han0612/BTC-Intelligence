import datetime, json
from .engine import now
from .study import evaluate, delayed_gaps

CN = dict(
    PRICE_UP_OI_UP="增仓式上涨",
    PRICE_DOWN_OI_UP="增仓式下跌",
    PRICE_UP_OI_DOWN="去杠杆式上涨",
    PRICE_DOWN_OI_DOWN="去杠杆式下跌",
    SIDEWAYS="横盘",
    LOW_CHANGE="持仓变化小",
    UNKNOWN="数据不足，无法判断",
    LONG_CROWDED="多头拥挤",
    SHORT_CROWDED="空头拥挤",
    NEUTRAL="未见一致拥挤",
    DIVERGENT="证据分歧",
)


def utc(t):
    return datetime.datetime.fromtimestamp(t / 1000, datetime.UTC).isoformat()


def fmt(v, scale=1):
    return "未知" if v is None else f"{v*scale:.5f}"


def names(v):
    return "、".join(v) or "无"


def snapshot(db, out, end, origin):
    t = now()
    worker = out.execute("select * from worker").fetchone()
    running = bool(worker and worker[2] and 0 <= t - worker[1] < 10000)
    x = out.execute("select b,body from minutes order by b desc limit 1").fetchone()
    hb = db.execute(
        "select max(at_ms) from health where channel='trade' and state='ok'"
    ).fetchone()[0]
    current = bool(
        origin == "online"
        and running
        and not end
        and hb
        and 0 <= t - hb <= 5000
        and x
        and 0 <= t - x[0] <= 70000
    )
    status = dict(
        current=current,
        mode=origin,
        task_running=running,
        collector_end=end,
        as_of=x[0] if x else None,
        age_ms=t - x[0] if x else None,
        quality_status="VALID" if current else "STALE" if x else "INSUFFICIENT_DATA",
    )
    if x:
        status["inputs"] = json.loads(x[1])
        status["windows"] = {
            str(n): json.loads(body)
            for n, body in out.execute("select n,body from decisions where b=?", (x[0],))
        }
        status["warmup"] = {
            k: dict(
                state=v["status"],
                minutes=v["evidence"]["observed_minutes"],
                quality=v["quality"],
                volume_baseline=v["evidence"]["baseline"]["volume"]["status"],
            )
            for k, v in status["windows"].items()
        }
        if current:
            q = status["windows"]["1"]["quality"]
            status["quality_status"] = (
                q["flow"]
                if q["flow"] != "VALID"
                else ("VALID" if all(v == "VALID" for v in q.values()) else "DEGRADED")
            )
        status["clock_states"] = {
            e: (v.get("clock") or {}).get("state", "unknown") for e, v in status["inputs"].items()
        }
        if current:
            flags = delayed_gaps(db, x[0], x[0])
            if flags:
                status.update(
                    current=False, quality_status="NOT_COMPARABLE", late_gap_review=flags[x[0]]
                )
    return status


def markdown(x, study):
    if not x["as_of"]:
        return "# 暂无完整分钟"
    w = x["windows"]
    pts = w["1"]["evidence"]["point"]
    lines = [
        "# BTC USDT 线性永续合约研究报告",
        "",
        utc(x["as_of"]) + " · " + ("实时评估" if x["current"] else "历史快照，禁止视为实时行情"),
        "",
        "## 可复算事实",
        "",
        f"末笔成交中位数 {fmt(pts['trade']['median'])} USDT，来源 {names(pts['trade']['prices'])}。标记价和指数价中位数分别为 {fmt(pts['mark']['median'])} 和 {fmt(pts['index']['median'])}。",
        "",
        f"等效 8 小时指示费率按同期 OI 加权为 {fmt(pts['weighted_8h'],100)}%，参与 {names(pts['weights'])}。",
    ]
    for e, r in x["inputs"].items():
        lines.append(
            f"- {e} 成交 {fmt(pts['trade']['prices'].get(e))}，单边 OI {fmt(r.get('oi',{}).get('btc'))} BTC，等效费率 {fmt(pts['rates'].get(e),100)}%，时钟 {(r.get('clock') or {}).get('state','未知')}。"
        )
    lines += [
        "",
        "|窗口|价格变化 %|同源 OI 变化 BTC|OI 来源|买入 / 卖出 BTC|Delta BTC|成交来源|观测多 / 空强平 BTC|强平来源|",
        "|---|---:|---:|---|---:|---:|---|---:|---|",
    ]
    for n, d in w.items():
        f = d["evidence"]
        ex = f["sources"]
        flow = f["flow"] or {}
        liq = f["liquidation"]
        lines.append(
            f"|{n}m|{fmt(f['price_return'],100)}|{fmt((f['oi'] or {}).get('delta_btc'))}|{names(ex['structure'])}|{fmt(flow.get('buy_btc'))} / {fmt(flow.get('sell_btc'))}|{fmt(flow.get('delta_btc'))}|{names(ex['flow'])}|{fmt(liq['LONG']['btc'])} / {fmt(liq['SHORT']['btc'])}|{names(ex['liquidation'])}|"
        )
    lines += [
        "",
        "## 结构假设和触发证据",
        "",
        "价格变化使用窗口内连续价格源。结构判断将价格和 OI 限制在共同来源。规则强度只计通过的条件。",
        "",
    ]
    for n, d in w.items():
        f = d["evidence"]
        lines.append(
            f"- {n}m {CN[d['market_state']]}，{CN[d['crowding']]}。{d['status']}，样本覆盖 {f['observed_minutes']} 分钟。"
        )
        if f["flow"]:
            y = f["flow"]
            th = d["thresholds"]
            v = f["baseline"]["volume"]
            lines.append(
                f"  - 主动成交失衡 {fmt(y['imbalance'])}，门槛 ±{th['pressure']}。成交量 {fmt(y['total_btc'])} BTC，前序同口径窗口 {v['n']} 个，中位数 {fmt(v.get('median'))} BTC。"
            )
            if "LARGE_TRADE" in d["triggers"]:
                for e in d["triggers"]["LARGE_TRADE"]["included_sources"]:
                    a = y["by_exchange"][e]["largest"]
                    lines.append(
                        f"  - {e} 最大单条 {a['kind']} 记录 {fmt(a['usdt'])} USDT，无法据此确认参与者身份。"
                    )
        if f["oi"]:
            z = f["oi"]
            th = d["thresholds"]
            lines.append(
                f"  - 同源价格 {fmt(z['price_return'],100)}%，OI {fmt(z['oi_return'],100)}%，对应门槛 ±{100*th['price']:.2f}% 和 ±{100*th['interest']:.2f}%。"
            )
        for name, t in d["triggers"].items():
            lines.append(
                f"  - {name} {t['phase'] or ''}，{names(t['included_sources'])}，符合 {names(t['conditions'])}，规则强度 {t['rule_strength']}，{t['lifecycle']}。"
            )
        unmet = [k for k in d["negative_evidence"] if "." not in k]
        if unmet:
            lines.append("  - 覆盖降级、证据冲突或不足的项目包括 " + names(unmet) + "。")
        if d["checks"]:
            missing = {k: [s for s, x in v.items() if not x] for k, v in d["checks"].items()}
            lines.append(
                "  - 多头和空头挤压分别缺少 "
                + names(missing["LONG_SQUEEZE"])
                + " / "
                + names(missing["SHORT_SQUEEZE"])
                + "。"
            )
    lines += ["", "## 成交与未成交挂单", ""]
    for n in ["5", "15", "60"]:
        f = w[n]["evidence"]
        if not f["flow"]:
            continue
        v = f["flow"]["profile"]
        lines.append(
            f"- {n}m {names(f['sources']['flow'])} 每桶 {v['bucket_usdt']} USDT。最大成交桶下界 {v['poc']}，下方及上方高成交候选桶下界 {fmt(v['support_candidate'])}、{fmt(v['resistance_candidate'])}。"
        )
    for e, v in pts["books"].items():
        zones = "，".join(
            f"{z['side']} {z['lower']}（{z['distance_bp']:.1f} bp，{z['observed_seconds']} 个样本）"
            for z in v["zones"]
        )
        lines.append(
            f"- {e} 各侧至少 {v['levels']} 档。最近一分钟集中挂单桶下界 {zones or '未发现'}。"
        )
    lines += ["", "## 历史验证", ""]
    if study:
        lines.append("已统计到 " + utc(study["end"]) + "。未出现的信号没有可验证样本。")
        for name, v in study["counts"].items():
            s = study["statistics"].get(name + "|5", {}).get("nonoverlap", {})
            lines.append(
                f"- {name} 共 {v['events']} 个事件，5 分钟非重叠样本 {s.get('n',0)}，{s.get('status','分阶段统计见 JSON')}。"
            )
    else:
        lines.append("尚未生成对应历史研究。")
    lines += [
        "",
        "## 不确定性及后续观察",
        "",
        "仅覆盖已接入合约，强平为公开观测。Binance、OKX 均只覆盖部分事件。缺口、监控不足、无可比来源时不能推断零值。时钟状态不能证明真实延迟达标。",
        "关注同来源 OI、主动成交与强平是否持续同向，以及盘口集中区是否撤走。无法由此确认开仓方、持仓成本、吸收行为或未来收益。",
    ]
    return "\n".join(lines)


def history_md(r):
    lines = [
        "# 历史事件研究",
        "",
        utc(r["start"]) + " 至 " + utc(r["end"]),
        "",
        "各期限依次展示剔除重叠后可用样本、待完成、不可评估。均值和中位数为 5 分钟市场价格变化百分比。",
        "",
        "|类型|触发|去重|5m|15m|60m|240m|均值 %|中位数 %|方向命中 %|",
        "|---|---:|---:|---|---|---|---|---:|---:|---:|",
    ]
    for label in sorted(set(x["type"] for x in r["observations"])):
        count = r["counts"][label.split("/")[0]]
        items = []
        for h in [5, 15, 60, 240]:
            x = r["statistics"].get(f"{label}|{h}", {})
            v = x.get("counts", {})
            items.append(
                f"{x.get('nonoverlap',{}).get('n',0)} / {v.get('PENDING',0)} / {v.get('UNAVAILABLE',0)}"
            )
        y = r["statistics"].get(label + "|5", {}).get("nonoverlap", {})
        lines.append(
            f"|{label}|{count['raw']}|{count['events']}|"
            + "|".join(items)
            + f"|{fmt(y.get('mean'),100)}|{fmt(y.get('median'),100)}|{fmt(y.get('hit_rate'),100)}|"
        )
    lines += [
        "",
        "同一类型的不同阶段共享触发与去重总数。去重事件仍可能相关。无方向事件仅研究波幅及绝对变化，命中率不适用。",
        "",
        "未出现的信号无有效结果。样本短，所有结果只用于工程核验。分组、基准、分位数、MFE、MAE 与 Wilson 区间见同次 JSON 输出。",
    ]
    return "\n".join(lines)


def query(op, args, db, out, end, origin, c):
    if op == "history":
        rows = out.execute(
            """select s.b,s.n,s.type,s.body,d.body from signals s join decisions d on d.b=s.b and d.n=s.n
            where s.b between ? and ? and (? is null or s.type=?) order by s.b,s.n,s.type""",
            (
                args.start_ms or 0,
                args.end_ms if args.end_ms is not None else 2**63 - 1,
                args.type,
                args.type,
            ),
        )
        result = []
        for b, n, name, body, decision in rows:
            data = json.loads(decision)
            if not args.evidence:
                data.pop("evidence")
            data.pop("triggers")
            result.append(dict(type=name, signal=json.loads(body), decision=data))
        return result
    if op == "evaluate":
        result = evaluate(out, c, db)
        return history_md(result) if not args.json else result
    x = snapshot(db, out, end, origin)
    if op == "status":
        x.pop("inputs", None)
        x.pop("windows", None)
    if op == "report":
        study = out.execute("select body from research order by created desc limit 1").fetchone()
        report = markdown(x, json.loads(study[0]) if study else None)
        if not args.json:
            return report
        x["markdown"] = report
    return x
