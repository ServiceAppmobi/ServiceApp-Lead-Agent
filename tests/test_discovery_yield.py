"""Discovery-yield regressions (diagnosed 23 Dec 2026).

Evidence behind these: São Paulo 1 offer/24h, Rio 3/24h at warmup cap 5.
Google News RSS site:facebook.com queries return ~100 items in relevance
order (stale first) but only the first 20 were evaluated; Bing HTML
returned unrelated hits that reset circuit breakers; AWS lead sync
retried 30 leads against an unreachable host every run.
"""
import sys
import types

for name in ("data", "data.sp_seed_data"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["data.sp_seed_data"].SAO_PAULO_DEMO_POSTS = []
sys.modules["data.sp_seed_data"].SAO_PAULO_SEED_PROVIDERS = []

import app.modules.crawler as crawler
from app.modules import provider_discovery as pd
from app.modules.aws_sync import sync_leads_to_aws
from app.modules.crawler import CrawlStats, crawl_google_news_rss_saopaulo


class FakeResp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


class FakeDB:
    def fetch_one(self, *a, **k):
        return None

    def execute(self, *a, **k):
        pass


def test_bing_garbage_hits_are_filtered_and_count_as_failure(monkeypatch):
    pd._BING_CONSECUTIVE_FAILURES = 0
    garbage = (
        '<li class="b_algo"><h2><a href="https://example.com/pizza">'
        "Pizza Hut Brasil: Ofertas</a></h2><p>delivery pizza</p></li>"
    )
    monkeypatch.setattr(pd.httpx, "get", lambda *a, **k: FakeResp(200, garbage))
    hits = pd._bing_html_search('"quem indica" eletricista "São Paulo"')
    assert hits == []
    assert pd._BING_CONSECUTIVE_FAILURES == 1


def test_relevant_hits_survive_filter():
    hits = [
        {"url": "https://example.com/a", "title": "Eletricista em São Paulo", "snippet": ""},
        {"url": "https://example.com/b", "title": "Pizza delivery", "snippet": "ofertas"},
    ]
    kept = pd._filter_relevant_hits('"preciso de" eletricista "São Paulo"', hits)
    assert [h["url"] for h in kept] == ["https://example.com/a"]


def test_google_news_evaluates_beyond_first_20_fresh_first(monkeypatch):
    stale = "".join(
        f"<item><title>Eletricista atende São Paulo {i}</title>"
        f"<link>https://example.com/stale{i}</link>"
        "<pubDate>Mon, 29 May 2017 15:46:07 GMT</pubDate></item>"
        for i in range(25)
    )
    fresh = (
        "<item><title>Procuro eletricista em São Paulo, quem indica?</title>"
        "<link>https://example.com/fresh</link>"
        "<pubDate>Wed, 23 Dec 2026 10:00:00 GMT</pubDate></item>"
    )
    rss = f"<rss><channel>{stale}{fresh}</channel></rss>"
    monkeypatch.setattr(crawler.httpx, "get", lambda *a, **k: FakeResp(200, rss))
    ingested = []
    monkeypatch.setattr(
        crawler,
        "_ingest_candidate",
        lambda db, post, stats: ingested.append(post.author_url) or "raw_1",
    )
    stats = CrawlStats()
    crawl_google_news_rss_saopaulo(FakeDB(), stats=stats)
    # The fresh request sits at position 26 in relevance order; it must
    # still be evaluated (and first, after fresh-first sorting).
    assert ingested and ingested[0] == "https://example.com/fresh"
    assert stats.fetched >= 26


def test_provider_ad_copy_is_rejected():
    reason = crawler._service_request_rejection(
        "Precisou de eletricista 24 horas em São Paulo? Realizamos "
        "instalações, chama no whatsapp e peça seu orçamento gratuito"
    )
    assert reason == "provider_ad_or_chatter"


def test_aws_sync_circuit_breaks_on_unreachable_host():
    calls = {"n": 0}

    def dead_post(*a, **k):
        calls["n"] += 1
        raise ConnectionError("empty reply")

    report = sync_leads_to_aws(
        [{"lead_id": f"l{i}"} for i in range(30)],
        "https://leads.serviceapp.mobi",
        "token",
        post_fn=dead_post,
    )
    assert calls["n"] == 1
    assert report["attempted"] == 1
    assert report["failed"] == 1
    assert report["host_unreachable"] == "ConnectionError"


def test_aws_sync_fail_closed_without_token():
    report = sync_leads_to_aws([{"lead_id": "l1"}], "https://x.example", "")
    assert report["attempted"] == 0
    assert "CRON_SYNC_TOKEN" in report["configuration_error"]
