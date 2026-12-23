from __future__ import annotations

import hashlib
from typing import Any, Dict, List

import httpx

from app.config import (
    ACTIVE_REGION,
    PROFESSIONS,
    REGION_CITIES,
    REGION_NEIGHBORHOODS,
    find_service_area_city,
    settings,
)
from app.database import Database


def _auth_headers() -> Dict[str, str]:
    headers: Dict[str, str] = {"Accept": "application/json", "Content-Type": "application/json"}
    if settings.aws_providers_api_key:
        if settings.aws_auth_header.lower() == "authorization":
            val = settings.aws_providers_api_key
            headers["Authorization"] = val if val.lower().startswith("bearer ") else f"Bearer {val}"
        else:
            headers[settings.aws_auth_header] = settings.aws_providers_api_key
    return headers


def _extract_items(payload: Any) -> List[Dict[str, Any]]:
    """Obsługuje różne formaty REST / ASP.NET / Dynamics CRM OData."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("value", "providers", "data", "items", "d", "results"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def _first_str(item: Dict[str, Any], *keys: str, default: str = "") -> str:
    for k in keys:
        val = item.get(k)
        if val is not None and str(val).strip():
            return str(val).strip()
    return default


def _normalize_category(raw_cat: str) -> str:
    low = raw_cat.lower().strip()
    if low in PROFESSIONS:
        return low
    for slug, cfg in PROFESSIONS.items():
        if slug in low or cfg.label_pt.lower() in low or cfg.label_pl.lower() in low:
            return slug
    return low or "marido_de_aluguel"


def normalize_aws_provider(item: Dict[str, Any]) -> Dict[str, Any]:
    """Mapuje rekord z AWS SQL Express / Microsoft Dynamics CRM na format tabeli `providers`."""
    email = _first_str(item, "email", "Email", "emailaddress1", "EmailAddress1").lower()
    neighborhood = _first_str(
        item, "neighborhood", "Neighborhood", "bairro", "Bairro", "address1_line2", "Address1_Line2", default="Centro"
    )
    city_raw = _first_str(
        item, "city", "City", "cidade", "Cidade", "address1_city", "Address1_City", default=ACTIVE_REGION.main_city
    )
    city = find_service_area_city(city_raw) or city_raw
    if city == ACTIVE_REGION.main_city:
        default_lat, default_lng = REGION_NEIGHBORHOODS.get(
            neighborhood, REGION_NEIGHBORHOODS["Centro"]
        )
    else:
        default_lat, default_lng = REGION_CITIES.get(
            city, REGION_NEIGHBORHOODS["Centro"]
        )
    pid = _first_str(
        item, "provider_id", "id", "Id", "contactid", "accountid",
        default=f"aws_{hashlib.sha256(email.encode()).hexdigest()[:10]}" if email else "",
    )
    raw_cat = _first_str(
        item, "service_category", "category", "Category", "specialty", "Specialty", "profissao", "Profissao"
    )
    lat_raw = item.get("lat") or item.get("Lat") or item.get("latitude") or item.get("Latitude") or item.get("address1_latitude")
    lng_raw = item.get("lng") or item.get("Lng") or item.get("longitude") or item.get("Longitude") or item.get("address1_longitude")

    langs = item.get("languages") or item.get("Languages") or ["pt"]
    if isinstance(langs, str):
        langs = [x.strip().lower() for x in langs.split(",") if x.strip()]

    return {
        "provider_id": pid,
        "name": _first_str(item, "name", "Name", "fullname", "FullName", "company_name", default=f"Profissional {ACTIVE_REGION.abbreviation}"),
        "email": email,
        "phone": _first_str(item, "phone", "Phone", "telephone1", "Telephone1", "mobilephone", "MobilePhone"),
        "service_category": _normalize_category(raw_cat),
        "city": city,
        "neighborhood": neighborhood,
        "lat": float(lat_raw) if lat_raw is not None else default_lat,
        "lng": float(lng_raw) if lng_raw is not None else default_lng,
        "languages": langs or ["pt"],
        "has_serviceapp": bool(item.get("has_serviceapp", True)),
        "source": "aws_dynamics_crm",
    }


def sync_providers_from_aws_webservice(db: Database) -> Dict[str, Any]:
    """
    Pobiera bazę usługodawców z Twojego WebService na AWS (SQL Express + Dynamics CRM)
    i zapisuje w lokalnej tabeli `providers` Agenta.
    """
    if not settings.aws_providers_api_url:
        return {
            "status": "skipped_not_configured",
            "message": "Ustaw AWS_PROVIDERS_API_URL w .env lub GitHub Secrets, aby zsynchronizować usługodawców z AWS SQL Express / Dynamics CRM.",
            "synced": 0,
        }

    resp = httpx.get(settings.aws_providers_api_url, headers=_auth_headers(), timeout=15.0)
    resp.raise_for_status()
    items = _extract_items(resp.json())

    synced = 0
    skipped_out_of_region = 0
    for item in items:
        normalized = normalize_aws_provider(item)
        if not normalized["email"]:
            continue
        if normalized["city"] not in REGION_CITIES:
            # Each regional agent keeps only its own service area, so the
            # Rio run does not import São Paulo providers (and vice versa).
            skipped_out_of_region += 1
            continue
        db.upsert_provider(normalized)
        synced += 1

    return {"status": "ok", "synced": synced, "total_received": len(items), "skipped_out_of_region": skipped_out_of_region, "region": ACTIVE_REGION.key}


def push_event_to_aws_webservice(event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Wysyła zdarzenie (lead_sold, provider_clicked_download, new_provider_discovered)
    do Twojego WebService na AWS, aby zaktualizować SQL Express / Dynamics CRM.
    """
    if settings.dry_run or not settings.aws_providers_api_url:
        return {"status": "dry_run_or_not_configured", "event_type": event_type}

    try:
        resp = httpx.post(
            f"{settings.aws_providers_api_url}/events",
            headers=_auth_headers(),
            json={"event_type": event_type, "data": data},
            timeout=10.0,
        )
        resp.raise_for_status()
        return {"status": "sent", "event_type": event_type}
    except Exception as exc:
        return {"status": "error", "event_type": event_type, "detail": str(exc)}


def sync_leads_to_aws(leads, public_base_url: str, cron_sync_token: str, post_fn=None) -> Dict[str, Any]:
    """POST ready/sent leads to the production API, fail-closed.

    Circuit-breaks on the first connection error: when
    leads.serviceapp.mobi is unreachable (empty reply, verified
    23 Dec 2026) retrying the same 30 leads every hour in both regions
    only burned run time and hid the real cause. One failed attempt is
    enough evidence the host is down; the next hourly run retries.
    """
    report: Dict[str, Any] = {
        "eligible": len(leads),
        "attempted": 0,
        "synced": 0,
        "failed": 0,
        "http_statuses": {},
    }
    if not cron_sync_token:
        report["configuration_error"] = "CRON_SYNC_TOKEN is missing; AWS sync was not attempted."
        print("[AWS SYNC] CRON_SYNC_TOKEN missing; refusing unauthenticated sync.")
        return report
    post = post_fn or httpx.post
    headers = {"X-Sync-Token": cron_sync_token}
    for row in leads:
        report["attempted"] += 1
        try:
            resp = post(
                f"{public_base_url.rstrip('/')}/api/sync/lead",
                json=row,
                headers=headers,
                timeout=6.0,
            )
        except Exception as exc:
            report["failed"] += 1
            report["host_unreachable"] = type(exc).__name__
            print(
                f"[AWS SYNC] Host unreachable ({type(exc).__name__}); "
                "stopping sync for this run instead of retrying every lead."
            )
            break
        status_key = str(resp.status_code)
        report["http_statuses"][status_key] = report["http_statuses"].get(status_key, 0) + 1
        if resp.status_code < 400:
            report["synced"] += 1
        else:
            report["failed"] += 1
            print(f"[AWS SYNC] API rejected one eligible lead: HTTP {resp.status_code}.")
    if not leads:
        print("[AWS SYNC] No leads in ready_to_send/sent state; nothing was eligible.")
    return report
