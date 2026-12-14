"""Synthetic test fixtures. Real network verification is recorded separately."""

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from btc_intelligence.intelligence.config import IntelConfig, Source
from btc_intelligence.intelligence.gdelt import GAL_URL, URL, parse_artlist, parse_gal
from btc_intelligence.intelligence.gdelt_stats import coverage_report
from btc_intelligence.intelligence.queries import event_rows, latest_news
from btc_intelligence.intelligence.service import IntelService
from btc_intelligence.intelligence.storage import IntelStore
from btc_intelligence.intelligence.transport import FetchError
from btc_intelligence.models import now_ms

DOC = Source("gdelt", "GDELT", "discovery", URL)
GAL = Source("gdelt-gal", "GAL", "discovery", GAL_URL, interval=120)
WSJ = Source("wsj", "WSJ", "global", "https://feeds.content.dowjones.io/public/rss/RSSWorldNews",
             publisher_id="dow_jones")


def artlist(*rows):
    return json.dumps({"articles": rows}).encode()


def test_doc_keeps_original_publication_unknown_and_rejects_unsafe_links():
    collected = int(datetime(2026, 11, 5, 12, tzinfo=UTC).timestamp() * 1000)
    hits, rejected, _ = parse_artlist(artlist(
        {"title": "<b>Federal Reserve holds rates</b>", "url": "https://www.reuters.com/economy/1?utm_source=test",
         "seendate": "20261105T110000Z", "domain": "cnbc.com"},
        {"title": "Bitcoin", "url": "http://127.0.0.1/"},
        {"title": "Bitcoin", "url": "https://example.org/item", "seendate": "20261106T110000Z"},
    ), collected)
    article, domain, raw, indexed = hits[0]
    assert rejected == 1 and domain == "www.reuters.com" and article["origin"] == "publisher:reuters"
    assert article["title"] == "Federal Reserve holds rates"
    assert article["url"] == "https://www.reuters.com/economy/1"
    assert article["published_at_ms"] is None and article["body"] is None
    assert raw == "20261105T110000Z" and indexed == collected - 3_600_000
    assert hits[1][3] is None
    with pytest.raises(FetchError):
        parse_artlist(b"upstream error", collected)


def test_gal_priority_filters_by_title_and_publisher():
    body = b"""<rss><channel>
    <item><title>Federal Reserve cuts rates</title><link>https://www.wsj.com/economy/test</link><pubDate>5 Nov 2026 11:59:00 +0000</pubDate></item>
    <item><title>Bitcoin falls</title><link>https://reuters.com.example.org/news</link></item>
    <item><title>Local sports</title><link>https://www.cnbc.com/other</link></item>
    </channel></rss>"""
    collected = int(datetime(2026, 11, 5, 12, tzinfo=UTC).timestamp() * 1000)
    hits, rejected, _, query = parse_gal(body, collected, "priority")
    assert len(hits) == 1 and rejected == 0 and query.startswith("GAL_TITLE_REGEX:")
    assert hits[0][3] == collected - 60_000
    assert hits[0][0]["published_at_ms"] is None


@pytest.mark.parametrize("rss_first", [True, False])
def test_same_url_and_syndicated_headline_share_event(tmp_path, rss_first):
    store = IntelStore(tmp_path / "synthetic.sqlite3")
    try:
        store.register([DOC, WSJ])
        stamp = now_ms() - 1000
        title = "Federal Reserve cuts interest rates after inflation data"
        hits, _, _ = parse_artlist(artlist(
            {"title": title, "url": "https://www.wsj.com/economy/test"},
            {"title": title, "url": "https://www.reuters.com/economy/test"},
        ), stamp)
        rss = dict(hits[0][0], url="https://www.wsj.com/economy/test?mod=rss_worldnews",
                   origin="wsj", published_at_ms=stamp-1000)
        if rss_first:
            store.save_articles(WSJ, [rss])
        stats = store.save_gdelt(DOC, hits, "priority", "synthetic-query", "BACKFILL", None, stamp)
        assert stats["article_rows_inserted"] == (1 if rss_first else 2)
        if not rss_first:
            store.save_articles(WSJ, [rss])
        store.save_gdelt(DOC, hits, "macro", "synthetic-query", "BACKFILL", None, stamp)
        assert store.db.execute("SELECT COUNT(*) FROM gdelt_discoveries").fetchone()[0] == 4
        for _ in range(2):
            groups = event_rows(store)
            assert len(groups) == 1
            group = groups[0]
            assert group["article_count"] == 2 and group["independent_publisher_count"] == 2
            assert group["independent_report_groups"] == 1
            assert all(item["verification"] == "UNVERIFIED" for item in group["evidence"] if item["source_id"] == "gdelt")
            store.reanalyze()
        report = coverage_report(store)
        assert report["gdelt"]["same_url_as_m2"] == 1
        assert report["gdelt"]["additional_major_event_candidates"] == 0
        assert report["gdelt"]["first_discovery_modes"] == {"BACKFILL": 2}
        assert report["steady_index_to_system"]["gdelt"]["samples"] == 0
        assert all(row["collection_status"] == "DISCOVERY_ONLY"
                   for row in latest_news(store) if row["source_id"] == "gdelt")
    finally:
        store.close()


def test_429_cooldown_is_persisted_and_does_not_block_other_sources(tmp_path):
    requests = []

    def respond(request):
        requests.append(request.url.host)
        if request.url.host == "api.gdeltproject.org":
            return httpx.Response(429, headers={"Retry-After": "600"})
        return httpx.Response(200, content=b"<rss><channel/></rss>")

    async def scenario():
        store = IntelStore(tmp_path / "synthetic.sqlite3")
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                service = IntelService(store, [DOC, WSJ], IntelConfig(), client)
                assert [source.id for source in service.select("news")] == ["wsj"]
                outcomes = await service.once("news", ["gdelt", "wsj"])
                assert [result["status"] for result in outcomes] == ["HTTP_ERROR", "OK"]
                assert store.health(DOC.id)["next_allowed_ms"] - now_ms() > 590_000
                assert (await service.once("news", ["gdelt"]))[0]["status"] == "COOLDOWN"
                assert requests.count("api.gdeltproject.org") == 1
        finally:
            store.close()
    asyncio.run(scenario())


def test_steady_discovery_distinguishes_backfill_late_and_unknown(tmp_path):
    store = IntelStore(tmp_path / "synthetic.sqlite3")
    stamp = now_ms() - 1000
    try:
        store.register([GAL])
        results, _, _ = parse_artlist(artlist(*[
            {"title": "Bitcoin price moves", "url": f"https://example.org/{i}"} for i in range(4)
        ]), stamp)
        stamps = [stamp - 250_000, stamp - 30_000, stamp - 200_000, None]
        rows = [(article, domain, "", value) for (article, domain, _, _), value in zip(results, stamps)]
        store.save_gdelt(GAL, rows[:1], "global", "test", "BACKFILL", None, stamp)
        store.save_gdelt(GAL, rows, "global", "test", "CONTINUOUS", stamp - 120_000, stamp)
        report = coverage_report(store)
        assert report["gdelt"]["first_discovery_modes"] == {
            "BACKFILL": 1, "MONITOR_NEW": 1, "LATE_INDEX": 1, "UNKNOWN_INDEX_TIME": 1,
        }
        assert report["steady_index_to_system"]["gdelt-gal"]["seconds"]["median"] == 30
        assert report["steady_same_url_lead_over_rss"]["gdelt-gal"]["samples"] == 0
    finally:
        store.close()


def test_boe_rate_forecast_and_its_syndicated_variant_link_once(tmp_path):
    store = IntelStore(tmp_path / "synthetic.sqlite3")
    try:
        store.register([GAL])
        stamp = now_ms() - 1000
        hits, _, _ = parse_artlist(artlist(
            {"title": "Bank of England set to hike interest rates to tackle rising inflation",
             "url": "https://example.org/economy/1"},
            {"title": "Bank of England set to hike interest rates to tackle higher inflation caused by Iran war",
             "url": "https://example.net/economy/1"},
        ), stamp)
        store.save_gdelt(GAL, hits, "macro", "synthetic-query", "BACKFILL", None, stamp)
        groups = event_rows(store)
        assert len(groups) == 1 and groups[0]["category"] == "MONETARY_POLICY"
        assert groups[0]["article_count"] == 2
        assert groups[0]["corroboration_status"] == "UNVERIFIED"
        assert coverage_report(store)["gdelt"]["additional_major_event_candidates"] == 1
    finally:
        store.close()


def test_gal_audit_filters_and_does_not_apply_doc_limit():
    items = [("Bitcoin falls", f"example.org/{i}") for i in range(75)]
    items += [("比特幣", "reuters.com/a"), ("ビットコイン", "wsj.com/b"),
              ("Banco Central decide manter taxa Selic", "example.com/c"),
              ("Sports", "cnbc.com/d"), ("Crypto prices", "bloomberg.com/e")]
    body = ("<rss><channel>" + "".join(
        f"<item><title>{t}</title><link>https://{u}</link></item>" for t, u in items
    ) + "</channel></rss>").encode()
    audit = {}
    hits, rejected, saturated, _ = parse_gal(body, now_ms(), "global", audit=audit)
    assert len(hits) == 79 and not rejected and not saturated
    assert audit["raw_items"] == 80 and audit["title_matches"] == 79
    assert audit["raw_priority"]["cnbc"] == 1 and "cnbc" not in audit["matched_priority"]
    assert len(audit["link_set_sha256"]) == 64
    assert len(parse_gal(body, now_ms(), "priority")[0]) == 3


def test_doc_empty_vs_invalid():
    assert parse_artlist(b'{"articles":[]}', now_ms()) == ([], 0, False)
    with pytest.raises(FetchError):
        parse_artlist(b'{"error":"unavailable"}', now_ms())


def test_same_window_report_uses_live_rss_and_preserves_both_inputs(tmp_path):
    import runpy
    from pathlib import Path
    from contextlib import closing
    compare = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/m25a_verify.py"))["compare"]
    live, isolated = tmp_path / "m2.sqlite3", tmp_path / "gal.sqlite3"
    t = now_ms() - 60000
    hits, _, _ = parse_artlist(artlist(
        {"title": "Bitcoin ETF outflows", "url": "https://www.wsj.com/overlap"},
        {"title": "比特幣", "url": "https://www.reuters.com/steady"},
        {"title": "Bitcoin rallies", "url": "https://www.wsj.com/old"},
    ), t)
    with closing(IntelStore(isolated)) as store:
        store.register([GAL])
        store.save_gdelt(GAL, [(a,d,"",t-10) for a,d,_,_ in hits], "global", "test", "CONTINUOUS", t-20, t)
    with closing(IntelStore(live)) as store:
        store.register([WSJ])
        store.save_articles(WSJ, [dict(hits[0][0], collected_at_ms=t+3000, published_at_ms=t-2000, origin="wsj")],
                            run_mode="continuous", checked_at=t+3000, previous_check=t-20000)
        store.save_articles(WSJ, [dict(hits[2][0], collected_at_ms=t-30000, origin="wsj")])
    before = (live.read_bytes(), isolated.read_bytes())
    result = compare(live, isolated, t-5000, t+4000)
    assert before == (live.read_bytes(), isolated.read_bytes())
    assert result["gdelt"]["same_url_as_m2"] == 1
    assert result["steady_same_url_lead_over_rss"]["gdelt-gal"]["seconds"]["median"] == 3
    added = result["deduplicated"]["steady_additional_over_m2_history"]
    assert added["urls"] == added["explicit_btc_direct"] == added["priority"]["reuters"] == 1
    assert added["publishers_added"] == ["reuters"]
