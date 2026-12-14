"""Read-only comparisons by system discovery time. Never migrate a reference DB."""

from collections import Counter
from contextlib import closing
import sqlite3

from ..models import now_ms, utc_iso
from .analysis import same_event
from .gdelt_stats import distribution
from .safety import article_url_key


def baseline(path, kind, start, end):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row
        if kind == "gdelt":
            sql = """SELECT d.url,d.first_seen_ms,d.title,d.discovery_kind,a.category FROM gdelt_discoveries d
                     JOIN news_articles a ON a.id=d.article_id WHERE d.first_seen_ms<?"""
            condition = "s.kind='discovery'"
        else:
            sql = """SELECT a.url,a.first_seen_ms,a.title,a.discovery_kind,a.category FROM news_articles a
                     JOIN source_health s USING(source_id)
                     WHERE s.kind NOT IN ('web','discovery','social') AND a.first_seen_ms<?"""
            condition = "s.kind NOT IN ('web','discovery','social')"
        rows = list(db.execute(sql, (end,)))
        runs = list(
            db.execute(
                """SELECT r.status,r.source_id FROM collection_runs r
            JOIN source_health s USING(source_id) WHERE """
                + condition
                + " AND r.started_at_ms>=? AND r.started_at_ms<?",
                (start, end),
            )
        )
    earliest = {}
    for r in rows:
        key = article_url_key(r["url"])
        if key not in earliest or earliest[key]["first_seen_ms"] > r["first_seen_ms"]:
            earliest[key] = r
    modes = Counter(r["discovery_kind"] for r in earliest.values() if r["first_seen_ms"] >= start)
    ok = sum(r["status"] == "OK" for r in runs)
    return (
        rows,
        set(earliest),
        dict(
            history_urls=len(earliest),
            window_urls=sum(modes.values()),
            first_discovery_modes=dict(modes),
            runs=len(runs),
            ok=ok,
            success_rate=round(ok / len(runs), 4) if runs else None,
        ),
    )


def web_report(store, start, end=None, m2=None, gdelt=None):
    end = end or now_ms()
    if start >= end:
        raise ValueError("无效的统计区间")
    db = store.db
    requests = list(
        db.execute(
            "SELECT * FROM web_requests WHERE started_ms>=? AND started_ms<? ORDER BY id", (start, end)
        )
    )
    obs = list(
        db.execute(
            """SELECT w.*,a.importance,a.relevance,a.category,l.event_id
        FROM web_observations w JOIN news_articles a ON w.article_id=a.id
        JOIN news_event_links l ON l.article_id=a.id WHERE w.first_seen_ms>=? AND w.first_seen_ms<?
        ORDER BY w.first_seen_ms,w.rowid""",
            (start, end),
        )
    )
    report = {
        "start": utc_iso(start),
        "end": utc_iso(end),
        "sources": {},
        "baselines": {},
        "basis": "按系统首见；详情不重复计新闻。相同标题或相似事件可能来自转载，候选不代表证实。",
    }
    history = []
    known = set()
    for name, path in (("m2", m2), ("gdelt", gdelt)):
        if path is not None:
            rows, urls, metrics = baseline(path, name, start, end)
            report["baselines"][name] = metrics
            known.update(urls)
            history.extend(r for r in rows if r["first_seen_ms"] >= start - 36 * 3600000)
    has_list = any(r["method"] == "LIST" and r["status"] == "OK" for r in requests)
    for src in db.execute("SELECT source_id FROM source_health WHERE kind='web' ORDER BY source_id"):
        group = [r for r in requests if r["source_id"] == src[0]]
        valid = [r for r in group if r["method"] == "LIST" and r["status"] == "OK"]
        ok = sum(r["status"] == "OK" for r in group)
        discovered = [r for r in obs if r["source_id"] == src[0] and r["method"] == "LIST"]
        report["sources"][src[0]] = dict(
            first_seen_urls=len(discovered),
            inserted=sum(r["inserted"] for r in discovered),
            discovery_kinds=dict(Counter(r["discovery_kind"] for r in discovered)),
            attempts=len(group),
            ok=ok,
            success_rate=round(ok / len(group), 4) if group else None,
            http=dict(Counter(str(r["http_status"] or "no_response") for r in group)),
            failures=dict(Counter(r["status"] for r in group if r["status"] != "OK")),
            raw_anchors=sum(r["raw_count"] for r in valid) if valid else None,
            valid_list_items=sum(r["valid_count"] for r in valid) if valid else None,
            list_attempts=sum(r["method"] == "LIST" for r in group),
            detail_attempts=sum(r["method"] == "DETAIL" for r in group),
            last_error=next((r["reason"] for r in reversed(group) if r["reason"]), None),
        )
    listed = [r for r in obs if r["method"] == "LIST"]
    report["new_rows"] = sum(r["inserted"] for r in listed)
    report["modes"] = dict(Counter(r["discovery_kind"] for r in listed))
    report["added_times"] = sum(r["added_time"] for r in obs)
    report["added_summaries"] = sum(r["added_summary"] for r in obs)
    report["detail_articles"] = len({r["article_id"] for r in obs if r["method"] == "DETAIL"})
    report["steady_delay"] = distribution(
        [
            (r["first_seen_ms"] - r["published_at_ms"]) / 1000
            for r in listed
            if r["discovery_kind"] == "MONITOR_NEW" and r["published_at_ms"] is not None
        ]
    )
    report["samples"] = [
        {
            k: r[k]
            for k in (
                "article_id",
                "source_id",
                "title",
                "url",
                "published_at_ms",
                "first_seen_ms",
                "discovery_kind",
                "relevance",
                "importance",
                "event_id",
            )
        }
        for r in listed[:20]
    ]
    for label, subset in (
        ("all", listed),
        ("backfill", [r for r in listed if r["discovery_kind"].endswith("BACKFILL")]),
        ("steady", [r for r in listed if r["discovery_kind"] == "MONITOR_NEW"]),
    ):
        added = [r for r in subset if r["url_key"] not in known and r["inserted"]]
        unique = set()
        for r in added:
            if r["importance"] not in {"High", "Critical"}:
                continue
            if db.execute(
                """SELECT 1 FROM news_event_links l JOIN news_articles a ON a.id=l.article_id
                WHERE l.event_id=? AND a.first_seen_ms<?""",
                (r["event_id"], r["first_seen_ms"]),
            ).fetchone():
                continue
            if not any(
                h["category"] == r["category"]
                and abs(h["first_seen_ms"] - r["first_seen_ms"]) <= 36 * 3600000
                and same_event(r["title"], h["title"], r["category"])
                for h in history
            ):
                unique.add(r["event_id"])
        report[label] = dict(
            distinct_urls=len({r["url_key"] for r in subset}),
            new_rows=sum(r["inserted"] for r in subset),
            additional_urls=len(added) if m2 and gdelt else None,
            additional_major_groups=len(unique) if m2 and gdelt else None,
            relevance=dict(Counter(r["relevance"] for r in subset)),
        )
    report["comparable"] = bool(
        m2 and gdelt and all(x["ok"] for x in report["baselines"].values()) and has_list
    )
    if not has_list and not listed:
        for label in ("all", "backfill", "steady"):
            report[label]["additional_urls"] = None
            report[label]["additional_major_groups"] = None
    return report
