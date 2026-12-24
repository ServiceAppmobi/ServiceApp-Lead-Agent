"""Testy działają offline: weryfikacja adresów nie odpytuje prawdziwego
DNS ani SMTP. Domyślnie lookup MX kończy się wynikiem ``unverified``
(fail open — jak zablokowany port 25 / awaria DNS), więc istniejące
testy pipeline'u zachowują się jak przed wprowadzeniem weryfikacji.
Testy weryfikacji nadpisują te stuby własnymi monkeypatchami."""

from __future__ import annotations

import pytest

from app.config import settings
from app.modules import email_verification, provider_discovery


@pytest.fixture(autouse=True)
def _offline_email_verification(monkeypatch):
    monkeypatch.setattr(settings, "email_verification_enabled", True)
    monkeypatch.setattr(settings, "email_smtp_probe_enabled", True)
    email_verification._MX_CACHE.clear()
    monkeypatch.setattr(
        email_verification, "_dns_lookup", lambda domain, record_type: None
    )
    # Polling Resend w testach nigdy nie wychodzi do sieci.
    monkeypatch.setattr(settings, "dry_run", True)
    # Circuit-breaker state must not leak between tests.
    provider_discovery.reset_search_backends()
    yield
    provider_discovery.reset_search_backends()
