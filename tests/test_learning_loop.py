"""Learning loop: persystencja wyników, adaptacja wag, guardraile reputacji."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.database import Database, utc_now_iso
from app.modules import learning
from app.modules.sender import assert_list_unsubscribe


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("LEARNING_JOURNAL_PATH", str(tmp_path / "learning_journal.md"))
    return Database(db_path=str(tmp_path / "leads.db"))


def _seed_send(db, email, days_ago=0, mode="resend"):
    now = datetime.now(timezone.utc) - timedelta(days=days_ago)
    db.execute(
        "INSERT OR IGNORE INTO raw_posts (id, source, text, found_at) VALUES (?,?,?,?)",
        ("raw1", "test", "preciso de encanador", now.isoformat()),
    )
    db.execute(
        "INSERT OR IGNORE INTO leads (lead_id, raw_post_id, service_category, "
        "service_detail, city, created_at) VALUES (?,?,?,?,?,?)",
        ("lead1", "raw1", "encanador", "x", "São Paulo", now.isoformat()),
    )
    pid = f"prov_{email}"
    db.execute(
        "INSERT OR IGNORE INTO providers (provider_id, name, email, service_category, "
        "city, lat, lng, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (pid, "P", email, "encanador", "São Paulo", 0.0, 0.0, now.isoformat()),
    )
    db.execute(
        "INSERT INTO sent_emails (email_id, lead_id, provider_id, subject_version, "
        "subject, html_body, delivery_mode, sent_at) VALUES (?,?,?,?,?,?,?,?)",
        (f"eml_{email}_{days_ago}_{mode}", "lead1", pid, "A", "s", "<p>x</p>",
         mode, now.isoformat()),
    )


def _seed_event(db, email, event_type, days_ago=0):
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    db.execute(
        "INSERT INTO email_delivery_events (email, event_type, provider_message_id, "
        "created_at) VALUES (?,?,?,?)",
        (email, event_type, f"msg_{email}_{event_type}", when),
    )


def test_record_run_persists_yield_weights_and_journal(db, tmp_path):
    summary = {
        "crawl_sources": {"Google News RSS": 3, "Reddit": 0},
        "crawled_raw_posts": 3, "cleaned_leads": 2, "approved_leads": 1,
        "emails_skipped_verification": 0,
        "crawl_diagnostics": {
            "Google News RSS": {"fetched": 200, "candidates": 10, "inserted": 3,
                                "approved_leads": 1, "offers_sent": 2,
                                "by_query": {"site:facebook.com x": {"raw": 100, "kept": 3}}},
            "Reddit": {"fetched": 120, "candidates": 0, "inserted": 0,
                       "approved_leads": 0, "offers_sent": 0, "by_query": {}},
        },
    }
    result = learning.record_run(db, summary, region="sao_paulo", dry_run=True)

    assert db.fetch_one("SELECT COUNT(*) c FROM learning_runs")["c"] == 1
    yields = db.fetch_all("SELECT * FROM learning_source_yield ORDER BY source, query_key")
    assert {(y["source"], y["query_key"]) for y in yields} == {
        ("Google News RSS", ""), ("Google News RSS", "site:facebook.com x"),
        ("Reddit", ""),
    }
    weights = learning.source_weights(db)
    assert weights["Reddit"] == 0.3          # zero yield, raw>=50 -> downweight
    assert weights["Google News RSS"] > 1.0  # konwertuje -> upweight
    assert all(learning.WEIGHT_MIN <= w <= learning.WEIGHT_MAX for w in weights.values())
    journal = learning.journal_entries(db)
    assert any(e["kind"] == "weight_change" and "Reddit" in e["reason"] for e in journal)
    assert result["baseline"]["outcomes_7d"]["replies"] == "unavailable"
    journal_file = (tmp_path / "learning_journal.md").read_text(encoding="utf-8")
    assert "weight_change" in journal_file and "Reddit" in journal_file

    # Drugi identyczny przebieg: brak duplikatów wpisów o zmianie wagi.
    before = len([e for e in learning.journal_entries(db) if e["kind"] == "weight_change"])
    learning.record_run(db, summary, region="sao_paulo", dry_run=True)
    after = len([e for e in learning.journal_entries(db) if e["kind"] == "weight_change"])
    assert after == before


def test_order_sources_keeps_exploration(db):
    sources = ["A", "B", "C"]
    weights = {"A": 2.0, "B": 1.0, "C": 0.3}
    ordered, exploration = learning.order_sources(sources, weights, run_index=0)
    assert ordered == ["A", "B", "C"] and not exploration
    ordered, exploration = learning.order_sources(sources, weights, run_index=3)
    assert ordered == ["C", "B", "A"] and exploration  # downweighted first
    assert set(ordered) == set(sources)  # nic nie jest usuwane


def test_query_key_normalizes_cities_and_dates():
    q1 = 'site:facebook.com "procuro" ("São Paulo" OR "Campinas" OR "Santos" OR "Osasco") after:2026-12-10'
    q2 = 'site:facebook.com "procuro" ("Guarulhos" OR "Mauá" OR "Diadema" OR "Cotia") after:2026-12-17'
    assert learning.query_key(q1) == learning.query_key(q2)


def test_complaint_in_7d_pauses_sending(db):
    _seed_send(db, "a@example.com")
    _seed_event(db, "a@example.com", "complained")
    state = learning.reputation_state(db)
    assert state["paused"] and state["strict_verification"]
    limit, _ = learning.effective_daily_limit(db, 10)
    assert limit == 0

    from app.modules.verifier import verify_provider_can_receive
    ok, reason = verify_provider_can_receive(
        db, {"provider_id": "p1", "email": "new@example.com"})
    assert not ok and reason.startswith("learning_reputation_pause")


def test_bounce_over_20pct_with_20_sends_pauses(db):
    for i in range(20):
        _seed_send(db, f"u{i}@example.com")
    for i in range(5):  # 25% bounce
        _seed_event(db, f"u{i}@example.com", "bounced")
    assert learning.reputation_state(db)["paused"]


def test_bounce_over_10pct_slows_and_tightens_verification(db):
    for i in range(10):
        _seed_send(db, f"u{i}@example.com")
    for i in range(2):  # 20% bounce, ale <20 wysyłek -> slow, nie pauza
        _seed_event(db, f"u{i}@example.com", "bounced")
    state = learning.reputation_state(db)
    assert not state["paused"] and state["slowed"] and state["strict_verification"]
    limit, _ = learning.effective_daily_limit(db, 10)
    assert limit == 5
    # Ścisła weryfikacja: 'unverified' (offline DNS w conftest) odrzucany.
    from app.modules.email_verification import pre_send_check
    allowed, result = pre_send_check(db, "someone@gmail.com")
    assert not allowed and result.reason == "strict_verification_bounce_elevated"


def test_old_complaint_outside_window_does_not_pause(db):
    _seed_send(db, "a@example.com", days_ago=10)
    _seed_event(db, "a@example.com", "complained", days_ago=10)
    assert not learning.reputation_state(db)["paused"]


def test_baseline_comparison_windows(db):
    for i in range(3):
        _seed_send(db, f"now{i}@example.com")
    for i in range(2):
        _seed_send(db, f"old{i}@example.com", days_ago=10)
    _seed_event(db, "now0@example.com", "opened")
    base = learning.baseline_comparison(db)
    assert base["outcomes_7d"]["sends"] == 3
    assert base["outcomes_prev_7d"]["sends"] == 2
    assert base["outcomes_28d"]["sends"] == 5
    assert base["outcomes_7d"]["opens_resend_events"] == 1
    assert base["outcomes_7d"]["replies"] == "unavailable"


def test_list_unsubscribe_guardrail():
    assert_list_unsubscribe({"List-Unsubscribe": "<mailto:office@serviceapp.mobi>"})
    with pytest.raises(RuntimeError):
        assert_list_unsubscribe({})
    with pytest.raises(RuntimeError):
        assert_list_unsubscribe({"List-Unsubscribe": ""})


def test_weekly_report_renders(db):
    learning.record_run(db, {"crawl_diagnostics": {}}, dry_run=True)
    report = learning.weekly_learning_report(db)
    assert "Learning loop" in report and "unavailable" in report
    assert "paused=False" in report


def test_caps_unchanged(db):
    # Learning nigdy nie podnosi limitu ponad warmup/hard cap.
    limit, _ = learning.effective_daily_limit(db, 10)
    assert limit == 10
    assert settings.max_daily_emails <= 20
    assert settings.max_providers_per_lead == 3
    assert settings.lead_price_brl == 30
