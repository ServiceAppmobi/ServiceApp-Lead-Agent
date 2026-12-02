from __future__ import annotations

import hashlib
from typing import Any, Dict, List

import httpx

from app.config import SAO_PAULO_NEIGHBORHOODS, settings
from app.database import Database


def sync_providers_from_aws_webservice(db: Database) -> Dict[str, Any]:
    """
    Pobiera bazę usługodawców z Twojego WebService na AWS (SQL Express + Dynamics CRM)
    i zapisuje w lokalnej tabeli `providers` Agenta.
    Oczekiwany format JSON z AWS: lista obiektów lub {"providers": [...]}.
    """
    if not settings.aws_providers_api_url:
        return {
            "status": "skipped_not_configured",
            "message": "Ustaw AWS_PROVIDERS_API_URL w pliku .env, aby zsynchronizować usługodawców z AWS SQL Express / Dynamics CRM.",
            "synced": 0,
        }

    headers: Dict[str, str] = {"Accept": "application/json"}
    if settings.aws_providers_api_key:
        headers["Authorization"] = f"Bearer {settings.aws_providers_api_key}"

    resp = httpx.get(settings.aws_providers_api_url, headers=headers, timeout=15.0)
    resp.raise_for_status()
    payload = resp.json()
    items: List[Dict[str, Any]] = payload if isinstance(payload, list) else payload.get("providers", [])

    synced = 0
    for item in items:
        email = str(item.get("email") or item.get("Email") or "").strip().lower()
        if not email:
            continue
        neighborhood = str(item.get("neighborhood") or item.get("bairro") or "Centro").strip()
        default_lat, default_lng = SAO_PAULO_NEIGHBORHOODS.get(neighborhood, SAO_PAULO_NEIGHBORHOODS["Centro"])
        pid = str(item.get("provider_id") or item.get("id") or f"aws_{hashlib.sha256(email.encode()).hexdigest()[:10]}")

        db.upsert_provider(
            {
                "provider_id": pid,
                "name": str(item.get("name") or item.get("Name") or "Profissional SP"),
                "email": email,
                "phone": str(item.get("phone") or item.get("Phone") or ""),
                "service_category": str(item.get("service_category") or item.get("category") or "marido_de_aluguel").lower(),
                "city": str(item.get("city") or item.get("City") or "São Paulo"),
                "neighborhood": neighborhood,
                "lat": float(item.get("lat") or default_lat),
                "lng": float(item.get("lng") or default_lng),
                "languages": item.get("languages") or ["pt"],
                "has_serviceapp": bool(item.get("has_serviceapp", True)),
                "source": "aws_dynamics_crm",
            }
        )
        synced += 1

    return {"status": "ok", "synced": synced}


def push_event_to_aws_webservice(event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Wysyła zdarzenie (np. lead_sold, provider_clicked_download, new_provider_discovered)
    do Twojego WebService na AWS, aby zaktualizować SQL Express / Dynamics CRM.
    """
    if settings.dry_run or not settings.aws_providers_api_url:
        return {"status": "dry_run_or_not_configured", "event_type": event_type}

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if settings.aws_providers_api_key:
        headers["Authorization"] = f"Bearer {settings.aws_providers_api_key}"

    try:
        resp = httpx.post(
            f"{settings.aws_providers_api_url}/events",
            headers=headers,
            json={"event_type": event_type, "data": data},
            timeout=10.0,
        )
        resp.raise_for_status()
        return {"status": "sent", "event_type": event_type}
    except Exception as exc:
        return {"status": "error", "event_type": event_type, "detail": str(exc)}
