from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, urlparse

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from twilio.request_validator import RequestValidator

from app.config import PROFESSIONS, settings
from app.database import Database, utc_now_iso
from app.models import ProviderIn, RawPostIn
from app.modules.aws_sync import push_event_to_aws_webservice, sync_providers_from_aws_webservice
from app.modules.cleaner import test_clean_single_text
from app.modules.crawler import ingest_raw_post, seed_sao_paulo_providers
from app.modules.email_verification import handle_resend_event
from app.modules.payments import (
    create_stripe_checkout_session,
    parse_stripe_event,
    verify_stripe_checkout_session,
    verify_stripe_webhook_signature,
)
from app.modules.provider_discovery import discover_providers_free_web
from app.modules.sender import _dispatch_email, render_email_step
from app.modules.whatsapp_ingest import (
    import_whatsapp_group_export,
    ingest_twilio_whatsapp_message,
)
from app.pipeline import run_followup_sequence, run_full_cycle

app = FastAPI(
    title="ServiceApp Lead Agent — São Paulo Pilot",
    version="0.1.0",
    description="5-modułowy Agent AI (Crawler -> Cleaner -> Matcher -> Verifier -> Sender) dla 5 zawodów w São Paulo.",
)

db = Database()


def require_admin(request: Request) -> None:
    """Fail-closed guard for private operational and personal-data API routes."""
    expected = settings.admin_api_token
    if not expected:
        raise HTTPException(status_code=503, detail="Admin API is not configured")
    supplied = request.headers.get("X-Admin-Token", "")
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=403, detail="Invalid admin token")

# 1x1 transparent GIF do śledzenia otwarć maila
TRANSPARENT_GIF = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)


@app.get("/api/stats", dependencies=[Depends(require_admin)])
def get_stats() -> Dict[str, Any]:
    raw_count = db.fetch_one("SELECT COUNT(*) as c FROM raw_posts")["c"]
    leads_by_status = db.fetch_all(
        "SELECT status, COUNT(*) as count FROM leads GROUP BY status"
    )
    leads_by_category = db.fetch_all(
        "SELECT service_category, COUNT(*) as count FROM leads GROUP BY service_category"
    )
    providers_count = db.fetch_one("SELECT COUNT(*) as c FROM providers")["c"]
    emails_summary = db.fetch_one(
        """
        SELECT
            COUNT(*) as total_sent,
            COALESCE(SUM(opened), 0) as opened,
            COALESCE(SUM(clicked_buy), 0) as clicked_buy,
            COALESCE(SUM(clicked_download), 0) as clicked_download,
            COALESCE(SUM(unsubscribed), 0) as unsubscribed
        FROM sent_emails
        """
    )
    ab_stats = db.fetch_all(
        """
        SELECT
            subject_version,
            COUNT(*) as sent,
            COALESCE(SUM(opened), 0) as opened,
            COALESCE(SUM(clicked_buy), 0) as clicked_buy,
            COALESCE(SUM(clicked_download), 0) as clicked_download
        FROM sent_emails
        WHERE sequence_step = 1
        GROUP BY subject_version
        ORDER BY subject_version
        """
    )
    return {
        "mode": "DRY_RUN" if settings.dry_run else "PRODUCTION",
        "city": settings.default_city,
        "download_url": settings.serviceapp_download_url,
        "gemini_enabled": bool(settings.gemini_api_key),
        "raw_posts": raw_count,
        "providers": providers_count,
        "leads_by_status": leads_by_status,
        "leads_by_category": leads_by_category,
        "emails": emails_summary,
        "ab_test": ab_stats,
    }


@app.post("/api/seed-providers", dependencies=[Depends(require_admin)])
def api_seed_providers() -> Dict[str, Any]:
    count = seed_sao_paulo_providers(db)
    return {"seeded": count, "city": "São Paulo", "professions": list(PROFESSIONS.keys())}


@app.post("/api/ingest", dependencies=[Depends(require_admin)])
def api_ingest_post(post: RawPostIn, run_pipeline: bool = True) -> Dict[str, Any]:
    res = ingest_raw_post(db, post)
    cycle = run_full_cycle(db, load_demo=False, crawl_reddit=False) if run_pipeline else None
    return {"ingest": res, "pipeline": cycle}


@app.post("/api/sync/lead")
async def api_sync_lead(request: Request) -> Dict[str, Any]:
    """
    Synchronizuje lead utworzony na GitHub Actions cron do bazy produkcyjnej na AWS,
    dzięki czemu strony /lead/{id}/buy i /lead/{id}/success zawsze znajdują ten lead.
    """
    if not settings.cron_sync_token:
        raise HTTPException(status_code=503, detail="Lead sync is not configured")
    token = (request.headers.get("x-sync-token") or "").strip()
    if not token or not hmac.compare_digest(token, settings.cron_sync_token):
        raise HTTPException(status_code=403, detail="Invalid X-Sync-Token")

    data = await request.json()
    lead_id = str(data.get("lead_id") or "").strip()
    if not lead_id:
        raise HTTPException(status_code=400, detail="Missing lead_id")

    raw_post_id = str(data.get("raw_post_id") or f"raw_sync_{lead_id}").strip()
    service_detail = str(data.get("service_detail") or "").strip()
    created_at = str(data.get("created_at") or utc_now_iso())

    db.execute(
        """
        INSERT OR IGNORE INTO raw_posts (
            id, source, text, author_name, author_url, author_phone, found_at, language, processed
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            raw_post_id,
            str(data.get("source") or "GitHub Actions Sync"),
            service_detail or "Synced lead",
            str(data.get("author_name") or "Cliente SP"),
            str(data.get("author_url") or ""),
            str(data.get("author_phone") or ""),
            created_at,
            str(data.get("language") or "pt"),
        ),
    )

    db.execute(
        """
        INSERT OR IGNORE INTO leads (
            lead_id, raw_post_id, service_category, service_detail, city, neighborhood,
            country, lat, lng, urgency, language, has_location, has_contact,
            is_spam, is_buy_intent, estimated_value_brl, confidence,
            author_name, author_url, author_phone, status, reject_reason, sold_to_provider_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            lead_id,
            raw_post_id,
            str(data.get("service_category") or "marido_de_aluguel"),
            service_detail,
            str(data.get("city") or "São Paulo"),
            str(data.get("neighborhood") or ""),
            str(data.get("country") or "Brasil"),
            data.get("lat"),
            data.get("lng"),
            str(data.get("urgency") or "esta_semana"),
            str(data.get("language") or "pt"),
            int(data.get("has_location") if data.get("has_location") is not None else 1),
            int(data.get("has_contact") if data.get("has_contact") is not None else 0),
            int(data.get("is_spam") if data.get("is_spam") is not None else 0),
            int(data.get("is_buy_intent") if data.get("is_buy_intent") is not None else 1),
            int(data.get("estimated_value_brl") or 300),
            float(data.get("confidence") or 0.9),
            str(data.get("author_name") or "Cliente SP"),
            str(data.get("author_url") or ""),
            str(data.get("author_phone") or ""),
            str(data.get("status") or "sent"),
            str(data.get("reject_reason") or ""),
            data.get("sold_to_provider_id"),
            created_at,
        ),
    )
    return {"synced": True, "lead_id": lead_id}


@app.get("/healthz")
def healthz() -> Dict[str, str]:
    """Minimalny health check dla load balancera; bez ujawniania danych operacyjnych."""
    return {"status": "ok"}


@app.post("/api/webhooks/twilio-whatsapp")
async def twilio_whatsapp_webhook(request: Request) -> Response:
    """
    Bezpieczny webhook przychodzących wiadomości Twilio WhatsApp.
    Weryfikuje X-Twilio-Signature na kanonicznym HTTPS URL, zapisuje wiadomość
    i NIE uruchamia automatycznie pipeline'u ani wysyłki wiadomości.
    """
    if not settings.twilio_auth_token:
        raise HTTPException(status_code=503, detail="Twilio webhook is not configured")
    public_url = settings.public_base_url.rstrip("/")
    parsed_public_url = urlparse(public_url)
    if parsed_public_url.scheme != "https" or not parsed_public_url.netloc:
        raise HTTPException(status_code=503, detail="HTTPS PUBLIC_BASE_URL is required")

    raw_body = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw_body, keep_blank_values=True)
    params = {key: values[-1] for key, values in parsed.items()}
    signature = request.headers.get("X-Twilio-Signature", "")
    canonical_url = f"{public_url}{request.url.path}"
    if request.url.query:
        canonical_url = f"{canonical_url}?{request.url.query}"

    validator = RequestValidator(settings.twilio_auth_token)
    if not signature or not validator.validate(canonical_url, params, signature):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")

    from_raw = (parsed.get("From") or [""])[0]
    body_text = (parsed.get("Body") or [""])[0]
    profile_name = (parsed.get("ProfileName") or ["Cliente WhatsApp"])[0]
    normalized_body = body_text.strip().upper()

    # Nie zamieniaj poleceń rezygnacji w leady. Nie wysyłamy tu żadnych wiadomości
    # marketingowych ani follow-upów; Twilio zarządza własnym blokowaniem STOP.
    if normalized_body not in {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "SAIR", "PARAR"}:
        if body_text.strip() and from_raw.startswith("whatsapp:"):
            ingest_twilio_whatsapp_message(
                db, from_raw=from_raw, body=body_text, profile_name=profile_name
            )

    # Pusta odpowiedź TwiML: webhook wyłącznie odbiera i zapisuje wiadomości.
    # Nie wysyłamy automatycznych odpowiedzi ani alertów WhatsApp/SMS.
    twiml = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'
    return Response(content=twiml, media_type="application/xml")


def _verify_resend_webhook_signature(
    secret: str, svix_id: str, svix_timestamp: str,
    svix_signature: str, raw_body: bytes,
) -> bool:
    """Podpis Svix używany przez Resend: HMAC-SHA256 nad
    ``{svix-id}.{svix-timestamp}.{body}``, sekret ``whsec_<base64>``."""
    if not (svix_id and svix_timestamp and svix_signature):
        return False
    try:
        timestamp = int(svix_timestamp)
    except ValueError:
        return False
    if abs(time.time() - timestamp) > 300:
        return False
    key_material = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        key = base64.b64decode(key_material)
    except Exception:
        return False
    signed = f"{svix_id}.{svix_timestamp}.".encode("utf-8") + raw_body
    expected = base64.b64encode(
        hmac.new(key, signed, hashlib.sha256).digest()
    ).decode("ascii")
    for part in svix_signature.split():
        version, _, signature = part.partition(",")
        if version == "v1" and signature and hmac.compare_digest(signature, expected):
            return True
    return False


@app.post("/api/webhooks/resend")
async def resend_webhook(request: Request) -> Dict[str, Any]:
    """Webhook Resend: bounce/complained/suppressed -> suppression list.

    Fail-closed: bez RESEND_WEBHOOK_SECRET endpoint zwraca 503. W GitHub
    Actions (brak publicznego endpointu) tę samą rolę pełni polling
    statusów na początku cyklu (sync_resend_delivery_statuses).
    """
    if not settings.resend_webhook_secret:
        raise HTTPException(status_code=503, detail="Resend webhook is not configured")
    raw_body = await request.body()
    if not _verify_resend_webhook_signature(
        settings.resend_webhook_secret,
        request.headers.get("svix-id", ""),
        request.headers.get("svix-timestamp", ""),
        request.headers.get("svix-signature", ""),
        raw_body,
    ):
        raise HTTPException(status_code=403, detail="Invalid Resend webhook signature")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    return handle_resend_event(db, payload)


@app.post("/api/import/whatsapp", dependencies=[Depends(require_admin)])
def api_import_whatsapp_export(
    group_name: str = Query(default="Vizinhos São Paulo", description="Nazwa grupy WhatsApp"),
    chat_text: str = Body(..., media_type="text/plain", description="Wklejona treść eksportu .txt z grupy WhatsApp"),
    run_pipeline: bool = Query(default=True),
) -> Dict[str, Any]:
    """Importuje eksport czatu z grupy WhatsApp (.txt), odsiawa pogaduszki i tworzy leady."""
    imp = import_whatsapp_group_export(db, raw_text=chat_text, group_name=group_name)
    cycle = run_full_cycle(db, load_demo=False, crawl_reddit=False) if (run_pipeline and imp["service_requests_ingested"] > 0) else None
    return {"import": imp, "pipeline": cycle}


@app.get("/api/webhooks/facebook")
def facebook_webhook_verify(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
) -> Response:
    """Oficjalny handshake weryfikacyjny Meta / Facebook Webhook."""
    if hub_mode == "subscribe" and hub_verify_token == settings.meta_webhook_verify_token:
        return Response(content=hub_challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="Invalid Meta webhook verify token")


@app.post("/api/webhooks/facebook", dependencies=[Depends(require_admin)])
async def facebook_webhook_receive(request: Request) -> Dict[str, Any]:
    """
    Automatyczny odbiór leadów na żywo z Facebooka / Meta (Lead Ads, komentarze na stronie,
    lub ujednolicony JSON z Social-Groups-Bot / n8n / Make).
    """
    payload = await request.json()
    ingested_ids = []

    # 1. Oficjalny format Meta Graph Webhook: {"entry": [{"changes": [{"value": {...}}]}]}
    entries = payload.get("entry") if isinstance(payload, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            for change in entry.get("changes", []):
                val = change.get("value") or {}
                text = (
                    val.get("message")
                    or val.get("text")
                    or val.get("service_description")
                    or ""
                ).strip()
                if not text:
                    continue
                sender = val.get("from") or {}
                author_name = sender.get("name") or val.get("full_name") or "Cliente Facebook"
                phone = str(val.get("phone_number") or val.get("phone") or "").strip()
                post = RawPostIn(
                    source="Facebook Auto Webhook",
                    text=text[:1000],
                    author_name=str(author_name)[:80],
                    author_url=str(val.get("permalink_url") or "https://facebook.com")[:300],
                    author_phone=phone,
                    language="pt",
                )
                res = ingest_raw_post(db, post)
                if res["inserted"]:
                    ingested_ids.append(res["id"])
    elif isinstance(payload, dict):
        # 2. Prosty format JSON (n8n / Make / Evolution API / Social-Groups-Bot)
        text = str(payload.get("text") or payload.get("message") or payload.get("body") or "").strip()
        if text:
            post = RawPostIn(
                source=str(payload.get("source") or "Social Auto Webhook")[:80],
                text=text[:1000],
                author_name=str(payload.get("author_name") or payload.get("name") or "Cliente SP")[:80],
                author_url=str(payload.get("author_url") or payload.get("url") or "")[:300],
                author_phone=str(payload.get("phone") or payload.get("author_phone") or "")[:40],
                language=str(payload.get("language") or "pt")[:5],
            )
            res = ingest_raw_post(db, post)
            if res["inserted"]:
                ingested_ids.append(res["id"])

    cycle = run_full_cycle(db, load_demo=False, crawl_reddit=False) if ingested_ids else None
    return {"received": True, "ingested": len(ingested_ids), "pipeline": cycle}


@app.post("/api/providers", dependencies=[Depends(require_admin)])
def api_add_provider(prov: ProviderIn) -> Dict[str, Any]:
    import uuid

    data = prov.model_dump()
    data["provider_id"] = f"prov_{uuid.uuid4().hex[:8]}"
    db.upsert_provider(data)
    return {"status": "ok", "provider_id": data["provider_id"]}


@app.post("/api/run-cycle", dependencies=[Depends(require_admin)])
def api_run_cycle(
    load_demo: bool = Query(default=True, description="Załaduj paczkę testową 9 wpisów z São Paulo"),
    crawl_reddit: bool = Query(default=False, description="Pobierz aktualne wpisy z r/saopaulo, r/brasil, r/AskBrazil, r/expats"),
    crawl_free_web: bool = Query(default=False, description="Uruchom darmowy własny crawler dla 5 zawodów w SP"),
    crawl_bluesky: bool = Query(default=False, description="Przeszukaj publiczne posty Bluesky dla São Paulo"),
    crawl_threads: bool = Query(default=False, description="Przeszukaj publiczne posty Threads (threads.com/threads.net) dla São Paulo"),
) -> Dict[str, Any]:
    return run_full_cycle(
        db,
        load_demo=load_demo,
        crawl_reddit=crawl_reddit,
        crawl_free_web=crawl_free_web,
        crawl_bluesky=crawl_bluesky,
        crawl_threads=crawl_threads,
    )


@app.post("/api/test-gemini", dependencies=[Depends(require_admin)])
def api_test_gemini(
    text: str = Query(
        default="Procuro encanador urgente em Pinheiros, São Paulo! Vazamento forte embaixo da pia da cozinha hoje.",
        description="Przykładowy wpis z São Paulo do przetestowania ekstrakcji JSON przez Gemini AI",
    ),
) -> Dict[str, Any]:
    """Testuje na żywo moduł Cleaner AI (Gemini) na pojedynczym wpisie bez zapisu do bazy."""
    return test_clean_single_text(text)


@app.post("/api/send-test-email", dependencies=[Depends(require_admin)])
def api_send_test_email(
    to_email: str = Query(..., description="Twój adres e-mail do testu dostarczalności"),
    step: int = Query(default=1, ge=1, le=3, description="Krok sekwencji: 1, 2 lub 3"),
) -> Dict[str, Any]:
    """
    Wysyła 1 prawdziwego próbnego maila (São Paulo PT-BR) wyłącznie na wskazany adres
    przez Twoje Resend lub Outlook SMTP, nawet gdy globalnie DRY_RUN=true.
    """
    sample_lead = {
        "lead_id": "lead_sp_test1",
        "service_category": "encanador",
        "service_detail": "Vazamento forte no cano embaixo da pia da cozinha em Pinheiros",
        "city": "São Paulo",
        "neighborhood": "Pinheiros",
        "urgency": "urgente",
        "language": "pt",
        "estimated_value_brl": 350,
    }
    sample_provider = {
        "provider_id": "prov_test_owner",
        "name": "Paweł (Teste ServiceApp)",
        "email": to_email.strip(),
    }
    version, subject, html_body = render_email_step(
        email_id="eml_test_preview",
        step=step,
        lead=sample_lead,
        provider=sample_provider,
        distance_km=1.8,
        weekly_count=5,
    )
    delivery = _dispatch_email(to_email.strip(), f"[TESTE] {subject}", html_body)
    return {
        "to": to_email.strip(),
        "step": step,
        "subject_version": version,
        "subject": f"[TESTE] {subject}",
        "delivery_mode": delivery,
    }


@app.post("/api/sync-aws-providers", dependencies=[Depends(require_admin)])
def api_sync_aws_providers() -> Dict[str, Any]:
    """Synchronizuje bazę usługodawców z Twojego WebService na AWS (SQL Express + Dynamics CRM)."""
    return sync_providers_from_aws_webservice(db)


@app.post("/api/discover-providers", dependencies=[Depends(require_admin)])
def api_discover_providers(
    profession: str = Query(default="encanador", description="Slug jednego z 5 zawodów"),
    neighborhood: str = Query(default="Pinheiros", description="Dzielnica São Paulo"),
    max_results: int = Query(default=8, ge=1, le=20),
) -> Dict[str, Any]:
    """Darmowe wyszukiwanie nowych firm w São Paulo i wyciąganie ich publicznych maili."""
    try:
        return discover_providers_free_web(db, profession_slug=profession, neighborhood=neighborhood, max_results=max_results)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/run-followups", dependencies=[Depends(require_admin)])
def api_run_followups(
    force_test: bool = Query(default=False, description="Wymuś natychmiastowe wysłanie Mail 2 / Mail 3 do testów"),
) -> Dict[str, Any]:
    return run_followup_sequence(db, force_test=force_test)


@app.get("/api/leads", dependencies=[Depends(require_admin)])
def api_list_leads() -> Dict[str, Any]:
    return {"leads": db.fetch_all("SELECT * FROM leads ORDER BY created_at DESC LIMIT 100")}


@app.get("/api/emails", dependencies=[Depends(require_admin)])
def api_list_emails() -> Dict[str, Any]:
    rows = db.fetch_all(
        """
        SELECT se.email_id, se.lead_id, se.provider_id, p.name as provider_name, p.email as provider_email,
               se.sequence_step, se.subject_version, se.subject, se.distance_km, se.delivery_mode,
               se.sent_at, se.opened, se.clicked_buy, se.clicked_download, se.unsubscribed
        FROM sent_emails se
        JOIN providers p ON p.provider_id = se.provider_id
        ORDER BY se.sent_at DESC LIMIT 100
        """
    )
    return {"emails": rows}


@app.get("/assets/serviceapp_logo.jpg")
def serve_logo() -> Response:
    from app.modules.sender import _load_logo_bytes

    data = _load_logo_bytes()
    if not data:
        raise HTTPException(status_code=404, detail="Logo not found")
    return Response(content=data, media_type="image/jpeg")


@app.get("/api/emails/{email_id}/preview", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def preview_email(email_id: str) -> str:
    row = db.fetch_one("SELECT html_body FROM sent_emails WHERE email_id = ?", (email_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Email not found")
    return row["html_body"].replace("cid:serviceapp-logo", "/assets/serviceapp_logo.jpg")


@app.get("/track/open/{email_id}.gif")
def track_open(email_id: str) -> Response:
    db.execute("UPDATE sent_emails SET opened = 1 WHERE email_id = ?", (email_id,))
    return Response(content=TRANSPARENT_GIF, media_type="image/gif")


@app.get("/track/click/{email_id}")
def track_click(email_id: str, target: str = Query("download")) -> RedirectResponse:
    row = db.fetch_one("SELECT * FROM sent_emails WHERE email_id = ?", (email_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Email not found")

    if target == "buy":
        db.execute("UPDATE sent_emails SET clicked_buy = 1, opened = 1 WHERE email_id = ?", (email_id,))
        return RedirectResponse(
            url=f"{settings.public_base_url}/lead/{row['lead_id']}/buy?provider_id={row['provider_id']}",
            status_code=302,
        )

    db.execute("UPDATE sent_emails SET clicked_download = 1, opened = 1 WHERE email_id = ?", (email_id,))
    return RedirectResponse(
        url=f"{settings.serviceapp_download_url}?ref={row['lead_id']}&pid={row['provider_id']}",
        status_code=302,
    )


@app.get("/unsubscribe/{provider_id}", response_class=HTMLResponse)
def unsubscribe_provider(provider_id: str) -> str:
    prov = db.fetch_one("SELECT * FROM providers WHERE provider_id = ?", (provider_id,))
    if not prov:
        raise HTTPException(status_code=404, detail="Provider not found")

    db.execute(
        "INSERT OR IGNORE INTO unsubscribed (email, provider_id, unsubscribed_at) VALUES (?, ?, ?)",
        (prov["email"].lower().strip(), provider_id, utc_now_iso()),
    )
    db.execute("UPDATE sent_emails SET unsubscribed = 1 WHERE provider_id = ?", (provider_id,))
    return f"""<!DOCTYPE html>
<html lang="pt-BR"><body style="font-family:sans-serif;max-width:520px;margin:60px auto;text-align:center;">
  <h2>Descadastro confirmado (LGPD)</h2>
  <p>O e-mail <strong>{prov['email']}</strong> foi removido e não receberá mais alertas de pedidos do ServiceApp.</p>
</body></html>"""


def _render_unlocked_contact_card(lead: Dict[str, Any]) -> str:
    """
    Okienko po potwierdzonej płatności Stripe:
    dane zlecenia + numer telefonu + przycisk Zadzwoń przez Tel + przycisk Zadzwoń przez WhatsApp.
    """
    prof = PROFESSIONS.get(lead["service_category"])
    prof_label = prof.label_pt if prof else lead["service_category"]
    loc = f"{lead['neighborhood']}, {lead['city']}" if lead.get("neighborhood") else lead["city"]
    raw_phone = (lead.get("author_phone") or "").strip()
    digits = re.sub(r"\D", "", raw_phone)
    tel_href = f"tel:+{digits}" if digits else "#"
    wa_text = quote(
        f"Olá {lead.get('author_name', '')}! Sou profissional parceiro da ServiceApp ({prof_label}) "
        f"e recebi seu pedido em {loc}. Posso te ajudar agora?"
    )
    wa_href = f"https://wa.me/{digits}?text={wa_text}" if digits else "#"
    download_link = f"{settings.serviceapp_download_url.rstrip('/')}/?ref={lead['lead_id']}&from=paid"

    call_buttons = (
        f"""
        <a href="{tel_href}" style="display:block;background:#1E7AFF;color:#ffffff;text-decoration:none;text-align:center;font-size:16px;font-weight:900;padding:16px 20px;border-radius:16px;margin-top:16px;">
          &#128222; LIGAR POR TELEFONE ({raw_phone})
        </a>
        <a href="{wa_href}" target="_blank" rel="noopener" style="display:block;background:#25D366;color:#ffffff;text-decoration:none;text-align:center;font-size:16px;font-weight:900;padding:16px 20px;border-radius:16px;margin-top:12px;">
          &#128172; CHAMAR / LIGAR NO WHATSAPP
        </a>
        """
        if digits
        else f"""
        <div style="background:#FEF3C7;color:#92400E;padding:14px;border-radius:12px;margin-top:14px;font-size:14px;">
          O cliente não deixou número no post — entre em contato direto pelo perfil de origem:<br/>
          <a href="{lead['author_url']}" target="_blank" rel="noopener" style="color:#1E7AFF;font-weight:700;">{lead['author_url']}</a>
        </div>
        """
    )

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Contato Liberado — Pedido #{lead['lead_id'].upper()} | ServiceApp</title>
</head>
<body style="margin:0;padding:20px 12px;background:#F1F5FA;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#0F1B2D;">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:20px;border:1px solid #DCE8F7;overflow:hidden;box-shadow:0 14px 40px rgba(15,27,45,0.10);">
    <div style="background:linear-gradient(135deg,#1E7AFF 0%,#2A9DFF 100%);padding:24px 22px;color:#ffffff;">
      <div style="display:inline-block;background:rgba(255,255,255,0.22);border-radius:999px;padding:6px 12px;font-size:11px;font-weight:900;letter-spacing:0.08em;">
        &#10003; PAGAMENTO CONFIRMADO &bull; CONTATO LIBERADO
      </div>
      <h1 style="margin:14px 0 0;font-size:24px;font-weight:900;line-height:1.15;">
        Dados do cliente liberados!
      </h1>
      <p style="margin:8px 0 0;font-size:14px;color:#EAF3FF;">
        Ligue ou chame no WhatsApp agora para fechar o serviço primeiro.
      </p>
    </div>

    <div style="padding:22px;">
      <div style="background:#F7FAFF;border:1.5px solid #EAF3FF;border-radius:16px;padding:18px;">
        <p style="margin:0;font-size:11px;font-weight:900;letter-spacing:0.15em;color:#1E7AFF;">PEDIDO #{lead['lead_id'].upper()}</p>
        <h2 style="margin:6px 0 12px;font-size:19px;font-weight:900;color:#0F1B2D;">{prof_label} em {loc}</h2>
        <p style="margin:6px 0;font-size:14.5px;"><strong>Cliente:</strong> {lead['author_name']}</p>
        <p style="margin:6px 0;font-size:14.5px;"><strong>Telefone / WhatsApp:</strong> <span style="color:#1E7AFF;font-weight:800;">{raw_phone or 'Via perfil de origem'}</span></p>
        <p style="margin:6px 0;font-size:14.5px;"><strong>Serviço:</strong> {lead['service_detail']}</p>
        <p style="margin:6px 0;font-size:14.5px;"><strong>Local:</strong> {loc}</p>
        <p style="margin:6px 0;font-size:14.5px;"><strong>Valor estimado:</strong> ~R$ {lead['estimated_value_brl']}</p>
      </div>

      {call_buttons}

      <div style="margin-top:22px;padding:16px;background:#EAF3FF;border-radius:16px;text-align:center;">
        <p style="margin:0 0 10px;font-size:13.5px;font-weight:700;color:#0F1B2D;">
          Quer receber os próximos <strong>3 leads GRÁTIS</strong> direto no celular?
        </p>
        <a href="{download_link}" style="display:inline-block;background:#ffffff;color:#1E7AFF;border:2px solid #1E7AFF;text-decoration:none;padding:11px 18px;border-radius:12px;font-weight:900;font-size:13.5px;">
          BAIXAR SERVICEAPP (mobile.serviceapp.mobi)
        </a>
      </div>
    </div>
  </div>
</body>
</html>"""


@app.get("/lead/{lead_id}/success", response_class=HTMLResponse)
def lead_payment_success(
    lead_id: str,
    session_id: Optional[str] = None,
    provider_id: Optional[str] = None,
) -> str:
    """
    Strona powrotu ze Stripe Checkout:
    1. Weryfikuje płatność w Stripe (payment_status == 'paid') — w DRY_RUN akceptuje status 'sold'.
    2. Odblokowuje kartę z danymi klienta, numerem telefonu i przyciskami Zadzwoń / WhatsApp.
    """
    lead = db.fetch_one("SELECT * FROM leads WHERE lead_id = ?", (lead_id,))
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    if lead["status"] != "sold":
        if session_id and settings.stripe_secret_key:
            session = verify_stripe_checkout_session(session_id)
            meta = session.get("metadata") or {}
            if session.get("payment_status") != "paid" or meta.get("lead_id") != lead_id:
                raise HTTPException(status_code=402, detail="Pagamento ainda não confirmado no Stripe.")
            buyer = provider_id or meta.get("provider_id") or "stripe_checkout"
            db.execute(
                "UPDATE leads SET status = 'sold', sold_to_provider_id = ? WHERE lead_id = ?",
                (buyer, lead_id),
            )
            push_event_to_aws_webservice(
                "lead_sold",
                {"lead_id": lead_id, "provider_id": buyer, "stripe_session_id": session_id},
            )
            lead = db.fetch_one("SELECT * FROM leads WHERE lead_id = ?", (lead_id,))
        else:
            raise HTTPException(status_code=402, detail="Pagamento não confirmado.")

    return _render_unlocked_contact_card(lead)


@app.get("/lead/{lead_id}/buy", response_class=HTMLResponse)
def lead_buy_teaser(lead_id: str, provider_id: Optional[str] = None) -> str:
    """Teaser leada bez numeru telefonu klienta + przycisk płatności (Stripe/DRY_RUN) + przekierowanie na mobile.serviceapp.mobi."""
    lead = db.fetch_one("SELECT * FROM leads WHERE lead_id = ?", (lead_id,))
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    if lead["status"] == "sold":
        return _render_unlocked_contact_card(lead)

    prof = PROFESSIONS.get(lead["service_category"])
    prof_label = prof.label_pt if prof else lead["service_category"]
    download_link = f"{settings.serviceapp_download_url.rstrip('/')}/?ref={lead_id}"
    contact_box = f"""
      <form method="post" action="/lead/{lead_id}/checkout?provider_id={provider_id or ''}">
        <button type="submit" style="width:100%;background:#1E7AFF;color:#fff;border:none;padding:15px;border-radius:14px;font-size:16px;font-weight:900;cursor:pointer;">
          Pagar e Liberar Contato {'(Simulação DRY_RUN)' if settings.dry_run else '(Stripe)'}
        </button>
      </form>
    """

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#F1F5FA;padding:24px;color:#0F1B2D;">
  <div style="max-width:560px;margin:0 auto;background:#fff;border:1px solid #DCE8F7;border-radius:20px;padding:28px;">
    <div style="font-size:12px;color:#1E7AFF;font-weight:900;text-transform:uppercase;">ServiceApp &bull; Pedido #{lead['lead_id'].upper()}</div>
    <h2 style="margin:6px 0 16px;">{prof_label} em {lead['neighborhood'] or lead['city']}</h2>
    <p><strong>Descrição:</strong> {lead['service_detail']}</p>
    <p><strong>Valor estimado:</strong> ~R$ {lead['estimated_value_brl']}</p>
    <p><strong>Urgência:</strong> {lead['urgency']}</p>
    <hr style="border:none;border-top:1px solid #EDF2F8;margin:20px 0;"/>
    {contact_box}
    <div style="margin-top:20px;padding:16px;background:#EAF3FF;border-radius:14px;text-align:center;">
      <p style="margin:0 0 10px;color:#0F1B2D;font-size:14px;"><strong>Prefere receber este lead GRÁTIS?</strong> Baixe o ServiceApp e ganhe 3 leads grátis.</p>
      <a href="{download_link}" style="display:inline-block;background:#ffffff;color:#1E7AFF;border:2px solid #1E7AFF;text-decoration:none;padding:12px 20px;border-radius:12px;font-weight:900;">
        Baixar ServiceApp (mobile.serviceapp.mobi)
      </a>
    </div>
  </div>
</body>
</html>"""


@app.post("/lead/{lead_id}/checkout")
def lead_checkout(lead_id: str, provider_id: Optional[str] = None) -> Response:
    lead = db.fetch_one("SELECT * FROM leads WHERE lead_id = ?", (lead_id,))
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    # Gdy DRY_RUN=false i ustawiony jest STRIPE_SECRET_KEY -> prawdziwy Stripe Checkout (BRL)
    if not settings.dry_run and settings.stripe_secret_key:
        session = create_stripe_checkout_session(lead=lead, provider_id=provider_id)
        return RedirectResponse(url=session["url"], status_code=303)

    # W DRY_RUN od razu oznaczamy lead jako sprzedany i pokazujemy dane klienta
    db.execute(
        "UPDATE leads SET status = 'sold', sold_to_provider_id = ? WHERE lead_id = ?",
        (provider_id or "direct_checkout", lead_id),
    )
    push_event_to_aws_webservice(
        "lead_sold",
        {"lead_id": lead_id, "provider_id": provider_id or "direct_checkout", "mode": "dry_run"},
    )
    return HTMLResponse(content=lead_buy_teaser(lead_id=lead_id, provider_id=provider_id))


@app.post("/api/webhooks/stripe")
async def stripe_webhook(request: Request) -> Dict[str, Any]:
    """Webhook Stripe: po opłaceniu (checkout.session.completed) odblokowuje lead i powiadamia AWS/Dynamics."""
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    if settings.stripe_webhook_secret:
        ok, reason = verify_stripe_webhook_signature(payload, sig_header, settings.stripe_webhook_secret)
        if not ok:
            raise HTTPException(status_code=400, detail=f"Invalid Stripe signature: {reason}")

    event = parse_stripe_event(payload)
    if event.get("type") == "checkout.session.completed":
        obj = (event.get("data") or {}).get("object") or {}
        meta = obj.get("metadata") or {}
        lead_id = meta.get("lead_id")
        provider_id = meta.get("provider_id", "stripe_checkout")
        if lead_id:
            db.execute(
                "UPDATE leads SET status = 'sold', sold_to_provider_id = ? WHERE lead_id = ?",
                (provider_id, lead_id),
            )
            push_event_to_aws_webservice(
                "lead_sold",
                {"lead_id": lead_id, "provider_id": provider_id, "stripe_session_id": obj.get("id")},
            )
            return {"received": True, "lead_id": lead_id, "status": "sold"}

    return {"received": True, "ignored_event": event.get("type")}


@app.get("/", response_class=HTMLResponse)
def operator_console() -> str:
    """Lekka konsola operatorska do testowania Agenta (nie zastępuje Twojego mobile.serviceapp.mobi)."""
    stats = get_stats()
    leads = db.fetch_all("SELECT * FROM leads ORDER BY created_at DESC LIMIT 30")
    emails = db.fetch_all(
        """
        SELECT se.*, p.name as provider_name, p.email as provider_email
        FROM sent_emails se
        JOIN providers p ON p.provider_id = se.provider_id
        ORDER BY se.sent_at DESC LIMIT 30
        """
    )

    lead_rows_list = []
    for l in leads:
        reason_txt = f" ({l['reject_reason']})" if l["reject_reason"] else ""
        lead_rows_list.append(
            f"<tr><td><code>{l['lead_id']}</code></td><td>{l['service_category']}</td>"
            f"<td>{l['neighborhood'] or l['city']}</td><td>R$ {l['estimated_value_brl']}</td>"
            f"<td><strong>{l['status']}</strong>{reason_txt}</td>"
            f"<td>{l['service_detail'][:70]}</td></tr>"
        )
    lead_rows = "".join(lead_rows_list)

    email_rows = "".join(
        f"<tr><td>Step {e['sequence_step']}</td><td>{e['subject_version']}</td>"
        f"<td>{e['provider_name']}<br/><small>{e['provider_email']}</small></td>"
        f"<td>{e['subject']}</td><td>{e['distance_km']} km</td>"
        f"<td><a href='/api/emails/{e['email_id']}/preview' target='_blank'>Podgląd HTML</a></td></tr>"
        for e in emails
    )

    return f"""<!DOCTYPE html>
<html lang="pl">
<head><meta charset="utf-8"/><title>ServiceApp Lead Agent — Konsola Testowa São Paulo</title></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f8fafc;color:#111827;padding:24px;max-width:1160px;margin:0 auto;">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px;">
    <div>
      <h1 style="margin:0;">ServiceApp Lead Agent — Pilotaż São Paulo (5 zawodów)</h1>
      <p style="margin:4px 0;color:#4b5563;">Tryb: <strong>{stats['mode']}</strong> • Gemini AI: <strong>{'AKTYWNE' if stats['gemini_enabled'] else 'Fallback lokalny (dodaj GEMINI_API_KEY w .env)'}</strong> • App URL: <a href="{stats['download_url']}" target="_blank">{stats['download_url']}</a></p>
    </div>
    <div style="display:flex;gap:8px;">
      <button onclick="runAction('/api/run-cycle?load_demo=true')" style="background:#2563eb;color:#fff;border:none;padding:10px 16px;border-radius:8px;font-weight:600;cursor:pointer;">▶ Uruchom test São Paulo (5 zawodów)</button>
      <button onclick="runAction('/api/run-followups?force_test=true')" style="background:#059669;color:#fff;border:none;padding:10px 16px;border-radius:8px;font-weight:600;cursor:pointer;">↻ Symuluj Follow-up (Mail 2 / 3)</button>
    </div>
  </div>

  <div style="display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:24px;">
    <div style="background:#fff;padding:16px;border-radius:10px;border:1px solid #e5e7eb;"><small>Surowe wpisy</small><h2 style="margin:4px 0 0;">{stats['raw_posts']}</h2></div>
    <div style="background:#fff;padding:16px;border-radius:10px;border:1px solid #e5e7eb;"><small>Usługodawcy SP</small><h2 style="margin:4px 0 0;">{stats['providers']}</h2></div>
    <div style="background:#fff;padding:16px;border-radius:10px;border:1px solid #e5e7eb;"><small>Wysłane maile</small><h2 style="margin:4px 0 0;">{stats['emails']['total_sent']}</h2></div>
    <div style="background:#fff;padding:16px;border-radius:10px;border:1px solid #e5e7eb;"><small>Kliknięcia KUP</small><h2 style="margin:4px 0 0;">{stats['emails']['clicked_buy']}</h2></div>
    <div style="background:#fff;padding:16px;border-radius:10px;border:1px solid #e5e7eb;"><small>Kliknięcia POBIERZ APP</small><h2 style="margin:4px 0 0;">{stats['emails']['clicked_download']}</h2></div>
  </div>

  <h3>Leady (Cleaner AI + Verifier)</h3>
  <table border="1" cellpadding="8" cellspacing="0" style="width:100%;border-collapse:collapse;background:#fff;font-size:13px;margin-bottom:24px;border-color:#e5e7eb;">
    <tr style="background:#f1f5f9;"><th>ID</th><th>Zawód</th><th>Dzielnica</th><th>Wartość</th><th>Status / Powód</th><th>Opis</th></tr>
    {lead_rows or '<tr><td colspan="6">Brak leadów — kliknij „Uruchom test São Paulo”.</td></tr>'}
  </table>

  <h3>Wygenerowane maile (Sender — kliknij „Podgląd HTML”, żeby zobaczyć gotowy mail po portugalsku)</h3>
  <table border="1" cellpadding="8" cellspacing="0" style="width:100%;border-collapse:collapse;background:#fff;font-size:13px;border-color:#e5e7eb;">
    <tr style="background:#f1f5f9;"><th>Krok</th><th>A/B</th><th>Usługodawca</th><th>Temat</th><th>Dystans</th><th>Akcja</th></tr>
    {email_rows or '<tr><td colspan="6">Brak maili.</td></tr>'}
  </table>

  <script>
    async function runAction(url) {{
      const res = await fetch(url, {{ method: 'POST' }});
      const data = await res.json();
      alert('Gotowe! ' + JSON.stringify(data).slice(0, 300));
      location.reload();
    }}
  </script>
</body>
</html>"""
