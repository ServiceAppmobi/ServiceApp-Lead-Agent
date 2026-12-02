from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Dict, Optional, Tuple

import httpx

from app.config import PROFESSIONS, settings


def create_stripe_checkout_session(
    lead: Dict[str, Any],
    provider_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Tworzy sesję płatności Stripe Checkout (BRL) przez oficjalne REST API Stripe.
    """
    if not settings.stripe_secret_key:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured")

    prof = PROFESSIONS.get(lead["service_category"])
    prof_label = prof.label_pt if prof else lead["service_category"]
    bairro = lead.get("neighborhood") or lead.get("city") or "São Paulo"
    amount_centavos = int(settings.lead_price_brl) * 100

    success_url = (
        f"{settings.public_base_url}/lead/{lead['lead_id']}/buy"
        f"?provider_id={provider_id or ''}&paid=1&session_id={{CHECKOUT_SESSION_ID}}"
    )
    cancel_url = f"{settings.public_base_url}/lead/{lead['lead_id']}/buy?provider_id={provider_id or ''}&cancelled=1"

    form_data = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "line_items[0][price_data][currency]": "brl",
        "line_items[0][price_data][unit_amount]": str(amount_centavos),
        "line_items[0][price_data][product_data][name]": f"ServiceApp Lead #{lead['lead_id'].upper()} — {prof_label} ({bairro})",
        "line_items[0][price_data][product_data][description]": lead["service_detail"][:200],
        "line_items[0][quantity]": "1",
        "metadata[lead_id]": lead["lead_id"],
        "metadata[provider_id]": provider_id or "direct_checkout",
    }

    resp = httpx.post(
        "https://api.stripe.com/v1/checkout/sessions",
        auth=(settings.stripe_secret_key, ""),
        data=form_data,
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json()


def verify_stripe_webhook_signature(
    payload: bytes,
    sig_header: str,
    webhook_secret: str,
    tolerance_seconds: int = 300,
) -> Tuple[bool, str]:
    """
    Weryfikuje podpis HMAC-SHA256 nagłówka `Stripe-Signature` zgodnie ze specyfikacją Stripe.
    """
    if not sig_header:
        return False, "missing_signature_header"

    parts: Dict[str, str] = {}
    for item in sig_header.split(","):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            parts[k] = v

    timestamp = parts.get("t")
    signature = parts.get("v1")
    if not timestamp or not signature:
        return False, "invalid_signature_format"

    try:
        ts_int = int(timestamp)
    except ValueError:
        return False, "invalid_timestamp"

    if abs(int(time.time()) - ts_int) > tolerance_seconds:
        return False, "timestamp_out_of_tolerance"

    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(
        webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        return False, "signature_mismatch"

    return True, "ok"


def parse_stripe_event(payload: bytes) -> Dict[str, Any]:
    return json.loads(payload.decode("utf-8"))
