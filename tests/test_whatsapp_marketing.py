from __future__ import annotations

import sqlite3

import pytest
from fastapi import HTTPException

from app.modules import whatsapp_marketing as wa


def test_marketing_consent_requires_e164_and_persists_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    wa.init_schema()
    result = wa.record_marketing_consent(
        wa.ConsentRequest(
            phone="+5511999999999",
            source="serviceapp_signup_checkbox",
            evidence="User checked WhatsApp marketing consent on signup",
        )
    )
    assert result["saved"] is True
    with wa._connect() as conn:
        row = conn.execute(
            "SELECT opted_in, consent_category, consent_source, consent_evidence FROM whatsapp_marketing_consent WHERE phone_e164=?",
            ("+5511999999999",),
        ).fetchone()
    assert row["opted_in"] == 1
    assert row["consent_category"] == "marketing"
    assert row["consent_source"] == "serviceapp_signup_checkbox"
    assert "checked" in row["consent_evidence"].lower()


def test_inbound_stop_is_persisted_and_message_sid_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    wa.record_marketing_consent(
        wa.ConsentRequest(
            phone="+5511999999999",
            source="serviceapp_signup_checkbox",
            evidence="Explicit opt-in captured in signup",
        )
    )
    first = wa.record_inbound_message("SM123", "whatsapp:+5511999999999", "SAIR")
    duplicate = wa.record_inbound_message("SM123", "whatsapp:+5511999999999", "SAIR")
    assert first["opt_out"] is True
    assert duplicate["duplicate"] is True
    with wa._connect() as conn:
        row = conn.execute(
            "SELECT opted_in, opted_out_at FROM whatsapp_marketing_consent WHERE phone_e164=?",
            ("+5511999999999",),
        ).fetchone()
    assert row["opted_in"] == 0
    assert row["opted_out_at"]


def test_marketing_send_is_dry_run_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    monkeypatch.setattr(wa.settings, "twilio_account_sid", "AC" + "1" * 32)
    monkeypatch.setattr(wa.settings, "twilio_auth_token", "not-a-real-token")
    monkeypatch.setattr(wa.settings, "twilio_whatsapp_from", "whatsapp:+15550000000")
    monkeypatch.delenv("ENABLE_WHATSAPP_MARKETING", raising=False)
    monkeypatch.delenv("WHATSAPP_MARKETING_DRY_RUN", raising=False)
    wa.record_marketing_consent(
        wa.ConsentRequest(
            phone="+5511999999999",
            source="serviceapp_signup_checkbox",
            evidence="Explicit opt-in captured in signup",
        )
    )
    result = wa.send_marketing_template(
        wa.TemplateSendRequest(phone="+5511999999999", content_sid="HX" + "a" * 32)
    )
    assert result["status"] == "dry_run"
    assert result["message_sent"] is False


def test_marketing_send_rejects_missing_consent(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    with pytest.raises(HTTPException) as exc:
        wa.send_marketing_template(
            wa.TemplateSendRequest(phone="+5511999999999", content_sid="HX" + "a" * 32)
        )
    assert exc.value.status_code == 409
