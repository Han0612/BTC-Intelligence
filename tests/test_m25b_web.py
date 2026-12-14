"""No remote traffic. HTML engine tests require the real optional installation."""

import asyncio
from contextlib import closing
from dataclasses import replace
import json

import httpx
import pytest

from btc_intelligence.intelligence import web
from btc_intelligence.intelligence.config import IntelConfig, load_sources
from btc_intelligence.intelligence.gdelt import parse_artlist
from btc_intelligence.intelligence.gdelt_stats import coverage_report
from btc_intelligence.intelligence.queries import event_rows, latest_news, source_health
from btc_intelligence.intelligence.report import brief
from btc_intelligence.intelligence.safety import article_url_key
from btc_intelligence.intelligence.service import IntelService
from btc_intelligence.intelligence.storage import IntelStore
from btc_intelligence.intelligence.transport import FetchError
from btc_intelligence.intelligence.web_stats import web_report
from btc_intelligence.models import now_ms

SOURCES = {s.id: s for s in load_sources()}
T = SOURCES["web-treasury"]
W = SOURCES["web-whitehouse"]
URL = T.url + "/sb1234"
TITLE = "Treasury announces new sanctions on oil exports"
HTML = f'<html><body><h3><a href="{URL}">{TITLE}</a></h3></body></html>'.encode()
DETAIL = f"""<html><head><link rel="canonical" href="{URL}/">
<meta name="description" content="A brief public summary">
<script type="application/ld+json">{{"@type":"NewsArticle","datePublished":"2026-10-10T06:30:00Z",
"dateModified":"2026-10-10T07:30:00Z"}}</script></head>
<body><h1>{TITLE}</h1><script>doNotRun()</script></body></html>""".encode()


@pytest.fixture
def store(tmp_path):
    with closing(IntelStore(tmp_path / "test.sqlite3")) as db:
        db.register(list(SOURCES.values()))
        yield db


def item(url=URL, time=None):
    return dict(url=url, title=TITLE, published=time, summary="", raw="", metadata={})


@pytest.mark.parametrize(
    "url",
    [
        "https://home.treasury.gov.bad.site/news/press-releases/sb1234",
        "https://user@home.treasury.gov/news/press-releases/sb1234",
        "http://home.treasury.gov/news/press-releases/sb1234",
        "//127.0.0.1/news/press-releases/sb1234",
        T.url,
        URL + "?page=2",
        URL + "/../admin",
        URL + "/%2e%2e",
        "https://home.treasury.gov:444/news/press-releases/sb1234",
    ],
)
def test_reject_unknown_paths(url):
    with pytest.raises(ValueError):
        web.approved(T, url)


def test_opt_in_and_disabled(store):
    service = IntelService(store, list(SOURCES.values()), IntelConfig(), None)
    assert T not in service.select("news") and W not in service.select()
    with pytest.raises(ValueError):
        web.approved(replace(T, enabled=False), URL)
    assert web.approved(T, "/news/press-releases/sb1234") == URL
    assert article_url_key(URL) == article_url_key(URL + "/?utm_source=example")
    assert web.approved(W, W.url + "2026/12/adjusting-import-duties/").startswith(W.url)


@pytest.mark.parametrize(
    "code,status", [(403, "RESTRICTED"), (429, "HTTP_ERROR"), (301, "HTTP_ERROR"), (401, "RESTRICTED")]
)
def test_cooldown_and_no_redirect(store, code, status):
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(
            code, headers={"retry-after": "900", "location": "https://not-approved.example/"}
        )

    async def execute():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply), follow_redirects=False) as client:
            service = IntelService(store, [T], IntelConfig(), client)
            start = now_ms()
            assert (await service.collect_source(T))["status"] == status
            assert (await service.collect_source(T))["status"] == "COOLDOWN"
            assert store.health(T.id)["next_allowed_ms"] >= start + {
                403: 86400000,
                401: 86400000,
                429: 900000,
            }.get(code, 300000)

    asyncio.run(execute())
    assert len(calls) == 1 and store.db.execute("SELECT http_status FROM web_requests").fetchone()[0] == code


def test_gateways_and_failure_isolation(store, monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr(web.asyncio, "sleep", no_wait)
    monkeypatch.setattr(web, "parse_list", lambda s, b, t: (3, [item()]))

    def reply(request):
        if "whitehouse" in request.url.host:
            return httpx.Response(502)
        return httpx.Response(200, headers={"content-type": "text/html"}, content=HTML)

    async def execute():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            service = IntelService(store, [T, W], IntelConfig(), client)
            results = await service.once("news", [T.id, W.id])
            assert [r["status"] for r in results] == ["OK", "HTTP_ERROR"]
            assert results[0]["inserted"] == 1

    asyncio.run(execute())
    # Include retries recorded in the current millisecond (exclusive end).
    report = web_report(store, 0, now_ms() + 1)
    assert report["sources"][W.id]["attempts"] == 2
    assert report["sources"][T.id]["raw_anchors"] == 3
    assert report["backfill"]["new_rows"] == 1


def test_web_dedup_status_published_and_steady_delay(store):
    t = now_ms() - 20000
    for i in range(2):
        result = web.save(store, T, [item()], "LIST", "INITIAL_BACKFILL", t + i)
        assert result["inserted"] == result["first"] == 1 - i
    web.save(
        store,
        T,
        [item(URL + "1", t + 4000), item(URL + "2", t - 300), item(URL + "3")],
        "LIST",
        "CONTINUOUS",
        t + 6000,
        t + 1000,
    )
    result = web_report(store, t, now_ms())
    assert result["steady_delay"]["seconds"]["median"] == 2
    assert result["modes"] == dict(INITIAL_BACKFILL=1, MONITOR_NEW=1, LATE_SOURCE_ARRIVAL=1, TIME_UNKNOWN=1)
    assert result["new_rows"] == 4
    assert coverage_report(store)["m2"]["urls"] == 0
    assert len(event_rows(store)) == 1
    assert event_rows(store)[0]["independent_report_groups"] == 1
    assert latest_news(store)[0]["verification"] == "OFFICIAL_STATEMENT"
    assert (
        store.db.execute("SELECT count(*) FROM news_articles WHERE published_at_ms IS NULL").fetchone()[0]
        == 2
    )
    assert store.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_gdelt_article_reused_for_list_and_detail(store, monkeypatch):
    t = now_ms() - 10000
    hits, _, _ = parse_artlist(json.dumps({"articles": [dict(url=URL, title=TITLE)]}).encode(), t)
    store.save_gdelt(SOURCES["gdelt"], hits, "global", "test", "BACKFILL", None, t)
    old = store.db.execute("SELECT * FROM news_articles").fetchone()
    assert web.save(store, T, [item(URL + "/")], "LIST", "INITIAL_BACKFILL", t + 1000)["inserted"] == 0
    monkeypatch.setattr(
        web, "parse_article", lambda s, b, ts, row: (1, [dict(item(time=t - 100), summary="Test summary")])
    )

    async def execute():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, headers={"content-type": "text/html"}, content=DETAIL)
            )
        ) as client:
            service = IntelService(store, [T], IntelConfig(), client)
            assert (await web.enrich(service, None))["added_time"] == 1
            assert (await web.enrich(service, old["id"]))["status"] == "COOLDOWN"

    asyncio.run(execute())
    assert len(latest_news(store)) == 1
    row = latest_news(store)[0]
    assert row["verification"] == "UNVERIFIED" and row["first_seen_ms"] == t
    assert row["verified_published_at_ms"] == t - 100 and row["published_at_ms"] is None
    assert row["summary"] == "Test summary" and len(row["web_observations"]) == 2
    assert "Test summary" in brief(store)
    assert web_report(store, t, now_ms() + 1)["added_summaries"] == 1
    assert not list(web.eligible(store, [T]))


def test_bad_content_type_and_size(store):
    async def execute():
        def reply(req):
            if "whitehouse" in req.url.host:
                return httpx.Response(200, content=b"x" * 3000001)
            return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=HTML)

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            service = IntelService(store, [T, W], IntelConfig(), client)
            results = await service.once("news", [T.id, W.id])
            assert results[0]["status"] == "STRUCTURE_CHANGED"
            assert "3 MB" in results[1]["error"]

    asyncio.run(execute())
    assert not latest_news(store)
    health = next(x for x in source_health(store) if x["source_id"] == T.id)
    assert health["health_status"] == "STRUCTURE_CHANGED"


def test_other_wire_titles_still_count_as_one():
    from btc_intelligence.intelligence.events import evidence_counts

    rows = [
        dict(
            id=i,
            title="Test headline " + str(i),
            source_id=str(i),
            origin="wire:Reuters",
            content_hash=str(i),
            published_at_ms=None,
            first_seen_ms=i,
            url_key=str(i),
        )
        for i in range(2)
    ]
    assert evidence_counts(rows)["independent_report_groups"] == 1


def test_three_way_baseline_and_no_duplicate_event_overclaim(tmp_path, store):
    t = now_ms() - 1000
    path = tmp_path / "empty.sqlite3"
    with closing(IntelStore(path)) as reference:
        reference.register(list(SOURCES.values()))
        hits, _, _ = parse_artlist(json.dumps({"articles": [dict(url=URL, title=TITLE)]}).encode(), t)
        reference.save_gdelt(SOURCES["gdelt"], hits, "global", "test", "BACKFILL", None, t)
    before = path.read_bytes()
    web.save(store, T, [item(), item(URL + "2")], "LIST", "INITIAL_BACKFILL", t + 100)
    result = web_report(store, t, now_ms(), path, path)
    assert result["baselines"]["gdelt"]["first_discovery_modes"] == {"BACKFILL": 1}
    assert result["all"]["additional_urls"] == 1
    assert result["all"]["additional_major_groups"] == 0
    assert not result["comparable"] and before == path.read_bytes()


def test_topic_gate():
    assert web.relevant(TITLE) and web.relevant("Financial Stability Oversight Council report")
    assert not web.relevant("Nominations Sent to the Senate")
    assert not web.relevant("National remembrance day proclamation")


def test_real_scrapling_list_and_detail():
    pytest.importorskip("scrapling")
    t = now_ms()
    raw, items = web.parse_list(T, HTML, t)
    assert raw == 1 and items[0]["published"] is None
    target = dict(url=URL, title=TITLE, url_key=article_url_key(URL))
    row = web.parse_article(T, DETAIL, t, target)[1][0]
    assert row["published"] and row["updated"] - row["published"] == 3600000
    assert row["summary"] == "A brief public summary" and "doNotRun" not in str(row)
    assert web.parse_list(T, HTML.replace(TITLE.encode(), b"Nominations Sent to the Senate"), t) == (1, [])


def test_real_scrapling_structural_change_and_paywall():
    pytest.importorskip("scrapling")
    for body in (
        b"<h1>No links</h1>",
        b'<form id="challenge-form"></form>',
        b'<div class="paywall">Locked</div>',
    ):
        with pytest.raises(FetchError):
            web.parse_list(T, body, now_ms())
    with pytest.raises(FetchError):
        web.parse_article(
            T,
            DETAIL.replace(URL.encode(), b"https://bad.example/"),
            now_ms(),
            dict(url=URL, title=TITLE, url_key=article_url_key(URL)),
        )


def test_isolated_runner_start_lock_stop_report(tmp_path):
    # Use only disposable databases. Pre-set a cooldown so no network runs.
    import os
    from pathlib import Path
    import shutil
    import subprocess
    import sys
    import time

    root = Path(__file__).resolve().parents[1]
    folder = tmp_path / "b"
    scripts = folder / "dev" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "web_run.py"
    shutil.copyfile(root / "scripts" / "web_run.py", script)
    (tmp_path / "m25a-20261214").mkdir()
    path = folder / "acceptance.sqlite3"
    for db in [tmp_path / "btc.sqlite3", tmp_path / "m25a-20261214" / "acceptance.sqlite3", path]:
        with closing(IntelStore(db)) as dbstore:
            dbstore.register([T, W])
            with dbstore.db:
                dbstore.db.execute("UPDATE source_health SET next_allowed_ms=?", (now_ms() + 600000,))
    env = dict(os.environ, BTC_DB_PATH=str(path), PYTHONPATH=str(root / "src"))

    def invoke(*args):
        return subprocess.run(
            [sys.executable, str(script), *args],
            env=env,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
        )

    process = subprocess.Popen([sys.executable, str(script), "run", "15"], env=env, cwd=root)
    try:
        for _ in range(100):
            if (folder / "web-window.json").exists():
                break
            time.sleep(0.05)
        assert json.loads(invoke("status").stdout)["running"]
        assert invoke("run", "1").returncode != 0
        assert invoke("stop").returncode == 0
        assert process.wait(timeout=10) == 0
        assert not json.loads(invoke("status").stdout)["running"]
        report = json.loads(invoke("report").stdout)
        assert report["sources"][T.id]["attempts"] == 0
        assert report["sources"][W.id]["success_rate"] is None
    finally:
        if process.poll() is None:
            (folder / "web.stop").touch()
            process.wait(timeout=20)


def test_missing_engine_is_explicit(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "scrapling", None)
    with pytest.raises(FetchError) as exc:
        web.document(HTML)
    assert exc.value.status == "DEPENDENCY_ERROR"


def test_rss_link_and_article_id_preserved(store):
    t = now_ms() - 5000
    hits, _, _ = parse_artlist(json.dumps({"articles": [dict(url=URL, title=TITLE)]}).encode(), t)
    rss = dict(hits[0][0], origin="fed", summary="Original release")
    store.save_articles(SOURCES["fed"], [rss])
    existing = store.db.execute("SELECT * FROM news_articles").fetchone()
    counts = web.save(
        store,
        T,
        [dict(item(time=t - 100), summary="Second summary")],
        "DETAIL",
        "ENRICHMENT",
        t + 100,
        target=existing,
    )
    assert counts["added_time"] == 1 and counts["added_summary"] == 0
    assert counts["inserted"] == 0 and len(latest_news(store)) == 1
    assert latest_news(store)[0]["summary"] == "Original release"
    assert latest_news(store)[0]["web_observations"][0]["article_id"] == existing["id"]


def test_real_whitehouse_time_and_script_safety():
    pytest.importorskip("scrapling")
    html = b"""<ul>
    <li><h2><a href="/presidential-actions/2026/12/adjusting-import-duties/">Adjusting import duties</a></h2>
    <time datetime="2026-10-05T12:22:00-04:00"></time></li>
    <li><h2><a href="/presidential-actions/2026/12/adjusting-import-duties/">Adjusting import duties</a></h2></li>
    <li><h2><a href="https://bad.example/">Bitcoin offsite link</a></h2></li>
    <li><h2><a href="/presidential-actions/2026/12/ads/">Sponsored content on oil</a></h2></li>
    <li><h2><a href="/presidential-actions/">Presidential Actions</a></h2></li></ul>"""
    raw, items = web.parse_list(W, html, now_ms())
    assert raw == 5 and len(items) == 1 and items[0]["published"] is not None
