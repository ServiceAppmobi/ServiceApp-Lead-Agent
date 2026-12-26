"""CRM (Dataverse) provider fallback: São Paulo, 7 categories, read-only."""
import datetime

import pytest

from app.config import settings
from app.database import Database
from app.modules import crm_provider_fallback as crm
from app.modules import provider_discovery as pd

NOW = datetime.datetime(2026, 12, 26, 12, 0, tzinfo=datetime.timezone.utc)


def row(email="empresa@gmail.com", category="elétrica", **over):
    base = {
        "companyname": "Empresa SP",
        "emailaddress1": email,
        "telephone1": "+5511999999999",
        crm._fld("city"): "Osasco",
        crm._fld("category"): category,
        crm._fld("status"): "new",
        crm._fld("suppressed"): False,
        crm._fld("suppressionreason"): "",
        crm._fld("deliverystatus"): "discovered",
        crm._fld("lastsentat"): None,
        crm._fld("confidence"): 0.8,
    }
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _clean_cache():
    crm.reset_crm_fallback_cache()
    yield
    crm.reset_crm_fallback_cache()


def test_category_mapping_covers_seven_and_only_seven():
    assert set(crm.CRM_CATEGORY_TO_SLUG) == {
        "elétrica", "hidráulica", "limpeza", "reformas",
        "ar-condicionado", "jardinagem", "montagem",
    }
    assert crm.SLUG_TO_CRM_CATEGORY["eletricista"] == "elétrica"
    assert crm.SLUG_TO_CRM_CATEGORY["encanador"] == "hidráulica"
    assert "chaveiro" not in crm.SLUG_TO_CRM_CATEGORY


def test_classify_keeps_new_and_delivered_first():
    rows = [
        row("new@gmail.com"),
        row("delivered@gmail.com", **{crm._fld("deliverystatus"): "delivered",
                                      crm._fld("status"): "sent"}),
    ]
    candidates, suppressed = crm.classify_rows(rows, "elétrica", now=NOW)
    assert [c["email"] for c in candidates] == [
        "delivered@gmail.com", "new@gmail.com"]
    assert suppressed == []
    assert candidates[0]["city"] == "Osasco"


def test_classify_suppressed_bounced_complained_sync_out():
    rows = [
        row("a@gmail.com", **{crm._fld("suppressed"): True}),
        row("b@gmail.com", **{crm._fld("deliverystatus"): "bounced"}),
        row("c@gmail.com", **{crm._fld("deliverystatus"): "complained"}),
        row("d@gmail.com", **{crm._fld("status"): "suppressed"}),
    ]
    candidates, suppressed = crm.classify_rows(rows, "elétrica", now=NOW)
    assert candidates == []
    assert suppressed == ["a@gmail.com", "b@gmail.com", "c@gmail.com", "d@gmail.com"]


def test_classify_skips_recent_send_and_soft_bounce_pause():
    recent = (NOW - datetime.timedelta(hours=10)).isoformat()
    old = (NOW - datetime.timedelta(hours=72)).isoformat()
    rows = [
        row("recent@gmail.com", **{crm._fld("lastsentat"): recent}),
        row("old@gmail.com", **{crm._fld("lastsentat"): old}),
        row("soft@gmail.com", **{
            crm._fld("deliverystatus"): "soft_bounced",
            crm._fld("suppressionreason"):
                "soft_bounce:count=1;next_retry=2026-12-30;resendid=x",
        }),
        row("softdone@gmail.com", **{
            crm._fld("deliverystatus"): "soft_bounced",
            crm._fld("suppressionreason"):
                "soft_bounce:count=1;next_retry=2026-12-20;resendid=x",
        }),
    ]
    candidates, _ = crm.classify_rows(rows, "elétrica", now=NOW)
    # Never-sent sorts before previously-sent at equal confidence.
    assert [c["email"] for c in candidates] == ["softdone@gmail.com", "old@gmail.com"]


def test_classify_rejects_unverified_category_and_bad_email():
    rows = [
        row("x@gmail.com", category="não verificada"),
        row("not-an-email"),
        row("dup@gmail.com"),
        row("dup@gmail.com"),
    ]
    candidates, _ = crm.classify_rows(rows, "elétrica", now=NOW)
    assert [c["email"] for c in candidates] == ["dup@gmail.com"]


def test_fetch_inert_without_secrets(monkeypatch):
    for name in crm.REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    assert crm.fetch_crm_candidates("eletricista") == ([], [])


def test_fetch_unknown_category_never_calls_dataverse(monkeypatch):
    monkeypatch.setattr(
        crm, "_fetch_rows",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    assert crm.fetch_crm_candidates("chaveiro") == ([], [])


def test_fetch_dataverse_error_is_swallowed(monkeypatch):
    for name in crm.REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(
        crm, "_fetch_rows",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert crm.fetch_crm_candidates("eletricista") == ([], [])


def test_fetch_rows_is_get_only(monkeypatch):
    for name in crm.REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    calls = []

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"access_token": "t", "value": [row()]}

    monkeypatch.setattr(crm.httpx, "post",
                        lambda url, **k: calls.append(("POST", url)) or Resp())
    monkeypatch.setattr(crm.httpx, "get",
                        lambda url, **k: calls.append(("GET", url)) or Resp())
    candidates, _ = crm.fetch_crm_candidates("eletricista")
    assert [c["email"] for c in candidates] == ["empresa@gmail.com"]
    # POST only to the Microsoft token endpoint, never to Dataverse.
    assert calls[0][0] == "POST" and "login.microsoftonline.com" in calls[0][1]
    assert calls[1][0] == "GET" and "/api/data/v9.2/leads" in calls[1][1]


def _lead():
    return {
        "lead_id": "lead1", "service_category": "eletricista",
        "city": "São Paulo", "neighborhood": "Pinheiros",
        "lat": -23.5667, "lng": -46.6914,
    }


def test_discovery_saves_crm_candidates_and_syncs_suppression(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "leads.db"))
    monkeypatch.setattr(settings, "enable_crm_provider_fallback", True)
    monkeypatch.setattr(pd, "_search_provider_web", lambda q, max_results=8: [])
    monkeypatch.setattr(pd, "verify_email_mx", lambda email: True)
    monkeypatch.setattr(
        pd, "fetch_crm_candidates",
        lambda slug: (
            [{"name": "Empresa SP", "email": "empresa@gmail.com",
              "phone": "+5511999999999", "city": "Osasco"}],
            ["blocked@gmail.com"],
        ),
    )
    result = pd.discover_providers_for_lead(db, _lead(), max_queries=1, target=3)
    assert result["crm_saved"] == 1
    assert result["saved"][0]["source"] == "crm_company_agent"
    assert result["saved"][0]["city"] == "Osasco"
    assert result["saved"][0]["service_category"] == "eletricista"
    assert result["crm_suppression_synced"] == 1
    assert db.fetch_one(
        "SELECT email FROM email_suppressions WHERE email = ?",
        ("blocked@gmail.com",))


def test_discovery_flag_off_skips_crm(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "leads.db"))
    monkeypatch.setattr(settings, "enable_crm_provider_fallback", False)
    monkeypatch.setattr(pd, "_search_provider_web", lambda q, max_results=8: [])
    monkeypatch.setattr(
        pd, "fetch_crm_candidates",
        lambda slug: (_ for _ in ()).throw(AssertionError("called")))
    result = pd.discover_providers_for_lead(db, _lead(), max_queries=1, target=3)
    assert result["saved"] == [] and result["crm_candidates"] == 0
