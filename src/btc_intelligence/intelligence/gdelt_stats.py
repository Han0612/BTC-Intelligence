"""Compare discovery channels against M2 for the same system-discovery window."""

import json
from collections import Counter, defaultdict
from statistics import median

from ..models import now_ms, utc_iso
from .events import publisher
from .gdelt import PRIORITY, publisher_identity


def distribution(samples):
    if not samples:
        return {"samples": 0, "seconds": None}
    return {
        "samples": len(samples),
        "seconds": {"min": round(min(samples), 3), "median": round(median(samples), 3),
                    "max": round(max(samples), 3)},
    }


def coverage_report(store, hours=24, *, at=None, since=None):
    end = now_ms() if at is None else at
    start = end - hours * 3_600_000 if since is None else since
    db = store.db
    rss = [dict(row) for row in db.execute("""
        SELECT a.*,s.publisher_id,l.event_id FROM news_articles a
        JOIN source_health s USING(source_id) JOIN news_event_links l ON a.id=l.article_id
        WHERE s.kind NOT IN ('discovery','web') AND a.first_seen_ms>=? AND a.first_seen_ms<?
        ORDER BY a.first_seen_ms,a.id""", (start, end))]
    hits = [dict(row) for row in db.execute("""
        SELECT d.*,a.category,a.relevance,a.importance,a.assets,a.published_at_ms,l.event_id
        FROM gdelt_discoveries d JOIN news_articles a ON a.id=d.article_id
        JOIN news_event_links l ON l.article_id=a.id
        WHERE d.first_seen_ms>=? AND d.first_seen_ms<? ORDER BY d.first_seen_ms,d.source_id,d.profile
        """, (start, end))]
    first_rss = {}
    first_hit = {}
    for row in rss:
        first_rss.setdefault(row["url_key"], row)
    prior_hits = {r[0] for r in db.execute("SELECT DISTINCT url_key FROM gdelt_discoveries WHERE first_seen_ms<?", (start,))}
    hits = [r for r in hits if r["url_key"] not in prior_hits]
    for row in hits:
        first_hit.setdefault(row["url_key"], row)
    prior_rss = {row[0] for row in db.execute("""
        SELECT DISTINCT url_key FROM news_articles JOIN source_health USING(source_id)
        WHERE kind NOT IN ('discovery','web') AND first_seen_ms<?""", (start,))}
    for key in prior_rss:
        first_rss.pop(key, None)
    rss = [r for r in rss if r["url_key"] not in prior_rss]
    matches = set(first_rss) & set(first_hit)
    all_rss_events = {row["event_id"] for row in rss}
    candidates = [row for row in first_hit.values()
                  if row["importance"] in {"High", "Critical"} and row["relevance"] in {"DIRECT", "INDIRECT"}]
    # 以前已有原始 RSS 报道的事件也不计作新增，即使该报道早于比较窗口。
    existing_events = {row[0] for row in db.execute("""
        SELECT DISTINCT l.event_id FROM news_event_links l JOIN news_articles a ON a.id=l.article_id
        JOIN source_health s USING(source_id) WHERE s.kind NOT IN ('discovery','web') AND a.first_seen_ms<?""", (end,))}
    candidate_events = {row["event_id"] for row in candidates}
    prior_events = {r[0] for r in db.execute("""
        SELECT DISTINCT l.event_id FROM gdelt_discoveries d JOIN news_event_links l USING(article_id)
        WHERE d.first_seen_ms<?""", (start,))}
    new_events = candidate_events - existing_events - prior_events
    rss_publishers = {publisher(row) for row in rss}
    gdelt_publishers = {publisher_identity(row["domain"]) for row in hits}
    modes = Counter(row["discovery_kind"] for row in first_hit.values())
    related_publishers = defaultdict(set)
    related_urls = defaultdict(set)
    for row in rss:
        related_publishers[row["event_id"]].add(publisher(row))
        related_urls[row["event_id"]].add(row["url_key"])
    rss_cross_media = {eid for eid, publishers in related_publishers.items() if len(publishers) > 1 and len(related_urls[eid]) > 1}
    for row in first_hit.values():
        related_publishers[row["event_id"]].add(publisher_identity(row["domain"]))
        related_urls[row["event_id"]].add(row["url_key"])
    cross_media = {eid for eid, publishers in related_publishers.items() if len(publishers) > 1 and len(related_urls[eid]) > 1}
    overlaps_by_channel = defaultdict(list)
    delays_by_channel = defaultdict(list)
    for row in first_hit.values():
        if row["discovery_kind"] == "MONITOR_NEW" and row["indexed_at_ms"] is not None:
            delays_by_channel[row["source_id"]].append((row["first_seen_ms"] - row["indexed_at_ms"]) / 1000)
    for key in matches:
        direct, discovery = first_rss[key], first_hit[key]
        if direct["delay_quality"] == "VALID_MONITOR" and discovery["discovery_kind"] == "MONITOR_NEW":
            overlaps_by_channel[discovery["source_id"]].append(
                (direct["first_seen_ms"] - discovery["first_seen_ms"]) / 1000
            )
    runs = defaultdict(Counter)
    for row in db.execute("""SELECT source_id,status,http_status,run_mode FROM collection_runs
        WHERE started_at_ms>=? AND started_at_ms<?""", (start, end)):
        counter = runs[row["source_id"]]
        counter["attempts"] += 1
        counter["successful"] += row["status"] == "OK"
        counter["continuous"] += row["run_mode"] == "continuous"
        if row["http_status"]:
            counter[f"http_{row['http_status']}"] += 1
    examples = {}
    for row in candidates:
        if row["event_id"] in new_events:
            examples.setdefault(row["event_id"], {name: row[name] for name in (
                "event_id", "category", "title", "url", "source_id", "domain", "profile",
                "indexed_at_ms", "first_seen_ms", "published_at_ms", "discovery_kind",
            )})
    def breakdown(rows):
        return {
            "urls": len(rows),
            "modes": dict(Counter(r["discovery_kind"] for r in rows)),
            "direct_crypto": sum(r["relevance"] == "DIRECT" for r in rows),
            "explicit_btc_direct": sum(r["relevance"] == "DIRECT" and "BTC" in json.loads(r["assets"]) for r in rows),
            "indirect": sum(r["relevance"] == "INDIRECT" for r in rows),
        }

    added = [r for key, r in first_hit.items() if key not in first_rss and key not in prior_rss]
    steady = [r for r in added if r["discovery_kind"] == "MONITOR_NEW"]
    baseline = {publisher(dict(r)) for r in db.execute("""
        SELECT origin,source_id,publisher_id FROM news_articles JOIN source_health USING(source_id)
        WHERE kind NOT IN ('discovery','web') AND first_seen_ms<?""", (end,))}
    first_event = {}
    for r in first_hit.values():
        first_event.setdefault(r["event_id"], r["url_key"])

    def increment(rows):
        by_domain = Counter(publisher_identity(r["domain"]) for r in rows)
        return dict(breakdown(rows), publishers_added=sorted(by_domain.keys() - baseline),
                    priority={k: by_domain[k] for k in sorted(PRIORITY)},
                    major_groups_added=len({r["event_id"] for r in rows if first_event[r["event_id"]] == r["url_key"]} & new_events))

    return {
        "deduplicated": {
            "m2": breakdown(list(first_rss.values())),
            "gdelt": breakdown(list(first_hit.values())),
            "additional_over_m2_history": increment(added),
            "steady_additional_over_m2_history": increment(steady),
        },
        "as_of_utc": utc_iso(end), "window_start_utc": utc_iso(start),
        "basis": "相同系统首次发现窗口；机构与事件均为候选，按规范化 URL 去重",
        "m2": {"urls": len(first_rss), "sources": sorted({row["source_id"] for row in rss}),
               "publisher_candidates": sorted(rss_publishers), "event_groups": len(all_rss_events),
               "major_event_groups": len({row["event_id"] for row in rss
                                          if row["importance"] in {"High", "Critical"}
                                          and row["relevance"] in {"DIRECT", "INDIRECT"}}),
               "cross_media_event_groups": len(rss_cross_media),
               "cross_media_group_ratio": round(len(rss_cross_media) / len(all_rss_events), 4) if all_rss_events else None},
        "gdelt": {"urls": len(first_hit), "domains": sorted({row["domain"] for row in hits}),
                  "priority_publishers": sorted(gdelt_publishers & PRIORITY),
                  "query_observations": len(hits), "first_discovery_modes": dict(modes),
                  "publisher_candidates": sorted(gdelt_publishers),
                  "publisher_candidates_added": sorted(gdelt_publishers - rss_publishers),
                  "same_url_as_m2": len(matches), "additional_urls_in_window": len(first_hit.keys() - matches),
                  "major_event_groups": len(candidate_events),
                  "additional_major_event_candidates": len(new_events),
                  "additional_major_candidates_by_category": dict(Counter(row["category"] for row in examples.values())),
                  "additional_major_examples": list(examples.values())[:10]},
        "combined": {"urls": len(first_rss.keys() | first_hit.keys()),
                     "publisher_candidates": len(rss_publishers | gdelt_publishers),
                     "cross_media_event_groups": len(cross_media),
                     "urls_in_cross_media_groups": len(set().union(*(related_urls[eid] for eid in cross_media))),
                     "cross_media_group_ratio": round(len(cross_media) / len(related_urls), 4) if related_urls else None},
        "steady_index_to_system": {channel: distribution(delays_by_channel[channel]) for channel in ("gdelt", "gdelt-gal")},
        "gdelt_time_basis": {"gdelt": "DOC seendate", "gdelt-gal": "GAL RSS pubDate（条目时间）"},
        "steady_same_url_lead_over_rss": {channel: distribution(overlaps_by_channel[channel]) for channel in ("gdelt", "gdelt-gal")},
        "network": {source: dict(counts, success_rate=round(counts["successful"] / counts["attempts"], 4))
                    for source, counts in sorted(runs.items())},
        "limits": [
            "DOC 用 seendate，GAL 用 RSS 条目时间；均与原媒体发布时间分列",
            "只有稳态双渠道同 URL 样本可比较领先时间；正值表示 GDELT 先发现",
            "候选组来自标题规则，可能拆分同一事件或合并不同进展，不能视为独立已证实事件",
            "域名不一定对应独立机构，且标题或署名不足以识别所有转载",
        ],
    }
