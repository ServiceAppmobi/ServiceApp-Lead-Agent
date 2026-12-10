from __future__ import annotations

import math
import re
from typing import Any, Dict, List

import httpx

from app.config import PROFESSIONS, find_service_area_city, settings
from app.database import Database


def _auth_headers() -> Dict[str, str]:
    """Build credentials only for a separately configured integration identity."""
    if not settings.aws_providers_api_key:
        raise RuntimeError("Dedicated read-only WebService credential is not configured")
    header_name = settings.aws_auth_header.strip()
    if not header_name or header_name.lower() in {"host", "content-length"}:
        raise RuntimeError("Invalid WebService authentication header")
    headers: Dict[str, str] = {"Accept": "application/json", header_name: settings.aws_providers_api_key}
    return headers


def _extract_items(payload: Any) -> List[Dict[str, Any]]:
    """Accept only known list envelopes; malformed payloads fail closed."""
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = next(
            (payload[key] for key in ("value", "providers", "data", "items", "d", "results")
             if isinstance(payload.get(key), list)),
            None,
        )
        if items is None:
            raise ValueError("WebService response does not contain a provider list")
    else:
        raise ValueError("WebService response must be a JSON list or object envelope")
    if any(not isinstance(item, dict) for item in items):
        raise ValueError("WebService provider list contains a non-object record")
    return items


def _first_str(item: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _normalize_category(raw_cat: str) -> str:
    low = raw_cat.casefold().strip()
    if low in PROFESSIONS:
        return low
    for slug, cfg in PROFESSIONS.items():
        if low in {cfg.label_pt.casefold(), cfg.label_pl.casefold()}:
            return slug
    raise ValueError("Provider has no recognized canonical service category")


def _required_coordinate(item: Dict[str, Any], *keys: str) -> float:
    raw = next((item[key] for key in keys if item.get(key) is not None and str(item[key]).strip()), None)
    if raw is None:
        raise ValueError("Provider is missing an explicit coordinate")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Provider coordinate is not numeric") from None
    if not math.isfinite(value):
        raise ValueError("Provider coordinate is not finite")
    return value


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
    raise ValueError("Provider boolean field has an unsupported value")


def normalize_aws_provider(item: Dict[str, Any]) -> Dict[str, Any]:
    """
    Strictly map a verified provider response into the agent's local provider shape.
    Missing identity, service, city, or coordinates are rejected instead of guessed.
    """
    pid = _first_str(item, "provider_id", "id", "Id", "contactid", "accountid")
    if not pid:
        raise ValueError("Provider is missing a stable CRM provider ID")

    email = _first_str(item, "email", "Email", "emailaddress1", "EmailAddress1").lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ValueError("Provider is missing a valid email address required by the local schema")

    raw_cat = _first_str(
        item, "service_category", "category", "Category", "specialty", "Specialty", "profissao", "Profissao"
    )
    category = _normalize_category(raw_cat)

    city_raw = _first_str(item, "city", "City", "cidade", "Cidade", "address1_city", "Address1_City")
    city = find_service_area_city(city_raw)
    if not city:
        raise ValueError("Provider city is missing or outside the configured service area")

    lat = _required_coordinate(item, "lat", "Lat", "latitude", "Latitude", "address1_latitude")
    lng = _required_coordinate(item, "lng", "Lng", "longitude", "Longitude", "address1_longitude")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("Provider coordinates are outside valid latitude/longitude ranges")

    languages = item.get("languages", item.get("Languages", ["pt"]))
    if isinstance(languages, str):
        languages = [part.strip().lower() for part in languages.split(",") if part.strip()]
    if not isinstance(languages, list) or any(not isinstance(part, str) or not part.strip() for part in languages):
        raise ValueError("Provider languages must be a list of non-empty strings")

    return {
        "provider_id": pid,
        "name": _first_str(item, "name", "Name", "fullname", "FullName", "company_name") or email,
        "email": email,
        "phone": _first_str(item, "phone", "Phone", "telephone1", "Telephone1", "mobilephone", "MobilePhone"),
        "service_category": category,
        "city": city,
        "neighborhood": _first_str(item, "neighborhood", "Neighborhood", "bairro", "Bairro", "address1_line2", "Address1_Line2"),
        "lat": lat,
        "lng": lng,
        "languages": languages or ["pt"],
        "has_serviceapp": _as_bool(item.get("has_serviceapp"), default=False),
        "source": "aws_dynamics_crm",
    }


def sync_providers_from_aws_webservice(db: Database) -> Dict[str, Any]:
    """
    Read provider records only from a separately approved HTTPS read-only endpoint.
    This remains inactive until endpoint and dedicated credential are configured.
    """
    if not settings.enable_aws_provider_sync:
        return {"status": "disabled_by_feature_flag", "synced": 0}
    if not settings.aws_providers_api_url:
        return {"status": "skipped_not_configured", "synced": 0}
    if not settings.aws_providers_api_url.lower().startswith("https://"):
        return {"status": "blocked_non_https", "synced": 0}
    headers = _auth_headers()

    resp = httpx.get(settings.aws_providers_api_url, headers=headers, timeout=15.0)
    resp.raise_for_status()
    items = _extract_items(resp.json())

    synced = 0
    rejected = 0
    for item in items:
        try:
            normalized = normalize_aws_provider(item)
        except ValueError:
            rejected += 1
            continue
        db.upsert_provider(normalized)
        synced += 1

    return {"status": "ok", "synced": synced, "rejected": rejected, "total_received": len(items)}


def push_event_to_aws_webservice(event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """CRM write-back is intentionally disabled: no approved write endpoint exists."""
    return {"status": "blocked_no_approved_write_endpoint", "event_type": event_type}
