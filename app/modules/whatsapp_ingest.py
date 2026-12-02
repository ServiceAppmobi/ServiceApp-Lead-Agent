from __future__ import annotations

import re
from typing import Any, Dict, List

from app.config import INTENT_KEYWORDS, PROFESSIONS
from app.database import Database
from app.models import RawPostIn
from app.modules.crawler import ingest_raw_post

# Format eksportu WhatsApp (Android / iOS, Brazylia i Europa):
# "02/12/2026 14:35 - Maria: Preciso de encanador em Pinheiros..."
# "[02/12/2026, 14:35:10] João: Alguém indica eletricista em Moema?"
WHATSAPP_LINE_RE = re.compile(
    r"^\[?(\d{1,2}/\d{1,2}/\d{2,4}),?\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s?[APMapm\.]{2,4})?)\]?\s*(?:-|\u2013)?\s*([^:]{1,80}):\s+(.+)$"
)

PHONE_RE = re.compile(r"(\+?55\s?\(?\d{2}\)?\s?9?\d{4}[-\s]?\d{4}|\(?\d{2}\)?\s?9\d{4}[-\s]?\d{4})")


def _looks_like_service_request(text: str) -> bool:
    low = text.lower()
    if len(low) < 15:
        return False
    has_intent = any(kw in low for kws in INTENT_KEYWORDS.values() for kw in kws)
    has_profession = any(
        kw in low for cfg in PROFESSIONS.values() for kw in cfg.keywords_pt
    )
    return has_intent and has_profession


def ingest_twilio_whatsapp_message(
    db: Database,
    from_raw: str,
    body: str,
    profile_name: str = "Cliente WhatsApp",
) -> Dict[str, Any]:
    """Przetwarza przychodzącą wiadomość z Twojego firmowego numeru Twilio WhatsApp."""
    clean_phone = from_raw.replace("whatsapp:", "").strip()
    digits = re.sub(r"\D", "", clean_phone)
    wa_url = f"https://wa.me/{digits}" if digits else "https://web.whatsapp.com"

    post = RawPostIn(
        source="Twilio WhatsApp Direct",
        text=body.strip()[:1000],
        author_name=(profile_name or "Cliente WhatsApp").strip()[:80],
        author_url=wa_url,
        author_phone=clean_phone,
        language="pt",
    )
    return ingest_raw_post(db, post)


def import_whatsapp_group_export(
    db: Database,
    raw_text: str,
    group_name: str = "Grupo WhatsApp SP",
) -> Dict[str, Any]:
    """
    Parsuje wyeksportowany plik .txt z grupy WhatsApp (São Paulo),
    odrzuca zwykłe rozmowy i zapisuje wyłącznie realne zapytania o usługi.
    """
    parsed_messages: List[Dict[str, str]] = []
    current: Dict[str, str] = {}

    for line in (raw_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = WHATSAPP_LINE_RE.match(line)
        if m:
            if current:
                parsed_messages.append(current)
            date_str, _time_str, sender, body = m.groups()
            current = {"date": date_str, "sender": sender.strip(), "body": body.strip()}
        elif current:
            current["body"] = f"{current['body']} {line}".strip()[:1000]

    if current:
        parsed_messages.append(current)

    inserted_ids: List[str] = []
    skipped_chatter = 0

    for msg in parsed_messages:
        body = msg["body"]
        if not _looks_like_service_request(body):
            skipped_chatter += 1
            continue

        phone_match = PHONE_RE.search(body) or PHONE_RE.search(msg["sender"])
        phone = phone_match.group(1) if phone_match else ""
        digits = re.sub(r"\D", "", phone)

        # Jeśli nie wspomniano wprost "São Paulo", dopisujemy kontekst grupy SP
        enriched_text = body if ("são paulo" in body.lower() or "sao paulo" in body.lower()) else f"{body} (São Paulo)"

        post = RawPostIn(
            source=f"WhatsApp Group: {group_name} ({msg['date']})",
            text=enriched_text[:1000],
            author_name=msg["sender"][:80],
            author_url=f"https://wa.me/{digits}" if digits else f"whatsapp://{group_name}/{msg['sender']}",
            author_phone=phone,
            language="pt",
        )
        res = ingest_raw_post(db, post)
        if res["inserted"]:
            inserted_ids.append(res["id"])

    return {
        "group_name": group_name,
        "total_messages_parsed": len(parsed_messages),
        "service_requests_ingested": len(inserted_ids),
        "chatter_ignored": skipped_chatter,
        "raw_post_ids": inserted_ids,
    }
