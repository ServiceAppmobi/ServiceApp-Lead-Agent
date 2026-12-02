from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Dict, Optional, Tuple

import httpx

from app.config import PROFESSIONS, settings


def format_currency_amount(unit_amount: int, currency: str = "brl") -> str:
    """Formatuje kwotę z centavos na czytelny napis, np. 1990 BRL -> 'R$ 19,90'."""
    amount = unit_amount / 100.0
    cur = (currency or "brl").lower()
    if cur == "brl":
        formatted = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"R$ {formatted}"
    if cur == "eur":
        return f"€ {amount:.2f}"
    if cur == "usd":
        return f"$ {amount:.2f}"
    return f"{amount:.2f} {cur.upper()}"


def get_stripe_product_price(
    product_id: Optional[str] = None,
    preferred_currency: str = "brl",
) -> Optional[Dict[str, Any]]:
    """
    Pobiera aktywną cenę (price_id, unit_amount, currency) ze Stripe dla produktu
    np. prod_ScqCtPDg6FFrTI (preferując walutę BRL dla Brazylii).
    """
    pid = (product_id or settings.stripe_product_id).strip()
    if not settings.stripe_secret_key or not pid:
        return None

    resp = httpx.get(
        "https://api.stripe.com/v1/prices",
        auth=(settings.stripe_secret_key, ""),
        params={"product": pid, "active": "true", "limit": 20},
        timeout=10.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Stripe Prices API error {resp.status_code}: {resp.text}")

    prices = resp.json().get("data", [])
    if not prices:
        return None

    # Najpierw szukaj ceny w BRL (Brazylia), potem pierwszej aktywnej
    chosen = next(
        (p for p in prices if (p.get("currency") or "").lower() == preferred_currency.lower() and p.get("unit_amount")),
        None,
    ) or next((p for p in prices if p.get("unit_amount")), prices[0])

    unit_amount = int(chosen.get("unit_amount") or 0)
    currency = (chosen.get("currency") or "brl").lower()
    return {
        "price_id": chosen["id"],
        "unit_amount": unit_amount,
        "currency": currency,
        "formatted": format_currency_amount(unit_amount, currency),
    }


def create_stripe_checkout_session(
    lead: Dict[str, Any],
    provider_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Tworzy sesję płatności Stripe Checkout używając dokładnego produktu i ceny ze Stripe
    (STRIPE_PRODUCT_ID, np. prod_ScqCtPDg6FFrTI dla Brazylii).
    """
    if not settings.stripe_secret_key:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured")

    is_public_backend = (
        settings.public_base_url.startswith("https://")
        and "127.0.0.1" not in settings.public_base_url
        and "localhost" not in settings.public_base_url
    )
    app_base = settings.serviceapp_download_url.rstrip("/") + "/"
    if is_public_backend:
        success_url = (
            f"{settings.public_base_url}/lead/{lead['lead_id']}/success"
            f"?provider_id={provider_id or ''}&session_id={{CHECKOUT_SESSION_ID}}"
        )
        cancel_url = f"{settings.public_base_url}/lead/{lead['lead_id']}/buy?provider_id={provider_id or ''}&cancelled=1"
    else:
        success_url = f"{app_base}?ref={lead['lead_id']}&paid=1&session_id={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{app_base}?ref={lead['lead_id']}&cancelled=1"

    form_data: Dict[str, str] = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "line_items[0][quantity]": "1",
        "client_reference_id": lead["lead_id"],
        "metadata[lead_id]": lead["lead_id"],
        "metadata[provider_id]": provider_id or "direct_checkout",
    }

    price_info = get_stripe_product_price(settings.stripe_product_id, preferred_currency="brl")
    if price_info and price_info.get("price_id"):
        form_data["line_items[0][price]"] = price_info["price_id"]
        price_formatted = price_info["formatted"]
    else:
        prof = PROFESSIONS.get(lead["service_category"])
        prof_label = prof.label_pt if prof else lead["service_category"]
        bairro = lead.get("neighborhood") or lead.get("city") or "São Paulo"
        amount_centavos = int(settings.lead_price_brl) * 100
        form_data["line_items[0][price_data][currency]"] = "brl"
        form_data["line_items[0][price_data][unit_amount]"] = str(amount_centavos)
        form_data["line_items[0][price_data][product_data][name]"] = (
            f"ServiceApp Lead #{lead['lead_id'].upper()} — {prof_label} ({bairro})"
        )
        price_formatted = format_currency_amount(amount_centavos, "brl")

    resp = httpx.post(
        "https://api.stripe.com/v1/checkout/sessions",
        auth=(settings.stripe_secret_key, ""),
        data=form_data,
        timeout=10.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Stripe Checkout API error {resp.status_code}: {resp.text}")

    data = resp.json()
    data["price_formatted"] = price_formatted
    return data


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


def verify_stripe_checkout_session(session_id: str) -> Dict[str, Any]:
    """
    Pobiera sesję ze Stripe API, aby natychmiast po powrocie z płatności potwierdzić
    payment_status == 'paid' (bez czekania na opóźnienie webhooka).
    """
    if not settings.stripe_secret_key:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured")

    resp = httpx.get(
        f"https://api.stripe.com/v1/checkout/sessions/{session_id}",
        auth=(settings.stripe_secret_key, ""),
        timeout=10.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Stripe Session Verify error {resp.status_code}: {resp.text}")
    return resp.json()


def parse_stripe_event(payload: bytes) -> Dict[str, Any]:
    return json.loads(payload.decode("utf-8"))
