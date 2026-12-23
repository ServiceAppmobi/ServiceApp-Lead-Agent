from __future__ import annotations

import os
import tempfile

from app.database import Database
from app.modules.crawler import _facebook_search_queries, seed_sao_paulo_providers
from app.modules.matcher import match_providers_for_lead
from app.pipeline import run_followup_sequence, run_full_cycle


def _make_temp_db() -> Database:
    from app.config import settings
    settings.admin_api_token = "test_admin_token"
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return Database(db_path=path)


def test_full_sao_paulo_5_professions_pipeline(monkeypatch) -> None:
    from app.config import settings

    # Testujemy produkcyjny wariant śledzonych linków niezależnie od env CI.
    monkeypatch.setattr(settings, "public_base_url", "https://leads.serviceapp.mobi")
    monkeypatch.setattr(settings, "stripe_secret_key", "")
    monkeypatch.setattr(settings, "max_daily_emails", 20)  # poza warmupem 5/dzień
    db = _make_temp_db()
    result = run_full_cycle(db, load_demo=True, crawl_reddit=False)

    assert result["providers_seeded"] == 15
    assert result["crawled_raw_posts"] == 9
    assert result["crawl_sources"] == {"Demo": 9}
    assert result["cleaned_leads"] == 9

    # Z 9 wpisów: 6 poprawnych (5 zawodów + expat EN), 3 odrzucone (duplikat, spam, R$ 40)
    assert result["approved_leads"] == 6
    assert len(result["rejected_leads"]) == 3

    reject_reasons = [r["reason"] for r in result["rejected_leads"]]
    assert any(r.startswith("duplicate_7d:") for r in reject_reasons)
    assert any(r == "spam_detected" for r in reject_reasons)
    assert any(r.startswith("value_too_low:") for r in reject_reasons)

    # Każdy z 5 zawodów dostał co najmniej 1 maila, a drugi lead elektryka tego samego dnia
    # został ograniczony przez limit max 1 mail/dzień na usługodawcę
    assert len(result["emails_sent"]) >= 12
    assert any(s["reason"] == "provider_daily_limit_reached" for s in result["skipped_providers"])

    # Publiczne maile używają bezpiecznego endpointu śledzącego; docelowy URL
    # aplikacji jest zwracany dopiero przez /track/click/{email_id}.
    emails = db.fetch_all("SELECT * FROM sent_emails")
    assert len(emails) == len(result["emails_sent"])
    for e in emails:
        assert f"https://leads.serviceapp.mobi/track/click/{e['email_id']}" in e["html_body"]
        assert "target=buy" in e["html_body"]  # krok 1: tylko zakup kontaktu
        assert "127.0.0.1" not in e["html_body"]
        assert "Descadastrar" in e["html_body"] or "descadastrar" in e["html_body"]
        # Krok 1 celowo bez przycisku pobrania (deliverability); tylko zakup kontaktu.
        assert "BAIXAR SERVICEAPP" not in e["html_body"]
        assert "COMPRAR DADOS DE CONTATO" in e["html_body"]


def test_test_email_download_link_skips_click_tracking(monkeypatch) -> None:
    from app.config import settings
    from app.modules.sender import render_email_step

    monkeypatch.setattr(settings, "public_base_url", "https://leads.serviceapp.mobi")
    monkeypatch.setattr(settings, "stripe_secret_key", "")
    lead = {
        "lead_id": "lead_sp_test1",
        "service_category": "encanador",
        "service_detail": "Vazamento em Pinheiros",
        "city": "São Paulo",
        "neighborhood": "Pinheiros",
        "urgency": "urgente",
        "language": "pt",
        "estimated_value_brl": 350,
    }
    provider = {
        "provider_id": "prov_test_owner",
        "name": "Teste ServiceApp",
        "email": "teste@example.com",
    }

    _, _, html_body = render_email_step(
        email_id="eml_test_gh",
        step=1,
        lead=lead,
        provider=provider,
        distance_km=1.8,
        weekly_count=5,
        track_links=False,
    )

    assert "https://leads.serviceapp.mobi/track/click/eml_test_gh" not in html_body
    # Krok 1: jedyny CTA to zakup kontaktu, bez śledzenia i bez przycisku pobrania.
    assert "https://mobile.serviceapp.mobi/?ref=lead_sp_test1&action=buy&pid=prov_test_owner" in html_body
    assert "BAIXAR SERVICEAPP" not in html_body


def test_english_expat_language_priority() -> None:
    db = _make_temp_db()
    seed_sao_paulo_providers(db)
    fake_en_lead = {
        "lead_id": "lead_en_test",
        "service_category": "eletricista",
        "city": "São Paulo",
        "lat": -23.5847,
        "lng": -46.6784,
        "language": "en",
    }
    matched = match_providers_for_lead(db, fake_en_lead)
    assert len(matched) == 3
    # Pierwszy dopasowany elektryk musi znać angielski (Rafael Costa)
    assert "en" in matched[0]["languages_list"]
    assert matched[0]["provider_id"] == "prov_sp_ele_01"


def test_3_email_followup_sequence_stops_on_click() -> None:
    db = _make_temp_db()
    run_full_cycle(db, load_demo=True, crawl_reddit=False)

    step1 = db.fetch_all("SELECT * FROM sent_emails WHERE sequence_step = 1")
    assert len(step1) > 0

    # Symulujemy, że pierwszy usługodawca kliknął POBIERZ SERVICEAPP
    clicked_email_id = step1[0]["email_id"]
    clicked_provider_id = step1[0]["provider_id"]
    db.execute("UPDATE sent_emails SET clicked_download = 1 WHERE email_id = ?", (clicked_email_id,))

    # Wymuszamy follow-up (Step 2)
    f2 = run_followup_sequence(db, force_test=True)
    assert f2["followups_sent"] == len(step1) - 1
    assert all(item["provider_id"] != clicked_provider_id for item in f2["items"])

    # Wymuszamy follow-up (Step 3)
    f3 = run_followup_sequence(db, force_test=True)
    assert f3["followups_sent"] == len(step1) - 1
    assert all(item["sequence_step"] == 3 for item in f3["items"])

    # Po Step 3 koniec sekwencji — kolejne wywołanie nic nie wysyła
    f4 = run_followup_sequence(db, force_test=True)
    assert f4["followups_sent"] == 0


def test_fastapi_routes_redirect_to_mobile_serviceapp_and_checkout(monkeypatch) -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.config import settings

    monkeypatch.setattr(settings, "max_daily_emails", 20)  # poza warmupem 5/dzień

    main_mod.db = _make_temp_db()
    client = TestClient(main_mod.app, headers={"X-Admin-Token": "test_admin_token"})

    r_cycle = client.post("/api/run-cycle?load_demo=true", headers={"X-Admin-Token": "test_admin_token"})
    assert r_cycle.status_code == 200
    data = r_cycle.json()
    assert len(data["emails_sent"]) >= 12

    first_email = data["emails_sent"][0]
    email_id = first_email["email_id"]
    lead_id = first_email["lead_id"]

    # 1. Klik POBIERZ przekierowuje prosto na https://mobile.serviceapp.mobi?ref=lead_id
    r_dl = client.get(f"/track/click/{email_id}?target=download", follow_redirects=False)
    assert r_dl.status_code == 302
    assert r_dl.headers["location"].startswith(f"https://mobile.serviceapp.mobi?ref={lead_id}")

    # 2. Teaser /lead/{id}/buy NIE pokazuje telefonu przed płatnością
    r_teaser = client.get(f"/lead/{lead_id}/buy")
    assert r_teaser.status_code == 200
    assert "+55 11 99" not in r_teaser.text

    # 3. Po checkout (DRY_RUN) otwiera się karta z telefonem i przyciskami Zadzwoń (tel:) + WhatsApp (wa.me)
    r_paid = client.post(f"/lead/{lead_id}/checkout")
    assert r_paid.status_code == 200
    assert "+55 11 99" in r_paid.text
    assert "href=\"tel:+551199" in r_paid.text
    assert "https://wa.me/551199" in r_paid.text
    assert "LIGAR POR TELEFONE" in r_paid.text
    assert "CHAMAR / LIGAR NO WHATSAPP" in r_paid.text

    # 4. Strona /lead/{id}/success zwraca tę samą odblokowaną kartę dla opłaconego leada
    r_succ = client.get(f"/lead/{lead_id}/success")
    assert r_succ.status_code == 200
    assert "PAGAMENTO CONFIRMADO" in r_succ.text


def test_stripe_webhook_hmac_and_email_extractor() -> None:
    import hashlib
    import hmac
    import json
    import time
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.config import settings
    from app.modules.provider_discovery import extract_public_email_from_html

    # 1. Test darmowego wyciągania publicznego maila ze strony firmy
    sample_html = '<a href="mailto:contato@hidraulicapaulista.com.br">Contato</a>'
    assert extract_public_email_from_html(sample_html) == "contato@hidraulicapaulista.com.br"
    assert extract_public_email_from_html("noise@sentry.io logo@example.com") is None

    # 2. Test webhooka Stripe z podpisem HMAC-SHA256
    main_mod.db = _make_temp_db()
    client = TestClient(main_mod.app, headers={"X-Admin-Token": "test_admin_token"})
    cycle = client.post("/api/run-cycle?load_demo=true", headers={"X-Admin-Token": "test_admin_token"}).json()
    lead_id = cycle["emails_sent"][0]["lead_id"]

    secret = "whsec_test_secret_sp"
    prev_secret = settings.stripe_webhook_secret
    settings.stripe_webhook_secret = secret
    try:
        payload = json.dumps(
            {
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": "cs_test_123",
                        "metadata": {"lead_id": lead_id, "provider_id": "prov_sp_enc_01"},
                    }
                },
            }
        ).encode("utf-8")
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + payload, hashlib.sha256).hexdigest()

        # Zły podpis -> 400
        r_bad = client.post("/api/webhooks/stripe", content=payload, headers={"stripe-signature": f"t={ts},v1=bad"})
        assert r_bad.status_code == 400

        # Poprawny podpis -> 200 i lead staje się 'sold'
        r_ok = client.post("/api/webhooks/stripe", content=payload, headers={"stripe-signature": f"t={ts},v1={sig}"})
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "sold"
        lead_row = main_mod.db.fetch_one("SELECT status FROM leads WHERE lead_id = ?", (lead_id,))
        assert lead_row["status"] == "sold"
    finally:
        settings.stripe_webhook_secret = prev_secret


def test_aws_dynamics_crm_payload_normalization() -> None:
    from app.modules.aws_sync import _extract_items, normalize_aws_provider

    odata_payload = {
        "value": [
            {
                "contactid": "dyn-001",
                "FullName": "Carlos Hidráulica CRM",
                "EmailAddress1": "carlos.crm@example.com.br",
                "Telephone1": "+55 11 99999-0001",
                "Category": "Encanador",
                "Address1_City": "São Paulo",
                "Address1_Line2": "Pinheiros",
            }
        ]
    }
    items = _extract_items(odata_payload)
    assert len(items) == 1
    norm = normalize_aws_provider(items[0])
    assert norm["provider_id"] == "dyn-001"
    assert norm["email"] == "carlos.crm@example.com.br"
    assert norm["service_category"] == "encanador"
    assert norm["neighborhood"] == "Pinheiros"
    assert norm["source"] == "aws_dynamics_crm"


def test_send_test_email_endpoint_safe_without_keys() -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.config import settings

    settings.admin_api_token = "test_admin_token"
    client = TestClient(main_mod.app, headers={"X-Admin-Token": "test_admin_token"})
    r = client.post("/api/send-test-email?to_email=test@serviceapp.mobi&step=1", headers={"X-Admin-Token": "test_admin_token"})
    assert r.status_code == 200
    body = r.json()
    assert body["to"] == "test@serviceapp.mobi"
    assert body["subject"].startswith("[TESTE]")
    assert body["delivery_mode"] == "dry_run_no_mail_credentials"


def test_admin_api_fails_closed_without_configured_token() -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.config import settings

    main_mod.db = _make_temp_db()
    client = TestClient(main_mod.app)
    previous = settings.admin_api_token
    try:
        settings.admin_api_token = ""
        assert client.get("/api/stats").status_code == 503
        settings.admin_api_token = "expected-admin-token"
        assert client.get("/api/stats").status_code == 403
        assert client.get("/api/stats", headers={"X-Admin-Token": "expected-admin-token"}).status_code == 200
    finally:
        settings.admin_api_token = previous


def test_stripe_product_id_and_brl_formatting() -> None:
    from app.config import settings
    from app.modules.payments import format_currency_amount

    assert settings.stripe_product_id == "prod_ScqCtPDg6FFrTI"
    assert format_currency_amount(1990, "brl") == "R$ 19,90"
    assert format_currency_amount(7900, "brl") == "R$ 79,00"
    assert format_currency_amount(1500, "eur") == "€ 15.00"


def test_markdown_report_contains_sent_and_sold_counts() -> None:
    from app.modules.reporting import render_markdown_report

    db = _make_temp_db()
    run_full_cycle(db, load_demo=True, crawl_reddit=False)
    first_lead = db.fetch_one("SELECT lead_id FROM leads WHERE status = 'sent' LIMIT 1")
    db.execute(
        "UPDATE leads SET status = 'sold', sold_to_provider_id = 'prov_sp_enc_01' WHERE lead_id = ?",
        (first_lead["lead_id"],),
    )

    md = render_markdown_report(db)
    assert "Offers sent (total emails)" in md
    assert "Paid leads (unlocked client contact)" in md
    assert first_lead["lead_id"] in md


def test_daily_report_lists_new_posts_by_source(monkeypatch) -> None:
    from app.modules.reporting import send_daily_email_report

    sent = {}

    def fake_dispatch(to_email, subject, html):
        sent["to"] = to_email
        sent["subject"] = subject
        sent["html"] = html
        return "dry_run"

    monkeypatch.setattr("app.modules.reporting._dispatch_email", fake_dispatch)
    result = send_daily_email_report(
        _make_temp_db(),
        "reports@example.com",
        crawl_sources={"Gemini Google Search": 3, "Reddit": 0},
    )

    assert result["delivery_mode"] == "dry_run"
    assert "New Posts by Source (this run)" in sent["html"]
    assert "Gemini Google Search" in sent["html"]
    assert ">3</td>" in sent["html"]
    assert "Reddit" in sent["html"]
    assert ">0</td>" in sent["html"]


def test_freshness_filter_rejects_old_posts() -> None:
    from datetime import datetime, timedelta, timezone
    from app.modules.crawler import is_recent_post_date

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    three_days_ago = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    cur_ym = datetime.now(timezone.utc).strftime("%Y-%m")
    ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")

    assert is_recent_post_date(today, max_age_days=30) is True
    assert is_recent_post_date(three_days_ago, max_age_days=30) is True
    assert is_recent_post_date(cur_ym, max_age_days=30) is True
    assert is_recent_post_date(ninety_days_ago, max_age_days=30) is False
    assert is_recent_post_date("2022-05-10", max_age_days=30) is False
    assert is_recent_post_date(None, max_age_days=30) is False


def test_service_area_includes_all_municipal_seats_within_50_km() -> None:
    from datetime import datetime, timezone

    from app.config import (
        SAO_PAULO_AREA_CITIES,
        SAO_PAULO_CENTER,
        SAO_PAULO_SEARCH_RADIUS_KM,
        find_service_area_city,
    )
    from app.modules.matcher import haversine_km
    from app.modules.cleaner import _clean_with_heuristic, _resolve_coordinates
    from app.modules.aws_sync import normalize_aws_provider
    from app.modules.crawler import _expanded_bluesky_queries

    assert len(SAO_PAULO_AREA_CITIES) == 43
    assert all(
        haversine_km(*SAO_PAULO_CENTER, *coordinates) <= SAO_PAULO_SEARCH_RADIUS_KM
        for coordinates in SAO_PAULO_AREA_CITIES.values()
    )
    assert find_service_area_city("Procuro encanador em Guarulhos") == "Guarulhos"
    assert find_service_area_city("Preciso de eletricista em Embu-Guaçu") == "Embu-Guaçu"
    assert find_service_area_city("Procuro encanador em Embu") == "Embu das Artes"

    lead = _clean_with_heuristic("Procuro encanador urgente em Guarulhos, para vazamento")
    assert lead.city == "Guarulhos"
    assert lead.has_location
    assert _resolve_coordinates("", lead.city) == SAO_PAULO_AREA_CITIES["Guarulhos"]
    assert not _clean_with_heuristic("Procuro encanador urgente para vazamento").has_location
    provider = normalize_aws_provider(
        {
            "EmailAddress1": "provider@example.com",
            "Category": "Encanador",
            "Address1_City": "Guarulhos",
        }
    )
    assert provider["city"] == "Guarulhos"
    assert (provider["lat"], provider["lng"]) == SAO_PAULO_AREA_CITIES["Guarulhos"]

    city_batches = [
        {
            query.removeprefix("alguém indica ")
            for query, _ in _expanded_bluesky_queries(
                datetime(2026, 12, 3, hour, tzinfo=timezone.utc)
            )
            if query.startswith("alguém indica ")
            and query.removeprefix("alguém indica ") in SAO_PAULO_AREA_CITIES
            and query.removeprefix("alguém indica ") != "São Paulo"
        }
        for hour in (12, 15, 18)
    ]
    assert all(len(batch) == 14 for batch in city_batches)
    assert set.union(*city_batches) == set(SAO_PAULO_AREA_CITIES) - {"São Paulo"}


def test_gemini_search_expands_queries_and_keeps_only_verified_requests(monkeypatch) -> None:
    import json
    import sys
    from datetime import datetime, timezone
    from types import ModuleType, SimpleNamespace

    from app.config import PROFESSIONS, settings
    from app.modules.crawler import (
        _build_gemini_sp_search_prompts,
        _is_valid_http_url,
        crawl_gemini_google_search_saopaulo,
    )

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prompts = _build_gemini_sp_search_prompts(
        "encanador",
        PROFESSIONS["encanador"],
        today,
        today,
        30,
        8,
        city_groups=[["São Paulo"], ["Guarulhos", "Osasco"]],
    )
    assert len(prompts) == 2
    assert prompts[0] != prompts[1]
    assert "alguém indica" in prompts[0]
    assert "Guarulhos" in prompts[1]
    assert _is_valid_http_url("https://reddit.com/r/saopaulo/comments/example")
    assert not _is_valid_http_url("javascript:alert(1)")

    valid_request = {
        "source": "Reddit r/saopaulo",
        "post_date": today,
        "city": "São Paulo",
        "text": "Procuro encanador urgente em Pinheiros, São Paulo, para vazamento na pia",
        "author_name": "Cliente SP",
        "author_url": "https://reddit.com/r/saopaulo/comments/example",
        "language": "pt",
    }
    bad_url = {**valid_request, "author_url": ""}
    not_a_request = {
        **valid_request,
        "text": "Encanador recomendado em Pinheiros, São Paulo",
        "author_url": "https://reddit.com/r/saopaulo/comments/recommendation",
    }
    stale_request = {
        **valid_request,
        "post_date": "2020-01-01",
        "author_url": "https://reddit.com/r/saopaulo/comments/stale",
    }
    prompt_calls = []

    class FakeInteractions:
        def create(self, **kwargs):
            prompt = kwargs["input"]
            prompt_calls.append(prompt)
            items = []
            if "encanador" in prompt:
                items = [valid_request, bad_url, not_a_request, stale_request]
            return SimpleNamespace(output_text=json.dumps(items))

    fake_google = ModuleType("google")
    fake_google.genai = SimpleNamespace(
        Client=lambda **kwargs: SimpleNamespace(interactions=FakeInteractions())
    )
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(settings, "enable_gemini_discovery", True)  # domyślnie OFF (hangfix)

    db = _make_temp_db()
    inserted = crawl_gemini_google_search_saopaulo(db)

    assert len(prompt_calls) == len(PROFESSIONS) * 2
    assert len(inserted) == 1
    stored = db.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted[0],))
    assert stored["author_url"] == valid_request["author_url"]


def test_search_diagnostics_distinguishes_empty_output_from_empty_results() -> None:
    from types import SimpleNamespace
    from run_search_diagnostics import summarize_interaction

    def interaction(text):
        return SimpleNamespace(
            output_text=text,
            model_dump=lambda **kwargs: {
                "status": "completed",
                "steps": [{
                    "type": "google_search_call",
                    "queries": ["encanador Guarulhos"],
                }],
            },
        )

    empty_output = summarize_interaction(interaction(""))
    empty_results = summarize_interaction(interaction("[]"))
    assert empty_output["json_items"] is None
    assert empty_results["json_items"] == 0
    assert empty_results["step_types"] == {"google_search_call": 1}
    assert empty_results["search_queries"] == ["encanador Guarulhos"]


def test_city_rotation_covers_each_category_in_six_scheduled_runs() -> None:
    from datetime import datetime, timezone
    from app.config import PROFESSIONS, SAO_PAULO_AREA_CITIES
    from app.modules.crawler import _rotating_city_groups

    runs = [
        datetime(2026, 12, day, hour, tzinfo=timezone.utc)
        for day, hour in ((3, 12), (3, 15), (3, 18), (3, 21), (4, 12), (4, 15))
    ]
    for index, _ in enumerate(PROFESSIONS):
        groups = [
            group for run in runs
            for group in _rotating_city_groups(index * 2, run)
        ]
        assert all(1 <= len(group) <= 4 for group in groups)
        assert {city for group in groups for city in group} == set(SAO_PAULO_AREA_CITIES)


def test_contextual_location_requires_evidence_and_survives_cleaning(monkeypatch) -> None:
    from datetime import datetime, timezone
    from app.config import settings
    from app.modules.cleaner import clean_unprocessed_posts
    from app.modules.crawler import CrawlStats, _ingest_search_items

    monkeypatch.setattr(settings, "gemini_api_key", "")
    db = _make_temp_db()
    stats = CrawlStats()
    original = "Quem indica um encanador para consertar o vazamento na pia?"
    base = {
        "text": original, "city": "São Paulo",
        "post_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    items = [
        {**base, "author_url": "https://www.reddit.com/r/saopaulo/comments/abc/pedido"},
        {**base, "author_url": "https://example.com/pedido"},
        {**base, "author_url": "https://example.com/outro", "post_date": None},
    ]
    inserted = _ingest_search_items(db, items, "Gemini GoogleSearch", stats, 8, 30)
    assert len(inserted) == 1
    assert stats.rejections == {"unverified_location": 1, "stale_or_undated": 1}
    raw = db.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted[0],))
    assert raw["text"] == original
    assert raw["location_evidence"] == "Reddit r/saopaulo community"
    lead = clean_unprocessed_posts(db)[0]
    assert lead["city"] == "São Paulo"
    assert lead["has_location"] == 1
    assert lead["confidence"] >= 0.75


def test_page_context_must_match_original_post_and_location(monkeypatch) -> None:
    import httpx
    from datetime import datetime, timezone
    from app.modules.crawler import CrawlStats, _ingest_search_items

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    text = "Me indiquem um eletricista para trocar o disjuntor hoje"
    evidence = "Comunidade de moradores de Guarulhos"
    url = "https://www.threads.com/@cliente/post/abc"
    item = {
        "text": text, "city": "Guarulhos", "post_date": today,
        "author_url": url, "location_evidence_url": url, "location_evidence": evidence,
    }
    monkeypatch.setattr(
        "app.modules.crawler.httpx.get",
        lambda *args, **kwargs: httpx.Response(200, text=f"<p>{evidence}</p><p>{text}</p>{today}"),
    )
    db = _make_temp_db()
    stats = CrawlStats()
    assert len(_ingest_search_items(db, [item], "Threads", stats, 8, 30)) == 1
    assert stats.by_city["Guarulhos"]["inserted"] == 1
    monkeypatch.setattr(
        "app.modules.crawler.httpx.get",
        lambda *args, **kwargs: httpx.Response(200, text=f"<p>{text}</p>{today}"),
    )
    assert _ingest_search_items(db, [item], "Threads", stats, 8, 30) == []
    assert stats.rejections["unverified_location"] == 1


def test_broader_intent_keeps_ads_and_chatter_out() -> None:
    from app.modules.crawler import _matches_sp_service_request, _expanded_bluesky_queries

    assert _matches_sp_service_request("Socorro, preciso resolver um vazamento na pia em Osasco")
    assert _matches_sp_service_request("Me indiquem alguém para trocar disjuntor em Guarulhos")
    assert not _matches_sp_service_request("Eletricista em Osasco, solicite orçamento para sua casa")
    assert not _matches_sp_service_request("Meu vizinho é encanador em São Paulo")
    assert not _matches_sp_service_request("Me indiquem um restaurante americano em São Paulo")
    assert _matches_sp_service_request("Preciso consertar os canos em Guarulhos")
    queries = {query for query, _ in _expanded_bluesky_queries()}
    assert "vazamento na pia" in queries
    assert "encanador" in queries


def test_source_duplicates_and_http_errors_are_reported(monkeypatch) -> None:
    import httpx
    from app.models import RawPostIn
    from app.modules.crawler import CrawlStats, _ingest_candidate, crawl_bluesky_saopaulo

    db = _make_temp_db()
    stats = CrawlStats()
    post = RawPostIn(
        source="Gemini", text="Preciso de encanador em Osasco urgente",
        author_url="https://www.reddit.com/r/saopaulo/comments/test/pedido",
    )
    assert _ingest_candidate(db, post, stats)
    post.source = "Reddit"
    assert _ingest_candidate(db, post, stats) is None
    assert stats.inserted == 1
    assert stats.duplicates == 1
    monkeypatch.setattr(
        "app.modules.crawler.httpx.get", lambda *args, **kwargs: httpx.Response(403),
    )
    blocked = CrawlStats()
    assert crawl_bluesky_saopaulo(db, stats=blocked) == []
    assert blocked.http_statuses["403"] == blocked.requests
    assert blocked.errors[0] == "Bluesky: HTTP 403"
    assert any("circuit-open" in e for e in blocked.errors[1:])


def test_public_web_search_indexes_only_fresh_dated_requests(monkeypatch) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.config import PROFESSIONS, settings
    from app.modules.crawler import CrawlStats, crawl_public_web_requests

    previous_brave = settings.brave_search_api_key
    previous_serper = settings.serper_api_key
    settings.brave_search_api_key = ""
    settings.serper_api_key = "test-serper-key"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    calls = []

    def fake_post(url, **kwargs):
        query = kwargs["json"]["q"]
        calls.append(query)
        if "site:facebook.com" in query:
            results = []
        elif '"encanador"' in query:
            results = [
                {
                    "title": "Preciso de encanador urgente em Guarulhos",
                    "snippet": "Quem indica profissional para vazamento na pia?",
                    "link": "https://www.reddit.com/r/saopaulo/comments/public/encanador/",
                    "date": today,
                },
                {
                    "title": "Procuro encanador em Guarulhos",
                    "snippet": "Preciso consertar vazamento",
                    "link": "https://www.reddit.com/r/saopaulo/comments/old/encanador/",
                    "date": "2 days ago",
                },
                {
                    "title": "Encanador em Guarulhos - solicite orçamento",
                    "snippet": "Atendemos hoje",
                    "link": "https://www.reddit.com/r/saopaulo/comments/ad/encanador/",
                    "date": today,
                },
            ]
        else:
            results = []
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"organic": results},
        )

    monkeypatch.setattr("app.modules.crawler.httpx.post", fake_post)
    try:
        db = _make_temp_db()
        stats = CrawlStats()
        inserted = crawl_public_web_requests(db, stats=stats)
        # One query per profession plus the site:facebook.com queries.
        assert len(calls) == len(PROFESSIONS) + len(_facebook_search_queries("x"))
        assert sum("site:facebook.com" in call for call in calls) == len(_facebook_search_queries("x")) == 8
        # "2 days ago" is a usable relative date, so both genuine requests pass.
        assert len(inserted) == 2
        assert "stale_or_undated" not in stats.rejections
        assert stats.rejections["provider_ad_or_chatter"] == 1
        raw = db.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted[0],))
        assert raw["post_date"] == today
        assert raw["location_city"] == "Guarulhos"
        assert raw["source"].startswith("Public web Serper encanador")
    finally:
        settings.brave_search_api_key = previous_brave
        settings.serper_api_key = previous_serper


def test_public_web_search_falls_back_to_duckduckgo_without_api_key(monkeypatch) -> None:
    from app.config import PROFESSIONS, settings
    from app.modules.crawler import CrawlStats, _facebook_search_queries, crawl_public_web_requests

    previous_brave = settings.brave_search_api_key
    previous_serper = settings.serper_api_key
    settings.brave_search_api_key = ""
    settings.serper_api_key = ""
    monkeypatch.setattr(
        "app.modules.crawler._ddg_html_search",
        lambda query, max_results=8: [],
    )
    try:
        stats = CrawlStats()
        assert crawl_public_web_requests(_make_temp_db(), stats=stats) == []
        # Bez płatnego klucza źródło nie gaśnie: zapytania idą przez DuckDuckGo.
        assert stats.requests == len(PROFESSIONS) + len(_facebook_search_queries("x"))
        assert not any("configure BRAVE" in e for e in stats.errors)
    finally:
        settings.brave_search_api_key = previous_brave
        settings.serper_api_key = previous_serper


def test_gemini_reports_missing_grounding_instead_of_empty_search_results() -> None:
    from types import SimpleNamespace
    import pytest
    from app.modules.crawler import CrawlStats, _run_gemini_search_prompt

    interaction = SimpleNamespace(
        output_text="[]",
        model_dump=lambda **kwargs: {
            "status": "completed", "steps": [{"type": "model_output"}],
        },
    )
    client = SimpleNamespace(
        interactions=SimpleNamespace(create=lambda **kwargs: interaction),
    )
    with pytest.raises(RuntimeError, match="no Google Search query metadata"):
        _run_gemini_search_prompt("Search Guarulhos", CrawlStats(), client)


def test_cycle_report_separates_new_outcomes_from_historical_totals(monkeypatch) -> None:
    from dataclasses import asdict
    from app.modules.crawler import CrawlStats
    from app.modules.reporting import render_cycle_diagnostics, send_daily_email_report

    cycle = {
        "approved_leads": 0, "rejected_leads": [],
        "crawl_diagnostics": {"Reddit": asdict(CrawlStats(
            http_statuses={"403": 4}, errors=["Reddit: HTTP 403"],
            rejections={"stale_or_undated": 2},
        ))},
    }
    markdown = render_cycle_diagnostics(cycle)
    assert "New approved leads: **0**" in markdown
    assert "Reddit: HTTP 403" in markdown
    assert "stale_or_undated" in markdown
    delivered = {}

    def dispatch(to_email, subject, html):
        delivered["html"] = html
        return "dry_run"

    monkeypatch.setattr("app.modules.reporting._dispatch_email", dispatch)
    send_daily_email_report(_make_temp_db(), "reports@example.com", cycle=cycle)
    assert "Results from this run (not historical totals)" in delivered["html"]
    assert "Reddit: HTTP 403" in delivered["html"]


def test_search_diagnostics_reports_http_block_instead_of_no_results(monkeypatch) -> None:
    import httpx
    from run_search_diagnostics import probe_http

    monkeypatch.setattr(
        "run_search_diagnostics.httpx.get",
        lambda *args, **kwargs: httpx.Response(403, text="Forbidden"),
    )
    blocked = probe_http("https://api.bsky.app/xrpc/app.bsky.feed.searchPosts")
    assert blocked["status_code"] == 403
    assert blocked["error_preview"] == "Forbidden"
    assert "returned_items" not in blocked


def test_search_diagnostics_identifies_stale_reddit_archive(monkeypatch) -> None:
    import httpx
    from run_search_diagnostics import probe_http

    monkeypatch.setattr(
        "run_search_diagnostics.httpx.get",
        lambda *args, **kwargs: httpx.Response(200, json={"data": [{
            "title": "Procuro encanador em Guarulhos",
            "selftext": "Preciso de ajuda urgente para vazamento",
            "created_utc": 1577836800,
        }]}),
    )
    result = probe_http("https://api.pullpush.io/reddit/search/submission/")
    assert result["returned_items"] == 1
    assert result["fresh_14d"] == 0
    assert result["service_requests_in_area"] == 1


def test_whatsapp_twilio_webhook_and_group_export() -> None:
    from fastapi.testclient import TestClient
    from twilio.request_validator import RequestValidator
    import app.main as main_mod
    from app.config import settings

    main_mod.db = _make_temp_db()
    client = TestClient(main_mod.app, headers={"X-Admin-Token": "test_admin_token"})
    old_token = settings.twilio_auth_token
    old_base_url = settings.public_base_url
    settings.twilio_auth_token = "test_twilio_auth_token"
    settings.public_base_url = "https://leads.serviceapp.mobi"
    try:
        # Podpis poprawny: zapisuje surową wiadomość, ale nie uruchamia pipeline'u.
        body = "From=whatsapp%3A%2B5511998887766&ProfileName=Carla+Mendes&Body=Procuro+encanador+urgente+em+Pinheiros%2C+S%C3%A3o+Paulo+vazamento+na+pia"
        url = "https://leads.serviceapp.mobi/api/webhooks/twilio-whatsapp"
        params = {
            "From": "whatsapp:+5511998887766",
            "ProfileName": "Carla Mendes",
            "Body": "Procuro encanador urgente em Pinheiros, São Paulo vazamento na pia",
        }
        signature = RequestValidator(settings.twilio_auth_token).compute_signature(url, params)
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": signature,
        }
        r_wa = client.post("/api/webhooks/twilio-whatsapp", content=body, headers=headers)
        assert r_wa.status_code == 200
        assert "<Response></Response>" in r_wa.text
        assert "<Message>" not in r_wa.text
        raw = main_mod.db.fetch_one("SELECT * FROM raw_posts WHERE author_name = 'Carla Mendes'")
        assert raw is not None
        assert raw["author_phone"] == "+5511998887766"
        assert main_mod.db.fetch_one("SELECT COUNT(*) AS c FROM leads")["c"] == 0

        # Niepoprawny podpis -> 403 i brak zapisu.
        bad_headers = {**headers, "X-Twilio-Signature": "invalid"}
        bad = client.post(
            "/api/webhooks/twilio-whatsapp",
            content="From=whatsapp%3A%2B5511990000000&ProfileName=Fake&Body=spam",
            headers=bad_headers,
        )
        assert bad.status_code == 403
        assert main_mod.db.fetch_one("SELECT COUNT(*) AS c FROM raw_posts")["c"] == 1
    finally:
        settings.twilio_auth_token = old_token
        settings.public_base_url = old_base_url

    # 2. Import eksportu grupy WhatsApp (.txt) — pogaduszki odrzucone, zlecenie elektryka przechodzi
    sample_export = (
        "02/12/2026 09:10 - Ana: Bom dia vizinhos!\n"
        "02/12/2026 09:12 - Pedro: Alguém sabe que horas abre a padaria?\n"
        "02/12/2026 09:15 - Bruno: Pessoal, preciso de eletricista urgente em Moema, disjuntor caindo toda hora! Tel 11 98765-4321\n"
    )
    r_imp = client.post(
        "/api/import/whatsapp?group_name=Vizinhos+Moema",
        content=sample_export,
        headers={"Content-Type": "text/plain", "X-Admin-Token": "test_admin_token"},
    )
    assert r_imp.status_code == 200
    data = r_imp.json()
    assert data["import"]["total_messages_parsed"] == 3
    assert data["import"]["chatter_ignored"] == 2
    assert data["import"]["service_requests_ingested"] == 1
    # Pipeline przetwarza również wcześniejszą, poprawnie podpisaną wiadomość
    # webhookową zapisaną jako raw_post; sam webhook nie uruchomił pipeline.
    assert data["pipeline"]["approved_leads"] == 2
    assert data["pipeline"]["cleaned_leads"] == 2


def test_facebook_meta_webhook_verify_and_auto_ingest() -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.config import settings

    main_mod.db = _make_temp_db()
    client = TestClient(main_mod.app, headers={"X-Admin-Token": "test_admin_token"})

    # 1. Meta GET verification challenge
    r_ver = client.get(
        f"/api/webhooks/facebook?hub.mode=subscribe&hub.verify_token={settings.meta_webhook_verify_token}&hub.challenge=CHALLENGE_123"
    )
    assert r_ver.status_code == 200
    assert r_ver.text == "CHALLENGE_123"

    # 2. Automatic POST from Facebook Page / Lead Ad
    fb_payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "message": "Preciso de chaveiro 24h urgente na Av. Paulista, São Paulo! Chave quebrou na fechadura.",
                            "from": {"name": "Lucas Prado"},
                            "phone_number": "+55 11 99111-2233",
                            "permalink_url": "https://facebook.com/post/999",
                        }
                    }
                ]
            }
        ]
    }
    r_post = client.post("/api/webhooks/facebook", json=fb_payload, headers={"X-Admin-Token": "test_admin_token"})
    assert r_post.status_code == 200
    body = r_post.json()
    assert body["ingested"] == 1
    assert body["pipeline"]["approved_leads"] == 1
    assert len(body["pipeline"]["emails_sent"]) == 3


def test_word_truncation_and_prod_no_fake_seed_and_sync_lead() -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.config import settings
    from app.modules.reporting import _truncate_words

    # 1. Word-boundary truncation
    sample = "Transporte e içamento de cama king size por fora da casa em Vila Santa Catarina pois não passa na escada"
    cut = _truncate_words(sample, max_len=90)
    assert cut == "Transporte e içamento de cama king size por fora da casa em Vila Santa Catarina pois não..."

    # 2. run_full_cycle must NOT seed fake providers when dry_run=False
    db = _make_temp_db()
    prev_dry_run = settings.dry_run
    settings.dry_run = False
    try:
        res = run_full_cycle(db, load_demo=False, crawl_reddit=False)
        assert res["providers_seeded"] == 0
        assert db.fetch_one("SELECT COUNT(*) as c FROM providers")["c"] == 0
    finally:
        settings.dry_run = prev_dry_run

    # 3. POST /api/sync/lead stores GitHub Actions lead in AWS DB for /buy and /success
    main_mod.db = _make_temp_db()
    client = TestClient(main_mod.app, headers={"X-Admin-Token": "test_admin_token"})
    sync_payload = {
        "lead_id": "lead_gh_sync_1",
        "raw_post_id": "raw_gh_sync_1",
        "service_category": "mudancas_frete",
        "service_detail": "Transporte e içamento de cama king size em Vila Santa Catarina",
        "city": "São Paulo",
        "neighborhood": "Vila Santa Catarina",
        "estimated_value_brl": 350,
        "author_name": "Mariana Silva",
        "author_phone": "+55 11 98888-7777",
        "status": "sent",
    }
    prev_token = settings.cron_sync_token
    settings.cron_sync_token = "test_sync_token"
    try:
        r_sync = client.post("/api/sync/lead", json=sync_payload, headers={"X-Sync-Token": "test_sync_token"})
        assert r_sync.status_code == 200
        assert r_sync.json()["synced"] is True
    finally:
        settings.cron_sync_token = prev_token

    r_buy = client.get("/lead/lead_gh_sync_1/buy")
    assert r_buy.status_code == 200
    assert "Vila Santa Catarina" in r_buy.text

    r_paid = client.post("/lead/lead_gh_sync_1/checkout")
    assert r_paid.status_code == 200
    assert "Mariana Silva" in r_paid.text
    assert "+55 11 98888-7777" in r_paid.text


def test_sync_lead_requires_cron_sync_token() -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.config import settings

    main_mod.db = _make_temp_db()
    client = TestClient(main_mod.app, headers={"X-Admin-Token": "test_admin_token"})
    payload = {
        "lead_id": "lead_sync_auth_1",
        "raw_post_id": "raw_sync_auth_1",
        "service_category": "eletricista",
        "service_detail": "Troca de disjuntor em Moema",
        "city": "São Paulo",
        "neighborhood": "Moema",
        "estimated_value_brl": 280,
        "author_name": "Carlos Souza",
        "author_phone": "+55 11 97777-6666",
        "status": "sent",
    }

    prev_token = settings.cron_sync_token
    settings.cron_sync_token = "test_secret_sync_token_123"
    try:
        settings.cron_sync_token = ""
        r_unconfigured = client.post("/api/sync/lead", json=payload)
        assert r_unconfigured.status_code == 503
        settings.cron_sync_token = "test_secret_sync_token_123"
        r_missing = client.post("/api/sync/lead", json=payload)
        assert r_missing.status_code == 403

        r_wrong = client.post(
            "/api/sync/lead",
            json=payload,
            headers={"X-Sync-Token": "wrong_token"},
        )
        assert r_wrong.status_code == 403

        r_valid = client.post(
            "/api/sync/lead",
            json=payload,
            headers={"X-Sync-Token": "test_secret_sync_token_123"},
        )
        assert r_valid.status_code == 200
        assert r_valid.json()["synced"] is True
        assert r_valid.json()["lead_id"] == "lead_sync_auth_1"
    finally:
        settings.cron_sync_token = prev_token


def test_bluesky_crawler_filters_news_and_ingests_sp_lead(monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from app.modules.crawler import crawl_bluesky_saopaulo

    db = _make_temp_db()
    yesterday_iso = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT14:00:00Z")

    mock_posts = [
        {
            "uri": "at://did:plc:abc/app.bsky.feed.post/3test123",
            "author": {"handle": "marianazzz.bsky.social", "displayName": "Mariana"},
            "record": {
                "text": "INDICASKY Alguém tem encanador firmeza na cidade de SP para indicar?",
                "createdAt": yesterday_iso,
                "langs": ["pt"],
            },
        },
        {
            "uri": "at://did:plc:bot1/app.bsky.feed.post/3news123",
            "author": {"handle": "g1-bot-rss.adilson.net.br", "displayName": "G1 Bot"},
            "record": {
                "text": "Alguém indica? Pedreiro sofre acidente em obra na zona sul de SP hoje",
                "createdAt": yesterday_iso,
                "langs": ["pt"],
            },
            "embed": {"external": {"uri": "https://g1.globo.com/sp/sao-paulo/noticia/2026/12/01/x.ghtml"}},
        },
        {
            "uri": "at://did:plc:old1/app.bsky.feed.post/3old123",
            "author": {"handle": "antigo.bsky.social", "displayName": "Antigo"},
            "record": {
                "text": "Preciso de eletricista em São Paulo urgente hoje!",
                "createdAt": "2024-01-10T12:00:00Z",
                "langs": ["pt"],
            },
        },
        {
            "uri": "at://did:plc:rio1/app.bsky.feed.post/3rio123",
            "author": {"handle": "carioca.bsky.social", "displayName": "Carioca"},
            "record": {
                "text": "Alguém indica eletricista no Rio de Janeiro? Preciso para amanhã",
                "createdAt": yesterday_iso,
                "langs": ["pt"],
            },
        },
        {
            "uri": "at://did:plc:promo1/app.bsky.feed.post/3promo123",
            "author": {"handle": "promo.bsky.social", "displayName": "Promo"},
            "record": {
                "text": "Pessoal de SP, se estiverem precisando de eletricista, eu recomendo a Eletrica XYZ",
                "createdAt": yesterday_iso,
                "langs": ["pt"],
            },
        },
    ]

    class FakeResp:
        status_code = 200

        def json(self):
            return {"posts": mock_posts}

    def fake_get(*args, **kwargs):
        return FakeResp()

    monkeypatch.setattr("app.modules.crawler.httpx.get", fake_get)

    inserted = crawl_bluesky_saopaulo(db, max_age_days=14)
    assert len(inserted) == 1

    row = db.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted[0],))
    assert row is not None
    assert row["author_name"] == "Mariana"
    assert row["author_url"] == "https://bsky.app/profile/marianazzz.bsky.social/post/3test123"
    assert row["source"].startswith("Bluesky SP")


def test_expanded_reddit_crawler_multi_subreddit_and_pullpush_fallback(monkeypatch) -> None:
    import time
    from app.config import settings
    from app.modules.crawler import crawl_public_reddit_saopaulo

    now_ts = time.time()
    recent_ts = now_ts - 86400
    stale_ts = now_ts - (60 * 86400)

    prev_cid = settings.reddit_client_id
    prev_csec = settings.reddit_client_secret
    settings.reddit_client_id = ""
    settings.reddit_client_secret = ""

    try:
        # Part A: public JSON multi-subreddit (`r/saopaulo`, `r/expats`, `r/brasil`)
        db_a = _make_temp_db()

        class RespJSON:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        def fake_get_direct(url, **kwargs):
            if "/r/saopaulo/new" in url:
                return RespJSON(
                    200,
                    {
                        "data": {
                            "children": [
                                {
                                    "data": {
                                        "id": "sp_plumber_1",
                                        "subreddit": "saopaulo",
                                        "title": "Preciso de encanador urgente",
                                        "selftext": "Alguém indica encanador em Pinheiros? Cano estourou hoje.",
                                        "author": "paulistano_1",
                                        "permalink": "/r/saopaulo/comments/abc1/preciso_encanador/",
                                        "created_utc": recent_ts,
                                    }
                                },
                                {
                                    "data": {
                                        "id": "sp_old_1",
                                        "subreddit": "saopaulo",
                                        "title": "Preciso de eletricista urgente",
                                        "selftext": "Post antigo de 60 dias atrás em Moema",
                                        "author": "old_user",
                                        "permalink": "/r/saopaulo/comments/old1/antigo/",
                                        "created_utc": stale_ts,
                                    }
                                },
                            ]
                        }
                    },
                )
            if "/r/expats/new" in url:
                return RespJSON(
                    200,
                    {
                        "data": {
                            "children": [
                                {
                                    "data": {
                                        "id": "exp_sp_1",
                                        "subreddit": "expats",
                                        "title": "Looking for English speaking electrician in São Paulo",
                                        "selftext": "Anyone recommend an electrician near Jardins?",
                                        "author": "expat_john",
                                        "permalink": "/r/expats/comments/exp1/electrician_sp/",
                                        "created_utc": recent_ts,
                                    }
                                }
                            ]
                        }
                    },
                )
            if "/r/brasil/new" in url:
                return RespJSON(
                    200,
                    {
                        "data": {
                            "children": [
                                {
                                    "data": {
                                        "id": "br_cwb_1",
                                        "subreddit": "brasil",
                                        "title": "Alguém indica eletricista em Curitiba?",
                                        "selftext": "Preciso para apartamento no Centro de Curitiba.",
                                        "author": "curitibano",
                                        "permalink": "/r/brasil/comments/br1/cwb/",
                                        "created_utc": recent_ts,
                                    }
                                }
                            ]
                        }
                    },
                )
            return RespJSON(200, {"data": {"children": []}})

        monkeypatch.setattr("app.modules.crawler.httpx.get", fake_get_direct)
        inserted_a = crawl_public_reddit_saopaulo(db_a, max_age_days=14)
        assert len(inserted_a) == 2

        rows_a = db_a.fetch_all("SELECT source, language, author_name FROM raw_posts ORDER BY source")
        assert {r["source"] for r in rows_a} == {"Reddit r/expats", "Reddit r/saopaulo"}
        expat_row = [r for r in rows_a if r["source"] == "Reddit r/expats"][0]
        assert expat_row["language"] == "en"

        # Part B: PullPush fallback when www.reddit.com returns 403
        db_b = _make_temp_db()

        def fake_get_fallback(url, **kwargs):
            if "www.reddit.com" in url:
                return RespJSON(403, {})
            if "api.pullpush.io" in url:
                params = kwargs.get("params") or {}
                if params.get("subreddit") == "saopaulo" and params.get("q") == "eletricista":
                    return RespJSON(
                        200,
                        {
                            "data": [
                                {
                                    "id": "pp_sp_1",
                                    "subreddit": "saopaulo",
                                    "title": "Alguém indica eletricista em Moema SP?",
                                    "selftext": "Preciso trocar disjuntor hoje",
                                    "author": "moema_resident",
                                    "permalink": "/r/saopaulo/comments/pp1/eletricista/",
                                    "created_utc": recent_ts,
                                }
                            ]
                        },
                    )
                return RespJSON(200, {"data": []})
            return RespJSON(404, {})

        monkeypatch.setattr("app.modules.crawler.httpx.get", fake_get_fallback)
        # PullPush queries rotate by UTC hour; pin them so this test does
        # not depend on the time of day it runs.
        monkeypatch.setattr(
            "app.modules.crawler._REDDIT_PULLPUSH_QUERIES",
            (("saopaulo", "eletricista"),),
        )
        inserted_b = crawl_public_reddit_saopaulo(db_b, max_age_days=14)
        assert len(inserted_b) == 1
        row_b = db_b.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted_b[0],))
        assert row_b is not None
        assert row_b["author_url"].startswith("https://reddit.com/")
        assert row_b["source"] == "Reddit r/saopaulo"
    finally:
        settings.reddit_client_id = prev_cid
        settings.reddit_client_secret = prev_csec


def test_threads_crawler_brave_and_serper_backends(monkeypatch) -> None:
    from datetime import datetime, timezone
    from app.config import settings
    from app.modules.crawler import crawl_threads_saopaulo

    prev_brave = settings.brave_search_api_key
    prev_serper = settings.serper_api_key
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    class RespJSON:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    try:
        # Part A: Brave Search API
        db_brave = _make_temp_db()
        settings.brave_search_api_key = "test_brave_key"
        settings.serper_api_key = ""

        def fake_brave_get(url, **kwargs):
            return RespJSON(
                200,
                {
                    "web": {
                        "results": [
                            {
                                "title": "Post de @joao_sp no Threads",
                                "description": "Alguém indica eletricista urgente em Pinheiros, São Paulo?",
                                "url": "https://www.threads.com/@joao_sp/post/1",
                                "age": today,
                            },
                            {
                                "title": "Not threads domain",
                                "description": "Alguém indica eletricista urgente em Pinheiros, São Paulo?",
                                "url": "https://example.com/blog/eletricista",
                            },
                            {
                                "title": "Promo @empresa",
                                "description": "Preciso de cliente em SP, faço orçamento grátis de eletricista",
                                "url": "https://www.threads.com/@empresa/post/2",
                            },
                        ]
                    }
                },
            )

        monkeypatch.setattr("app.modules.crawler.httpx.get", fake_brave_get)
        inserted_brave = crawl_threads_saopaulo(db_brave, max_age_days=14)
        assert len(inserted_brave) == 1
        row_brave = db_brave.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted_brave[0],))
        assert row_brave is not None
        assert row_brave["source"].startswith("Threads SP (Brave)")
        assert row_brave["author_name"] == "@joao_sp"

        # Part B: Serper.dev API
        db_serper = _make_temp_db()
        settings.brave_search_api_key = ""
        settings.serper_api_key = "test_serper_key"

        def fake_serper_post(url, **kwargs):
            return RespJSON(
                200,
                {
                    "organic": [
                        {
                            "title": "Post de @maria_sp no Threads",
                            "snippet": "Preciso de encanador em Moema, São Paulo hoje urgente!",
                            "link": "https://www.threads.net/@maria_sp/post/9",
                            "date": today,
                        },
                        {
                            "title": "Post Rio",
                            "snippet": "Preciso de encanador no Rio de Janeiro hoje",
                            "link": "https://www.threads.net/@carioca/post/10",
                        },
                    ]
                },
            )

        monkeypatch.setattr("app.modules.crawler.httpx.post", fake_serper_post)
        inserted_serper = crawl_threads_saopaulo(db_serper, max_age_days=14)
        assert len(inserted_serper) == 1
        row_serper = db_serper.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted_serper[0],))
        assert row_serper is not None
        assert row_serper["source"].startswith("Threads SP (Serper)")
        assert row_serper["author_name"] == "@maria_sp"
    finally:
        settings.brave_search_api_key = prev_brave
        settings.serper_api_key = prev_serper


def test_cleaner_recognizes_sp_abbreviation_and_rejects_company_ads() -> None:
    from app.modules.cleaner import _clean_with_heuristic

    req_sp = _clean_with_heuristic("INDICASKY Alguém tem encanador firmeza na cidade de SP para indicar?")
    assert req_sp.has_location is True
    assert req_sp.city == "São Paulo"
    assert req_sp.service_category == "encanador"
    assert req_sp.is_buy_intent is True
    assert req_sp.is_spam is False

    ad_vet = _clean_with_heuristic(
        "Quando o veterinário indica oxigênio em casa, a Oxigênio 24 horas aluga o equipamento"
    )
    assert ad_vet.is_spam is True
    assert ad_vet.is_buy_intent is False

    chatter = _clean_with_heuristic("Preciso ter como pagar a conta de luz de um ar condicionado em SP")
    assert chatter.is_buy_intent is False

    other_city = _clean_with_heuristic("Alguém indica eletricista no Centro de Curitiba?")
    assert other_city.has_location is False
















def test_urgency_word_with_service_and_location_passes_intent_filter() -> None:
    from app.modules.crawler import _matches_sp_service_request

    # Service + SP+50 km location + urgency/intent word is enough now.
    assert _matches_sp_service_request("Encanador urgente em Osasco")
    assert _matches_sp_service_request("Chaveiro hoje em Guarulhos")
    assert _matches_sp_service_request("Eletricista agora em Santo André")
    assert _matches_sp_service_request("Quem indica pintor em Mauá?")
    # Still no service term / no location / provider ad -> rejected.
    assert not _matches_sp_service_request("Urgente hoje em Osasco, me ajudem")
    assert not _matches_sp_service_request("Encanador urgente no Rio de Janeiro")
    assert not _matches_sp_service_request(
        "Encanador em Osasco hoje, solicite orçamento, atendemos em toda a região"
    )


def test_crawler_limits_and_matching_radius_defaults() -> None:
    import inspect

    from app.config import settings
    from app.modules.crawler import (
        crawl_free_web_saopaulo,
        crawl_gemini_google_search_saopaulo,
        crawl_public_reddit_saopaulo,
        crawl_public_web_requests,
    )

    assert inspect.signature(crawl_gemini_google_search_saopaulo).parameters[
        "max_per_profession"
    ].default == 20
    assert inspect.signature(crawl_public_reddit_saopaulo).parameters["limit"].default == 50
    assert inspect.signature(crawl_public_web_requests).parameters[
        "max_results_per_query"
    ].default == 20
    assert inspect.signature(crawl_free_web_saopaulo).parameters[
        "max_per_profession"
    ].default == 12
    assert settings.max_distance_km == 25.0


def test_undated_fresh_source_result_kept_at_lower_confidence(monkeypatch) -> None:
    from app.config import settings
    from app.modules.cleaner import clean_unprocessed_posts
    from app.modules.crawler import CrawlStats, _exact_search_date, _ingest_search_items

    assert _exact_search_date("2 days ago")
    assert _exact_search_date("há 3 dias")
    assert _exact_search_date("ontem")

    monkeypatch.setattr(settings, "gemini_api_key", "")
    db = _make_temp_db()
    stats = CrawlStats()
    item = {
        "text": "Preciso de encanador urgente em Guarulhos para vazamento na pia",
        "city": "Guarulhos",
        "post_date": None,
        "author_url": "https://www.facebook.com/groups/exemplo/posts/123",
    }
    # Without indicated source freshness an undated result is still dropped...
    assert _ingest_search_items(db, [item], "Public web", stats, 20, 14) == []
    assert stats.rejections["stale_or_undated"] == 1
    # ...but with a freshness window it is kept, undated, at capped confidence.
    inserted = _ingest_search_items(
        db, [item], "Public web", stats, 20, 14, allow_undated=True,
    )
    assert len(inserted) == 1
    raw = db.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (inserted[0],))
    assert raw["post_date"] == ""
    lead = clean_unprocessed_posts(db)[0]
    assert lead["has_location"] == 1
    assert 0.65 <= lead["confidence"] <= 0.70


def test_located_lead_passes_at_055_confidence() -> None:
    from app.modules.verifier import verify_lead

    db = _make_temp_db()
    lead = {
        "lead_id": "lead_conf_test",
        "is_spam": 0,
        "is_buy_intent": 1,
        "service_category": "encanador",
        "city": "Guarulhos",
        "has_location": 1,
        "confidence": 0.70,
        "estimated_value_brl": 350,
        "author_url": "",
    }
    assert verify_lead(db, lead) == (True, "ok")
    assert verify_lead(db, {**lead, "confidence": 0.60}) == (True, "ok")
    assert verify_lead(db, {**lead, "confidence": 0.50})[0] is False


def test_matcher_uses_neighbouring_cities_within_25_km() -> None:
    from app.config import SAO_PAULO_AREA_CITIES

    db = _make_temp_db()
    for provider_id, city in (
        ("prov_osasco", "Osasco"),          # ~17 km from central São Paulo
        ("prov_mogi", "Mogi das Cruzes"),   # >25 km away
    ):
        lat, lng = SAO_PAULO_AREA_CITIES[city]
        db.upsert_provider({
            "provider_id": provider_id,
            "name": f"Encanador {city}",
            "email": f"{provider_id}@example.com",
            "service_category": "encanador",
            "city": city,
            "lat": lat,
            "lng": lng,
            "languages": ["pt"],
        })
    lead = {
        "lead_id": "lead_match_test",
        "service_category": "encanador",
        "city": "São Paulo",
        "lat": -23.5505,
        "lng": -46.6333,
        "language": "pt",
    }
    matched = match_providers_for_lead(db, lead)
    assert [m["provider_id"] for m in matched] == ["prov_osasco"]
    assert matched[0]["distance_km"] <= 25.0


def test_report_shows_last_24h_next_to_historical_totals() -> None:
    from app.modules.reporting import collect_report_metrics, render_markdown_report

    db = _make_temp_db()
    run_full_cycle(db, load_demo=True, crawl_reddit=False)
    metrics = collect_report_metrics(db)
    assert metrics["last_24h"]["raw_posts"] == metrics["raw_total"] == 9
    assert metrics["last_24h"]["leads"]["approved"] == metrics["leads"]["approved"]
    assert metrics["last_24h"]["emails"]["total_sent"] == metrics["emails"]["total_sent"]
    md = render_markdown_report(db)
    assert "| Metric | Last 24h | All time |" in md


def test_personal_provider_email_is_not_rejected() -> None:
    from app.modules.provider_discovery import extract_public_email_from_html

    assert extract_public_email_from_html(
        '<a href="mailto:joao.eletricista@gmail.com">contato</a>'
    ) == "joao.eletricista@gmail.com"
    assert extract_public_email_from_html("maria.diarista@hotmail.com") == (
        "maria.diarista@hotmail.com"
    )


def test_verify_email_mx_accepts_personal_and_rejects_no_mx(monkeypatch) -> None:
    from app.modules import provider_discovery as pd

    pd._MX_CACHE.clear()
    answers = {
        ("gmail.com", "MX"): [{"data": "5 gmail-smtp-in.l.google.com."}],
        ("no-mail.example.org", "MX"): [],
        ("no-mail.example.org", "A"): [],
    }
    monkeypatch.setattr(
        pd, "_dns_records", lambda domain, rtype: answers.get((domain, rtype), []),
    )
    assert pd.verify_email_mx("joao.eletricista@gmail.com") is True
    assert pd.verify_email_mx("contato@no-mail.example.org") is False
    assert pd.verify_email_mx("not-an-email") is False
    pd._MX_CACHE.clear()


def test_on_demand_provider_search_saves_mx_verified_provider(monkeypatch) -> None:
    from app.config import settings
    from app.modules import provider_discovery as pd

    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "brave_search_api_key", "")
    monkeypatch.setattr(settings, "serper_api_key", "")
    queries = []

    def fake_search(query, max_results=8):
        queries.append(query)
        if "contato email" in query and "Osasco" in query:
            return [
                {
                    "url": "https://encanador-osasco.example-site.com.br",
                    "title": "Encanador Osasco - João",
                    "snippet": "Atendimento urgente, contato joao.encanador@gmail.com",
                },
                {
                    "url": "https://sem-email.example-site.com.br",
                    "title": "Encanador sem e-mail",
                    "snippet": "Ligue agora",
                },
            ]
        return []

    monkeypatch.setattr(pd, "_search_provider_web", fake_search)
    monkeypatch.setattr(pd, "fetch_public_email_from_website", lambda url, timeout=4.0: None)
    monkeypatch.setattr(pd, "verify_email_mx", lambda email: email.endswith("@gmail.com"))

    db = _make_temp_db()
    lead = {
        "lead_id": "lead_ondemand_1",
        "service_category": "encanador",
        "city": "Osasco",
        "neighborhood": "",
        "lat": -23.5324,
        "lng": -46.7916,
        "language": "pt",
    }
    result = pd.discover_providers_for_lead(db, lead, max_queries=2, target=1)
    assert result["queries_used"] == 1  # stops once target reached
    assert len(result["saved"]) == 1
    assert result["saved"][0]["email"] == "joao.encanador@gmail.com"
    stored = db.fetch_one(
        "SELECT * FROM providers WHERE email = ?", ("joao.encanador@gmail.com",),
    )
    assert stored is not None
    assert stored["city"] == "Osasco"
    assert stored["provider_source"] == "on_demand_web_search"
    # Second time the provider is already in the database: no duplicate save.
    again = pd.discover_providers_for_lead(db, lead, max_queries=2, target=1)
    assert again["saved"] == []
    assert again["skipped_existing"] == 1
    assert again["queries_used"] <= 2


def test_pipeline_searches_internet_when_lead_has_no_db_match(monkeypatch) -> None:
    from app.config import settings
    from app.modules import provider_discovery as pd
    from app.modules.crawler import ingest_raw_post
    from app.models import RawPostIn

    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "dry_run", True)
    monkeypatch.setattr(
        pd, "_search_provider_web",
        lambda query, max_results=8: [{
            "url": "https://chaveiro-guarulhos.example-site.com.br",
            "title": "Chaveiro Guarulhos 24h",
            "snippet": "Contato: chaveiro.guarulhos@hotmail.com",
        }],
    )
    monkeypatch.setattr(pd, "verify_email_mx", lambda email: True)

    db = _make_temp_db()  # empty provider base: no database match possible
    ingest_raw_post(db, RawPostIn(
        source="Test",
        text="Preciso de chaveiro urgente em Guarulhos, chave quebrou na fechadura",
        author_name="Cliente",
        author_url="https://www.facebook.com/groups/exemplo/posts/999",
        language="pt",
        location_city="Guarulhos",
        post_date="2026-12-13",
    ))
    result = run_full_cycle(db, ensure_seed_providers=False)
    assert result["approved_leads"] == 1
    assert result["providers_discovered"] == 1
    assert result["provider_search"][0]["queries_used"] <= (
        settings.provider_search_max_queries_per_lead
    )
    # Offer goes out through the normal sender, still in DRY_RUN.
    assert len(result["emails_sent"]) == 1
    assert result["emails_sent"][0]["delivery_mode"] == "dry_run"
    provider = db.fetch_one(
        "SELECT * FROM providers WHERE email = ?", ("chaveiro.guarulhos@hotmail.com",),
    )
    assert provider is not None


def test_scheduled_run_enables_free_and_public_web(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.config import settings
    from run_agent import _resolve_crawler_flags

    scheduled = SimpleNamespace(
        gemini_search=True, google_news_rss=True, bluesky=True, threads=True,
        reddit=True, public_web_search=None, free_web=None,
    )
    monkeypatch.setattr(settings, "brave_search_api_key", "")
    monkeypatch.setattr(settings, "serper_api_key", "")
    # Free web needs no key; public web stays off without Brave/Serper.
    assert _resolve_crawler_flags(scheduled) == (False, True)
    monkeypatch.setattr(settings, "serper_api_key", "test-key")
    assert _resolve_crawler_flags(scheduled) == (True, True)
    # Explicit opt-outs win.
    scheduled.public_web_search = False
    scheduled.free_web = False
    assert _resolve_crawler_flags(scheduled) == (False, False)


def test_lead_offers_sent_from_new_lead_address(monkeypatch) -> None:
    from app.config import settings
    from app.modules import sender

    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"id": "msg_test"}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(json or {})
        return FakeResponse()

    monkeypatch.setattr(settings, "email_provider", "resend")
    monkeypatch.setattr(settings, "resend_api_key", "test-key")
    monkeypatch.setattr(sender.httpx, "post", fake_post)
    mode, _ = sender._dispatch_email_with_id(
        "provider@example.com", "Novo pedido", "<p>oi</p>",
        from_address=settings.lead_email_from,
    )
    assert mode == "resend"
    assert "new.lead@serviceapp.mobi" in captured["from"]
    assert captured["reply_to"] == "office@serviceapp.mobi"
