"""Opt-in static official pages. Scrapling handles HTML only, never networking."""

import asyncio
import json
import re
from urllib.parse import urljoin, urlsplit

from ..models import now_ms
from .analysis import classify_news
from .rss import timestamp
from .safety import article_url_key, clean_text, digest, language, public_url
from .transport import FetchError

LISTS = {
    "web-treasury": "https://home.treasury.gov/news/press-releases",
    "web-whitehouse": "https://www.whitehouse.gov/presidential-actions/",
}
PATHS = {
    "web-treasury": r"/news/press-releases/[a-z]{1,5}[0-9]{2,8}/?",
    "web-whitehouse": r"/presidential-actions/20[0-9]{2}/(?:0[1-9]|1[0-2])/[a-z0-9]+(?:-[a-z0-9]+)*/?",
}


def approved(source, value):
    if not source.enabled or LISTS.get(source.id) != source.url or source.kind != "web":
        raise ValueError("来源未启用或入口未审核")
    if not isinstance(value, str) or not value or len(value) > 2000 or any(ord(c) < 33 for c in value):
        raise ValueError("链接无效")
    raw = urljoin(source.url, value)
    parts = urlsplit(public_url(raw))
    if (
        parts.scheme != "https"
        or parts.netloc != urlsplit(source.url).netloc
        or parts.query
        or not re.fullmatch(PATHS[source.id], parts.path)
    ):
        raise ValueError("非核准的公开新闻路径")
    return parts.geturl()


def document(body):
    try:
        from scrapling import Selector
    except ImportError:
        raise FetchError("缺少 Scrapling 解析依赖", "DEPENDENCY_ERROR", http_status=200) from None
    page = Selector(body.decode("utf-8", errors="replace"))
    if page.css('input[type="password"], .paywall, #challenge-form, [data-paywall="true"]'):
        raise FetchError("页面要求授权或验证", "RESTRICTED", now_ms() + 86400000, 200)
    return page


def relevant(title):
    # Some official headlines are useful for triage without being high-impact events.
    if classify_news(title, official=True).relevance in {"DIRECT", "INDIRECT"}:
        return True
    return bool(
        re.search(
            r"\b(?:financial stability|illicit finance|fatf|ofac|sanction\w*|debt (?:limit|ceiling)|"
            r"treasury (?:securities|auction|bonds?)|digital assets?|stablecoins?|national security|"
            r"economic (?:emergency|outcast)|foreign exchange|minister of finance|opec|oil network|"
            r"export controls?|import duties|inflation|employment situation|nonfarm|banking)\b",
            title,
            re.I,
        )
    )


def parse_list(source, body, collected):
    page = document(body)
    anchors = page.css("h2 a[href], h3 a[href], .views-row a[href], .wp-block-post-title a[href]")
    valid = {}
    for node in anchors:
        title = clean_text(str(node.get_all_text()), 500)
        if len(title) < 12 or re.search(
            r"^(advertisement|sponsored|subscribe|read more|view all)\b", title, re.I
        ):
            continue
        try:
            url = approved(source, node.attrib["href"])
        except ValueError:
            continue
        times = node.xpath(
            "ancestor::*[self::li or self::article or contains(@class,'views-row')][1]//time/@datetime"
        )
        raw = str(times.get() or "")
        published, _ = timestamp(raw, collected)
        if published and published > collected:
            published = None
        valid.setdefault(
            article_url_key(url),
            dict(url=url, title=title, published=published, raw=raw, summary="", metadata={}),
        )
    if not valid:
        raise FetchError("页面未找到有效新闻，检查结构或访问状态", "STRUCTURE_CHANGED", http_status=200)
    return len(anchors), [item for item in valid.values() if relevant(item["title"])]


def save(store, source, items, method, batch, t, previous=None, target=None):
    db = store.db
    counts = dict(inserted=0, first=0, monitor=0, backfill=0, added_time=0, added_summary=0)
    with db:
        for item in items:
            url, title, published = item["url"], item["title"], item["published"]
            key = article_url_key(url)
            old = db.execute(
                "SELECT * FROM news_articles WHERE url_key=? ORDER BY id LIMIT 1", (key,)
            ).fetchone()
            if target is not None:
                if target["url_key"] != key:
                    raise ValueError("请求文章和补充记录不匹配")
                old = db.execute(
                    "SELECT * FROM news_articles WHERE id=? AND url_key=?", (target["id"], key)
                ).fetchone()
                if old is None:
                    raise ValueError("目标文章已变化")
            if old is None:
                summary = item["summary"]
                article = dict(
                    url=url,
                    title=title,
                    external_id=digest(key),
                    summary=summary,
                    published_at_ms=published,
                    published_raw=item["raw"],
                    collected_at_ms=t,
                    time_quality="SOURCE_PROVIDED" if published else "MISSING",
                    body=None,
                    content_hash=digest(title + "\n" + summary),
                    origin="publisher:" + source.publisher_id,
                    language=language(title),
                )
                store._save_articles(
                    source,
                    [article],
                    run_mode="continuous",
                    checked_at=t,
                    bootstrap=batch != "CONTINUOUS",
                    previous_check=previous,
                )
                article_id = db.execute("SELECT id FROM news_articles WHERE url_key=?", (key,)).fetchone()[0]
                counts["inserted"] += 1
            else:
                article_id = old["id"]
            kind = batch
            if batch == "CONTINUOUS":
                if published is None or published > t:
                    kind = "TIME_UNKNOWN"
                elif published < previous:
                    kind = "LATE_SOURCE_ARRIVAL"
                else:
                    kind = "MONITOR_NEW"
            if old is None and kind != "MONITOR_NEW":
                db.execute(
                    """UPDATE news_articles SET discovery_kind=?,delay_quality=? WHERE id=?""",
                    (kind, "EXCLUDED_" + kind, article_id),
                )
            exists = db.execute(
                "SELECT 1 FROM web_observations WHERE source_id=? AND url_key=? AND method=?",
                (source.id, key, method),
            ).fetchone()
            add_time = int(
                bool(old and published and not (old["published_at_ms"] or old["verified_published_at_ms"]))
            )
            add_summary = int(bool(old and item["summary"] and not old["summary"]))
            if add_time:
                db.execute(
                    "UPDATE news_articles SET verified_published_at_ms=?,verified_time_basis=? WHERE id=?",
                    (published, "公开网页结构化时间 " + source.id, article_id),
                )
            if add_summary:
                db.execute("UPDATE news_articles SET summary=? WHERE id=?", (item["summary"], article_id))
            counts["added_time"] += add_time
            counts["added_summary"] += add_summary
            if not exists:
                counts["first"] += 1
                counts["monitor"] += int(kind == "MONITOR_NEW")
                counts["backfill"] += int(kind.endswith("BACKFILL"))
            db.execute(
                """INSERT INTO web_observations
                (source_id,url_key,article_id,method,url,domain,title,first_seen_ms,last_seen_ms,
                discovery_kind,published_at_ms,updated_at_ms,summary,excerpt,canonical,metadata,
                inserted,added_time,added_summary,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_id,url_key,method) DO UPDATE SET last_seen_ms=excluded.last_seen_ms,
                published_at_ms=coalesce(web_observations.published_at_ms,excluded.published_at_ms),
                updated_at_ms=coalesce(excluded.updated_at_ms,web_observations.updated_at_ms),
                summary=coalesce(nullif(excluded.summary,''),web_observations.summary),
                added_time=max(added_time,excluded.added_time),added_summary=max(added_summary,excluded.added_summary),
                metadata=excluded.metadata,excerpt=excluded.excerpt,canonical=excluded.canonical""",
                (
                    source.id,
                    key,
                    article_id,
                    method,
                    url,
                    urlsplit(url).hostname,
                    title,
                    t,
                    t,
                    kind,
                    published,
                    item.get("updated"),
                    item["summary"],
                    item.get("excerpt"),
                    item.get("canonical"),
                    json.dumps(item["metadata"], ensure_ascii=False),
                    int(old is None),
                    add_time,
                    add_summary,
                    "OK",
                ),
            )
    return counts


async def request(store, http, source, url, started, method, parse, article_id=None):
    if source.url != LISTS.get(source.id) or not source.enabled or source.interval < 300:
        raise ValueError("未批准的来源或轮询间隔")
    if method != "LIST":
        url = approved(source, url)
    elif url != source.url:
        raise ValueError("列表地址不匹配")
    db = store.db
    with db:
        acquired = db.execute(
            """UPDATE source_health SET next_allowed_ms=?
            WHERE source_id=? AND next_allowed_ms<=?""",
            (started + source.interval * 1000, source.id, started),
        ).rowcount
    if not acquired:
        return None
    # Retry only transient gateway errors once. Count each attempt separately.
    code, raw, valid, status, error = None, None, None, "ERROR", None
    try:
        for attempt in range(min(2, http.config.retries)):
            try:
                code, body, headers = await http.get(url, attempts=1)
                break
            except FetchError as exc:
                if attempt or http.config.retries < 2 or exc.http_status not in {502, 504}:
                    raise
                with db:
                    db.execute(
                        "INSERT INTO web_requests VALUES(NULL,?,?,?,?,?,?,?,?,?)",
                        (
                            source.id,
                            method,
                            started,
                            exc.status,
                            exc.http_status,
                            str(exc),
                            article_id,
                            None,
                            None,
                        ),
                    )
                await asyncio.sleep(5)
                started = now_ms()
        if code != 200 or headers.get("content-type", "").split(";")[0].strip().lower() != "text/html":
            raise FetchError("网页未返回 HTML", "STRUCTURE_CHANGED", http_status=code)
        raw, items = parse(source, body, now_ms())
        valid = len(items)
        status = "OK"
        return raw, items
    except FetchError as exc:
        code, status, error = exc.http_status, exc.status, str(exc)
        if code == 429:
            exc.retry_at = max(exc.retry_at, now_ms() + 300000)
        with db:
            db.execute(
                "UPDATE source_health SET next_allowed_ms=max(next_allowed_ms,?) WHERE source_id=?",
                (exc.retry_at, source.id),
            )
        raise
    except asyncio.CancelledError:
        status, error = "CANCELLED", "timeout or stop"
        raise
    except Exception as exc:
        error = type(exc).__name__
        raise FetchError("网页处理失败 " + error, "ERROR", http_status=code) from None
    finally:
        with db:
            db.execute(
                "INSERT INTO web_requests VALUES(NULL,?,?,?,?,?,?,?,?,?)",
                (source.id, method, started, status, code, error, article_id, raw, valid),
            )


async def collect(store, http, source, started, run_mode, health):
    result = await request(store, http, source, source.url, started, "LIST", parse_list)
    if result is None:
        return {"source": source.id, "status": "COOLDOWN"}
    raw, items = result
    prev = health["last_success_ms"]
    steady = (
        prev
        and health["status"] == "OK"
        and run_mode == "continuous"
        and store.state(source.id, "web_mode") == "continuous"
        and 0 <= started - prev <= source.interval * 3000
    )
    batch = "CONTINUOUS" if steady else ("RECOVERY_BACKFILL" if prev else "INITIAL_BACKFILL")
    counts = save(store, source, items, "LIST", batch, now_ms(), prev)
    with store.db:
        store.set_state(source.id, "web_mode", run_mode)
    filters = dict(batch=batch, raw=raw, valid=len(items), **counts)
    store.finish_run(
        source,
        started,
        "OK",
        len(items),
        counts["inserted"],
        published=max((x["published"] for x in items if x["published"]), default=None),
        next_allowed=started + source.interval * 1000,
        http_status=200,
        run_mode=run_mode,
        backfill=counts["backfill"],
        monitor=counts["monitor"],
        filters=filters,
    )
    return dict(source=source.id, status="OK", http_status=200, **filters)


def parse_article(source, body, collected, target):
    """Only trust explicit, time-zoned article metadata on the requested publisher."""
    from difflib import SequenceMatcher

    page = document(body)
    h1 = page.css("h1").first
    title = clean_text(str(h1.get_all_text()), 500) if h1 is not None else ""

    def normalize(text):
        return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()

    if source.id == "web-treasury" and normalize(target["title"]) and normalize(title) in {"", "press releases", "press release", "u s department of the treasury"}:
        candidates = [title] + [clean_text(str(n.get_all_text()), 500) for n in page.css("h2")[:20]]
        title = max(candidates, key=lambda v: SequenceMatcher(None, normalize(v), normalize(target["title"])).ratio())
    if (
        not normalize(title)
        or not normalize(target["title"])
        or SequenceMatcher(None, normalize(title), normalize(target["title"])).ratio() < 0.72
    ):
        raise FetchError("网页标题与目标文章不一致", "STRUCTURE_CHANGED", http_status=200)
    canonical = page.css('link[rel="canonical"]::attr(href)').get()
    if canonical:
        try:
            canonical = approved(source, canonical)
            if article_url_key(canonical) != target["url_key"]:
                raise ValueError()
        except ValueError:
            raise FetchError("规范地址未通过来源或文章身份检查", "PARTIAL", http_status=200) from None
    meta = {}
    for element in page.css("meta[content]"):
        key = (element.attrib.get("property") or element.attrib.get("name") or "").lower()
        if key in {
            "article:published_time",
            "article:modified_time",
            "description",
            "og:description",
            "og:site_name",
        }:
            meta[key] = clean_text(element.attrib["content"], 600)
    for raw in page.css('script[type="application/ld+json"]::text').getall()[:10]:
        if len(raw) > 150000:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        nodes = data if isinstance(data, list) else [data]
        if isinstance(data, dict) and isinstance(data.get("@graph"), list):
            nodes = data["@graph"]
        for node in nodes[:50]:
            if not isinstance(node, dict) or node.get("@type") not in (
                "NewsArticle",
                "Article",
                "BlogPosting",
            ):
                continue
            if str(node.get("isAccessibleForFree", "true")).casefold() in ("false", "0"):
                raise FetchError("非公开文章", "RESTRICTED", collected + 86400000, 200)
            if node.get("headline") and normalize(str(node["headline"])) != normalize(title):
                continue
            for key in ("datePublished", "dateModified", "description"):
                if isinstance(node.get(key), str):
                    meta.setdefault(key, clean_text(node[key], 600))
    raw = (
        meta.get("datePublished")
        or meta.get("article:published_time")
        or page.css('time[itemprop="datePublished"]::attr(datetime), time.published::attr(datetime)').get()
        or ""
    )
    stamp = timestamp(raw, collected)[0]
    modified = timestamp(meta.get("dateModified") or meta.get("article:modified_time"), collected)[0]
    if stamp and stamp > collected:
        stamp = None
    if modified and not (stamp or 0) <= modified <= collected:
        modified = None
    paragraphs = [
        clean_text(str(p.get_all_text()), 600)
        for p in page.css(
            "article p, .field--name-body p, .wp-block-post-content p, .field--name-field-body p"
        )[:8]
    ]
    excerpt = next((p for p in paragraphs if len(p) >= 70), "")
    if source.id == "web-treasury" and not excerpt:
        for node in page.css(".field--name-field-news-body p, main p, [role=main] p")[:30]:
            text = clean_text(str(node.get_all_text()), 600)
            if len(text) >= 70 and re.search(r"\b(?:washington|treasury|ofac|sanctions?)\b",text,re.I):
                excerpt = text
                break
    summary = meta.get("description") or meta.get("og:description") or excerpt
    if not (stamp or summary or modified):
        raise FetchError("未发现可补充的文章字段", "PARTIAL", http_status=200)
    return 1, [
        dict(
            title=title,
            url=target["url"],
            summary=summary[:600],
            published=stamp,
            raw=raw,
            canonical=canonical,
            updated=modified,
            metadata=meta,
            excerpt=excerpt,
        )
    ]


def eligible(store, sources, article_id=None):
    """Higher priority first. A manual id still has to pass the exact URL policy."""
    rows = store.db.execute(
        """SELECT a.* FROM news_articles a WHERE
        (? IS NOT NULL AND a.id=?) OR (? IS NULL AND
          (a.importance IN ('Critical','High') OR a.relevance='DIRECT') AND
          NOT EXISTS (SELECT 1 FROM web_observations w WHERE w.url_key=a.url_key AND w.method='DETAIL'))
        ORDER BY CASE a.importance WHEN 'Critical' THEN 0 WHEN 'High' THEN 1 ELSE 2 END,
        (a.relevance='DIRECT') DESC,a.first_seen_ms DESC""",
        (article_id, article_id, article_id),
    )
    for row in rows:
        for source in sources:
            if source.kind != "web" or not source.enabled:
                continue
            try:
                approved(source, row["url"])
            except ValueError:
                continue
            yield source, row


async def enrich(service, article_id):
    store = service.store
    for source, row in eligible(store, service.sources, article_id):
        started = now_ms()
        if store.health(source.id)["next_allowed_ms"] > started:
            if article_id is None:
                continue
            return dict(status="COOLDOWN", source=source.id)
        try:
            async with asyncio.timeout(service.config.timeout * 2 + 10):
                result = await request(
                    store,
                    service.http,
                    source,
                    row["url"],
                    started,
                    "DETAIL",
                    lambda s, b, t: parse_article(s, b, t, row),
                    row["id"],
                )
            if not result:
                return dict(status="COOLDOWN", source=source.id)
            counts = save(store, source, result[1], "DETAIL", "ENRICHMENT", now_ms(), target=row)
            return dict(status="OK", source=source.id, article_id=row["id"], **counts)
        except FetchError as exc:
            return dict(status=exc.status, reason=str(exc), http_status=exc.http_status, source=source.id)
        except ValueError as exc:
            return dict(status="PARTIAL", reason=str(exc), source=source.id)
        except TimeoutError:
            return dict(status="TIMEOUT", source=source.id)
    return dict(status="NO_ELIGIBLE_ARTICLE", reason="未找到符合来源、优先级与冷却条件的文章")
