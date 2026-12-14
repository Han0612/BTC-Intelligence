import pytest
from btc_intelligence.intelligence.analysis import classify_news

@pytest.mark.parametrize("title,topic,level",[
 ("Financial Stability Oversight Council issues nonbank guidance","FINANCIAL_RISK","Medium"),
 ("Operation Economic Outcast targets a major oil network","ENERGY","High"),
 ("Operation Economic Outcast targets UAE branches of a foreign bank","GEOPOLITICS","Medium"),
 ("Remarks from Secretary of the Treasury Scott Bessent on Operation Economic Outcast","GEOPOLITICS","Medium"),
 ("100 days of Operation Economic Outcast and the Iranian regime","GEOPOLITICS","Medium")])
def test_official_scope(title,topic,level):
    a=classify_news(title,official=True)
    assert (a.category,a.importance,a.relevance)==(topic,level,"INDIRECT")
    assert classify_news(title,official=False).relevance=="IRRELEVANT"

def test_no_keyword_only_promotion():
    for title in ("Generic financial stability forum","Remarks on Operation Economic Outcast",
                  "Oil network newsletter","Call with the minister of finance"):
        assert classify_news(title,official=True).relevance=="IRRELEVANT"
    assert classify_news("Bitcoin ETF outflows",official=True).relevance=="DIRECT"

def test_treasury_detail_identity():
    from btc_intelligence.intelligence.web import parse_article
    from btc_intelligence.intelligence.config import load_sources
    from btc_intelligence.intelligence.safety import article_url_key
    from btc_intelligence.models import now_ms
    src=next(x for x in load_sources() if x.id=="web-treasury")
    u=src.url.rstrip('/')+"/sb0706"
    body=b'<h1>Press Releases</h1><main><h2>Test oil announcement</h2><p>WASHINGTON - This public report describes the actions in detail and is long enough for a public excerpt.</p></main>'
    r=parse_article(src,body,now_ms(),dict(url=u,title="Test oil announcement",url_key=article_url_key(u)))[1][0]
    assert r["published"] is None and "public report" in r["summary"]
