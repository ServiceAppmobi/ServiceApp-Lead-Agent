from __future__ import annotations

import hmac
import json
import os
import re
import uuid
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import settings

router = APIRouter(prefix="/api/whatsapp/marketing", tags=["WhatsApp marketing"])
E164_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")
OPT_OUT = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "SAIR", "PARAR"}
OPT_IN = {"START", "UNSTOP", "INICIAR", "COMEÇAR", "COMECAR"}
DB_PATH = settings.database_path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_schema() -> None:
    with _connect() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_consent (
            phone_e164 TEXT PRIMARY KEY,
            opted_in INTEGER NOT NULL DEFAULT 0,
            consented_at TEXT,
            consent_source TEXT NOT NULL DEFAULT '',
            consent_evidence TEXT NOT NULL DEFAULT '',
            consent_category TEXT NOT NULL DEFAULT 'marketing',
            opted_out_at TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS whatsapp_inbound_messages (
            message_sid TEXT PRIMARY KEY,
            from_phone TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            received_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_audience (
            contact_id TEXT PRIMARY KEY,
            phone_e164 TEXT NOT NULL UNIQUE,
            phone_country_code TEXT NOT NULL DEFAULT '',
            first_name TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT 'customer',
            country TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            app_installed INTEGER NOT NULL DEFAULT 0,
            app_registered INTEGER NOT NULL DEFAULT 0,
            device_platform TEXT NOT NULL DEFAULT 'Unknown',
            provided_services TEXT NOT NULL DEFAULT '[]',
            provided_service_ids TEXT NOT NULL DEFAULT '[]',
            source TEXT NOT NULL DEFAULT 'crm_sync',
            whatsapp_campaign_status TEXT NOT NULL DEFAULT 'not_contacted',
            last_whatsapp_campaign TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wa_audience_segment ON whatsapp_marketing_audience(country,city,role,app_registered);
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_crm_records (
            entity_name TEXT NOT NULL,
            record_id TEXT NOT NULL,
            phone TEXT NOT NULL DEFAULT '',
            first_name TEXT NOT NULL DEFAULT '',
            last_name TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            device_platform TEXT NOT NULL DEFAULT 'Unknown',
            device_platforms TEXT NOT NULL DEFAULT '[]',
            provided_services TEXT NOT NULL DEFAULT '[]',
            provided_service_ids TEXT NOT NULL DEFAULT '[]',
            app_registered INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(entity_name,record_id)
        );
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_campaigns (
            campaign_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            segment TEXT NOT NULL,
            country TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            content_sid TEXT NOT NULL,
            template_variables TEXT NOT NULL DEFAULT '{}',
            utm_campaign TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'prepared',
            scheduled_at TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_events (
            event_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            phone_e164 TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_value TEXT NOT NULL DEFAULT '',
            occurred_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_campaign_recipients (
            campaign_id TEXT NOT NULL,
            phone_e164 TEXT NOT NULL,
            contact_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            twilio_sid TEXT,
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            PRIMARY KEY(campaign_id, phone_e164)
        );
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_sends (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone_e164 TEXT NOT NULL,
            content_sid TEXT NOT NULL,
            status TEXT NOT NULL,
            twilio_sid TEXT,
            created_at TEXT NOT NULL
        );
        """)
        campaign_columns = {row["name"] for row in conn.execute("PRAGMA table_info(whatsapp_marketing_campaigns)")}
        if "template_variables" not in campaign_columns:
            conn.execute("ALTER TABLE whatsapp_marketing_campaigns ADD COLUMN template_variables TEXT NOT NULL DEFAULT '{}'")
        if "scheduled_at" not in campaign_columns:
            conn.execute("ALTER TABLE whatsapp_marketing_campaigns ADD COLUMN scheduled_at TEXT")
        audience_columns = {row["name"] for row in conn.execute("PRAGMA table_info(whatsapp_marketing_audience)")}
        for column, definition in (
            ("phone_country_code", "TEXT NOT NULL DEFAULT ''"),
            ("whatsapp_campaign_status", "TEXT NOT NULL DEFAULT 'not_contacted'"),
            ("last_whatsapp_campaign", "TEXT NOT NULL DEFAULT ''"),
            ("device_platform", "TEXT NOT NULL DEFAULT 'Unknown'"),
            ("provided_services", "TEXT NOT NULL DEFAULT '[]'"),
            ("provided_service_ids", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if column not in audience_columns:
                conn.execute(f"ALTER TABLE whatsapp_marketing_audience ADD COLUMN {column} {definition}")


def _require_admin(request: Request) -> None:
    expected = settings.admin_api_token
    supplied = request.headers.get("X-Admin-Token", "")
    if not expected:
        raise HTTPException(status_code=503, detail="Admin API is not configured")
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=403, detail="Invalid admin token")


def normalize_phone(value: str) -> str:
    phone = (value or "").strip()
    if not E164_RE.fullmatch(phone):
        raise HTTPException(status_code=422, detail="Phone must be in E.164 format, e.g. +5511999999999")
    return phone


class ConsentRequest(BaseModel):
    phone: str
    source: str = Field(min_length=3, max_length=120)
    evidence: str = Field(min_length=8, max_length=1000)
    category: str = Field(default="marketing", pattern="^marketing$")


class TemplateSendRequest(BaseModel):
    phone: str
    content_sid: str = Field(min_length=30, max_length=80)
    variables: Dict[str, Any] = Field(default_factory=dict)


def record_inbound_message(message_sid: str, from_raw: str, body: str) -> Dict[str, Any]:
    """Idempotently record Twilio inbound message and persist WhatsApp opt-out state."""
    init_schema()
    phone = (from_raw or "").removeprefix("whatsapp:").strip()
    if not E164_RE.fullmatch(phone):
        return {"duplicate": False, "opt_out": False, "recorded": False}
    sid = (message_sid or "").strip()
    if not sid:
        return {"duplicate": False, "opt_out": False, "recorded": False}
    normalized = (body or "").strip().upper()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO whatsapp_inbound_messages(message_sid,from_phone,body,received_at) VALUES(?,?,?,?)",
            (sid, phone, (body or "")[:1600], _now()),
        )
        if cur.rowcount == 0:
            return {"duplicate": True, "opt_out": False, "recorded": True}
        if normalized in OPT_OUT:
            conn.execute("""
                INSERT INTO whatsapp_marketing_consent(phone_e164,opted_in,consent_source,consent_evidence,consent_category,opted_out_at,updated_at)
                VALUES(?,0,'whatsapp_inbound_keyword',?,'marketing',?,?)
                ON CONFLICT(phone_e164) DO UPDATE SET opted_in=0,opted_out_at=excluded.opted_out_at,updated_at=excluded.updated_at
            """, (phone, normalized, _now(), _now()))
            return {"duplicate": False, "opt_out": True, "recorded": True}
        if normalized in OPT_IN:
            # START is not treated as marketing consent unless an explicit, auditable
            # marketing consent flow is separately recorded by the business.
            return {"duplicate": False, "opt_out": False, "recorded": True}
    return {"duplicate": False, "opt_out": False, "recorded": True}


@router.post("/consent", dependencies=[Depends(_require_admin)])
def record_marketing_consent(payload: ConsentRequest) -> Dict[str, Any]:
    """Record an explicit, evidenced marketing-only opt-in captured by an approved UX."""
    init_schema()
    phone = normalize_phone(payload.phone)
    now = _now()
    with _connect() as conn:
        conn.execute("""
            INSERT INTO whatsapp_marketing_consent(phone_e164,opted_in,consented_at,consent_source,consent_evidence,consent_category,opted_out_at,updated_at)
            VALUES(?,1,?,?,?,'marketing',NULL,?)
            ON CONFLICT(phone_e164) DO UPDATE SET opted_in=1,consented_at=excluded.consented_at,
              consent_source=excluded.consent_source,consent_evidence=excluded.consent_evidence,
              consent_category='marketing',opted_out_at=NULL,updated_at=excluded.updated_at
        """, (phone, now, payload.source, payload.evidence, now))
    return {"saved": True, "phone": phone, "category": "marketing", "consented_at": now}


@router.post("/send-template", dependencies=[Depends(_require_admin)])
def send_marketing_template(payload: TemplateSendRequest) -> Dict[str, Any]:
    """Send one approved WhatsApp template only to a currently opted-in recipient."""
    init_schema()
    phone = normalize_phone(payload.phone)
    consent = None
    with _connect() as conn:
        consent = conn.execute(
            "SELECT opted_in, opted_out_at FROM whatsapp_marketing_consent WHERE phone_e164=?",
            (phone,),
        ).fetchone()
    if not consent or not consent["opted_in"] or consent["opted_out_at"]:
        raise HTTPException(status_code=409, detail="No active WhatsApp marketing consent")
    if not settings.twilio_account_sid or not settings.twilio_auth_token or not settings.twilio_whatsapp_from:
        raise HTTPException(status_code=503, detail="Twilio WhatsApp sender is not configured")
    enabled = os.getenv("ENABLE_WHATSAPP_MARKETING", "false").strip().lower() in {"1","true","yes","on"}
    dry_run = os.getenv("WHATSAPP_MARKETING_DRY_RUN", "true").strip().lower() not in {"0","false","no","off"}
    if not enabled or dry_run:
        status = "dry_run" if dry_run else "disabled"
        with _connect() as conn:
            conn.execute("INSERT INTO whatsapp_marketing_sends(phone_e164,content_sid,status,created_at) VALUES(?,?,?,?)",
                         (phone, payload.content_sid, status, _now()))
        return {"status": status, "phone": phone, "template_only": True, "message_sent": False}
    if not payload.content_sid.startswith("HX"):
        raise HTTPException(status_code=422, detail="A Twilio-approved Content Template SID is required")
    url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Messages.json"
    data = {
        "From": settings.twilio_whatsapp_from if settings.twilio_whatsapp_from.startswith("whatsapp:") else f"whatsapp:{settings.twilio_whatsapp_from}",
        "To": f"whatsapp:{phone}",
        "ContentSid": payload.content_sid,
    }
    if payload.variables:
        import json
        data["ContentVariables"] = json.dumps(payload.variables, separators=(",", ":"))
    response = httpx.post(url, auth=(settings.twilio_account_sid, settings.twilio_auth_token), data=data, timeout=15.0)
    response.raise_for_status()
    twilio_sid = response.json().get("sid")
    with _connect() as conn:
        conn.execute("INSERT INTO whatsapp_marketing_sends(phone_e164,content_sid,status,twilio_sid,created_at) VALUES(?,?,?,?,?)",
                     (phone, payload.content_sid, "submitted", twilio_sid, _now()))
    return {"status": "submitted", "phone": phone, "twilio_sid": twilio_sid, "template_only": True}


class AudienceContact(BaseModel):
    contact_id: str = Field(min_length=1, max_length=80)
    phone: str
    phone_country_code: str = Field(default="", max_length=8)
    first_name: str = Field(default="", max_length=120)
    role: str = Field(default="customer", pattern="^(customer|provider)$")
    country: str = Field(default="", max_length=100)
    city: str = Field(default="", max_length=120)
    app_installed: bool = False
    app_registered: bool = False
    device_platform: str = Field(default="Unknown", max_length=80)
    provided_services: list[str] = Field(default_factory=list, max_length=100)
    provided_service_ids: list[str] = Field(default_factory=list, max_length=100)
    # CRM imports must never imply WhatsApp marketing consent.
    whatsapp_opt_in: bool = False
    consent_source: str = Field(default="", max_length=120)
    consent_evidence: str = Field(default="", max_length=1000)


class AudienceSyncRequest(BaseModel):
    contacts: list[AudienceContact] = Field(min_length=0, max_length=20000)
    source: str = Field(default="serviceapp_crm", max_length=120)


class CampaignCreateRequest(BaseModel):
    name: str = Field(min_length=3, max_length=120)
    segment: str = Field(pattern="^(customers|providers|reactivation)$")
    country: str = Field(default="Brasil", max_length=100)
    city: str = Field(default="", max_length=120)
    content_sid: str = Field(min_length=30, max_length=80)
    template_variables: Dict[str, str] = Field(default_factory=dict)
    scheduled_at: datetime | None = None


def _contacted_in_last_24h(conn: sqlite3.Connection, phone: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM whatsapp_marketing_sends WHERE phone_e164=? AND created_at >= datetime('now','-24 hours') LIMIT 1",
        (phone,),
    ).fetchone()
    return row is not None


def _active_consent(conn: sqlite3.Connection, phone: str) -> bool:
    row = conn.execute(
        "SELECT opted_in,opted_out_at FROM whatsapp_marketing_consent WHERE phone_e164=?",
        (phone,),
    ).fetchone()
    return bool(row and row["opted_in"] and not row["opted_out_at"])


@router.post("/audience/sync", dependencies=[Depends(_require_admin)])
def sync_marketing_audience(payload: AudienceSyncRequest) -> Dict[str, Any]:
    """Upsert CRM audience snapshots without deriving consent from a phone number."""
    init_schema()
    imported = 0
    consented = 0
    skipped = 0
    duplicate_phone_skipped = 0
    now = _now()
    with _connect() as conn:
        for contact in payload.contacts:
            try:
                phone = normalize_phone(contact.phone)
            except HTTPException:
                skipped += 1
                continue
            try:
                conn.execute("""
                    INSERT INTO whatsapp_marketing_audience(
                        contact_id,phone_e164,phone_country_code,first_name,role,country,city,app_installed,app_registered,
                        device_platform,provided_services,provided_service_ids,source,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(contact_id) DO UPDATE SET
                        phone_e164=excluded.phone_e164,phone_country_code=excluded.phone_country_code,
                        first_name=excluded.first_name,role=excluded.role,country=excluded.country,city=excluded.city,
                        app_installed=excluded.app_installed,app_registered=excluded.app_registered,
                        device_platform=excluded.device_platform,provided_services=excluded.provided_services,
                        provided_service_ids=excluded.provided_service_ids,source=excluded.source,updated_at=excluded.updated_at
                """, (
                    contact.contact_id, phone, contact.phone_country_code or (phone[1:3] if phone.startswith('+') else ''), contact.first_name, contact.role,
                    contact.country, contact.city, int(contact.app_installed),
                    int(contact.app_registered), contact.device_platform,
                    json.dumps(contact.provided_services, ensure_ascii=False),
                    json.dumps(contact.provided_service_ids),
                    payload.source, now,
                ))
            except sqlite3.IntegrityError:
                # The full CRM mirror retains every record; campaign audience is unique by phone.
                duplicate_phone_skipped += 1
                continue
            imported += 1
            if contact.whatsapp_opt_in and contact.consent_source and contact.consent_evidence:
                conn.execute("""
                    INSERT INTO whatsapp_marketing_consent(
                        phone_e164,opted_in,consented_at,consent_source,consent_evidence,
                        consent_category,opted_out_at,updated_at
                    ) VALUES(?,1,?,?,?,'marketing',NULL,?)
                    ON CONFLICT(phone_e164) DO UPDATE SET
                        opted_in=1,consented_at=excluded.consented_at,
                        consent_source=excluded.consent_source,consent_evidence=excluded.consent_evidence,
                        consent_category='marketing',opted_out_at=NULL,updated_at=excluded.updated_at
                """, (phone, now, contact.consent_source, contact.consent_evidence, now))
                consented += 1
    return {
        "imported_or_updated": imported,
        "new_explicit_consents": consented,
        "skipped_invalid_phones": skipped,
        "skipped_duplicate_phone_audience_rows": duplicate_phone_skipped,
        "consent_inferred_from_phone": False,
        "source": payload.source,
    }



@router.post("/audience/sync-from-crm", dependencies=[Depends(_require_admin)])
def sync_audience_from_dynamics() -> Dict[str, Any]:
    """Pull the existing registered ServiceApp audience from the authenticated backend CRM export."""
    if not settings.marketing_crm_audience_url or not settings.marketing_crm_sync_token:
        raise HTTPException(status_code=503, detail="Dynamics marketing audience sync is not configured")
    if not settings.marketing_crm_provider_sync_token:
        raise HTTPException(status_code=503, detail="Dynamics provider-service reconciliation is not configured")
    read_headers = {"X-Marketing-Sync-Token": settings.marketing_crm_sync_token}
    write_headers = {"X-Provider-Service-Sync-Token": settings.marketing_crm_provider_sync_token}
    sync_url = settings.marketing_crm_audience_url.rsplit("/", 1)[0] + "/sync-provider-services"
    service_sync_response = httpx.post(sync_url, headers=write_headers, timeout=90.0)
    service_sync_response.raise_for_status()
    response = httpx.get(settings.marketing_crm_audience_url, headers=read_headers, timeout=90.0)
    response.raise_for_status()
    payload = response.json()
    contacts = payload.get("contacts") or []
    records = payload.get("records") or []
    if not isinstance(records, list):
        raise HTTPException(status_code=502, detail="CRM record export is invalid")
    if not isinstance(contacts, list):
        raise HTTPException(status_code=502, detail="CRM audience response is invalid")
    sync_payload = AudienceSyncRequest(
        source="Dynamics CRM",
        contacts=[AudienceContact(
            contact_id=str(item.get("contact_id") or ""),
            phone=str(item.get("phone") or ""),
            phone_country_code=str(item.get("phone_country_code") or ""),
            first_name=str(item.get("first_name") or ""),
            role=str(item.get("role") or "customer"),
            country=str(item.get("country") or ""),
            city=str(item.get("city") or ""),
            app_installed=bool(item.get("app_installed", False)),
            app_registered=bool(item.get("app_registered", True)),
            device_platform=str(item.get("device_platform") or "Unknown"),
            provided_services=[str(x) for x in (item.get("provided_services") or []) if x],
            provided_service_ids=[str(x) for x in (item.get("provided_service_ids") or []) if x],
            whatsapp_opt_in=False,
        ) for item in contacts if item.get("contact_id") and item.get("phone")]
    )
    result = sync_marketing_audience(sync_payload)
    now = _now()
    records_imported = 0
    with _connect() as conn:
        for record in records:
            entity_name = str(record.get("entity_name") or "").lower()
            record_id = str(record.get("record_id") or "")
            if entity_name not in {"contact", "lead"} or not record_id:
                continue
            conn.execute("""
                INSERT INTO whatsapp_marketing_crm_records(
                    entity_name,record_id,phone,first_name,last_name,email,country,city,device_platform,
                    device_platforms,provided_services,provided_service_ids,app_registered,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(entity_name,record_id) DO UPDATE SET
                    phone=excluded.phone,first_name=excluded.first_name,last_name=excluded.last_name,
                    email=excluded.email,country=excluded.country,city=excluded.city,
                    device_platform=excluded.device_platform,device_platforms=excluded.device_platforms,
                    provided_services=excluded.provided_services,provided_service_ids=excluded.provided_service_ids,
                    app_registered=excluded.app_registered,updated_at=excluded.updated_at
            """, (
                entity_name, record_id, str(record.get("phone") or ""), str(record.get("first_name") or ""),
                str(record.get("last_name") or ""), str(record.get("email") or ""), str(record.get("country") or ""),
                str(record.get("city") or ""), str(record.get("device_platform") or "Unknown"),
                json.dumps(record.get("device_platforms") or []), json.dumps(record.get("provided_services") or [], ensure_ascii=False),
                json.dumps(record.get("provided_service_ids") or []), int(bool(record.get("app_registered", False))), now
            ))
            records_imported += 1
    result["crm_records_imported_or_updated"] = records_imported
    result["provider_service_sync"] = service_sync_response.json()
    result["crm_export_total"] = payload.get("total", len(contacts))
    result["crm_source"] = payload.get("source", "Dynamics CRM")
    result["marketing_consent_imported"] = False
    return result
@router.post("/campaigns/prepare", dependencies=[Depends(_require_admin)])
def prepare_campaign(payload: CampaignCreateRequest) -> Dict[str, Any]:
    """Build a deduplicated campaign recipient snapshot from the synced CRM audience."""
    init_schema()
    if not payload.content_sid.startswith("HX"):
        raise HTTPException(status_code=422, detail="A Twilio-approved Content Template SID is required")
    campaign_id = str(uuid.uuid4())
    now = _now()
    utm_campaign = re.sub(r"[^a-z0-9]+", "-", payload.name.lower()).strip("-")[:80] or campaign_id[:8]
    if payload.segment == "customers":
        segment_sql = "role='customer' AND app_registered=0"
    elif payload.segment == "providers":
        segment_sql = "role='provider' AND app_registered=0"
    else:
        segment_sql = "app_registered=1"
    scheduled_at = None
    status = "prepared"
    if payload.scheduled_at is not None:
        if payload.scheduled_at.tzinfo is None:
            raise HTTPException(status_code=422, detail="scheduled_at must include a timezone")
        scheduled_at = payload.scheduled_at.astimezone(timezone.utc).isoformat()
        status = "scheduled"
    with _connect() as conn:
        conn.execute("""
            INSERT INTO whatsapp_marketing_campaigns(
                campaign_id,name,segment,country,city,content_sid,template_variables,utm_campaign,status,scheduled_at,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """, (campaign_id, payload.name, payload.segment, payload.country, payload.city, payload.content_sid,
              json.dumps(payload.template_variables), utm_campaign, status, scheduled_at, now))
        rows = conn.execute(f"""
            SELECT a.contact_id,a.phone_e164
            FROM whatsapp_marketing_audience a
            JOIN whatsapp_marketing_consent c ON c.phone_e164=a.phone_e164
            WHERE {segment_sql}
              AND LOWER(TRIM(a.country))=LOWER(TRIM(?))
              AND (?='' OR LOWER(TRIM(a.city))=LOWER(TRIM(?)))
              AND c.opted_in=1 AND c.opted_out_at IS NULL
            GROUP BY a.phone_e164
        """, (payload.country, payload.city, payload.city)).fetchall()
        for row in rows:
            conn.execute("""
                INSERT OR IGNORE INTO whatsapp_marketing_campaign_recipients(
                    campaign_id,phone_e164,contact_id,status,created_at
                ) VALUES(?,?,?,'pending',?)
            """, (campaign_id, row["phone_e164"], row["contact_id"], now))
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM whatsapp_marketing_campaign_recipients WHERE campaign_id=?",
            (campaign_id,),
        ).fetchone()["c"]
    return {
        "campaign_id": campaign_id,
        "name": payload.name,
        "segment": payload.segment,
        "country": payload.country,
        "city": payload.city,
        "eligible_recipients": count,
        "utm": {
            "utm_source": "whatsapp",
            "utm_medium": "marketing",
            "utm_campaign": utm_campaign,
        },
        "status": status,
        "scheduled_at": scheduled_at,
        "message_sent": False,
    }


@router.get("/campaigns/{campaign_id}/preview", dependencies=[Depends(_require_admin)])
def preview_campaign(campaign_id: str) -> Dict[str, Any]:
    init_schema()
    with _connect() as conn:
        campaign = conn.execute(
            "SELECT * FROM whatsapp_marketing_campaigns WHERE campaign_id=?", (campaign_id,)
        ).fetchone()
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")
        counts = conn.execute("""
            SELECT status,COUNT(*) AS count
            FROM whatsapp_marketing_campaign_recipients
            WHERE campaign_id=? GROUP BY status
        """, (campaign_id,)).fetchall()
        daily = conn.execute("""
            SELECT COUNT(DISTINCT phone_e164) AS c
            FROM whatsapp_marketing_sends
            WHERE created_at >= datetime('now','-24 hours')
        """).fetchone()["c"]
    return {
        "campaign": dict(campaign),
        "recipient_status": {row["status"]: row["count"] for row in counts},
        "unique_recipients_last_24h": daily,
        "daily_safety_cap": 250,
        "remaining_safety_capacity": max(0, 250 - daily),
    }


def _campaign_personalized_value(value: str, campaign_id: str, phone: str, utm_campaign: str) -> str:
    with _connect() as conn:
        row = conn.execute("""
            SELECT a.first_name,a.city FROM whatsapp_marketing_audience a
            JOIN whatsapp_marketing_campaign_recipients r ON r.contact_id=a.contact_id
            WHERE r.campaign_id=? AND r.phone_e164=?
        """, (campaign_id, phone)).fetchone()
    first_name = row["first_name"] if row else ""
    city = row["city"] if row else ""
    from urllib.parse import urlencode
    tracked_url = settings.serviceapp_download_url + "?" + urlencode({
        "utm_source": "whatsapp", "utm_medium": "marketing", "utm_campaign": utm_campaign
    })
    return value.replace("{{first_name}}", first_name).replace("{{city}}", city).replace("{{download_url}}", tracked_url)


@router.post("/campaigns/{campaign_id}/event", dependencies=[Depends(_require_admin)])
def record_campaign_event(campaign_id: str, phone: str, event_type: str, event_value: str = "") -> Dict[str, Any]:
    allowed = {"delivered", "read", "clicked", "app_installed", "app_registered", "lead_successful"}
    if event_type not in allowed:
        raise HTTPException(status_code=422, detail="Unsupported campaign event")
    normalized_phone = normalize_phone(phone)
    event_id = str(uuid.uuid4())
    with _connect() as conn:
        exists = conn.execute("SELECT 1 FROM whatsapp_marketing_campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Campaign not found")
        conn.execute("INSERT INTO whatsapp_marketing_events(event_id,campaign_id,phone_e164,event_type,event_value,occurred_at) VALUES(?,?,?,?,?,?)",
                     (event_id, campaign_id, normalized_phone, event_type, event_value[:500], _now()))
        if event_type in {"app_installed", "app_registered"}:
            column = "app_installed" if event_type == "app_installed" else "app_registered"
            conn.execute(f"UPDATE whatsapp_marketing_audience SET {column}=1,updated_at=? WHERE phone_e164=?", (_now(), normalized_phone))
    return {"recorded": True, "event_id": event_id, "event_type": event_type}


@router.get("/campaigns/{campaign_id}/report", dependencies=[Depends(_require_admin)])
def campaign_report(campaign_id: str) -> Dict[str, Any]:
    with _connect() as conn:
        campaign = conn.execute("SELECT * FROM whatsapp_marketing_campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")
        sends = conn.execute("SELECT status,COUNT(*) AS count FROM whatsapp_marketing_campaign_recipients WHERE campaign_id=? GROUP BY status", (campaign_id,)).fetchall()
        events = conn.execute("SELECT event_type,COUNT(DISTINCT phone_e164) AS unique_contacts FROM whatsapp_marketing_events WHERE campaign_id=? GROUP BY event_type", (campaign_id,)).fetchall()
        delivered = conn.execute("SELECT COUNT(DISTINCT phone_e164) AS c FROM whatsapp_marketing_campaign_recipients WHERE campaign_id=? AND status IN ('delivered','read')", (campaign_id,)).fetchone()["c"]
        registered = conn.execute("SELECT COUNT(DISTINCT phone_e164) AS c FROM whatsapp_marketing_events WHERE campaign_id=? AND event_type='app_registered'", (campaign_id,)).fetchone()["c"]
    estimated_cost = round(delivered * settings.whatsapp_marketing_cost_per_message_brl, 2)
    return {"campaign": dict(campaign), "recipient_status": {r["status"]: r["count"] for r in sends},
            "unique_events": {r["event_type"]: r["unique_contacts"] for r in events},
            "delivered_or_read": delivered, "estimated_meta_cost_brl": estimated_cost,
            "estimated_cost_per_registration_brl": round(estimated_cost / registered, 2) if registered else None}

@router.post("/campaigns/dispatch-due", dependencies=[Depends(_require_admin)])
def dispatch_due_campaigns(limit: int = 10) -> Dict[str, Any]:
    """Scheduled runner: only explicitly scheduled campaigns are dispatched, in capped batches."""
    init_schema()
    if limit < 1 or limit > 20:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 20")
    enabled = os.getenv("ENABLE_WHATSAPP_MARKETING", "false").strip().lower() in {"1", "true", "yes", "on"}
    dry_run = os.getenv("WHATSAPP_MARKETING_DRY_RUN", "true").strip().lower() not in {"0", "false", "no", "off"}
    if not enabled or dry_run:
        return {"automation": "paused", "reason": "marketing sending is disabled or dry-run is active", "campaigns_processed": 0, "message_sent": False}
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        due = conn.execute("SELECT campaign_id FROM whatsapp_marketing_campaigns WHERE status='scheduled' AND scheduled_at IS NOT NULL AND scheduled_at<=? ORDER BY scheduled_at LIMIT ?", (now, limit)).fetchall()
    results = []
    for item in due:
        campaign_id = item["campaign_id"]
        result = dispatch_campaign_batch(campaign_id, batch_size=25)
        with _connect() as conn:
            pending = conn.execute("SELECT COUNT(*) AS c FROM whatsapp_marketing_campaign_recipients WHERE campaign_id=? AND status='pending'", (campaign_id,)).fetchone()["c"]
            if pending == 0:
                conn.execute("UPDATE whatsapp_marketing_campaigns SET status='completed' WHERE campaign_id=?", (campaign_id,))
        results.append(result)
    return {"campaigns_processed": len(results), "results": results, "message_sent": any(x.get("message_sent", False) for x in results)}


@router.post("/campaigns/{campaign_id}/dispatch", dependencies=[Depends(_require_admin)])
def dispatch_campaign_batch(campaign_id: str, batch_size: int = 25) -> Dict[str, Any]:
    """Dispatch a small batch only; hard cap 250 unique recipients per rolling 24h."""
    init_schema()
    if batch_size < 1 or batch_size > 50:
        raise HTTPException(status_code=422, detail="batch_size must be between 1 and 50")
    with _connect() as conn:
        campaign = conn.execute(
            "SELECT * FROM whatsapp_marketing_campaigns WHERE campaign_id=?", (campaign_id,)
        ).fetchone()
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")
        daily = conn.execute("""
            SELECT COUNT(DISTINCT phone_e164) AS c
            FROM whatsapp_marketing_sends
            WHERE created_at >= datetime('now','-24 hours')
              AND status IN ('submitted','dry_run')
        """).fetchone()["c"]
        remaining = max(0, 250 - daily)
        recipients = conn.execute("""
            SELECT r.phone_e164,r.contact_id
            FROM whatsapp_marketing_campaign_recipients r
            WHERE r.campaign_id=? AND r.status='pending'
            ORDER BY r.created_at LIMIT ?
        """, (campaign_id, min(batch_size, remaining))).fetchall()
    if not recipients:
        return {"campaign_id": campaign_id, "processed": 0, "reason": "daily_cap_reached_or_no_pending_recipients", "message_sent": False}
    enabled = os.getenv("ENABLE_WHATSAPP_MARKETING", "false").strip().lower() in {"1","true","yes","on"}
    dry_run = os.getenv("WHATSAPP_MARKETING_DRY_RUN", "true").strip().lower() not in {"0","false","no","off"}
    if not enabled or dry_run:
        status = "dry_run" if dry_run else "disabled"
        now = _now()
        with _connect() as conn:
            for recipient in recipients:
                if _contacted_in_last_24h(conn, recipient["phone_e164"]):
                    conn.execute("""
                        UPDATE whatsapp_marketing_campaign_recipients SET status='excluded',error='already_contacted_in_last_24h'
                        WHERE campaign_id=? AND phone_e164=?
                    """, (campaign_id, recipient["phone_e164"]))
                    continue
                if not _active_consent(conn, recipient["phone_e164"]):
                    conn.execute("""
                        UPDATE whatsapp_marketing_campaign_recipients SET status='excluded',error='consent_missing_or_revoked'
                        WHERE campaign_id=? AND phone_e164=?
                    """, (campaign_id, recipient["phone_e164"]))
                    continue
                conn.execute("""
                    UPDATE whatsapp_marketing_campaign_recipients SET status=? WHERE campaign_id=? AND phone_e164=?
                """, (status, campaign_id, recipient["phone_e164"]))
                conn.execute("UPDATE whatsapp_marketing_audience SET whatsapp_campaign_status=?,last_whatsapp_campaign=?,updated_at=? WHERE phone_e164=?", (status, campaign_id, now, recipient["phone_e164"]))
                conn.execute("""
                    INSERT INTO whatsapp_marketing_sends(phone_e164,content_sid,status,created_at)
                    VALUES(?,?,?,?)
                """, (recipient["phone_e164"], campaign["content_sid"], status, now))
        return {"campaign_id": campaign_id, "processed": len(recipients), "status": status, "message_sent": False}
    if not settings.twilio_account_sid or not settings.twilio_auth_token or not settings.twilio_whatsapp_from:
        raise HTTPException(status_code=503, detail="Twilio WhatsApp sender is not configured")
    sent = 0
    failed = 0
    for recipient in recipients:
        phone = recipient["phone_e164"]
        with _connect() as conn:
            if _contacted_in_last_24h(conn, phone):
                conn.execute("""
                    UPDATE whatsapp_marketing_campaign_recipients SET status='excluded',error='already_contacted_in_last_24h'
                    WHERE campaign_id=? AND phone_e164=?
                """, (campaign_id, phone))
                continue
            if not _active_consent(conn, phone):
                conn.execute("""
                    UPDATE whatsapp_marketing_campaign_recipients SET status='excluded',error='consent_missing_or_revoked'
                    WHERE campaign_id=? AND phone_e164=?
                """, (campaign_id, phone))
                continue
        url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Messages.json"
        data = {
            "From": settings.twilio_whatsapp_from if settings.twilio_whatsapp_from.startswith("whatsapp:") else f"whatsapp:{settings.twilio_whatsapp_from}",
            "To": f"whatsapp:{phone}",
            "ContentSid": campaign["content_sid"],
            "ContentVariables": json.dumps({key: _campaign_personalized_value(value, campaign_id, phone, campaign["utm_campaign"]) for key, value in json.loads(campaign["template_variables"] or "{}").items()}, separators=(",", ":")),
            "StatusCallback": settings.public_base_url + "/api/whatsapp/marketing/status",
        }
        try:
            response = httpx.post(url, auth=(settings.twilio_account_sid, settings.twilio_auth_token), data=data, timeout=15.0)
            response.raise_for_status()
            sid = response.json().get("sid")
            now = _now()
            with _connect() as conn:
                conn.execute("""
                    UPDATE whatsapp_marketing_campaign_recipients SET status='submitted',twilio_sid=?
                    WHERE campaign_id=? AND phone_e164=?
                """, (sid, campaign_id, phone))
                conn.execute("""
                    INSERT INTO whatsapp_marketing_sends(phone_e164,content_sid,status,twilio_sid,created_at)
                    VALUES(?,?,'submitted',?,?)
                """, (phone, campaign["content_sid"], sid, now))
                conn.execute("UPDATE whatsapp_marketing_audience SET whatsapp_campaign_status='submitted',last_whatsapp_campaign=?,updated_at=? WHERE phone_e164=?", (campaign_id, now, phone))
            sent += 1
        except Exception as exc:
            with _connect() as conn:
                now = _now()
                conn.execute("""
                    UPDATE whatsapp_marketing_campaign_recipients SET status='failed',error=?
                    WHERE campaign_id=? AND phone_e164=?
                """, (str(exc)[:500], campaign_id, phone))
                conn.execute("""
                    INSERT INTO whatsapp_marketing_sends(phone_e164,content_sid,status,created_at)
                    VALUES(?,?,'failed',?)
                """, (phone, campaign["content_sid"], now))
                conn.execute("UPDATE whatsapp_marketing_audience SET whatsapp_campaign_status='failed',last_whatsapp_campaign=?,updated_at=? WHERE phone_e164=?", (campaign_id, now, phone))
            failed += 1
    return {"campaign_id": campaign_id, "submitted": sent, "failed": failed, "message_sent": sent > 0}

@router.post("/status")
async def twilio_marketing_status(request: Request) -> Dict[str, Any]:
    if not settings.twilio_auth_token:
        raise HTTPException(status_code=503, detail="Twilio status callback is not configured")
    raw = await request.body()
    parsed = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
    params = {key: values[-1] for key, values in parsed.items()}
    signature = request.headers.get("X-Twilio-Signature", "")
    url = settings.public_base_url.rstrip("/") + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    from twilio.request_validator import RequestValidator
    if not signature or not RequestValidator(settings.twilio_auth_token).validate(url, params, signature):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")
    sid = params.get("MessageSid", "")
    status = params.get("MessageStatus", "").lower()
    if not sid or status not in {"queued", "accepted", "sending", "sent", "delivered", "read", "failed", "undelivered"}:
        raise HTTPException(status_code=400, detail="Invalid Twilio status callback")
    allowed_transitions = {
        "submitted": {"queued", "accepted", "sending", "sent", "delivered", "read", "failed", "undelivered"},
        "queued": {"accepted", "sending", "sent", "delivered", "read", "failed", "undelivered"},
        "accepted": {"sending", "sent", "delivered", "read", "failed", "undelivered"},
        "sending": {"sent", "delivered", "read", "failed", "undelivered"},
        "sent": {"delivered", "read", "failed", "undelivered"},
        "delivered": {"read"},
        "read": set(),
        "failed": set(),
        "undelivered": set(),
    }
    with _connect() as conn:
        send_row = conn.execute(
            "SELECT phone_e164,status FROM whatsapp_marketing_sends WHERE twilio_sid=? ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        recipient = conn.execute(
            "SELECT phone_e164,campaign_id,status FROM whatsapp_marketing_campaign_recipients WHERE twilio_sid=?",
            (sid,),
        ).fetchone()
        if not send_row or not recipient:
            return {"updated": False, "message_status": status, "reason": "unknown_message_sid"}

        current_send_status = (send_row["status"] or "submitted").lower()
        current_recipient_status = (recipient["status"] or "pending").lower()
        send_can_advance = status == current_send_status or status in allowed_transitions.get(current_send_status, set())
        recipient_can_advance = status == current_recipient_status or status in allowed_transitions.get(current_recipient_status, set())
        if send_can_advance:
            conn.execute("UPDATE whatsapp_marketing_sends SET status=? WHERE twilio_sid=?", (status, sid))
        if recipient_can_advance:
            conn.execute("UPDATE whatsapp_marketing_campaign_recipients SET status=? WHERE twilio_sid=?", (status, sid))

        # Update the audience summary only when this SID is still the latest send
        # for the phone and the audience points at this same campaign.
        latest_send = conn.execute(
            "SELECT twilio_sid FROM whatsapp_marketing_sends WHERE phone_e164=? ORDER BY id DESC LIMIT 1",
            (recipient["phone_e164"],),
        ).fetchone()
        audience = conn.execute(
            "SELECT last_whatsapp_campaign FROM whatsapp_marketing_audience WHERE phone_e164=?",
            (recipient["phone_e164"],),
        ).fetchone()
        if (recipient_can_advance and latest_send and latest_send["twilio_sid"] == sid
                and audience and audience["last_whatsapp_campaign"] == recipient["campaign_id"]):
            conn.execute(
                "UPDATE whatsapp_marketing_audience SET whatsapp_campaign_status=?,updated_at=? WHERE phone_e164=?",
                (status, _now(), recipient["phone_e164"]),
            )
    return {"updated": bool(send_can_advance or recipient_can_advance), "message_status": status}
