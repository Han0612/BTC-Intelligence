"""GDELT DOC ArtList: discover public links without requesting publisher pages."""

from collections import Counter
from hashlib import sha256
import json
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from ..models import now_ms
from .rss import timestamp
from .safety import clean_text, digest, language, public_url
from .transport import FetchError

URL = "https://api.gdeltproject.org/api/v2/doc/doc"
GAL_URL = "https://data.gdeltproject.org/gdeltv3/gal/feed.rss"
MAX_RECORDS = 75
TOPICS = {
    "macro": '("federal reserve" OR "central bank" OR inflation OR "oil supply")',
    "geopolitics": '("air strikes" OR "military strikes" OR ceasefire OR sanctions OR "strait of hormuz")',
    "crypto": '(bitcoin OR cryptocurrency OR "bitcoin etf")',
}
GLOBAL_QUERY = (
    '(bitcoin OR "federal reserve" OR "central bank" OR inflation OR "oil supply" '
    'OR "military strikes" OR ceasefire OR sanctions)'
)
QUERIES = {
    "global": GLOBAL_QUERY,
    "priority": GLOBAL_QUERY + ' (domain:reuters.com OR domain:bloomberg.com OR domain:wsj.com OR domain:cnbc.com)',
    **TOPICS,
}
PUBLISHERS = {
    "reuters.com": "reuters",
    "bloomberg.com": "bloomberg",
    "wsj.com": "dow_jones",
    "cnbc.com": "cnbc",
    "coindesk.com": "coindesk",
    "cointelegraph.com": "cointelegraph",
    "decrypt.co": "decrypt",
    "apnews.com": "ap",
}
PRIORITY = {"reuters", "bloomberg", "dow_jones", "cnbc"}
GAL_TERMS = {
    "macro": r"federal reserve|central banks?|inflation|oil (?:prices?|suppl\w*)|interest rates?|treasury yields?|通胀|通膨|央行|原油"
             r"|\b(?:banco central|banque centrale|inflación|inflação|inflazione)\b|美联储|聯準會",
    "geopolitics": (
        r"air\s?strikes?|missile strikes?|military (?:strikes?|conflict)|ceasefire|sanctions|strait of hormuz"
        r"|\b(?:russia|china|iran|israel|ukraine|taiwan)\b.{0,80}\b(?:aggress\w*|escalat\w*|missiles?|military|conflict|war)\b"
        r"|停火|制裁|空袭"
    ),
    "crypto": r"\b(?:bitcoin|btc|crypto|cryptocurrency|stablecoins?|биткоин|біткоїн)\b|比特[币幣]|加密[货貨][币幣]|ビットコイン|비트코인",
}


def publisher_identity(host):
    domain = host.removeprefix("www.")
    for known, publisher in PUBLISHERS.items():
        if domain == known or domain.endswith("." + known):
            return publisher
    return domain


def index_time(raw, collected):
    try:
        value = int(datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).timestamp() * 1000)
    except (ValueError, OverflowError):
        return None
    return value if 0 <= value <= collected else None


def parse_artlist(body, collected):
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise FetchError("GDELT ArtList 返回非 JSON 响应", "PARTIAL", http_status=200) from None
    # 空 JSON 对象是 ArtList 的无命中响应。其他缺少 articles 的对象不能视为成功。
    hits = payload.get("articles", [] if not payload else None) if isinstance(payload, dict) else None
    if not isinstance(hits, list):
        raise FetchError("GDELT ArtList 响应缺少有效 articles 列表", "PARTIAL", http_status=200)
    return normalize_hits(hits, collected)


def normalize_hits(hits, collected, *, gal=False):
    results = []
    rejected = 0
    for hit in (hits if gal else hits[:MAX_RECORDS]):
        try:
            if not isinstance(hit, dict) or not isinstance(hit.get("url"), str) or not isinstance(hit.get("title"), str):
                raise ValueError("无标题或链接")
            url = public_url(hit["url"])
            title = clean_text(hit["title"], 500)
            if not title or len(url) > 2000:
                raise ValueError("无标题或链接过长")
        except ValueError:
            rejected += 1
            continue
        domain = urlsplit(url).hostname
        raw_seen = hit.get("seendate")
        raw_seen = raw_seen[:64] if isinstance(raw_seen, str) else ""
        article = {
            "external_id": digest(url), "title": title, "summary": "", "body": None,
            "url": url, "language": language(title), "published_at_ms": None, "published_raw": "",
            "time_quality": "MISSING", "collected_at_ms": collected,
            "content_hash": digest(title + "\n"), "origin": "publisher:" + publisher_identity(domain),
        }
        stamp = timestamp(raw_seen, collected)[0] if gal else index_time(raw_seen, collected)
        results.append((article, domain, raw_seen, stamp if stamp is not None and stamp <= collected else None))
    return results, rejected, not gal and len(hits) >= MAX_RECORDS


def parse_gal(body, collected, profile, *, audit=None):
    terms = GAL_TERMS.get(profile) or "|".join(GAL_TERMS.values())
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, DefusedXmlException, ValueError):
        raise FetchError("GDELT GAL RSS 格式异常", "PARTIAL", http_status=200) from None
    if root.tag != "rss" or root.find("channel") is None:
        raise FetchError("GDELT GAL 响应不是 RSS", "PARTIAL", http_status=200)
    priority, other = [], []
    items = root.findall("channel/item")
    raw_priority, matched_priority = Counter(), Counter()
    for item in items:
        title = item.findtext("title", "")
        url = item.findtext("link", "")
        try:
            name = publisher_identity(urlsplit(url).hostname or "")
            is_priority = name in PRIORITY
        except ValueError:
            is_priority = False
        if is_priority:
            raw_priority[name] += 1
        if not re.search(terms, title, re.I):
            continue
        if is_priority:
            matched_priority[name] += 1
        if profile == "priority" and not is_priority:
            continue
        hit = {"title": title, "url": url, "seendate": item.findtext("pubDate", "")}
        (priority if is_priority else other).append(hit)
    if audit is not None:
        audit.update(raw_items=len(items), title_matches=len(priority)+len(other),
                     raw_priority=dict(raw_priority), matched_priority=dict(matched_priority),
                     feed_build=root.findtext("channel/lastBuildDate", "")[:80],
                     body_sha256=sha256(body).hexdigest(),
                     link_set_sha256=sha256(json.dumps(sorted({x.findtext("link", "") for x in items})).encode()).hexdigest())
    hits, rejected, saturated = normalize_hits(priority + other, collected, gal=True)
    return hits, rejected, saturated, "GAL_TITLE_REGEX:" + terms


async def collect(store, transport, source, profile, started, run_mode, health):
    last_success = health["last_success_ms"]
    steady = (
        run_mode == "continuous"
        and health["status"] == "OK"
        and last_success is not None
        and 0 <= started - last_success <= 3 * source.interval * 1000
        and store.state(source.id, "last_profile") == profile
        and store.state(source.id, "last_run_mode") == "continuous"
    )
    if steady:
        batch = "CONTINUOUS"
    elif run_mode == "continuous" and last_success is not None:
        batch = "RECOVERY_BACKFILL"
    else:
        batch = "BACKFILL"
    query = QUERIES[profile]
    params = {
        "query": query, "mode": "ArtList", "format": "json",
        "timespan": "2h" if steady else "24h", "maxrecords": MAX_RECORDS, "sort": "DateDesc",
    }
    try:
        code, body, headers = await transport.get(source.url, params=None if source.url == GAL_URL else params, attempts=1)
    except FetchError as exc:
        if exc.http_status == 429:
            exc.retry_at = max(exc.retry_at, now_ms() + 300_000)
        raise
    if code != 200:
        raise FetchError("GDELT 发现渠道未返回 HTTP 200", "HTTP_ERROR", http_status=code)
    collected = now_ms()
    audit = {}
    if source.url == GAL_URL:
        audit["response"] = {k: headers[k][:160] for k in ("date", "age", "etag", "last-modified", "cache-control") if k in headers}
        hits, rejected, saturated, query = parse_gal(body, collected, profile, audit=audit)
        params["timespan"] = "15m-rolling-feed"
    else:
        hits, rejected, saturated = parse_artlist(body, collected)
    counts = store.save_gdelt(source, hits, profile, query, batch, last_success, started)
    status = "PARTIAL" if rejected else "OK"
    with store.db:
        store.set_state(source.id, "last_profile", profile)
        store.set_state(source.id, "last_run_mode", run_mode)
    filters = {"profile": profile, "batch": batch, "timespan": params["timespan"],
               "limit_reached": saturated, "rejected": rejected, **audit, **counts}
    store.finish_run(
        source, started, status, len(hits), counts["article_rows_inserted"],
        f"无效条目 {rejected}" if rejected else None,
        next_allowed=started + source.interval * 1000,
        http_status=code, run_mode=run_mode, backfill=counts["backfill_discoveries"],
        monitor=counts["monitor_discoveries"], filters=filters,
    )
    return {"source": source.id, "status": status, "http_status": code, "fetched": len(hits), **filters}
