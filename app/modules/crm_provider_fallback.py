"""Read-only CRM (Dataverse) provider fallback for São Paulo leads.

The company outreach agent (Working-AI-Agents) stores São Paulo metro
service companies in Dynamics/Dataverse ``leads``. Web discovery from
GitHub Actions IPs is currently blocked (Brave HTTP 429), so when the
on-demand web search for a lead finds nobody, this module reads that
existing company pool directly and hands candidates to the normal
save/match/verify/send pipeline. It never writes to CRM: no PATCH,
no POST to ``/leads``, only the OAuth token request and GET reads.

Scope is deliberately narrow: São Paulo region only and the seven
categories the company agent actually classifies. Rio and the other
Lead Agent categories still need a web discovery source (Exa/Tavily
decision pending). Caps, max-3-per-lead, email verification and
suppression checks are unchanged because candidates go through the
same ``save_candidate`` path as web hits.

Configuration (same seven secrets as Working-AI-Agents, values only in
GitHub Actions secrets / workflow env, never in code):
DATAVERSE_URL, DATAVERSE_TENANT_ID, DATAVERSE_CLIENT_ID,
DATAVERSE_CLIENT_SECRET, CRM_FIELD_PREFIX, CRM_PUBLISHER_PREFIX,
CRM_FIELD_CITY. Without them the fallback is inert and logs why.
"""
from __future__ import annotations

import datetime
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

# CRM category (company agent) -> Lead Agent profession slug.
CRM_CATEGORY_TO_SLUG: Dict[str, str] = {
    "elétrica": "eletricista",
    "hidráulica": "encanador",
    "limpeza": "limpeza",
    "reformas": "pintura_reforma",
    "ar-condicionado": "ar_condicionado",
    "jardinagem": "jardim_pets",
    "montagem": "marido_de_aluguel",
}
SLUG_TO_CRM_CATEGORY: Dict[str, str] = {
    slug: category for category, slug in CRM_CATEGORY_TO_SLUG.items()
}

REQUIRED_ENV = (
    "DATAVERSE_URL",
    "DATAVERSE_TENANT_ID",
    "DATAVERSE_CLIENT_ID",
    "DATAVERSE_CLIENT_SECRET",
)
# Field-name secrets have working defaults in the company agent, but
# Pawel copies all seven so both agents read identical field names.
FIELD_ENV = ("CRM_FIELD_PREFIX", "CRM_PUBLISHER_PREFIX", "CRM_FIELD_CITY")

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_PERMANENT_DELIVERY = frozenset({"bounced", "complained", "suppressed"})
# A company mailed by the company agent less than this long ago is not
# mailed a lead offer too (one inbox, two agents, same domain).
MIN_HOURS_SINCE_LAST_SENT = 48

# One Dataverse read per category per process (one cron run).
_CACHE: Dict[str, Tuple[List[Dict[str, Any]], List[str]]] = {}


def reset_crm_fallback_cache() -> None:
    _CACHE.clear()


def missing_env() -> List[str]:
    return [name for name in REQUIRED_ENV if not os.getenv(name, "").strip()]


def _fld(name: str) -> str:
    """Custom Dataverse field logical name, same rule as agent_crm.py."""
    prefix = os.getenv("CRM_FIELD_PREFIX", "cr841_")
    publisher = os.getenv("CRM_PUBLISHER_PREFIX", "new_")
    if name == "city":
        logical = os.getenv("CRM_FIELD_CITY") or prefix + "displayname"
    else:
        logical = prefix + "serviceapp" + name
    return logical if logical.startswith(publisher) else publisher + logical


def _token() -> str:
    tenant = os.environ["DATAVERSE_TENANT_ID"].strip()
    org = os.environ["DATAVERSE_URL"].strip().rstrip("/")
    resp = httpx.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={
            "client_id": os.environ["DATAVERSE_CLIENT_ID"].strip(),
            "client_secret": os.environ["DATAVERSE_CLIENT_SECRET"].strip(),
            "grant_type": "client_credentials",
            "scope": org + "/.default",
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    return str(resp.json()["access_token"])


def _fetch_rows(crm_category: str, top: int = 100) -> List[Dict[str, Any]]:
    org = os.environ["DATAVERSE_URL"].strip().rstrip("/")
    custom = [
        "city", "category", "status", "suppressed", "suppressionreason",
        "deliverystatus", "lastsentat", "confidence", "discoveredat",
    ]
    select = ",".join(
        ["leadid", "companyname", "emailaddress1", "telephone1",
         "mobilephone", "websiteurl"] + [_fld(name) for name in custom]
    )
    escaped = crm_category.replace("'", "''")
    resp = httpx.get(
        org + "/api/data/v9.2/leads",
        headers={
            "Authorization": "Bearer " + _token(),
            "Accept": "application/json",
            "OData-Version": "4.0",
            "OData-MaxVersion": "4.0",
        },
        params={
            "$filter": f"{_fld('category')} eq '{escaped}'",
            "$select": select,
            "$top": str(top),
        },
        timeout=45.0,
    )
    resp.raise_for_status()
    rows = resp.json().get("value", [])
    return rows if isinstance(rows, list) else []


def _parse_datetime(value: Any) -> Optional[datetime.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _soft_bounce_retry_after(row: Dict[str, Any], today: datetime.date) -> bool:
    """True while a CRM soft-bounce pause (next_retry) is still running."""
    reason = str(row.get(_fld("suppressionreason")) or "")
    if not reason.startswith("soft_bounce:"):
        return False
    for part in reason.split(";"):
        if part.startswith("next_retry="):
            try:
                return today < datetime.date.fromisoformat(part.split("=", 1)[1][:10])
            except ValueError:
                return False
    return False


def classify_rows(
    rows: List[Dict[str, Any]],
    crm_category: str,
    now: Optional[datetime.datetime] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Split CRM rows into sendable candidates and suppressed emails.

    Pure function (no network) so every filter is unit-testable.
    Delivered/opened/clicked companies sort first: their address is
    proven reachable, unlike ``new`` rows nobody has mailed yet.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    candidates: List[Dict[str, Any]] = []
    suppressed: List[str] = []
    seen: set = set()
    for row in rows:
        if str(row.get(_fld("category")) or "").strip().lower() != crm_category:
            continue  # includes "não verificada" and any drift
        email = str(row.get("emailaddress1") or "").strip().lower()
        if not _EMAIL_RE.fullmatch(email) or email in seen:
            continue
        seen.add(email)
        status = str(row.get(_fld("status")) or "").strip().lower()
        delivery = str(row.get(_fld("deliverystatus")) or "").strip().lower()
        if row.get(_fld("suppressed")) or status == "suppressed" or delivery in _PERMANENT_DELIVERY:
            suppressed.append(email)
            continue
        if status in ("rejected", "sending"):
            continue
        if delivery == "soft_bounced" and _soft_bounce_retry_after(row, now.date()):
            continue
        last_sent = _parse_datetime(row.get(_fld("lastsentat")))
        if last_sent and (now - last_sent) < datetime.timedelta(
            hours=MIN_HOURS_SINCE_LAST_SENT
        ):
            continue
        try:
            confidence = float(row.get(_fld("confidence")) or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        candidates.append({
            "name": str(row.get("companyname") or "").strip(),
            "email": email,
            "phone": str(row.get("mobilephone") or row.get("telephone1") or "").strip(),
            "city": str(row.get(_fld("city")) or "").strip(),
            "website": str(row.get("websiteurl") or "").strip(),
            "delivery_status": delivery,
            "confidence": confidence,
            "last_sent_at": last_sent,
        })
    proven = {"delivered": 0, "opened": 0, "clicked": 0}
    candidates.sort(key=lambda c: (
        proven.get(c["delivery_status"], 1),
        -c["confidence"],
        c["last_sent_at"] or datetime.datetime.min.replace(
            tzinfo=datetime.timezone.utc),
        c["email"],
    ))
    return candidates, suppressed


def fetch_crm_candidates(
    profession_slug: str,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Candidates + suppressed emails for one Lead Agent category.

    Returns empty lists (and logs one line) when the category is not
    one of the seven, secrets are missing, or Dataverse errors: the
    fallback must never break a lead run that web search could serve.
    """
    crm_category = SLUG_TO_CRM_CATEGORY.get(profession_slug)
    if not crm_category:
        return [], []
    if profession_slug in _CACHE:
        return _CACHE[profession_slug]
    missing = missing_env()
    if missing:
        print(
            "[crm-fallback] inert, missing env: " + ", ".join(missing)
            + " (add the 7 Dataverse/CRM secrets and pass them in the workflow env)"
        )
        _CACHE[profession_slug] = ([], [])
        return _CACHE[profession_slug]
    try:
        rows = _fetch_rows(crm_category)
    except Exception as exc:  # network, auth, HTTP: log, never raise
        status = getattr(getattr(exc, "response", None), "status_code", None)
        print(
            f"[crm-fallback] Dataverse read failed category={crm_category!r} "
            f"status={status} error={type(exc).__name__}"
        )
        _CACHE[profession_slug] = ([], [])
        return _CACHE[profession_slug]
    candidates, suppressed = classify_rows(rows, crm_category)
    print(
        f"[crm-fallback] category={crm_category!r} rows={len(rows)} "
        f"candidates={len(candidates)} suppressed={len(suppressed)}"
    )
    _CACHE[profession_slug] = (candidates, suppressed)
    return _CACHE[profession_slug]
