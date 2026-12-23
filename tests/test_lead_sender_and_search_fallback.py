"""Regression tests for 14 Dec 2026 runs #48-#51 (0 leads, wrong sender).

- Lead-offer sender is forced to new.lead@serviceapp.mobi, whatever the
  LEAD_EMAIL_FROM secret/env says.
- MAX_DAILY_EMAILS=50 (secret or old workflow default) still caps at 20.
- A dead Serper key (HTTP 400, no credits) is circuit-broken and web
  search falls back to free DuckDuckGo instead of returning zero hits.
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


def test_dead_serper_falls_back_to_duckduckgo(monkeypatch):
    monkeypatch.setattr(settings, "brave_search_api_key", "")
    monkeypatch.setattr(settings, "serper_api_key", "dead-key-no-credits")
    calls = {"serper": 0, "ddg": 0}

    def fake_post(url, **kwargs):
        calls["serper"] += 1
        return _Resp(400, {"message": "Not enough credits"})

    def fake_ddg(query, max_results=8):
        calls["ddg"] += 1
        assert "after:" not in query
        return [{
            "url": "https://example.com/post/1",
            "title": "Preciso de eletricista em São Paulo",
            "snippet": "Quem indica um eletricista em São Paulo hoje?",
            "post_date": "",
        }]

    monkeypatch.setattr(crawler.httpx, "post", fake_post)
    monkeypatch.setattr(crawler, "_ddg_html_search", fake_ddg)

    stats = crawler.CrawlStats()
    hits, backend, paid_failed = crawler._search_web_with_ddg_fallback(
        '"São Paulo" procuro eletricista after:2026-12-01', stats=stats,
    )
    assert backend == "DuckDuckGo"
    assert paid_failed is True
    assert len(hits) == 1
    assert provider_discovery.search_backend_disabled("Serper")

    # Second query must not hit Serper again (circuit breaker).
    hits, backend, paid_failed = crawler._search_web_with_ddg_fallback(
        '"São Paulo" procuro encanador', stats=stats,
    )
    assert calls["serper"] == 1
    assert calls["ddg"] == 2
    assert backend == "DuckDuckGo"


def test_free_web_ingests_ddg_hit_when_serper_dead(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "brave_search_api_key", "")
    monkeypatch.setattr(settings, "serper_api_key", "dead-key-no-credits")
    monkeypatch.setattr(
        crawler.httpx, "post",
        lambda url, **kwargs: _Resp(400, {"message": "Not enough credits"}),
    )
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
