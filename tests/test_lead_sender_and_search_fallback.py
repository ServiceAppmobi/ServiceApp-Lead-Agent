"""Regression tests for 14 Dec 2026 runs #48-#51 (0 leads, wrong sender).

- Lead-offer sender is forced to new.lead@serviceapp.mobi, whatever the
  LEAD_EMAIL_FROM secret/env says.
- MAX_DAILY_EMAILS=50 (secret or old workflow default) still caps at 20.
- Blocked free Brave HTML is circuit-broken and web search falls back
  to DuckDuckGo instead of returning zero hits.
"""
from __future__ import annotations

import pytest

from app import config
from app.config import LEAD_EMAIL_FROM, Settings, _lead_email_from, _max_daily_emails, settings
from app.database import Database
from app.modules import crawler, provider_discovery


@pytest.fixture(autouse=True)
def _reset_search_backends():
    provider_discovery._DISABLED_SEARCH_BACKENDS.clear()
    yield
    provider_discovery._DISABLED_SEARCH_BACKENDS.clear()


def test_lead_sender_ignores_env_secret(monkeypatch):
    monkeypatch.setenv("LEAD_EMAIL_FROM", "ServiceApp <office@serviceapp.mobi>")
    assert _lead_email_from() == "Pawel da ServiceApp <new.lead@serviceapp.mobi>"
    monkeypatch.setenv("LEAD_EMAIL_FROM", "Promo <promo@other.example>")
    assert _lead_email_from() == LEAD_EMAIL_FROM


def test_lead_sender_forced_on_settings_construction():
    assert Settings(lead_email_from="ServiceApp <office@serviceapp.mobi>").lead_email_from == LEAD_EMAIL_FROM
    assert settings.lead_email_from == LEAD_EMAIL_FROM


def test_max_daily_emails_secret_50_caps_at_20(monkeypatch):
    monkeypatch.setenv("EMAIL_WARMUP_START_DATE", "2026-01-01")  # warmup skończony
    monkeypatch.setenv("MAX_DAILY_EMAILS", "50")
    assert _max_daily_emails() == 20
    monkeypatch.setenv("MAX_DAILY_EMAILS", "not-a-number")
    assert _max_daily_emails() == 20
    assert Settings(max_daily_emails=50).max_daily_emails == 20


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_blocked_brave_html_falls_back_to_duckduckgo(monkeypatch):
    monkeypatch.setattr(settings, "brave_search_api_key", "")
    calls = {"brave_html": 0, "ddg": 0}

    def fake_brave_html(query, max_results=8):
        calls["brave_html"] += 1
        provider_discovery.disable_search_backend("BraveHTML")
        return []

    def fake_ddg(query, max_results=8):
        calls["ddg"] += 1
        assert "after:" not in query
        return [{
            "url": "https://example.com/post/1",
            "title": "Preciso de eletricista em São Paulo",
            "snippet": "Quem indica um eletricista em São Paulo hoje?",
            "post_date": "",
        }]

    monkeypatch.setattr(crawler, "_brave_html_search", fake_brave_html)
    monkeypatch.setattr(crawler, "_ddg_html_search", fake_ddg)

    stats = crawler.CrawlStats()
    hits, backend, paid_failed = crawler._search_web_with_ddg_fallback(
        '"São Paulo" procuro eletricista after:2026-12-01', stats=stats,
    )
    assert backend == "DuckDuckGo"
    assert paid_failed is True
    assert len(hits) == 1
    assert provider_discovery.search_backend_disabled("BraveHTML")

    hits, backend, paid_failed = crawler._search_web_with_ddg_fallback(
        '"São Paulo" procuro encanador', stats=stats,
    )
    assert calls["brave_html"] == 1
    assert calls["ddg"] == 2
    assert backend == "DuckDuckGo"


def test_brave_html_parser_extracts_facebook_post():
    page = (
        '<div class="snippet" data-pos="1" data-type="web">'
        '<cite class="snippet-url">https://facebook.com/groups/123/posts/456</cite>'
        '<div class="title search-snippet-title" title="Preciso de indicação de eletricista"></div>'
        '<div class="snippet-description">Quem indica em São Paulo?</div></div>'
    )
    hits = provider_discovery._parse_brave_html_results(page)
    assert hits and hits[0]["url"] == "https://facebook.com/groups/123/posts/456"
    assert "eletricista" in hits[0]["title"]


def test_free_web_ingests_ddg_hit_when_brave_html_blocked(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "brave_search_api_key", "")

    def fake_brave_html(query, max_results=8):
        provider_discovery.disable_search_backend("BraveHTML")
        return []

    monkeypatch.setattr(crawler, "_brave_html_search", fake_brave_html)
    monkeypatch.setattr(crawler, "_ddg_html_search", lambda query, max_results=8: [{
        "url": "https://example.com/post/2",
        "title": "Preciso de eletricista em São Paulo",
        "snippet": "Quem indica um eletricista em São Paulo hoje? Preciso urgente.",
        "post_date": "",
    }])
    db = Database(str(tmp_path / "leads.db"))
    stats = crawler.CrawlStats()
    inserted = crawler.crawl_free_web_saopaulo(db, stats=stats)
    assert inserted, f"expected DDG fallback to insert, stats={stats}"
    assert stats.inserted >= 1


class _HtmlResp:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_empty_brave_html_200_does_not_trip_circuit_breaker(monkeypatch, capsys):
    """24 Dec 2026: empty-but-200 answers disabled BraveHTML all run."""
    provider_discovery.reset_search_backends()
    monkeypatch.setattr(
        provider_discovery.httpx, "get",
        lambda *a, **k: _HtmlResp(200, "<html>no results</html>"),
    )
    for _ in range(5):
        assert provider_discovery._brave_html_search(
            "preciso eletricista São Paulo"
        ) == []
    assert not provider_discovery.search_backend_disabled("BraveHTML")
    assert provider_discovery._BRAVE_HTML_CONSECUTIVE_FAILURES == 0
    assert "status=200" in capsys.readouterr().out


def test_brave_html_fatal_status_disables_and_logs(monkeypatch, capsys):
    provider_discovery.reset_search_backends()
    monkeypatch.setattr(
        provider_discovery.httpx, "get",
        lambda *a, **k: _HtmlResp(429, "too many requests"),
    )
    assert provider_discovery._brave_html_search("eletricista São Paulo") == []
    assert provider_discovery.search_backend_disabled("BraveHTML")
    assert "status=429" in capsys.readouterr().out
