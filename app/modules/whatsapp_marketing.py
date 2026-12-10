from __future__ import annotations

import hmac
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict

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
        CREATE TABLE IF NOT EXISTS whatsapp_marketing_sends (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone_e164 TEXT NOT NULL,
            content_sid TEXT NOT NULL,
            status TEXT NOT NULL,
            twilio_sid TEXT,
            created_at TEXT NOT NULL
        );
        """)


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
