"""Twardy limit 20 e-maili dziennie na region (São Paulo i Rio osobno),
po zakończeniu warmupu (5/dzień w 1. tygodniu od 2026-12-17, +5/tydzień)."""
from __future__ import annotations

from app.config import (
    MAX_DAILY_EMAILS_HARD_CAP,
    REGIONS,
    Settings,
    _max_daily_emails,
    settings,
)


def test_hard_cap_is_20():
    assert MAX_DAILY_EMAILS_HARD_CAP == 20
    assert settings.max_daily_emails <= 20


def test_env_above_cap_is_clamped_to_20(monkeypatch):
    # Np. sekret MAX_DAILY_EMAILS=50 w workflow nie podnosi limitu.
    monkeypatch.setenv("EMAIL_WARMUP_START_DATE", "2026-01-01")  # warmup skończony
    monkeypatch.setenv("MAX_DAILY_EMAILS", "50")
    assert _max_daily_emails() == 20
    monkeypatch.setenv("MAX_DAILY_EMAILS", "100")
    assert _max_daily_emails() == 20


def test_env_below_cap_is_kept(monkeypatch):
    monkeypatch.setenv("EMAIL_WARMUP_START_DATE", "2026-01-01")
    monkeypatch.setenv("MAX_DAILY_EMAILS", "10")
    assert _max_daily_emails() == 10


def test_default_is_20(monkeypatch):
    monkeypatch.setenv("EMAIL_WARMUP_START_DATE", "2026-01-01")
    monkeypatch.delenv("MAX_DAILY_EMAILS", raising=False)
    assert _max_daily_emails() == 20


def test_settings_constructor_is_capped(monkeypatch):
    monkeypatch.setenv("EMAIL_WARMUP_START_DATE", "2026-01-01")
    assert Settings(max_daily_emails=50).max_daily_emails == 20
    assert Settings(max_daily_emails=5).max_daily_emails == 5


def test_warmup_cap_ramps_from_5(monkeypatch):
    import datetime

    from app.config import warmup_daily_cap

    monkeypatch.setenv("EMAIL_WARMUP_START_DATE", "2026-12-17")
    assert warmup_daily_cap(datetime.date(2026, 12, 17)) == 5
    assert warmup_daily_cap(datetime.date(2026, 12, 23)) == 5
    assert warmup_daily_cap(datetime.date(2026, 12, 24)) == 10
    assert warmup_daily_cap(datetime.date(2027, 2, 1)) == 20
    monkeypatch.setenv("MAX_DAILY_EMAILS", "50")
    assert _max_daily_emails() == warmup_daily_cap()


def test_regions_have_separate_databases_for_separate_counters():
    # Osobna baza = osobny licznik sent_emails, więc 20/dzień dla
    # São Paulo i osobne 20/dzień dla Rio de Janeiro.
    assert (
        REGIONS["sao_paulo"].database_filename
        != REGIONS["rio_de_janeiro"].database_filename
    )
