from __future__ import annotations

from typing import Any, Dict

import httpx

from app.config import PROFESSIONS, settings


def send_twilio_alert(
    to_phone: str,
    lead: Dict[str, Any],
    distance_km: float,
    channel: str = "sms",
) -> Dict[str, Any]:
    """
    Lekki adapter pod Twoje firmowe Twilio (SMS lub WhatsApp).
    W trybie DRY_RUN lub gdy ENABLE_TWILIO_ALERTS=false nie wysyła prawdziwych wiadomości.
    """
    prof = PROFESSIONS.get(lead["service_category"])
    prof_label = prof.label_pt if prof else lead["service_category"]
    bairro = lead.get("neighborhood") or lead.get("city") or "São Paulo"
    download_link = f"{settings.serviceapp_download_url}?ref={lead['lead_id']}"

    body = (
        f"ServiceApp SP: Novo pedido de {prof_label} em {bairro} ({distance_km:.1f} km, "
        f"~R$ {lead.get('estimated_value_brl', 300)}). "
        f"Pegue grátis (3 leads) no app: {download_link}"
    )

    if settings.dry_run or not settings.enable_twilio_alerts:
        return {"status": "dry_run", "channel": channel, "to": to_phone, "body": body}

    if not settings.twilio_account_sid or not settings.twilio_auth_token:
        return {"status": "skipped_no_twilio_credentials", "channel": channel, "to": to_phone}

    from_addr = settings.twilio_whatsapp_from if channel == "whatsapp" else settings.twilio_sms_from
    to_addr = f"whatsapp:{to_phone}" if (channel == "whatsapp" and not to_phone.startswith("whatsapp:")) else to_phone

    if not from_addr:
        return {"status": "skipped_missing_from_number", "channel": channel, "to": to_phone}

    url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Messages.json"
    resp = httpx.post(
        url,
        auth=(settings.twilio_account_sid, settings.twilio_auth_token),
        data={"From": from_addr, "To": to_addr, "Body": body},
        timeout=10.0,
    )
    resp.raise_for_status()
    return {"status": "sent", "channel": channel, "sid": resp.json().get("sid")}
