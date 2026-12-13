"""Weryfikacja adresów przed wysyłką: składnia, MX, SMTP probe,
suppression list, soft bounce, Resend webhook/polling i raport."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import tempfile
import time

from app.config import settings
from app.database import Database, utc_now_iso
from app.modules import email_verification as ev


def _db() -> Database:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return Database(db_path=path)


def _mx_ok(monkeypatch, hosts=("mx.example-provider.com.br",)):
    def fake_lookup(domain, record_type):
        if record_type == "MX":
            return [
                {"type": 15, "data": f"{10 + i} {host}."}
                for i, host in enumerate(hosts)
            ]
        return []

    monkeypatch.setattr(ev, "_dns_lookup", fake_lookup)


def _probe(monkeypatch, status, reason, code=250, catch_all=False):
    monkeypatch.setattr(
        ev, "smtp_probe",
        lambda email, mx_hosts: (status, reason, code, f"probe {reason}", catch_all),
    )


# ---------------------------------------------------------------------------
# Składnia / adresy osobiste i rolowe
# ---------------------------------------------------------------------------

def test_syntax_validation_and_personal_addresses_accepted(monkeypatch) -> None:
    db = _db()
    _mx_ok(monkeypatch)
    _probe(monkeypatch, "accepted", "ok")

    # Adresy osobiste drobnych przedsiębiorców NIE są odrzucane.
    for email in (
        "joao.eletricista@gmail.com",
        "maria.diarista@hotmail.com",
        "andre.lima@uol.com.br",
        "carlos.encanador@outlook.com",
    ):
        result = ev.verify_email_address(db, email)
        assert result.allowed, email
        assert result.status == "valid"

    for bad in ("not-an-email", "a@@b.com", "a@b", ".a@gmail.com",
                "a..b@gmail.com", "a@gmail", "a b@gmail.com", ""):
        result = ev.verify_email_address(db, bad)
        assert not result.allowed, bad
        assert result.reason == "syntax_invalid"


def test_role_address_flagged_lower_confidence_not_rejected(monkeypatch) -> None:
    db = _db()
    _mx_ok(monkeypatch)
    _probe(monkeypatch, "accepted", "ok")
    result = ev.verify_email_address(db, "contato@hidraulicapaulista.com.br")
    assert result.allowed
    assert result.is_role is True
    assert result.confidence == "medium"  # high obniżone przez rolę


# ---------------------------------------------------------------------------
# MX
# ---------------------------------------------------------------------------

def test_no_mx_and_null_mx_rejected_dns_failure_fails_open(monkeypatch) -> None:
    db = _db()
    monkeypatch.setattr(ev, "_dns_lookup", lambda domain, rt: [])
    result = ev.verify_email_address(db, "contato@sem-email.com.br")
    assert not result.allowed
    assert result.reason == "no_mx"

    def null_mx(domain, record_type):
        return [{"type": 15, "data": "0 ."}] if record_type == "MX" else []

    monkeypatch.setattr(ev, "_dns_lookup", null_mx)
    result = ev.verify_email_address(db, "contato@nullmx.com.br")
    assert not result.allowed
    assert result.reason == "null_mx"

    # Awaria DNS: unverified, adres nie jest odrzucany.
    monkeypatch.setattr(ev, "_dns_lookup", lambda domain, rt: None)
    result = ev.verify_email_address(db, "joao@gmail.com")
    assert result.allowed
    assert result.status == "unverified"
    assert result.reason == "dns_lookup_failed"


def test_implicit_mx_fallback(monkeypatch) -> None:
    db = _db()

    def lookup(domain, record_type):
        if record_type == "MX":
            return []
        return [{"type": 1, "data": "203.0.113.10"}] if record_type == "A" else []

    monkeypatch.setattr(ev, "_dns_lookup", lookup)
    _probe(monkeypatch, "accepted", "ok")
    result = ev.verify_email_address(db, "rafael@costaeletrica.com.br")
    assert result.allowed
    assert result.mx_hosts == ["costaeletrica.com.br"]


# ---------------------------------------------------------------------------
# SMTP probe
# ---------------------------------------------------------------------------

def test_smtp_user_unknown_and_mailbox_full_suppress_permanently(monkeypatch) -> None:
    db = _db()
    _mx_ok(monkeypatch)

    _probe(monkeypatch, "invalid", "user_unknown", code=550)
    result = ev.verify_email_address(db, "naoexiste@empresa.com.br")
    assert not result.allowed
    assert ev.check_suppression(db, "naoexiste@empresa.com.br")["permanent"] == 1

    _probe(monkeypatch, "invalid", "mailbox_full", code=552)
    result = ev.verify_email_address(db, "cheia@empresa.com.br")
    assert not result.allowed
    assert result.reason == "mailbox_full"
    assert ev.check_suppression(db, "cheia@empresa.com.br")["reason"] == "mailbox_full"

    # Nawet gdyby probe zaczął przyjmować, suppression wygrywa z cache/probe.
    _probe(monkeypatch, "accepted", "ok")
    result = ev.verify_email_address(db, "naoexiste@empresa.com.br", force=True)
    assert not result.allowed
    assert result.status == "suppressed"


def test_smtp_unreachable_is_unverified_not_rejected(monkeypatch) -> None:
    """GitHub Actions: port 25 zablokowany -> unverified, wysyłka dozwolona."""
    db = _db()
    _mx_ok(monkeypatch)
    _probe(monkeypatch, "unverified", "smtp_unreachable", code=None)
    result = ev.verify_email_address(db, "joao.eletricista@gmail.com")
    assert result.allowed
    assert result.status == "unverified"
    assert result.reason == "smtp_unreachable"
    assert ev.check_suppression(db, "joao.eletricista@gmail.com") is None


def test_catch_all_flagged_lower_confidence_not_rejected(monkeypatch) -> None:
    db = _db()
    _mx_ok(monkeypatch)
    _probe(monkeypatch, "accepted", "ok", catch_all=True)
    result = ev.verify_email_address(db, "qualquer@empresa.com.br")
    assert result.allowed
    assert result.status == "catch_all"
    assert result.is_catch_all is True
    assert result.confidence == "low"


def test_rcpt_classification() -> None:
    assert ev._classify_rcpt(250, "OK") == ("accepted", "ok")
    assert ev._classify_rcpt(550, "5.1.1 User unknown") == ("invalid", "user_unknown")
    assert ev._classify_rcpt(552, "Mailbox full") == ("invalid", "mailbox_full")
    assert ev._classify_rcpt(450, "Greylisted, try later")[0] == "unverified"
    assert ev._classify_rcpt(554, "Rejected by policy")[0] == "unverified"


def test_verification_result_is_cached(monkeypatch) -> None:
    db = _db()
    _mx_ok(monkeypatch)
    calls = {"n": 0}

    def counting_probe(email, mx_hosts):
        calls["n"] += 1
        return "accepted", "ok", 250, "ok", False

    monkeypatch.setattr(ev, "smtp_probe", counting_probe)
    first = ev.verify_email_address(db, "cache@empresa.com.br")
    second = ev.verify_email_address(db, "cache@empresa.com.br")
    assert first.from_cache is False
    assert second.from_cache is True
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# Suppression / soft bounce / zdarzenia Resend
# ---------------------------------------------------------------------------

def test_soft_bounce_pause_then_permanent_after_limit(monkeypatch) -> None:
    db = _db()
    monkeypatch.setattr(settings, "email_soft_bounce_max", 3)
    monkeypatch.setattr(settings, "email_soft_bounce_pause_days", 3)
    email = "instavel@empresa.com.br"

    for i in (1, 2):
        outcome = ev.record_delivery_event(
            db, email, "bounced", bounce_type="Transient",
            detail="temporary failure", provider_message_id=f"msg-{i}",
        )
        assert outcome["action"] == "soft_bounce_paused"
        row = ev.check_suppression(db, email)
        assert row is not None and row["permanent"] == 0
        assert row["paused_until"] > utc_now_iso()

    outcome = ev.record_delivery_event(
        db, email, "bounced", bounce_type="Transient",
        detail="temporary failure", provider_message_id="msg-3",
    )
    assert outcome["action"] == "suppressed_permanent"
    assert ev.check_suppression(db, email)["permanent"] == 1


def test_delivery_event_dedupe_and_delivered_clears_soft_state() -> None:
    db = _db()
    email = "volta@empresa.com.br"
    ev.record_delivery_event(
        db, email, "bounced", bounce_type="Transient",
        provider_message_id="msg-1",
    )
    dup = ev.record_delivery_event(
        db, email, "bounced", bounce_type="Transient",
        provider_message_id="msg-1",
    )
    assert dup["action"] == "duplicate"
    assert ev.check_suppression(db, email)["soft_bounce_count"] == 1

    ev.record_delivery_event(db, email, "delivered", provider_message_id="msg-2")
    assert ev.check_suppression(db, email) is None


def test_hard_bounce_complained_suppressed_mailbox_full_permanent() -> None:
    db = _db()
    cases = [
        ("hard@empresa.com.br", "bounced", "Permanent", "General", "hard_bounce"),
        ("spam@empresa.com.br", "complained", "", "", "complained"),
        ("supp@empresa.com.br", "suppressed", "", "", "resend_suppressed"),
        ("cheia@empresa.com.br", "bounced", "Transient", "MailboxFull quota exceeded", "mailbox_full"),
        ("sumiu@empresa.com.br", "bounced", "Permanent", "NoEmail 5.1.1", "user_unknown"),
    ]
    for email, event, bounce_type, detail, reason in cases:
        ev.record_delivery_event(
            db, email, event, bounce_type=bounce_type, detail=detail,
            provider_message_id=f"m-{email}",
        )
        row = ev.check_suppression(db, email)
        assert row is not None and row["permanent"] == 1, email
        assert row["reason"] == reason, email


def test_resend_webhook_payload_handling() -> None:
    db = _db()
    payload = {
        "type": "email.bounced",
        "created_at": "2026-12-13T20:00:00Z",
        "data": {
            "email_id": "resend-123",
            "to": ["morto@empresa.com.br"],
            "bounce": {
                "type": "Permanent",
                "subType": "NoEmail",
                "message": "user unknown",
                "diagnosticCode": ["smtp; 550 5.1.1 mailbox unavailable"],
            },
        },
    }
    result = ev.handle_resend_event(db, payload)
    assert result["handled"] is True
    assert ev.check_suppression(db, "morto@empresa.com.br")["reason"] == "user_unknown"
    # Powtórka webhooka nie dubluje zdarzenia.
    again = ev.handle_resend_event(db, payload)
    assert again["results"][0]["action"] == "duplicate"


def test_resend_webhook_signature_and_fail_closed(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    import app.main as main_module

    client = TestClient(main_module.app)
    monkeypatch.setattr(settings, "resend_webhook_secret", "")
    resp = client.post("/api/webhooks/resend", json={"type": "email.bounced"})
    assert resp.status_code == 503

    secret = "whsec_" + base64.b64encode(b"test-secret-key-123456").decode()
    monkeypatch.setattr(settings, "resend_webhook_secret", secret)
    body = json.dumps({
        "type": "email.complained",
        "data": {"email_id": "r-1", "to": ["reclamou@empresa.com.br"]},
    }).encode()
    svix_id, timestamp = "msg_test", str(int(time.time()))
    signed = f"{svix_id}.{timestamp}.".encode() + body
    signature = base64.b64encode(
        hmac.new(base64.b64decode(secret[6:]), signed, hashlib.sha256).digest()
    ).decode()
    headers = {
        "svix-id": svix_id,
        "svix-timestamp": timestamp,
        "svix-signature": f"v1,{signature}",
        "content-type": "application/json",
    }
    # Baza aplikacji jest podmieniana na tymczasową, żeby test nie pisał
    # do produkcyjnego pliku SQLite.
    monkeypatch.setattr(main_module, "db", _db())
    resp = client.post("/api/webhooks/resend", content=body, headers=headers)
    assert resp.status_code == 200
    assert ev.check_suppression(main_module.db, "reclamou@empresa.com.br") is not None

    bad = dict(headers, **{"svix-signature": "v1,invalid"})
    resp = client.post("/api/webhooks/resend", content=body, headers=bad)
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Polling Resend
# ---------------------------------------------------------------------------

def test_resend_polling_imports_suppressions_and_bounces(monkeypatch) -> None:
    db = _db()
    db.upsert_provider({
        "provider_id": "prov_1", "name": "João", "email": "joao@empresa.com.br",
        "service_category": "eletricista", "city": "São Paulo",
        "lat": -23.55, "lng": -46.63, "languages": ["pt"],
    })
    db.execute(
        "INSERT INTO raw_posts (id, source, text, found_at) VALUES ('raw_1', 't', 'x', ?)",
        (utc_now_iso(),),
    )
    db.execute(
        "INSERT INTO leads (lead_id, raw_post_id, service_category, service_detail,"
        " city, created_at) VALUES ('lead_1', 'raw_1', 'eletricista', 'x', 'São Paulo', ?)",
        (utc_now_iso(),),
    )
    db.execute(
        "INSERT INTO sent_emails (email_id, lead_id, provider_id, subject_version,"
        " subject, html_body, delivery_mode, sent_at, provider_message_id, delivery_status)"
        " VALUES ('eml_1', 'lead_1', 'prov_1', 'A', 's', '<p>x</p>', 'resend', ?, 'resend-msg-1', 'sent')",
        (utc_now_iso(),),
    )
    monkeypatch.setattr(settings, "dry_run", False)
    monkeypatch.setattr(settings, "resend_api_key", "re_test")
    monkeypatch.setattr(settings, "email_provider", "resend")
    monkeypatch.setattr(settings, "resend_delivery_sync_enabled", True)

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload
            self.content = b"{}"

        def json(self):
            return self._payload

    def fake_get(url, **kwargs):
        if url.endswith("/suppressions"):
            return FakeResp({"data": [
                {"email": "antigo@empresa.com.br", "origin": "bounce"},
                {"email": "reclamou@empresa.com.br", "origin": "complaint"},
            ]})
        return FakeResp({
            "last_event": "bounced",
            "bounce": {"type": "Permanent", "subType": "NoEmail",
                       "message": "user unknown"},
        })

    monkeypatch.setattr(ev.httpx, "get", fake_get)
    summary = ev.sync_resend_delivery_statuses(db)
    assert summary["suppressions_imported"] == 2
    assert summary["emails_polled"] == 1
    assert ev.check_suppression(db, "antigo@empresa.com.br")["reason"] == "hard_bounce"
    assert ev.check_suppression(db, "reclamou@empresa.com.br")["reason"] == "complained"
    assert ev.check_suppression(db, "joao@empresa.com.br")["reason"] == "user_unknown"
    row = db.fetch_one("SELECT delivery_status FROM sent_emails WHERE email_id = 'eml_1'")
    assert row["delivery_status"] == "bounced"


# ---------------------------------------------------------------------------
# Integracja: sender / matcher / on-demand / raport / SP+Rio
# ---------------------------------------------------------------------------

def _lead_and_provider(db, email="joao.eletricista@gmail.com"):
    db.execute(
        "INSERT INTO raw_posts (id, source, text, found_at) VALUES ('raw_1', 't', 'x', ?)",
        (utc_now_iso(),),
    )
    lead = {
        "lead_id": "lead_1", "service_category": "eletricista",
        "service_detail": "Trocar disjuntor", "city": "São Paulo",
        "neighborhood": "Pinheiros", "urgency": "urgente", "language": "pt",
        "estimated_value_brl": 300, "confidence": 0.95, "lat": -23.56, "lng": -46.68,
    }
    db.execute(
        "INSERT INTO leads (lead_id, raw_post_id, service_category, service_detail,"
        " city, neighborhood, urgency, language, estimated_value_brl, confidence,"
        " lat, lng, status, created_at) VALUES (?, 'raw_1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready_to_send', ?)",
        (lead["lead_id"], lead["service_category"], lead["service_detail"],
         lead["city"], lead["neighborhood"], lead["urgency"], lead["language"],
         lead["estimated_value_brl"], lead["confidence"], lead["lat"], lead["lng"],
         utc_now_iso()),
    )
    provider = {
        "provider_id": "prov_1", "name": "João Eletricista", "email": email,
        "service_category": "eletricista", "city": "São Paulo",
        "neighborhood": "Pinheiros", "lat": -23.56, "lng": -46.68,
        "languages": ["pt"], "has_serviceapp": False, "source": "test",
    }
    db.upsert_provider(provider)
    return lead, provider


def test_sender_skips_suppressed_without_recording_send(monkeypatch) -> None:
    from app.modules.sender import send_lead_email

    db = _db()
    lead, provider = _lead_and_provider(db)
    ev.record_suppression(db, provider["email"], "mailbox_full", source="test")
    result = send_lead_email(db, lead, provider, distance_km=1.0, step=1)
    assert result["skipped"] is True
    assert result["skip_reason"] == "mailbox_full"
    assert db.fetch_one("SELECT COUNT(*) as c FROM sent_emails")["c"] == 0
    skip = db.fetch_one("SELECT * FROM email_send_skips")
    assert skip["reason"] == "mailbox_full"
    assert skip["lead_id"] == "lead_1"


def test_matcher_excludes_suppressed_providers() -> None:
    from app.modules.matcher import match_providers_for_lead

    db = _db()
    lead, provider = _lead_and_provider(db)
    assert len(match_providers_for_lead(db, lead)) == 1
    ev.record_suppression(db, provider["email"], "hard_bounce", source="test")
    assert match_providers_for_lead(db, lead) == []


def test_on_demand_discovery_skips_suppressed(monkeypatch) -> None:
    from app.modules import provider_discovery as pd

    db = _db()
    lead, _ = _lead_and_provider(db)
    ev.record_suppression(db, "novo@empresa.com.br", "complained", source="test")
    monkeypatch.setattr(
        pd, "_search_provider_web",
        lambda query, max_results=8: [{
            "title": "Novo Eletricista", "url": "https://empresa.com.br",
            "snippet": "contato novo@empresa.com.br",
        }],
    )
    monkeypatch.setattr(pd, "verify_email_mx", lambda email: True)
    result = pd.discover_providers_for_lead(db, lead)
    assert result["saved"] == []
    assert result["skipped_suppressed"] >= 1
    assert db.fetch_one(
        "SELECT * FROM providers WHERE email = 'novo@empresa.com.br'"
    ) is None


def test_report_shows_skips_by_reason_and_bounce_rate() -> None:
    from app.modules.reporting import collect_report_metrics, render_markdown_report

    db = _db()
    lead, provider = _lead_and_provider(db)
    ev.log_send_skip(db, "a@empresa.com.br", "user_unknown", lead_id="lead_1")
    ev.log_send_skip(db, "b@empresa.com.br", "mailbox_full", lead_id="lead_1")
    ev.log_send_skip(db, "c@empresa.com.br", "user_unknown", lead_id="lead_1")
    ev.record_delivery_event(
        db, "d@empresa.com.br", "bounced", bounce_type="Permanent",
        provider_message_id="m-1",
    )
    for i in range(4):
        db.execute(
            "INSERT INTO sent_emails (email_id, lead_id, provider_id, subject_version,"
            " subject, html_body, delivery_mode, sent_at)"
            " VALUES (?, 'lead_1', 'prov_1', 'A', 's', 'x', 'resend', ?)",
            (f"eml_{i}", utc_now_iso()),
        )
    metrics = collect_report_metrics(db)
    ev_metrics = metrics["email_verification"]
    assert ev_metrics["skipped_24h"] == 3
    assert ev_metrics["skipped_24h_by_reason"] == {
        "user_unknown": 2, "mailbox_full": 1,
    }
    assert ev_metrics["bounce_rate_24h_pct"] == 25.0
    md = render_markdown_report(db)
    assert "Email Verification" in md
    assert "Bounce rate" in md
    assert "user_unknown" in md


def test_suppression_merges_between_sp_and_rio_databases() -> None:
    db_sp, db_rio = _db(), _db()
    ev.record_suppression(db_sp, "morto@empresa.com.br", "hard_bounce", source="sp")
    ev.record_soft_bounce(db_rio, "instavel@empresa.com.br", source="rio")
    ev.merge_suppression_state(db_sp, db_rio)
    assert ev.check_suppression(db_rio, "morto@empresa.com.br")["permanent"] == 1
    assert ev.check_suppression(db_sp, "instavel@empresa.com.br") is not None
