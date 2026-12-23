"""Regression tests for runs 90/91 hang + zero sends (17 Dec 2026)."""
import sys, types, time
# crawler imports seed data not needed here
for name in ("data", "data.sp_seed_data"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["data.sp_seed_data"].SAO_PAULO_DEMO_POSTS = []
sys.modules["data.sp_seed_data"].SAO_PAULO_SEED_PROVIDERS = []

from app.config import settings
from app.modules import provider_discovery as pd
from app.modules.crawler import CrawlStats, crawl_google_news_rss_saopaulo, crawl_bing_news_rss_saopaulo
import app.modules.crawler as crawler


class FakeResp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text
    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


class FakeDB:
    def fetch_one(self, *a, **k): return None
    def execute(self, *a, **k): pass


def test_gemini_discovery_off_by_default():
    assert settings.enable_gemini_discovery is False
    assert settings.run_time_budget_seconds <= 1800


def test_ddg_circuit_breaks_to_bing(monkeypatch):
    pd._DDG_CONSECUTIVE_FAILURES = 0
    pd._BING_CONSECUTIVE_FAILURES = 0
    calls = {"ddg": 0, "bing": 0}
    def fake_post(*a, **k):
        calls["ddg"] += 1
        raise Exception("blocked")
    def fake_get(*a, **k):
        calls["bing"] += 1
        return FakeResp(200, '<li class="b_algo"><h2><a href="https://example.com/x">Encanador São Paulo</a></h2><p>encanador contato</p></li>')
    monkeypatch.setattr(pd.httpx, "post", fake_post)
    monkeypatch.setattr(pd.httpx, "get", fake_get)
    for _ in range(5):
        hits = pd._ddg_html_search("encanador sao paulo")
        assert hits and hits[0]["url"] == "https://example.com/x"
    assert calls["ddg"] == 3  # circuit opened, no more DDG hammering
    assert calls["bing"] >= 3


def test_google_news_breaks_on_429(monkeypatch):
    calls = {"n": 0}
    def fake_get(*a, **k):
        calls["n"] += 1
        return FakeResp(429, "")
    monkeypatch.setattr(crawler.httpx, "get", fake_get)
    stats = CrawlStats()
    assert crawl_google_news_rss_saopaulo(FakeDB(), stats=stats) == []
    assert calls["n"] == 1


def test_bing_news_rss_ingests(monkeypatch):
    rss = """<rss><channel><item><title>Preciso de encanador em São Paulo, quem indica?</title>
    <link>https://example.com/post1</link><description>preciso de encanador urgente São Paulo</description>
    </item></channel></rss>"""
    monkeypatch.setattr(crawler.httpx, "get", lambda *a, **k: FakeResp(200, rss))
    monkeypatch.setattr(crawler, "_ingest_candidate", lambda db, post, stats: "raw_1")
    stats = CrawlStats()
    out = crawl_bing_news_rss_saopaulo(FakeDB(), stats=stats)
    assert out  # at least one query ingested
