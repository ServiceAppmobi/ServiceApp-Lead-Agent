from __future__ import annotations

import sqlite3
import json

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


def test_crm_audience_sync_never_infers_whatsapp_consent(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    result = wa.sync_marketing_audience(
        wa.AudienceSyncRequest(
            source="Dynamics CRM",
            contacts=[
                wa.AudienceContact(
                    contact_id="crm-1",
                    phone="+5511999999999",
                    first_name="Ana",
                    role="customer",
                    country="Brasil",
                    city="São Paulo",
                    app_registered=True,
                )
            ],
        )
    )
    assert result["imported_or_updated"] == 1
    assert result["new_explicit_consents"] == 0
    with wa._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM whatsapp_marketing_consent").fetchone()[0] == 0


def test_campaign_preparation_filters_role_city_registration_and_consent(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    wa.sync_marketing_audience(
        wa.AudienceSyncRequest(
            source="Dynamics CRM",
            contacts=[
                wa.AudienceContact(contact_id="c1", phone="+5511999999991", role="customer", country="Brasil", city="São Paulo"),
                wa.AudienceContact(contact_id="c2", phone="+5511999999992", role="customer", country="Brasil", city="Rio de Janeiro"),
                wa.AudienceContact(contact_id="p1", phone="+5511999999993", role="provider", country="Brasil", city="São Paulo"),
                wa.AudienceContact(contact_id="r1", phone="+5511999999994", role="customer", country="Brasil", city="São Paulo", app_registered=True),
            ],
        )
    )
    for phone in ["+5511999999991", "+5511999999992", "+5511999999993", "+5511999999994"]:
        wa.record_marketing_consent(
            wa.ConsentRequest(phone=phone, source="signup_checkbox", evidence="Explicit WhatsApp marketing consent"),
        )
    result = wa.prepare_campaign(
        wa.CampaignCreateRequest(
            name="São Paulo customers",
            segment="customers",
            country="Brasil",
            city="São Paulo",
            content_sid="HX" + "b" * 32,
        )
    )
    assert result["eligible_recipients"] == 1


def test_campaign_dispatch_enforces_250_unique_recipient_rolling_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    wa.sync_marketing_audience(
        wa.AudienceSyncRequest(
            contacts=[wa.AudienceContact(contact_id="crm-1", phone="+5511999999999", country="Brasil", city="São Paulo")],
        )
    )
    wa.record_marketing_consent(
        wa.ConsentRequest(phone="+5511999999999", source="signup_checkbox", evidence="Explicit WhatsApp marketing consent"),
    )
    campaign = wa.prepare_campaign(
        wa.CampaignCreateRequest(
            name="Daily cap test",
            segment="customers",
            country="Brasil",
            city="São Paulo",
            content_sid="HX" + "c" * 32,
        )
    )
    with wa._connect() as conn:
        for i in range(250):
            phone = f"+5511888{i:07d}"
            conn.execute(
                "INSERT INTO whatsapp_marketing_sends(phone_e164,content_sid,status,created_at) VALUES(?,?,?,datetime('now'))",
                (phone, "HX" + "d" * 32, "submitted"),
            )
    result = wa.dispatch_campaign_batch(campaign["campaign_id"], batch_size=25)
    assert result["processed"] == 0
    assert result["message_sent"] is False


def test_device_platform_and_english_service_catalogue_are_synced(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "DB_PATH", str(tmp_path / "wa.db"))
    result = wa.sync_marketing_audience(
        wa.AudienceSyncRequest(
            source="Dynamics CRM",
            contacts=[
                wa.AudienceContact(
                    contact_id="provider-contact-1",
                    phone="+5511999999999",
                    role="provider",
                    country="Brasil",
                    city="São Paulo",
                    app_registered=True,
                    device_platform="Android,iOS",
                    provided_services=["Plumbing", "Electrical"],
                    provided_service_ids=["subject-plumbing", "subject-electrical"],
                )
            ],
        )
    )
    assert result["imported_or_updated"] == 1
    with wa._connect() as conn:
        row = conn.execute(
            "SELECT device_platform,provided_services,provided_service_ids FROM whatsapp_marketing_audience WHERE contact_id=?",
            ("provider-contact-1",),
        ).fetchone()
        conn.execute(
            """INSERT INTO whatsapp_marketing_crm_records(
                entity_name,record_id,device_platform,device_platforms,provided_services,
                provided_service_ids,app_registered,updated_at
            ) VALUES('lead','lead-1','iOS',?,'[]','[]',0,?)""",
            (json.dumps(["iOS"]), wa._now()),
        )
        lead = conn.execute(
            "SELECT entity_name,device_platform FROM whatsapp_marketing_crm_records WHERE record_id='lead-1'"
        ).fetchone()
    assert row["device_platform"] == "Android,iOS"
    assert row["provided_services"] == '["Plumbing", "Electrical"]'
    assert row["provided_service_ids"] == '["subject-plumbing", "subject-electrical"]'
    assert lead["entity_name"] == "lead"
    assert lead["device_platform"] == "iOS"
