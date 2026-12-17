"""Read-only audit of a derivatives run and its derived store, with optional sampler output."""

from collections import Counter
from pathlib import Path
from statistics import mean
import argparse, json, sqlite3, math


def stats(values):
    if not values:
        return None
    x = sorted(values)
    return dict(
        count=len(x),
        mean=mean(x),
        maximum=max(x),
        **{f"p{q}": x[math.ceil(q * len(x) / 100) - 1] for q in (50, 95, 99)},
    )


def read(path, expected):
    if not path.is_absolute() or path.name == "btc.sqlite3" or path.is_symlink():
        raise ValueError("require absolute non-production database paths")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    if db.execute("pragma application_id").fetchone()[0] != expected:
        raise ValueError("database type")
    db.execute("begin")
    return db


def audit(db, store):
    result = {}
    for key, d in [("market", db), ("signals", store)]:
        result[key] = dict(
            integrity=d.execute("pragma integrity_check").fetchone()[0],
            foreign_key_errors=len(d.execute("pragma foreign_key_check").fetchall()),
        )
    start, end = db.execute(
        "select start_ms,end_ms from runs where kind='live' order by start_ms desc limit 1"
    ).fetchone()
    since, settings, mode = store.execute("select * from meta").fetchone()
    if since != start:
        raise ValueError("run mismatch")
    result.update(start=start, end=end, mode=mode)
    result["raw_counts"] = db.execute(
        "select exchange,channel,count(*) from events where received_ms>=? group by 1,2", (start,)
    ).fetchall()
    result["requests"] = db.execute(
        "select exchange,status,count(*) from rest_audit where at_ms>=? group by 1,2", (start,)
    ).fetchall()
    result["gaps"] = db.execute(
        "select exchange,channel,count(*) from gaps where detected_ms>=? group by 1,2", (start,)
    ).fetchall()
    result["alerts"] = store.execute(
        "select type,count(*),sum(alert) from signals where lifecycle!='END' group by 1"
    ).fetchall()
    result["duplicate_alerts"] = store.execute(
        "select count(*) from (select episode from signals where alert=1 group by episode having count(*)>1)"
    ).fetchone()[0]
    rows = store.execute("select b,elapsed,available-b,body from minutes order by b").fetchall()
    result["elapsed_ms"] = stats([t for _, t, _, _ in rows if t is not None])
    result["publish_ms"] = (
        stats([v for _, _, v, _ in rows if v is not None]) if mode == "online" else None
    )
    result["skipped"] = sum((y[0] - x[0]) // 60000 - 1 for x, y in zip(rows, rows[1:]))
    result["valid_minutes"] = {
        e: {
            ch: sum(bool(json.loads(x[3])[e].get(ch)) for x in rows)
            for ch in ("trade", "oi", "book", "funding", "liquidation", "candle")
        }
        for e in ("binance", "bybit", "okx")
    }
    result["windows"] = {}
    for n in json.loads(settings)["windows"]:
        samples = [
            json.loads(x[0]) for x in store.execute("select body from decisions where n=?", (n,))
        ]
        statuses = Counter(v for x in samples for v in x["rule_status"].values())
        result["windows"][str(n)] = dict(
            decisions=len(samples),
            comparable=sum(x["market_state"] != "UNKNOWN" for x in samples),
            rule_checks=dict(statuses),
            coverage=dict(
                Counter(",".join(x["evidence"]["sources"]["structure"]) or "none" for x in samples)
            ),
        )
    return result


def resources(path):
    samples = [json.loads(x) for x in path.read_text().splitlines()]
    profiles = {}
    for r in samples:
        for line in r["ps"].splitlines():
            pid, cpu, rss = line.split()
            x = profiles.setdefault(pid, dict(cpu=[], rss=[]))
            x["cpu"].append(float(cpu))
            x["rss"].append(int(rss) / 1024)
    return dict(
        samples=len(samples),
        longest_pause_s=max((b["t"] - a["t"] for a, b in zip(samples, samples[1:])), default=None),
        raw_peak_mib=max(x["raw"] for x in samples) / 2**20,
        derived_peak_mib=max(x["derived"] for x in samples) / 2**20,
        processes=[
            dict(cpu_pct=stats(v["cpu"]), rss_mib=stats(v["rss"])) for v in profiles.values()
        ],
    )


def main():
    p = argparse.ArgumentParser()
    for x in ("input", "store", "resources"):
        p.add_argument("--" + x, type=Path, required=x != "resources")
    args = p.parse_args()
    result = audit(read(args.input, 0x4D334131), read(args.store, 0x4D334331))
    if args.resources:
        result["resources"] = resources(args.resources)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
